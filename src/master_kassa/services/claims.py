import asyncio
import re
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from master_kassa.db.models import Approval, Asset, Business, Client, Notification, PaymentOp, RefundOp, WorkOrder, now, utc
from master_kassa.db.repositories import approval_for_event, locked_order, notify
from master_kassa.domain.states import ConsentType, OperationStatus, Purpose
from master_kassa.llm.claim_tools import ClaimTools
from master_kassa.llm.investigation import INVESTIGATION_DEADLINE, REFUNDS, InvestigationUnavailable
from master_kassa.llm.privacy import redact_personal_data
from master_kassa.rules.consent import from_action
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import BUSINESS_TIME
from master_kassa.services.orders import FlowError

CLAIM = "client_claim"
MANUAL_REVIEW = {"state": "review", "version": 1, "decision": "review",
                 "owner_text": "Данных для предложения недостаточно. Проверьте обращение вручную."}
ORDER_REFERENCE = re.compile(r"(?:\bзаказ(?:а|у|ом|е)?\s+|[#№]\s*)[#№]?\s*(\d{1,10})\b", re.I)
DECISIONS = {
    "refund_full": "Полный возврат платежа",
    "refund_partial": "Частичный возврат",
    "redo_without_refund": "Переделать работу без возврата",
    "reject": "Отказать по претензии",
    "review": "Нужна ручная проверка",
}
PAYMENT_PURPOSES = {Purpose.DIAGNOSTICS: "диагностика", Purpose.FINAL: "итоговый ремонт", Purpose.EXTRA: "допработы"}


def claim_resolution_text(order_id, decision):
    prefix = f"По заказу №{order_id} "
    if decision == "redo_without_refund":
        return f"Согласовали бесплатную переделку по заказу №{order_id}. Запросите время визита у мастера."
    if decision == "reject":
        return prefix + "владелец отклонил претензию. За подробностями обратитесь в сервис."
    if decision == "proposal_rejected":
        return prefix + "владелец отклонил предложенное решение. Уточните дальнейшие действия в сервисе."
    return prefix + "владелец рассмотрел претензию. За подробностями обратитесь в сервис."


def claim_client_label(client, actor):
    return " ".join(client.name.split()) or f"Telegram ID {actor}"


def payment_label(payment):
    date = utc(payment.provider_paid_at or payment.created_at).astimezone(BUSINESS_TIME).date().isoformat()
    date_label = "оплачен" if payment.provider_paid_at else "создан"
    return f"№{payment.id} · {PAYMENT_PURPOSES[payment.purpose]} · {date_label} {date}"


def refund_needs_warranty_decision(details):
    coverage = details.get("line_warranties", {})
    return details["decision"] in REFUNDS and (
        not details.get("line_indexes")
        or any(coverage.get(str(index), {}).get("within_warranty_window") is not True
               for index in details["line_indexes"])
    )


