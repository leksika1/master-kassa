import asyncio
import logging
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from master_kassa.db.models import Notification, PaymentOp, WorkOrder, now, utc
from master_kassa.domain.states import OperationStatus, Purpose

from .claims import proposal_card
from .keyboards import button, keyboard, limit_keyboard
from .texts import ACCEPT_CHECKOUT, START_CONSENT, money

logger = logging.getLogger(__name__)
PURPOSES = {Purpose.DIAGNOSTICS: "диагностика", Purpose.FINAL: "ремонт", Purpose.EXTRA: "допработы"}


def _claim_card_parts(text: str):
    # Each Unicode character needs at most two UTF-16 code units.
    limit = 2000
    while len(text) > limit:
        end = text.rfind("\n", limit // 2, limit)
        if end == -1:
            end = limit
        yield text[:end]
        text = text[end:].lstrip("\n")
    yield text


def render(notification, fake: bool):
    order, data, kind = notification.work_order_id, notification.data, notification.kind
    subject = PURPOSES.get(data.get("purpose"), "заказ")
    prefix = f"Заказ №{order}. "
    price = money(data["amount"]) if "amount" in data else ""
    markup = None
    if kind in {"checkout", "reminder"}:
        text = ("Ссылка на оплату ещё действует" if kind == "reminder" else
                f"К оплате за {subject} {price}")
        if fake:
            text += "\nДемонстрационный платёж."
            markup = keyboard([button("Оплатить в демо", "fake", order, str(data["operation_id"]))])
        else:
            text += f"\n{data['url']}"
        if kind == "checkout" and data["purpose"] == Purpose.DIAGNOSTICS:
            text += "\nЛимит ниже разрешает оплату выполненных допработ с сохранённой карты."
            markup = keyboard(*(markup.inline_keyboard if markup else []), *limit_keyboard(order).inline_keyboard)
    elif kind == "diagnostics_offer":
        text = "Диагностика готова. " + START_CONSENT.format(amount=price)
        markup = keyboard([button(ACCEPT_CHECKOUT, "join", order)])
    elif kind == "final_offer":
        text = f"Итого {price}. "
        controls = []
        if data["card"] and data["last4"]:
            text += f"Списать с карты *{data['last4']}?"
            controls.append([button("Подтвердить списание", "card", order, data["card"])])
        controls.append([button("Получить счёт", "invoice", order)])
        markup = keyboard(*controls)
    elif kind == "payment_failed_client":
        operation = str(data["operation_id"])
        text = f"Оплата за {subject} на {price} отменена. Выберите способ повторной оплаты."
        if data["purpose"] == Purpose.DIAGNOSTICS:
            markup = keyboard([button("Новая ссылка", "retrylink", order, operation)])
        else:
            rows = []
            if data["card"] and data["last4"]:
                rows.append([button(f"Повторить с карты *{data['last4']}", "retrycard", order,
                                    f"{operation}.{data['card']}")])
            rows.append([button("Новый счёт", "retryinv", order, operation)])
            markup = keyboard(*rows)
    elif kind == "paid_master":
        text = f"Оплачено {price} ({subject}). Чек зарегистрирован."
        if data["purpose"] == Purpose.DIAGNOSTICS:
            markup = keyboard([button("Подготовить смету", "draft", order)])
        elif data["purpose"] == Purpose.FINAL:
            markup = keyboard([button("Закрыть заказ", "close", order)])
    elif kind == "paid_client":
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
    elif kind == "overdue":
        text = f"Клиент ещё не оплатил ({subject})."
    elif kind == "claim_proposal":
        text, markup = proposal_card(data)
    elif kind == "claim_resolution":
        text = f"Претензия №{data['claim_id']}. {data['message']}"
    elif kind == "refund_status":
        text = f"Возврат {price} выполнен." if data["status"] == "succeeded" else f"Возврат {price} отменён."
        if data.get("claim_id"):
            text = f"Претензия №{data['claim_id']}. {text}"
        if data.get("fiscal"):
            text += f" Фискальный документ №{data['fiscal']}."
        if data.get("message") and data["status"] == "succeeded":
            text += f"\n{data['message']}"
    elif kind == "refund_manual":
        text = (f"Проверьте возврат {price} вручную в ЮKassa. "
                f"Код операции {data['operation_key']}.")
        if data.get("claim_id"):
            text = f"Претензия №{data['claim_id']}. {text}"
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
    def __init__(self, sessions, business_id, bot, *, fake: bool):
        self.sessions, self.business_id, self.bot, self.fake = sessions, business_id, bot, fake

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.warning("delivery_iteration_failed type=%s", type(exc).__name__)
            await asyncio.sleep(1)

    async def tick(self):
        for _ in range(50):
            async with self.sessions.begin() as session:
                event = await session.scalar(select(Notification).join(
                    WorkOrder, WorkOrder.id == Notification.work_order_id
                ).where(
                    Notification.delivered_at.is_(None), Notification.next_attempt_at <= now(),
                    WorkOrder.business_id == self.business_id,
                ).order_by(Notification.id).limit(1).with_for_update(skip_locked=True, of=Notification))
                if event is None:
                    return
                if event.kind in {"checkout", "reminder"}:
                    operation = await session.get(PaymentOp, event.data["operation_id"])
                    if operation.status != OperationStatus.PENDING:
                        event.delivered_at = now()
                        continue
                event.next_attempt_at = now() + timedelta(minutes=2)
            try:
                text, markup = render(event, self.fake)
                if event.kind == "paid_client":
                    rows = [
                        f"{row['description']} × {row['quantity']} · "
                        f"{money(Decimal(row['price']) * row['quantity'])}"
                        for row in event.data["items"]
                    ]
                    for line in rows:
                        if len(text) + len(line) >= 3700:
                            await self.bot.send_message(event.recipient, text)
                            text = "Позиции чека"
                        text += "\n" + line
                elif event.kind == "claim_proposal":
                    *parts, text = _claim_card_parts(text)
                    for part in parts:
                        await self.bot.send_message(event.recipient, part)
                await self.bot.send_message(event.recipient, text, reply_markup=markup)
            except Exception as exc:
                logger.warning("notification_failed id=%s type=%s", event.id, type(exc).__name__)
                continue
            async with self.sessions.begin() as session:
                event = await session.get(Notification, event.id, with_for_update=True)
                event.delivered_at = now()
                if event.kind == "checkout" and event.data["purpose"] == Purpose.FINAL:
                    order = await session.get(WorkOrder, event.work_order_id, with_for_update=True)
                    if order.voice_received_at and order.voice_link_logged_at is None:
                        order.voice_link_logged_at = event.delivered_at
                        elapsed = (event.delivered_at - utc(order.voice_received_at)).total_seconds()
                        logger.info("voice_to_payment_link_seconds=%.2f order_id=%s", elapsed, order.id)
