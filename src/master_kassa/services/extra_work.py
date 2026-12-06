from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from master_kassa.bot.texts import extra_offer_text, money, moneyless
from master_kassa.config import SERVICE_TIME
from master_kassa.db.models import (
    Approval, AuditLog, Client, ClientLimit, EstimateLine, Notification, PaymentOp, WorkOrder, now, utc,
)
from master_kassa.db.repositories import approval_for_event, contact_of, locked_order, notify, order_lines, snapshot
from master_kassa.domain.estimate import check_draft_quantities, estimate, total_amount
from master_kassa.domain.money import rub
from master_kassa.domain.receipt import receipt_for
from master_kassa.domain.states import ConsentType, LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.llm.extra_work import EXPLANATIONS, ExplanationWriter, ReplyClassifier
from master_kassa.rules.consent import HumanAction, extra_consent_expiry, from_action, recorded
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.extra_limit import RESERVATION_PREFIX, limit_used
from master_kassa.rules.guard import Charge, ExtraConsentExpired, NON_CANCELED

from .billing import Billing, card_key, schedule_link
from .orders import FlowError

DRAFT = "extra_draft"
ANSWER = "extra_answer"
NOTICE = "extra_work"
MASTER_NOTE_FIELDS = {
    "причина": "reason", "срок": "duration", "если отложить": "if_deferred", "если не делать": "if_deferred",
}
CONSENT_REMINDER = "consent-reminder"
CONSENT_HANDOFF = "consent-handoff"
WITHDRAW_LABEL = "Отменить согласие"


@dataclass(frozen=True)
class LimitBalance:
    grant: Approval | None
    available: Decimal

    def covers(self, amount: Decimal) -> bool:
        return self.grant is not None and amount <= self.available


async def limit_balance(session, order, client) -> LimitBalance:
    limit = await session.get(ClientLimit, order.id)
    grant = await session.get(Approval, limit.consent_id) if limit else None
    if (order.status == OrderStatus.CLOSED or not recorded(grant, order, now())
            or grant.type != ConsentType.CLIENT_LIMIT or grant.purpose != Purpose.EXTRA
            or grant.actor_tg_id != client.tg_id or grant.amount != limit.amount
            or limit.unlimited or grant.details.get("unlimited") is True):
        return LimitBalance(None, Decimal("0.00"))
    committed = await limit_used(session, order.id, NON_CANCELED)
    return LimitBalance(grant, max(Decimal("0.00"), limit.amount - committed))


def audit(session, order, reason, *, allowed=True):
    session.add(AuditLog(work_order_id=order.id, tool=NOTICE, allowed=allowed, reason=reason))


def status(draft, state, **details):
    draft.details = {**draft.details, **details, "state": state}


def waiting_for_consent(draft, version):
    return draft is not None and draft.type == DRAFT and draft.details["state"] == "awaiting" and (
        draft.details["offer_version"] == version and not draft.details.get("consent_answered")
    )


def stop_consent_reminders(draft):
    draft.consent_reminder_at = None
    status(draft, draft.details["state"], consent_answered=True)


def consent_evening_cutoff(requested_at: datetime) -> datetime:
    day = requested_at.astimezone(SERVICE_TIME).date()
    return datetime.combine(day, time(17), SERVICE_TIME)


def items_text(lines) -> str:
    return "\n".join(f"{line.name} · {moneyless(line.quantity)} {line.unit} · {money(line.total)}"
                     for line in lines)


def _finding_and_notes(text):
    finding, notes = [], {}
    for line in text.splitlines():
        label, separator, value = line.partition(":")
        field = MASTER_NOTE_FIELDS.get(label.strip().casefold())
        if field and separator:
            notes[field] = value.strip()
        else:
            finding.append(line)
    return "\n".join(finding), notes


async def tell(session, order, recipient, key, text, *, buttons=(), offer=None, role=None, **data):
    parts = [text[start:start + 3500] for start in range(0, len(text), 3500)]
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        await notify(session, order, recipient, NOTICE, f"{key}:{index}", role=role, text=part,
                     buttons=list(buttons) if last else [], offer=offer if last else None, **data)