class Claims:
    def __init__(self, orders, refunds, investigator):
        self.orders, self.refunds, self.investigator = orders, refunds, investigator
        self.sessions, self.catalog = orders.sessions, orders.catalog

    async def choices(self, actor, complaint):
        async with self.sessions() as session:
            rows = list((await session.execute(select(WorkOrder.id, Asset.description).join(
                Client, Client.id == WorkOrder.client_id,
            ).join(Asset, Asset.id == WorkOrder.asset_id).where(
                WorkOrder.business_id == self.orders.business_id, Client.tg_id == actor,
            ).order_by(WorkOrder.id.desc()))).tuples())
        refs = {int(match) for match in ORDER_REFERENCE.findall(complaint)}
        if refs and not (rows := [row for row in rows if row[0] in refs]):
            raise FlowError("Заказ с таким номером не найден среди ваших заказов.")
        return rows

    async def _by_message(self, session, actor, event_key):
        return await session.scalar(select(Approval).join(WorkOrder).where(
            WorkOrder.business_id == self.orders.business_id, Approval.type == CLAIM,
            Approval.actor_tg_id == actor, Approval.event_key == event_key,
        ))

    async def existing_submission(self, actor, event_key):
        async with self.sessions() as session:
            claim = await self._by_message(session, actor, event_key)
            return (claim.id, claim.work_order_id) if claim else None

    async def submit(self, order_id, action):
        complaint = action.text.strip()
        if not 1 <= len(complaint) <= 4000:
            raise FlowError("Опишите проблему сообщением до 4000 символов.")
        action = replace(action, text=complaint)
        with ExitStack() as admission:
            async with self.sessions.begin() as session:
                # One Telegram message can open only one claim, even with concurrent order selections.
                business = await session.get(Business, self.orders.business_id, with_for_update=True)
                order, client = await self.orders.client_order(session, order_id, action.actor)
                existing = await self._by_message(session, action.actor, action.event_key)
                if existing:
                    if existing.work_order_id != order_id:
                        raise FlowError(f"Эта претензия уже оформлена по заказу №{existing.work_order_id}.")
                    return existing.id
                if not business.owner_tg_ids:
                    raise FlowError("Приём претензий пока недоступен. Обратитесь в сервис.")
                admission.enter_context(self.orders.expensive.admit(action.actor))
                model_text = redact_personal_data(complaint, (client.name, client.email, client.phone))
                claim = from_action(order, action, CLAIM, Purpose.REFUND, None)
                # A review claim without an initial card is a durable investigation job.
                claim.details = MANUAL_REVIEW
                session.add(claim)
                await session.flush()

            tools = ClaimTools(self.refunds.guard, self.orders.business_id, order_id, self.catalog, utc(claim.created_at))
            try:
                async with asyncio.timeout(INVESTIGATION_DEADLINE):
                    details = await self._investigate(model_text, tools)
            except (InvestigationUnavailable, TimeoutError):
                details = MANUAL_REVIEW

        await self._finish_investigation(order_id, claim.id, details)
        return claim.id

    @staticmethod
    def _with_initial_card():
        return select(Notification.id).where(
            Notification.work_order_id == Approval.work_order_id, Notification.kind == "claim_proposal",
            Notification.data["claim_id"].as_integer() == Approval.id,
        ).exists()

    async def recover_investigations(self):
        expired = now() - timedelta(seconds=INVESTIGATION_DEADLINE)
        async with self.sessions() as session:
            pending = (await session.execute(select(Approval.work_order_id, Approval.id).join(WorkOrder).where(
                WorkOrder.business_id == self.orders.business_id, Approval.type == CLAIM,
                Approval.created_at <= expired, Approval.details["state"].as_string() == "review",
                Approval.details["version"].as_integer() == 1, ~self._with_initial_card(),
            ).order_by(Approval.id).limit(50))).all()
        for order_id, claim_id in pending:
            await self._finish_investigation(order_id, claim_id, MANUAL_REVIEW)

    async def _finish_investigation(self, order_id, claim_id, details):
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            business = await session.get(Business, order.business_id)
            saved = await session.scalar(select(Approval).where(Approval.id == claim_id, ~self._with_initial_card()))
            if saved is None or saved.details != MANUAL_REVIEW or not business.owner_tg_ids:
                return
            saved.details = details
            RulesGuard._audit(session, "claim_investigation", order.id, details["state"] == "proposed",
                              details["decision"] if details["state"] == "proposed" else "manual_review")
            await self._owner_cards(session, order, business, saved)

    async def _investigate(self, complaint, tools):
        proposal = await self.investigator.run(complaint, tools)
        details = {
            **proposal.model_dump(), "state": "proposed", "version": 1,
            "warranty": self._rule(proposal.warranty_category),
            "owner_text": f"Изучены данные заказа №{tools.order_id} и правила гарантии.",
        }
        if proposal.decision not in REFUNDS:
            return details
        payment = tools.payments[proposal.payment_ref]
        indexes = sorted(proposal.line_indexes or range(len(payment.receipt["items"])))
        categories = tools.categories[payment.id]
        details.update(
            line_indexes=indexes, line_categories=categories, line_warranties=tools.line_warranties[payment.id],
            warranty_rules={category: self._rule(category) for category in set(categories.values())
                            if category in self.catalog.warranty},
        )
        async with self.sessions.begin() as session:
            order = await session.get(WorkOrder, tools.order_id)
            try:
                amount, receipt = await self.refunds.preview(session, order, payment, indexes)
            except GuardViolation as exc:
                details.update(state="review", owner_text=str(exc))
            else:
                details.update(self._refund_details(amount, receipt))
        return details

    def _rule(self, category):
        rule = self.catalog.warranty.get(category)
        return {"category": category, **rule.model_dump()} if rule else None

    def _refund_details(self, amount, receipt):
        return {
            "amount": str(amount),
            "exceeds_threshold": amount > self.catalog.business.owner_refund_threshold,
            "lines": [item["description"] for item in receipt["items"]],
        }

    @staticmethod
    async def _owner_cards(session, order, business, claim):
        details = claim.details
        payment = await session.get(PaymentOp, details["payment_ref"]) if details.get("payment_ref") else None
        client = await session.get(Client, order.client_id)
        for owner in set(business.owner_tg_ids):
            await notify(session, order, owner, "claim_proposal",
                         f"{claim.id}:{claim.details['version']}:{owner}", claim_id=claim.id,
                         client_label=claim_client_label(client, claim.actor_tg_id), complaint=claim.raw_text[:700],
                         payment_label=payment_label(payment) if payment else None,
                         **details)

    async def _owner_claim(self, session, claim_id, actor, version):
        claim = await session.get(Approval, claim_id)
        if claim is None or claim.type != CLAIM:
            raise FlowError("Претензия не найдена.")
        order = await locked_order(session, claim.work_order_id)
        if order.business_id != self.orders.business_id:
            raise FlowError("Претензия не найдена.")
        business = await session.get(Business, order.business_id)
        if actor not in business.owner_tg_ids:
            raise FlowError("Решение по претензии доступно владельцу.")
        await session.refresh(claim)
        if claim.details["version"] != version:
            raise FlowError("Предложение уже изменилось. Откройте свежую карточку.")
        return claim, order, business

    @staticmethod
    def _open(claim):
        if claim.details["state"] not in {"proposed", "review"}:
            raise FlowError("По претензии уже принято решение.")

    async def _payment(self, session, claim, order):
        ref = claim.details.get("payment_ref")
        payment = await session.get(PaymentOp, ref) if ref is not None else None
        if payment is None or payment.work_order_id != order.id:
            raise FlowError("У предложения нет платёжных позиций для изменения.")
        return payment

    async def payment_choices(self, claim_id, actor, version):
        async with self.sessions() as session:
            claim, order, _ = await self._owner_claim(session, claim_id, actor, version)
            self._open(claim)
            payments = await session.scalars(select(PaymentOp).where(
                PaymentOp.work_order_id == order.id, PaymentOp.status == OperationStatus.SUCCEEDED,
                PaymentOp.payment_id.is_not(None),
            ).order_by(PaymentOp.id.desc()))
            return [(payment.id, payment_label(payment)) for payment in payments]

    async def select_payment(self, claim_id, version, action, payment_ref):
        async with self.sessions.begin() as session:
            claim, order, business = await self._owner_claim(session, claim_id, action.actor, version)
            self._open(claim)
            payment = await session.get(PaymentOp, payment_ref)
            if (payment is None or payment.work_order_id != order.id
                    or payment.status != OperationStatus.SUCCEEDED or not payment.payment_id):
                raise FlowError("Выберите успешный платёж по этой претензии.")
            tools = ClaimTools(self.refunds.guard, business.id, order.id, self.catalog, utc(claim.created_at))
            await tools.load_order(session, order)
            categories = tools.categories[payment.id]
            claim.details = {
                "state": "review", "version": version + 1, "decision": "review", "payment_ref": payment.id,
                "owner_text": "Платёж выбран владельцем. Выберите позиции для возврата.", "line_indexes": [],
                "line_categories": {str(index): category for index, category in categories.items()},
                "line_warranties": tools.line_warranties[payment.id], "warranty_category": None,
                "warranty_rules": {category: self._rule(category) for category in set(categories.values())
                                   if category in self.catalog.warranty},
                "selected_by": action.actor, "selection_message_id": action.message_id,
            }
            RulesGuard._audit(session, "claim_change", order.id, True, "owner_selected_payment")
            await self._owner_cards(session, order, business, claim)

    async def editable(self, claim_id, actor, version):
        async with self.sessions() as session:
            claim, order, _ = await self._owner_claim(session, claim_id, actor, version)
            self._open(claim)
            payment = await self._payment(session, claim, order)
            return payment.receipt["items"], claim.details["line_indexes"]

    async def change(self, claim_id, version, action, indexes):
        denial = None
        async with self.sessions.begin() as session:
            claim, order, business = await self._owner_claim(session, claim_id, action.actor, version)
            self._open(claim)
            payment = await self._payment(session, claim, order)
            indexes = sorted(indexes)
            try:
                amount, receipt = await self.refunds.preview(session, order, payment, indexes)
            except GuardViolation as exc:
                denial = exc
            else:
                details = claim.details
                category_map = details["line_categories"]
                categories = [category_map.get(str(index)) for index in indexes]
                category = details["warranty_category"]
                if category not in categories:
                    category = next((value for value in categories if value), None)
                decision = "refund_full" if len(indexes) == len(payment.receipt["items"]) else "refund_partial"
                claim.details = {
                    **details, **self._refund_details(amount, receipt), "version": version + 1,
                    "state": "proposed", "decision": decision, "line_indexes": indexes,
                    "owner_text": "Состав возврата изменён владельцем.", "warranty_category": category,
                    "warranty": self._rule(category),
                    "edited_by": action.actor, "edit_message_id": action.message_id,
                }
                RulesGuard._audit(session, "claim_change", order.id, True, decision)
                await self._owner_cards(session, order, business, claim)
        if denial:
            raise denial

    async def approve(self, claim_id, version, action, *, accept_warranty_exception=False, payment_ref=None):
        async with self.sessions.begin() as session:
            claim, order, _ = await self._owner_claim(session, claim_id, action.actor, version)
            details = claim.details
            if details["state"] not in {"proposed", "approved"}:
                raise FlowError("Это предложение недоступно для подтверждения.")
            if details["decision"] not in REFUNDS:
                if details["state"] == "proposed":
                    await self._close(session, claim, order, action, accepted=True)
                return None

            payment = await self._payment(session, claim, order)
            if payment_ref is not None and payment_ref != payment.id:
                raise FlowError("Платёж не совпадает с карточкой. Откройте свежее предложение.")
            event_key = f"claim:{claim.id}:{version}"
            approval = await approval_for_event(session, order.id, ConsentType.OWNER_REFUND, event_key)
            if approval is None and details["state"] == "approved":
                legacy = await approval_for_event(session, order.id, ConsentType.OWNER_REFUND, f"claim:{claim.id}")
                if legacy and legacy.details.get("version") == version:
                    approval = legacy
            if approval is not None and (approval.details.get("payment_op_id") != payment.id
                                         or approval.details.get("line_indexes") != details["line_indexes"]):
                raise FlowError("Платёж или позиции не совпадают с подтверждённым возвратом.")
            if approval is None:
                if refund_needs_warranty_decision(details) and not accept_warranty_exception:
                    raise FlowError("Явно подтвердите возврат по позициям с истёкшим или неизвестным сроком гарантии.")
                approval = from_action(order, replace(action, event_key=event_key), ConsentType.OWNER_REFUND,
                                       Purpose.REFUND, Decimal(details["amount"]), claim_id=claim.id,
                                       version=version, payment_op_id=payment.id, line_indexes=details["line_indexes"],
                                       warranty_exception=accept_warranty_exception,
                                       reason=" ".join(claim.raw_text.split()),
                                       description=f"Возврат по претензии №{claim.id}, заказ №{order.id}")
                session.add(approval)
                claim.details = {**details, "state": "approved"}
                RulesGuard._audit(session, "claim_approve", order.id, True, details["decision"])
        # Consent is durable before RulesGuard can reserve or send a refund.
        try:
            return await self.refunds.issue(order.id, approval, payment)
        except GuardViolation as exc:
            await self._reopen_if_unreserved(order.id, claim_id, approval.id, version, exc)
            raise

    async def _reopen_if_unreserved(self, order_id, claim_id, approval_id, version, denial):
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            claim = await session.get(Approval, claim_id)
            if claim.details["version"] != version:
                return
            if await session.scalar(select(RefundOp.id).where(RefundOp.approval_id == approval_id)) is not None:
                return
            # Invalidate the consent under the same lock used by RulesGuard before exposing the new version.
            approval = await session.get(Approval, approval_id)
            approval.valid_until = now()
            claim.details = {**claim.details, "state": "review", "version": version + 1, "owner_text": str(denial)}
            business = await session.get(Business, order.business_id)
            RulesGuard._audit(session, "claim_reopen", order.id, True, denial.reason)
            await self._owner_cards(session, order, business, claim)

    @classmethod
    async def reopen_canceled_refund(cls, session, order, business, claim, approval):
        if claim is None or claim.type != CLAIM or claim.work_order_id != order.id:
            return
        details = claim.details
        if (details.get("state") != "approved" or details.get("decision") not in REFUNDS
                or details.get("version") != approval.details.get("version")):
            return
        at = now()
        if approval.valid_until is None or utc(approval.valid_until) > at:
            approval.valid_until = at
        claim.details = {**details, "state": "proposed", "version": details["version"] + 1,
                         "owner_text": "ЮKassa отменила возврат. Проверьте предложение и подтвердите его снова."}
        RulesGuard._audit(session, "claim_reopen", order.id, True, "provider_refund_canceled")
        await cls._owner_cards(session, order, business, claim)

    async def reject(self, claim_id, version, action):
        async with self.sessions.begin() as session:
            claim, order, _ = await self._owner_claim(session, claim_id, action.actor, version)
            self._open(claim)
            await self._close(session, claim, order, action, accepted=False)

    @staticmethod
    async def _close(session, claim, order, action, *, accepted):
        details = claim.details
        claim.details = {**details, "state": "approved" if accepted else "rejected",
                         "decided_by": action.actor, "decision_message_id": action.message_id}
        RulesGuard._audit(session, "claim_approve" if accepted else "claim_reject", order.id, True,
                          details["decision"] if accepted else "owner_rejected_proposal")
        decision = details["decision"] if accepted else "proposal_rejected"
        await notify(session, order, claim.actor_tg_id, "claim_resolution", str(claim.id),
                     claim_id=claim.id, decision=decision, message=claim_resolution_text(order.id, decision))
        if decision == "redo_without_refund":
            await notify(session, order, order.master_tg_id, "claim_redo_master", str(claim.id), claim_id=claim.id)

    async def _redo_claim(self, session, claim_id):
        claim = await session.get(Approval, claim_id)
        if (claim is None or claim.type != CLAIM or claim.details.get("state") != "approved"
                or claim.details.get("decision") != "redo_without_refund"):
            raise FlowError("Запись на повторный осмотр недоступна.")
        return claim

    async def request_visit(self, claim_id, actor):
        async with self.sessions.begin() as session:
            claim = await self._redo_claim(session, claim_id)
            order, _ = await self.orders.client_order(session, claim.work_order_id, actor)
            if claim.actor_tg_id != actor:
                raise FlowError("Претензия не найдена.")
            await notify(session, order, order.master_tg_id, "claim_visit_request", str(claim.id), claim_id=claim.id)

    async def suggest_visit(self, claim_id, actor, action=None):
        async with self.sessions.begin() as session:
            claim = await self._redo_claim(session, claim_id)
            order = await self.orders.master_order(session, claim.work_order_id, actor)
            if action is not None:
                text = action.text.strip()
                if not 1 <= len(text) <= 240:
                    raise FlowError("Укажите дату и время сообщением до 240 символов.")
                await notify(session, order, claim.actor_tg_id, "claim_visit_time",
                             f"{claim.id}:{action.event_key}", claim_id=claim.id, time=text)
