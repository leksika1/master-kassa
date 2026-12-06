import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram.exceptions import TelegramRetryAfter
from sqlalchemy import select

from master_kassa.config import ConsentSettings
from master_kassa.db.models import Approval, Business, Client, Notification, PaymentOp, WorkOrder, now, utc
from master_kassa.db.repositories import (
    DIAGNOSTICS_LINK, ORDER_CARD, REFUND_NOTICES, locked_order, notice_role, queue_order_card,
)
from master_kassa.domain.states import OperationStatus, OrderStatus, Purpose
from master_kassa.services.claims import claim_client_label, claim_resolution_text
from master_kassa.services.extra_work import (
    CONSENT_HANDOFF, CONSENT_REMINDER, DRAFT, NOTICE, consent_evening_cutoff, status, waiting_for_consent,
)
from master_kassa.services.orders import FlowError

from .claims import proposal_card, visit_button
from .keyboards import button, keyboard
from .order_card import LINK_PUSH, OrderCardDelivery, is_order_card_update, render_order_card
from .session import REJECTED_REQUEST_ERRORS
from .texts import final_work_text, money

logger = logging.getLogger(__name__)
PURPOSES = {Purpose.DIAGNOSTICS: "диагностика", Purpose.FINAL: "ремонт", Purpose.EXTRA: "допработы"}
PAYMENT_PURPOSES = {**PURPOSES, Purpose.DIAGNOSTICS: "диагностику"}
RETRY_DELAY = timedelta(minutes=2)
DIRECT_EXTRA_REPLIES = {"answer", "clarify", "subset"}