class ExtraWork:
    def __init__(self, billing: Billing, classifier: ReplyClassifier, writer: ExplanationWriter):
        self.orders, self.guard, self.sessions = billing.orders, billing.guard, billing.sessions
        self.classifier, self.writer = classifier, writer

    async def propose(self, order_id: int, action: HumanAction):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            if order.status != OrderStatus.IN_PROGRESS:
                raise FlowError("Допработы можно предложить после начала ремонта.")
        finding, notes = _finding_and_notes(action.text)
        parsed = await self.orders.parser.parse(finding, self.orders.catalog)
        unmatched = parsed.unmatched
        if unmatched or not parsed.items:
            return None, [], unmatched
        try:
            lines = estimate(self.orders.catalog, [(item.code, item.quantity) for item in parsed.items])
        except ValueError as exc:
            raise FlowError(str(exc)) from None
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            if order.status != OrderStatus.IN_PROGRESS:
                raise FlowError("Допработы можно предложить после начала ремонта.")
            draft = await approval_for_event(session, order.id, DRAFT, action.event_key)
            if draft is None:
                previous = await session.scalars(select(Approval).where(
                    Approval.work_order_id == order.id, Approval.type == DRAFT,
                    Approval.details["state"].as_string() == "draft",
                    Approval.details["parent"].as_integer().is_(None),
                ))
                for obsolete in previous:
                    status(obsolete, "superseded")
                    for row in await self._rows(session, order, obsolete):
                        row.status = LineStatus.DECLINED
                    audit(session, order, "draft_superseded")
                draft = await self._save_draft(session, order, action, lines, finding, master_notes=notes)
            else:
                lines = [snapshot(row) for row in await self._rows(session, order, draft)]
            return draft.id, lines, []

    @staticmethod
    async def _save_draft(session, order, action, lines, finding, **details):
        draft = from_action(order, action, DRAFT, Purpose.EXTRA, total_amount(lines),
                            state="draft", finding=finding, **details)
        session.add(draft)
        await session.flush()
        session.add_all(EstimateLine(work_order_id=order.id, revision=draft.id, kind="extra", **asdict(line))
                        for line in lines)
        audit(session, order, "draft_created")
        return draft

    @staticmethod
    def _open(order):
        if order.status == OrderStatus.CLOSED or order.closed_at is not None:
            raise FlowError("Заказ уже закрыт.")

    @staticmethod
    async def _get_draft(session, order, draft_id):
        draft = await session.get(Approval, draft_id)
        if draft is None or draft.work_order_id != order.id or draft.type != DRAFT:
            raise FlowError("Смета допработ не найдена.")
        return draft

    @staticmethod
    async def _rows(session, order, draft):
        return await order_lines(session, order.id, EstimateLine.kind == "extra", EstimateLine.revision == draft.id)

    async def confirm(self, order_id: int, draft_id: int, action: HumanAction):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if draft.details["state"] == "superseded":
                raise FlowError("Эта смета заменена. Подтвердите последнюю версию.")
            if draft.details["state"] != "draft":
                return draft.details["state"]
            client = await session.get(Client, order.client_id)
            if client.tg_id is None:
                raise FlowError("Попросите клиента открыть заказ через Telegram.")
            rows = await self._rows(session, order, draft)
            lines = {row.id: snapshot(row) for row in rows}
            self._check_draft(list(lines.values()))
            balance = await limit_balance(session, order, client)
            method = await Billing._method(session, client.id)
        generated = None
        if draft.details.get("parent") or method is None or not balance.covers(draft.amount):
            finding = draft.details.get("master_notes", {}).get("reason") or draft.details["finding"]
            with self.orders.expensive.admit(action.actor):
                generated = await self.writer.write(finding, lines, draft.amount, balance.available)

        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if draft.details["state"] == "superseded":
                raise FlowError("Эта смета заменена. Подтвердите последнюю версию.")
            if draft.details["state"] != "draft":
                return draft.details["state"]
            client = await session.get(Client, order.client_id)
            rows = await self._rows(session, order, draft)
            lines = [snapshot(row) for row in rows]
            self._check_draft(lines)
            master = from_action(order, action, ConsentType.MASTER_ESTIMATE, Purpose.EXTRA, draft.amount,
                                 draft_id=draft.id)
            session.add(master)
            await session.flush()
            status(draft, "awaiting", master_id=master.id)
            for row in rows:
                row.approval_id = master.id
            balance = await limit_balance(session, order, client)
            method = await Billing._method(session, client.id)
            if not draft.details.get("parent") and method and balance.covers(draft.amount):
                grant = balance.grant
                approval = from_action(
                    order, self._source_action(grant, f"{RESERVATION_PREFIX}{draft.id}"),
                    ConsentType.CLIENT_LIMIT, Purpose.EXTRA, draft.amount,
                    limit_consent_id=grant.id, master_approval_id=master.id,
                    payment_method_id=method.payment_method_id, classification="limit",
                )
                approval.valid_until = grant.valid_until
                session.add(approval)
                await session.flush()
                self._accept(draft, rows, approval, "card")
                remaining = money(balance.available - draft.amount)
                await tell(session, order, client.tg_id, f"limit:{draft.id}",
                           f"Мастер обнаружил дополнительные работы. Делаем за {money(draft.amount)} "
                           f"в рамках вашего лимита (остаток {remaining}).\n{items_text(lines)}",
                           buttons=[(WITHDRAW_LABEL, "x_withdraw", f"{draft.id}.{approval.id}")],
                           active_consent=f"{draft.id}.{approval.id}")
                await self._ready(session, order, draft)
                audit(session, order, "covered_by_limit")
            else:
                await self._offer(session, order, client, draft, rows, method, generated)
            return draft.details["state"]

    @staticmethod
    def _source_action(source, key):
        return HumanAction(source.actor_tg_id, source.tg_message_id, key, source.raw_text)

    @staticmethod
    def _accept(draft, rows, approval, mode):
        for row in rows:
            if row.status == LineStatus.PROPOSED:
                row.status = LineStatus.APPROVED
        status(draft, "approved", consent_id=approval.id, mode=mode,
               accepted_consent_id=draft.details.get("accepted_consent_id", approval.id))

    async def _offer(self, session, order, client, draft, rows, method, generated=None, *, direct_reply=False):
        version = draft.details.get("offer_version", 0) + 1
        mode = "card" if method else "link"
        draft.consent_reminder_at = None
        status(draft, "awaiting", offer_version=version, mode=mode, consent_answered=False,
               consent_requested_at=None, consent_reminders=[], consent_evening_sent_at=None,
               card=card_key(method) if method else None, last4=method.last4 if method else None)
        explanation = generated or EXPLANATIONS["general"]
        target = f"{draft.id}.{version}"
        notes = {} if draft.details.get("done") else draft.details.get("master_notes", {})
        await tell(session, order, client.tg_id, f"offer:{target}",
                   extra_offer_text(explanation, items_text(snapshot(row) for row in rows), self._terms(draft),
                                    duration=notes.get("duration", ""), if_deferred=notes.get("if_deferred", "")),
                   buttons=self.offer_buttons(target), offer=target, consent_offer=target, direct_reply=direct_reply)
        audit(session, order, "explanation_selected" if generated else "explanation_template")
        audit(session, order, f"consent_requested_{mode}")

    @staticmethod
    def _terms(draft):
        amount = money(draft.amount)
        if draft.details.get("done"):
            return f"Работы уже выполнены. Подтвердите получение ссылки на оплату {amount}."
        if draft.details["mode"] == "card":
            last4 = draft.details.get("last4")
            card = f"карты •{last4}" if last4 else "сохранённой карты"
            return f"После выполнения спишем {amount} с {card}. Если платёж отменится, пришлём ссылку."
        return f"После выполнения пришлём ссылку на оплату {amount}."

    @staticmethod
    def offer_buttons(target):
        return [("Согласен", "x_yes", target), ("Отказаться", "x_no", target),
                ("Написать ответ", "x_reply", target)]

    @staticmethod
    def _check_offer(draft, version):
        if draft.details["state"] != "awaiting" or draft.details["offer_version"] != version:
            raise FlowError("Этот запрос уже обработан. Откройте актуальную смету.")

    async def check_reply(self, order_id, draft_id, version, actor):
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, actor)
            self._open(order)
            self._check_offer(await self._get_draft(session, order, draft_id), version)

    async def find_reply(self, actor, reply_to=None, *, uncertain_offer=None):
        if reply_to is None and uncertain_offer is None:
            return None
        if uncertain_offer is None:
            binding = (Notification.delivered_at.is_not(None),
                       Notification.data["message_id"].as_integer() == reply_to)
        else:
            order_id, target = uncertain_offer
            binding = (Notification.delivery_uncertain_at.is_not(None), Notification.work_order_id == order_id,
                       Notification.data["offer"].as_string() == target)
        async with self.sessions() as session:
            notice = await session.scalar(select(Notification).join(WorkOrder).where(
                Notification.recipient == actor, Notification.kind == NOTICE,
                WorkOrder.business_id == self.orders.business_id, WorkOrder.status != OrderStatus.CLOSED,
                Notification.data["offer"].as_string().is_not(None), *binding,
            ).limit(1))
            if notice is None:
                return None
            draft_id, version = map(int, notice.data["offer"].split("."))
            self._check_offer(await session.get(Approval, draft_id), version)
            return notice.work_order_id, draft_id, version

    async def has_awaiting_offer(self, actor):
        async with self.sessions() as session:
            return await session.scalar(select(Approval.id).join(WorkOrder).join(Client).where(
                WorkOrder.business_id == self.orders.business_id, WorkOrder.status != OrderStatus.CLOSED,
                Client.tg_id == actor, Approval.type == DRAFT, Approval.details["state"].as_string() == "awaiting",
            ).limit(1)) is not None

    async def _reply_recorded(self, session, action):
        return await session.scalar(select(Approval.id).join(WorkOrder).where(
            WorkOrder.business_id == self.orders.business_id,
            Approval.type == ConsentType.CLIENT_EXTRA, Approval.actor_tg_id == action.actor,
            Approval.event_key == action.event_key,
        ).limit(1)) is not None

    async def reply(self, order_id, draft_id, version, action, *, choice=None, reply_to=None):
        if choice not in (None, "yes", "no"):
            raise FlowError("Неизвестный ответ.")
        if choice is None and not reply_to:
            raise FlowError("Ответьте на сообщение с актуальной сметой.")
        classified = None
        if choice is None:
            async with self.sessions.begin() as session:
                order, _ = await self.orders.client_order(session, order_id, action.actor)
                self._open(order)
                draft = await self._get_draft(session, order, draft_id)
                if await self._reply_recorded(session, action):
                    return "repeated"
                self._check_offer(draft, version)
                stop_consent_reminders(draft)
                lines = {row.id: snapshot(row) for row in await self._rows(session, order, draft)}
            with self.orders.expensive.admit(action.actor):
                classified = await self.classifier.classify(action.text, lines)
        label = choice or (classified.label if classified else "unclear")
        issue = False
        async with self.sessions.begin() as session:
            # Serialize replies for the same Telegram chat inside this business.
            if session.get_bind().dialect.name == "postgresql":
                key = f"extra_reply:{self.orders.business_id}:{action.actor}"
                await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
            order, client = await self.orders.client_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if await self._reply_recorded(session, action):
                return "repeated"
            self._check_offer(draft, version)
            stop_consent_reminders(draft)
            rows = await self._rows(session, order, draft)
            if label == "yes" and not draft.details.get("done"):
                self._check_draft([snapshot(row) for row in rows])
            selected_lines = []
            if label == "partial":
                if not draft.details.get("done"):
                    selection = {item.line_id: item.quantity for item in classified.selection}
                    try:
                        selected_lines = self._selected_lines(rows, selection)
                    except ValueError:
                        pass
                label = "partial_preview" if selected_lines else "unclear"
            mode = draft.details["mode"]
            method = await Billing._method(session, client.id) if mode == "card" and label == "yes" else None
            usable_card = method is not None and card_key(method) == draft.details.get("card")
            evidence = from_action(
                order, action, ConsentType.CLIENT_EXTRA, Purpose.EXTRA, draft.amount, draft_id=draft.id,
                master_approval_id=draft.details["master_id"], classification=label, offer_version=version,
                offer_message_id=action.message_id if choice else reply_to,
            )
            session.add(evidence)
            await session.flush()
            if label == "yes" and mode == "card" and not usable_card:
                await self._offer(session, order, client, draft, rows, None, direct_reply=True)
                audit(session, order, "card_conditions_changed")
                return "reoffered"
            if label == "yes":
                evidence.details = {**evidence.details, "mode": mode,
                                    "payment_method_id": method.payment_method_id if method else None}
                self._set_consent_expiry(evidence)
                self._accept(draft, rows, evidence, mode)
                issue = draft.details.get("done", False)
                if not issue:
                    await self._ready(session, order, draft)
            elif label == "no" and not draft.details.get("done"):
                status(draft, "declined")
                for row in rows:
                    row.status = LineStatus.DECLINED
                await tell(session, order, order.master_tg_id, f"decline:{evidence.id}",
                           f"Клиент отказался от допработ на {money(draft.amount)}.\n"
                           f"{items_text(snapshot(row) for row in rows)}")
            elif label == "no":
                status(draft, "payment_declined")
                await tell(session, order, order.master_tg_id, f"decline:{evidence.id}",
                           f"Клиент отказался от ссылки на оплату выполненных допработ ({money(draft.amount)}).",
                           buttons=[("Запросить оплату снова", "x_reoffer", f"{draft.id}.{version}")])
            elif label == "partial_preview":
                evidence.details = {**evidence.details, "selection": [
                    {"line_id": line_id, "quantity": str(quantity)} for line_id, quantity in selection.items()
                ]}
                await tell(session, order, client.tg_id, f"subset:{evidence.id}",
                           f"Подтвердите новый состав допработ на {money(total_amount(selected_lines))}.\n"
                           f"{items_text(selected_lines)}\n\n"
                           "Чтобы сохранить текущую смету, воспользуйтесь её кнопками.",
                           buttons=[("Подтвердить состав", "x_subset", str(evidence.id))])
            elif label == "question":
                await tell(session, order, order.master_tg_id, f"question:{evidence.id}",
                           f"Вопрос клиента по допработам\n{action.text}",
                           buttons=[("Ответить клиенту", "x_answer", str(evidence.id))])
            else:
                target = f"{draft.id}.{version}"
                await tell(session, order, client.tg_id, f"clarify:{evidence.id}",
                           f"{items_text(snapshot(row) for row in rows)}\n\n{self._terms(draft)}\n"
                           "Подтвердите или откажитесь. Чтобы изменить смету, ответьте на это сообщение.",
                           buttons=self.offer_buttons(target), offer=target)
            audit(session, order, f"client_{label}", allowed=label == "yes")
        if issue:
            await self.issue(order_id, draft_id)
        return label

    def _set_consent_expiry(self, evidence):
        ttl = timedelta(hours=self.guard.consent_settings.consent_ttl_hours)
        evidence.valid_until = utc(evidence.created_at) + ttl

    async def withdrawal_targets(self, actor, *, draft_id=None, offer_version=None):
        query = select(Approval).join(WorkOrder).join(Client).where(
            WorkOrder.business_id == self.orders.business_id, WorkOrder.closed_at.is_(None),
            WorkOrder.status != OrderStatus.CLOSED, Client.tg_id == actor,
            Approval.type == DRAFT, Approval.details["state"].as_string() == "approved",
            Approval.details["done"].as_boolean().is_not(True),
        ).order_by(Approval.id.desc())
        if draft_id is not None:
            query = query.where(Approval.id == draft_id)
        if offer_version is not None:
            query = query.where(Approval.details["offer_version"].as_integer() == offer_version)
        async with self.sessions() as session:
            return [(draft.work_order_id, draft.id, draft.details["consent_id"], draft.amount)
                    for draft in await session.scalars(query)]

    async def withdraw(self, order_id, draft_id, consent_id, action):
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if draft.details.get("withdrawn_consent_id") == consent_id:
                return False
            if (draft.details["state"] != "approved" or draft.details.get("done")
                    or draft.details.get("consent_id") != consent_id):
                raise FlowError("Согласие можно отменить до отметки о выполнении работ.")
            consent = await session.get(Approval, consent_id)
            proof = from_action(
                order, action, ConsentType.CLIENT_EXTRA, Purpose.EXTRA, draft.amount,
                classification="no", draft_id=draft.id, master_approval_id=draft.details["master_id"],
                withdrawn_consent_id=consent.id,
            )
            session.add(proof)
            await session.flush()
            details = {**consent.details, "withdrawal_id": proof.id}
            if consent.type == ConsentType.CLIENT_LIMIT:
                details["released_limit_consent_id"] = details.pop("limit_consent_id")
            consent.details = details
            at = now()
            consent.valid_until = min(at, utc(consent.valid_until)) if consent.valid_until else at
            status(draft, "declined", withdrawn_consent_id=consent.id)
            stop_consent_reminders(draft)
            for row in await self._rows(session, order, draft):
                row.status = LineStatus.DECLINED
            await tell(session, order, order.master_tg_id, f"withdrawal:{proof.id}",
                       f"Клиент отменил согласие — не выполняйте допработы на {money(draft.amount)}.",
                       role="master")
            audit(session, order, "client_withdrew_consent", allowed=False)
            return True

    def _check_draft(self, lines):
        try:
            check_draft_quantities(self.orders.catalog, lines)
        except ValueError as exc:
            raise FlowError(str(exc)) from None

    def _selected_lines(self, rows, selection):
        catalog = self.orders.catalog.by_code
        lines = []
        for row in rows:
            if row.id not in selection:
                continue
            item = catalog.get(row.code)
            if item is None:
                raise FlowError("Уточните позицию в смете.")
            quantity = item.checked_quantity(selection[row.id])
            total = rub(row.unit_price * quantity)
            if quantity > row.quantity or total <= 0:
                raise FlowError("Уточните количество для оставшейся позиции.")
            lines.append(replace(snapshot(row), quantity=quantity, total=total))
        if not lines or len(lines) != len(selection) or total_amount(lines) >= sum(row.total for row in rows):
            raise FlowError("Выберите меньший состав из текущей сметы.")
        self._check_draft(lines)
        return lines

    async def confirm_selection(self, order_id, preview_id, action):
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, action.actor)
            self._open(order)
            evidence = await session.get(Approval, preview_id)
            if (evidence is None or evidence.work_order_id != order.id or evidence.actor_tg_id != action.actor
                    or evidence.type != ConsentType.CLIENT_EXTRA
                    or evidence.details.get("classification") not in {"partial_preview", "partial"}):
                raise FlowError("Предложенный состав не найден.")
            if evidence.details.get("confirmed_message_id"):
                return "repeated"
            draft = await self._get_draft(session, order, evidence.details["draft_id"])
            self._check_offer(draft, evidence.details["offer_version"])
            rows = await self._rows(session, order, draft)
            selection = {item["line_id"]: item["quantity"] for item in evidence.details["selection"]}
            lines = self._selected_lines(rows, selection)
            evidence.details = {**evidence.details, "classification": "partial",
                                "confirmed_message_id": action.message_id, "confirmed_event_key": action.event_key,
                                "confirmed_at": now().isoformat()}
            await self._revise(session, order, draft, rows, evidence, lines)
            audit(session, order, "client_partial_confirmed")
            return "partial"

    async def _revise(self, session, order, draft, rows, evidence, lines):
        status(draft, "revised")
        for row in rows:
            row.status = LineStatus.DECLINED
        revised = await self._save_draft(
            session, order, self._source_action(evidence, f"partial:{evidence.id}"), lines,
            draft.details["finding"], parent=draft.id, master_notes=draft.details.get("master_notes", {}),
        )
        await tell(session, order, order.master_tg_id, f"partial:{revised.id}",
                   f"Клиент подтвердил новый состав допработ. Проверьте обновлённую смету "
                   f"на {money(revised.amount)}.\n{items_text(lines)}",
                   buttons=[("Подтвердить смету", "x_confirm", str(revised.id))])

    async def check_question(self, order_id, question_id, actor):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, actor)
            self._open(order)
            question = await self._question(session, order, question_id)
            if await approval_for_event(session, order.id, ANSWER, f"question:{question.id}"):
                raise FlowError("На этот вопрос уже ответили.")

    @staticmethod
    async def _question(session, order, question_id):
        question = await session.get(Approval, question_id)
        if (question is None or question.work_order_id != order.id or question.type != ConsentType.CLIENT_EXTRA
                or question.details.get("classification") != "question"):
            raise FlowError("Вопрос не найден.")
        return question

    async def answer(self, order_id, question_id, action):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            question = await self._question(session, order, question_id)
            if await approval_for_event(session, order.id, ANSWER, f"question:{question.id}"):
                return False
            answer = from_action(order, replace(action, event_key=f"question:{question.id}"), ANSWER,
                                 Purpose.EXTRA, question.amount, question_id=question.id)
            session.add(answer)
            await tell(session, order, question.actor_tg_id, f"answer:{question.id}",
                       f"Мастер ответил по допработам\n{action.text}")
            audit(session, order, "question_answered")
        return True

    @staticmethod
    async def _ready(session, order, draft):
        await tell(session, order, order.master_tg_id, f"ready:{draft.id}",
                   f"Допработы на {money(draft.amount)} согласованы. "
                   "Отметьте выполнение, когда они будут готовы.",
                   buttons=[("Допработы выполнены", "x_done", str(draft.id))],
                   active_consent=f"{draft.id}.{draft.details['consent_id']}")

    @staticmethod
    async def declined_payments(session, order):
        return list(await session.scalars(select(Approval).where(
            Approval.work_order_id == order.id, Approval.type == DRAFT,
            Approval.details["state"].as_string() == "payment_declined",
        ).order_by(Approval.id)))

    async def reoffer_payment(self, order_id, draft_id, version, action):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if (draft.details["state"] != "payment_declined" or not draft.details.get("done")
                    or draft.details["offer_version"] != version):
                raise FlowError("Запрос уже изменился. Откройте актуальную карточку заказа.")
            if await session.scalar(select(PaymentOp.id).where(
                PaymentOp.work_order_id == order.id, PaymentOp.purpose == Purpose.EXTRA,
                PaymentOp.master_approval_id == draft.details["master_id"], PaymentOp.status.in_(NON_CANCELED),
            ).limit(1)) is not None:
                raise GuardViolation("active")
            client = await session.get(Client, order.client_id)
            await self._offer(session, order, client, draft, await self._rows(session, order, draft), None)
            audit(session, order, "payment_consent_requested_again")

    async def complete(self, order_id, draft_id, action):
        async with self.sessions.begin() as session:
            order = await self.orders.master_order(session, order_id, action.actor)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if draft.details["state"] not in {"approved", "done", "needs_review"}:
                raise FlowError("Сначала согласуйте текущую смету допработ с клиентом.")
            if draft.details["state"] == "approved":
                for row in await self._rows(session, order, draft):
                    row.status = LineStatus.DONE
                status(draft, "done", done=True)
                session.add(from_action(order, action, "extra_completion", Purpose.EXTRA, draft.amount,
                                        draft_id=draft.id, master_approval_id=draft.details["master_id"]))
                audit(session, order, "work_completed")
            elif draft.details["state"] == "needs_review":
                status(draft, "done")
        return await self.issue(order_id, draft_id)

    async def issue(self, order_id, draft_id):
        async with self.sessions.begin() as session:
            order = await locked_order(session, order_id)
            self._open(order)
            draft = await self._get_draft(session, order, draft_id)
            if draft.details["state"] not in {"approved", "done"} or not draft.details.get("done"):
                return None
            status(draft, "done")
            client = await session.get(Client, order.client_id)
            lines = [snapshot(row) for row in await self._rows(session, order, draft)]
            command = Charge(order.id, Purpose.EXTRA, draft.details["consent_id"], draft.details["master_id"],
                             total_amount(lines), receipt_for(lines, contact_of(client), order.tax_system_code),
                             draft.details["mode"])
        try:
            result = await self.guard.create_payment(command)
        except ExtraConsentExpired:
            async with self.sessions.begin() as session:
                order = await locked_order(session, order_id)
                self._open(order)
                draft = await self._get_draft(session, order, draft_id)
                if draft.details["state"] == "done" and draft.details["consent_id"] == command.approval_id:
                    rows = await self._rows(session, order, draft)
                    await self._offer(session, order, client, draft, rows, None)
                    await tell(session, order, order.master_tg_id, f"consent-expired:{command.approval_id}",
                               "Срок согласия на допработы истёк. Запрашиваем новое согласие на оплату.",
                               role="master")
                    audit(session, order, "client_consent_expired", allowed=False)
            return None
        except GuardViolation as exc:
            if exc.reason not in {"limit", "client"} or command.mode != "card":
                if exc.reason in {"amount", "receipt", "master", "client", "work", "mode"}:
                    async with self.sessions.begin() as session:
                        order = await locked_order(session, order_id)
                        draft = await self._get_draft(session, order, draft_id)
                        if draft.details["state"] == "done" and draft.details["consent_id"] == command.approval_id:
                            status(draft, "needs_review")
                            await tell(session, order, order.master_tg_id, f"review:{command.approval_id}:{exc.reason}",
                                       f"Оплата допработ приостановлена. {exc}")
                            audit(session, order, "payment_needs_review", allowed=False)
                raise
            async with self.sessions.begin() as session:
                order = await locked_order(session, order_id)
                self._open(order)
                draft = await self._get_draft(session, order, draft_id)
                if draft.details["state"] == "done" and draft.details["consent_id"] == command.approval_id:
                    rows = await self._rows(session, order, draft)
                    await self._offer(session, order, client, draft, rows, None)
                    audit(session, order, "card_conditions_changed")
            return None
        if self.guard.payment_status_of(result) == OperationStatus.PENDING:
            async with self.sessions.begin() as session:
                order = await locked_order(session, order_id)
                operation = await session.scalar(select(PaymentOp).where(
                    PaymentOp.work_order_id == order_id, PaymentOp.purpose == Purpose.EXTRA,
                    PaymentOp.approval_id == command.approval_id,
                ))
                await schedule_link(session, order, client, operation)
        return result

    async def card_canceled(self, session, order, client, draft, operation):
        source = await session.get(Approval, operation.approval_id)
        if (order.status == OrderStatus.CLOSED or draft.details["state"] != "done"
                or draft.details["consent_id"] != operation.approval_id):
            return
        at = now()
        expiry = extra_consent_expiry(source, self.guard.consent_settings.consent_ttl_hours)
        source_valid = (recorded(source, order, at) and source.actor_tg_id == client.tg_id
                        and (expiry is None or at < expiry))
        if source_valid and source.type == ConsentType.CLIENT_LIMIT:
            balance = await limit_balance(session, order, client)
            source_valid = balance.grant is not None and balance.grant.id == operation.limit_consent_id
        if not source_valid:
            await self._offer(session, order, client, draft, await self._rows(session, order, draft), None)
            audit(session, order, "canceled_card_needs_consent")
            return
        evidence = from_action(
            order, self._source_action(source, f"extra-fallback:{operation.id}"), ConsentType.CLIENT_EXTRA,
            Purpose.EXTRA, operation.amount, mode="link", draft_id=draft.id,
            master_approval_id=operation.master_approval_id, classification=source.details["classification"],
            derived_from=source.id, canceled_card_id=operation.id,
        )
        evidence.valid_until = expiry if expiry is not None else source.valid_until
        session.add(evidence)
        await session.flush()
        status(draft, "done", consent_id=evidence.id, mode="link")
        audit(session, order, "canceled_card_fallback_link")

    async def retry_link(self, order_id, operation_id, action):
        async with self.sessions.begin() as session:
            order, _ = await self.orders.client_order(session, order_id, action.actor)
            self._open(order)
            operation = await session.get(PaymentOp, operation_id)
            if (operation is None or operation.work_order_id != order.id or operation.purpose != Purpose.EXTRA
                    or operation.mode != "link" or operation.status != OperationStatus.CANCELED):
                raise FlowError("Эту ссылку нельзя перевыпустить.")
            master = await session.get(Approval, operation.master_approval_id)
            draft = await self._get_draft(session, order, master.details["draft_id"])
            if await approval_for_event(session, order.id, ConsentType.CLIENT_EXTRA, action.event_key):
                return None
            if draft.details["state"] != "link_canceled" or draft.details["consent_id"] != operation.approval_id:
                raise FlowError("По этим допработам уже есть более свежий запрос.")
            evidence = from_action(
                order, action, ConsentType.CLIENT_EXTRA, Purpose.EXTRA, operation.amount, mode="link",
                master_approval_id=master.id, draft_id=draft.id, classification="yes", retry_of=operation.id,
            )
            session.add(evidence)
            await session.flush()
            self._set_consent_expiry(evidence)
            status(draft, "done", consent_id=evidence.id)
            audit(session, order, "client_requested_new_link")
        return await self.issue(order_id, draft.id)