def _long_message_parts(text: str):
    # Each Unicode character needs at most two UTF-16 code units.
    limit = 2000
    while len(text) > limit:
        end = text.rfind("\n", limit // 2, limit)
        if end == -1:
            end = limit
        yield text[:end]
        text = text[end:].lstrip("\n")
    yield text


def _message_parts(event, text):
    if event.kind == "claim_proposal" or event.kind == "paid_client" and event.data.get("summary"):
        yield from _long_message_parts(text)
        return
    if event.kind == "paid_client":
        for row in event.data["items"]:
            line = f"{row['description']} × {row['quantity']} · {money(Decimal(row['price']) * row['quantity'])}"
            if len(text) + len(line) >= 3700:
                yield text
                text = "Позиции чека"
            text += "\n" + line
    yield text


def render(notification, fake: bool):
    return render_notice(notification.work_order_id, notification.kind, notification.data, fake)


def render_notice(order, kind, data, fake):
    subject = PURPOSES.get(data.get("purpose"), "заказ")
    prefix = f"Заказ №{order}. "
    price = money(data["amount"]) if "amount" in data else ""
    markup = None
    if kind == NOTICE:
        buttons = [[button(label, verb, order, arg)] for label, verb, arg in data["buttons"]]
        text, markup = data["text"], keyboard(*buttons) if buttons else None
    elif kind in {"checkout", "reminder"}:
        if kind == "reminder":
            text = "Ссылка на оплату ещё действует"
        elif data["purpose"] == Purpose.FINAL:
            text = final_work_text(data["amount"], data.get("items", []))
        else:
            text = f"К оплате за {PAYMENT_PURPOSES.get(data.get('purpose'), 'заказ')} {price}"
        if fake:
            text += "\nДемонстрационный платёж."
            markup = keyboard([button("Оплатить в демо", "fake", order, str(data["operation_id"]))])
        else:
            text += f"\n{data['url']}"
    elif kind == "diagnostics_offer":
        card = render_order_card(order, data["amount"], ready=True)
        return card.text, card.markup
    elif kind == DIAGNOSTICS_LINK:
        return LINK_PUSH, None
    elif kind == "checkout_processing":
        text = "Проверяем оплату. Откройте заказ позже, чтобы увидеть статус."
    elif kind == "final_offer":
        paid = [f"{label} — {money(data[key])}" for key, label in (
            ("diagnostics_paid", "диагностика"), ("extra_paid", "допработы"),
        ) if Decimal(data.get(key, "0")) > 0]
        text = final_work_text(data["amount"], data.get("items", []))
        if paid:
            text += "\nУже оплачено: " + ", ".join(paid) + "."
        controls = []
        if data["card"]:
            text += (f"\nСписать с карты *{data['last4']}?" if data["last4"]
                     else "\nСписать сохранённым способом оплаты?")
            controls.append([button("Подтвердить списание", "card", order, data["card"])])
        controls.append([button("Получить счёт", "invoice", order)])
        markup = keyboard(*controls)
    elif kind == "payment_failed_client":
        operation = str(data["operation_id"])
        text = f"Оплата за {PAYMENT_PURPOSES.get(data.get('purpose'), 'заказ')} на {price} отменена. Выберите способ повторной оплаты."
        if data["purpose"] == Purpose.DIAGNOSTICS:
            markup = keyboard([button("Новая ссылка", "retrylink", order, operation)])
        else:
            rows = []
            if data["card"]:
                label = ("Повторить с карты *" + data["last4"] if data["last4"]
                         else "Повторить сохранённым способом")
                rows.append([button(label, "retrycard", order, f"{operation}.{data['card']}")])
            rows.append([button("Новый счёт", "retryinv", order, operation)])
            markup = keyboard(*rows)
    elif kind in {"diagnostics_paid_master", "diagnostics_paid_client"}:
        text = f"Диагностика оплачена ({price}). Чек регистрируется."
        if kind == "diagnostics_paid_master":
            markup = keyboard([button("Подготовить смету", "draft", order)])
    elif kind == "paid_master":
        text = f"Оплачено {price} ({subject}). Чек зарегистрирован."
        if data["purpose"] == Purpose.DIAGNOSTICS:
            markup = keyboard([button("Подготовить смету", "draft", order)])
        elif data["purpose"] == Purpose.FINAL:
            markup = keyboard([button("Закрыть заказ", "close", order)])
    elif kind == "paid_client":
        text = data.get("summary")
        if text is None:
            text = f"Оплачено {price} ({subject}). Чек зарегистрирован."
            if data.get("fiscal"):
                text += f" Фискальный документ №{data['fiscal']}."
    elif kind == "receipt_failed":
        text = f"Оплата подтверждена ({subject}, {price}). ЮKassa сообщила об ошибке регистрации чека."
    elif kind == "receipt_failed_client":
        text = "Оплата получена. При регистрации чека произошла ошибка, мастер уведомлён."
    elif kind == "payment_failed_master":
        text = f"Оплата отменена ({subject}). Клиент получил варианты повторной оплаты."
    elif kind == "provider_unknown":
        text = f"Нужно сверить результат в ЮKassa ({subject}). Код операции {data['operation_key']}."
    elif kind == "owner_reconciliation":
        kind_label = "счёта" if data["mode"] == "invoice" else "платежа"
        text = (f"ЮKassa ещё не подтвердила исход ({subject}, {price}). "
                f"Найдите ID {kind_label} по коду {data['operation_key']} в ЮKassa. "
                f"Затем отправьте /reconcile {data['operation_id']} ID")
    elif kind == "overdue":
        text = f"Клиент ещё не оплатил ({subject})."
    elif kind == "claim_proposal":
        text, markup = proposal_card(data)
    elif kind == "claim_resolution":
        decision = data.get("decision")
        text = f"Претензия №{data['claim_id']}. {claim_resolution_text(order, decision)}"
        if decision == "redo_without_refund":
            markup = keyboard([visit_button(data["claim_id"], master=False)])
        return text, markup
    elif kind in {"claim_redo_master", "claim_visit_request"}:
        text = (f"По претензии №{data['claim_id']} согласован повторный осмотр."
                if kind == "claim_redo_master" else "Клиент просит согласовать время повторного осмотра.")
        markup = keyboard([visit_button(data["claim_id"], master=True)])
    elif kind == "claim_visit_time":
        text = f"Мастер предлагает время повторного осмотра\n{data['time']}"
    elif kind == "refund_status":
        text = f"Возврат {price} выполнен." if data["status"] == "succeeded" else f"Возврат {price} отменён."
        if data.get("claim_id"):
            text = f"Претензия №{data['claim_id']}. {text}"
        if data.get("fiscal"):
            text += f" Фискальный документ №{data['fiscal']}."
        text = prefix + text
    elif kind == "refund_manual":
        text = (f"Проверьте возврат {price} вручную в ЮKassa. "
                f"Код операции {data['operation_key']}.")
        if data.get("claim_id"):
            text = f"Претензия №{data['claim_id']}. {text}"
    elif kind == "external_refund_review":
        text = (f"Не удалось определить позиции внешнего возврата по платежу №{data['payment_op_id']}. "
                "Проверьте возврат в ЮKassa и укажите номера позиций исходного чека, начиная с 1:\n"
                f"/reconcile_refund {data['payment_op_id']} {data['refund_id']} 1,2 "
                "(замените 1,2 фактическими номерами). До сверки новые возвраты заблокированы.")
    elif kind == "refund_receipt":
        text = ("Чек возврата зарегистрирован." if data["status"] == "succeeded"
                else "ЮKassa сообщила об ошибке регистрации чека возврата.")
        if data.get("claim_id"):
            text = f"Претензия №{data['claim_id']}. {text}"
        if data.get("fiscal"):
            text += f" Фискальный документ №{data['fiscal']}."
    else:
        raise ValueError("Unknown notification kind")
    return prefix + text, markup


class Delivery:
    def __init__(self, sessions, business_id, bot, *, fake: bool, renderer=render,
                 consent_settings: ConsentSettings | None = None):
        self.sessions, self.business_id, self.bot, self.fake = sessions, business_id, bot, fake
        self.renderer = renderer
        self.consent_settings = consent_settings or ConsentSettings()
        self._card_lock = asyncio.Lock()
        self.cards = OrderCardDelivery(sessions, bot, fake, self._retry_card)

    async def refresh_card(self, order_id, actor, *, force=False):
        async with self.sessions.begin() as session:
            order = await session.get(WorkOrder, order_id, with_for_update=True)
            client = await session.get(Client, order.client_id) if order and order.business_id == self.business_id else None
            if client is None or client.tg_id != actor:
                raise FlowError("Заказ не найден.")
            await queue_order_card(session, order.id, actor, force=force)
        await self._deliver_card(order_id)

    async def _deliver_card(self, order_id):
        async with self._card_lock:
            async with self.sessions.begin() as session:
                event = await session.scalar(select(Notification).where(
                    Notification.work_order_id == order_id, Notification.kind == ORDER_CARD,
                    Notification.delivered_at.is_(None), Notification.next_attempt_at <= now(),
                    Notification.delivery_uncertain_at.is_(None),
                ).with_for_update())
                if event is None:
                    return
                order = await session.get(WorkOrder, order_id)
                try:
                    view = await self.cards.prepare(session, order, event)
                except Exception as exc:
                    event.next_attempt_at = now() + RETRY_DELAY
                    logger.warning("order_card_render_failed id=%s type=%s", event.id, type(exc).__name__)
                    return
            if view is not None:
                await self.cards.deliver(event, view)

    async def _retry_card(self, event_id, seconds=None):
        await self._retry(event_id, RETRY_DELAY if seconds is None else timedelta(seconds=max(1, seconds)))

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.warning("delivery_iteration_failed type=%s", type(exc).__name__)
            await asyncio.sleep(1)

    async def tick(self):
        for _ in range(50):
            card_update = None
            async with self.sessions.begin() as session:
                row = (await session.execute(select(Notification, WorkOrder, Business, Client.tg_id).join(
                    WorkOrder, WorkOrder.id == Notification.work_order_id
                ).join(Business, Business.id == WorkOrder.business_id).join(Client, Client.id == WorkOrder.client_id
                ).where(
                    Notification.delivered_at.is_(None), Notification.next_attempt_at <= now(),
                    Notification.delivery_uncertain_at.is_(None),
                    WorkOrder.business_id == self.business_id,
                ).order_by(Notification.id).limit(1).with_for_update(skip_locked=True, of=Notification))).first()
                if row is None:
                    return
                event, order, business, client_tg_id = row
                if not self._authorized(event, order, business, client_tg_id):
                    event.delivered_at = now()
                    continue
                if self._observe_quiet_hours(event, client_tg_id):
                    quiet_until = self.consent_settings.quiet_until(now())
                    if quiet_until is not None:
                        event.next_attempt_at = utc(quiet_until)
                        continue
                consent_target = self._consent_target(event)
                active_consent = event.data.get("active_consent")
                if (consent_target or active_consent) and not await self._valid_extra_notice(
                    session, event, consent_target, active_consent,
                ):
                    event.delivered_at = now()
                    continue
                if event.kind in {"checkout", "reminder", DIAGNOSTICS_LINK}:
                    operation = await session.get(PaymentOp, event.data["operation_id"])
                    if operation.status != OperationStatus.PENDING:
                        event.delivered_at = now()
                        continue
                if event.kind == "owner_reconciliation":
                    operation = await session.get(PaymentOp, event.data["operation_id"])
                    if operation.status != OperationStatus.UNKNOWN:
                        event.delivered_at = now()
                        continue
                if is_order_card_update(event.kind, event.data):
                    await queue_order_card(session, order.id, client_tg_id)
                    event.delivered_at = now()
                    continue
                if event.kind == ORDER_CARD:
                    card_update = order.id
                else:
                    try:
                        if event.kind == "claim_proposal" and "client_label" not in event.data:
                            client = await session.get(Client, order.client_id)
                            event.data = {**event.data, "client_label": claim_client_label(client, client_tg_id)}
                        text, markup = self.renderer(event, self.fake)
                        parts = list(_message_parts(event, text))
                        part = parts[event.delivered_parts]
                    except Exception as exc:
                        event.next_attempt_at = now() + RETRY_DELAY
                        logger.warning("notification_render_failed id=%s type=%s", event.id, type(exc).__name__)
                        continue
                    last = event.delivered_parts == len(parts) - 1
                    event.delivery_uncertain_at = now()
            if card_update is not None:
                await self._deliver_card(card_update)
                continue
            try:
                sent = await self.bot.send_message(event.recipient, part, reply_markup=markup if last else None)
            except TelegramRetryAfter as exc:
                await self._retry(event.id, timedelta(seconds=max(1, exc.retry_after)))
                continue
            except REJECTED_REQUEST_ERRORS as exc:
                logger.warning("notification_rejected id=%s type=%s", event.id, type(exc).__name__)
                await self._retry(event.id, RETRY_DELAY)
                continue
            except Exception as exc:
                logger.warning("notification_outcome_unknown id=%s type=%s", event.id, type(exc).__name__)
                continue
            async with self.sessions.begin() as session:
                consent_delivery = last and consent_target and (
                    self._is_original_offer(event) or event.data.get("consent_slot") == "evening"
                )
                if consent_delivery:
                    order = await locked_order(session, event.work_order_id)
                event = await session.get(Notification, event.id, with_for_update=True)
                event.delivered_parts += 1
                event.delivery_uncertain_at = None
                if not last:
                    continue
                event.delivered_at = now()
                if event.data.get("offer"):
                    event.data = {**event.data, "message_id": sent.message_id}
                if consent_delivery and order.status != OrderStatus.CLOSED and order.closed_at is None:
                    await self._advance_consent_reminders(session, event, consent_target)
                if event.kind == "checkout" and event.data["purpose"] == Purpose.FINAL:
                    order = await session.get(WorkOrder, event.work_order_id, with_for_update=True)
                    if order.voice_received_at and order.voice_link_logged_at is None:
                        order.voice_link_logged_at = event.delivered_at
                        elapsed = (event.delivered_at - utc(order.voice_received_at)).total_seconds()
                        logger.info("voice_to_payment_link_seconds=%.2f order_id=%s", elapsed, order.id)

    async def _retry(self, event_id, delay):
        async with self.sessions.begin() as session:
            event = await session.get(Notification, event_id, with_for_update=True)
            event.delivery_uncertain_at = None
            event.next_attempt_at = now() + delay

    @staticmethod
    def _suffix(event):
        return event.key.split(":", 2)[-1]

    @classmethod
    def _is_original_offer(cls, event):
        return event.kind == NOTICE and cls._suffix(event).startswith("offer:") and bool(event.data.get("offer"))

    @classmethod
    def _consent_target(cls, event):
        if event.kind == NOTICE:
            return event.data.get("consent_offer") or (event.data.get("offer") if cls._is_original_offer(event) else None)
        return None

    @staticmethod
    async def _valid_extra_notice(session, event, target, active_consent):
        order = await session.get(WorkOrder, event.work_order_id, populate_existing=True, with_for_update=True)
        if order.status == OrderStatus.CLOSED or order.closed_at is not None:
            return False
        draft_id, version = map(int, (target or active_consent).split("."))
        draft = await session.get(Approval, draft_id)
        if draft is None or draft.type != DRAFT or draft.work_order_id != order.id:
            return False
        if active_consent:
            return draft.details["state"] == "approved" and draft.details["consent_id"] == version
        if not waiting_for_consent(draft, version):
            return False
        if event.data.get("consent_slot") == "evening":
            second_sent_at = await session.scalar(select(Notification.delivered_at).where(
                Notification.key == f"{order.id}:{NOTICE}:{CONSENT_REMINDER}:{target}:second:0",
                Notification.delivered_parts > 0,
            ))
            requested_at = datetime.fromisoformat(draft.details["consent_requested_at"])
            return second_sent_at is not None and utc(second_sent_at) <= consent_evening_cutoff(requested_at)
        return True

    @classmethod
    async def _advance_consent_reminders(cls, session, event, target):
        draft_id, version = map(int, target.split("."))
        draft = await session.get(Approval, draft_id)
        if not waiting_for_consent(draft, version):
            return
        at = event.delivered_at
        if cls._is_original_offer(event):
            status(draft, "awaiting", consent_requested_at=at.isoformat())
            draft.consent_reminder_at = at
        elif "handoff" not in draft.details.get("consent_reminders", []):
            status(draft, "awaiting", consent_evening_sent_at=at.isoformat())
            draft.consent_reminder_at = at

    @classmethod
    def _observe_quiet_hours(cls, event, client_tg_id):
        suffix = cls._suffix(event)
        extra = suffix.partition(":")[0] if event.kind == NOTICE else None
        if cls._role(event, client_tg_id) == "client":
            return (not event.data.get("direct_reply") and extra not in DIRECT_EXTRA_REPLIES
                    and event.kind != "claim_visit_time")
        return event.kind == "overdue" or extra in {CONSENT_HANDOFF, "question"}

    @classmethod
    def _role(cls, event, client_tg_id):
        role = event.recipient_role
        if role is None:
            # Existing queue rows predate recipient roles. Refund notices were sent to both roles.
            role = notice_role(event.kind, cls._suffix(event))
            if event.kind in REFUND_NOTICES:
                role = "client" if event.recipient == client_tg_id else "owner"
        return role

    @classmethod
    def _authorized(cls, event, order, business, client_tg_id):
        role = cls._role(event, client_tg_id)
        if role == "owner":
            return event.recipient in business.owner_tg_ids
        if role == "master":
            return event.recipient == order.master_tg_id and event.recipient in business.master_tg_ids
        return role == "client" and event.recipient == client_tg_id
