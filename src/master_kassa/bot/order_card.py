import hashlib
import json
import logging
from dataclasses import dataclass
from decimal import Decimal

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from master_kassa.db.models import Approval, ClientLimit, Notification, PaymentOp, WorkOrder, now
from master_kassa.db.repositories import DIAGNOSTICS_LINK, get_order_card, notify, queue_order_card
from master_kassa.domain.states import OperationStatus, OrderStatus, Purpose
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import Billing
from master_kassa.services.orders import Orders

from .keyboards import button, keyboard, limit_keyboard
from .session import REJECTED_REQUEST_ERRORS
from .texts import ACCEPT_CHECKOUT, money

logger = logging.getLogger(__name__)
LINK_PUSH = "Диагностика готова, ссылка на оплату в карточке заказа ↑"
LIMIT_HELP = "Сохраните карту и задайте лимит, чтобы мелкие работы не задерживали ремонт и не приходилось каждый раз оплачивать по ссылке."
LOCKED_LIMIT_STATES = {OrderStatus.DONE, OrderStatus.PAID, OrderStatus.CLOSED}


def _signature(text, markup):
    data = [text, markup.model_dump(mode="json", exclude_none=True) if markup else None]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class OrderCardView:
    text: str
    markup: InlineKeyboardMarkup | None
    link_operation: int | None = None

    @property
    def signature(self):
        return _signature(self.text, self.markup)


def render_order_card(order_id, amount, *, ready=False, consented=False, paid=False, limit=None, version=0,
                      custom=False, editable=True, link=None, operation_id=None, retry_id=None, fake=False):
    prefix = f"Заказ №{order_id}"
    price = money(amount)
    if not consented and not paid:
        text = (f"{prefix}. Диагностика готова — {price}. Нажмите «{ACCEPT_CHECKOUT}», и пришлём ссылку."
                if ready else f"{prefix} открыт. Диагностика — {price}, ссылку пришлём, когда будет готова. "
                              "На странице оплаты можно сохранить карту.")
        return OrderCardView(text, keyboard([button(ACCEPT_CHECKOUT, "join", order_id)]))

    text, rows = [prefix + "."], []
    if paid:
        text.append("Диагностика оплачена ✓")
    else:
        text.append("Ссылки на оплату — согласие получено")
        if retry_id is not None:
            text.append("Оплата диагностики отменена. Можно запросить новую ссылку.")
            rows.append([button("Новая ссылка", "retrylink", order_id, str(retry_id))])
        elif link:
            text.append(f"Диагностика готова — {price}.")
            rows.append([button("Оплатить в демо", "fake", order_id, str(operation_id)) if fake else
                         InlineKeyboardButton(text=f"Оплатить диагностику — {price}", url=link)])
        elif ready:
            text.append(f"Диагностика готова — {price}. Готовим ссылку на оплату.")
        else:
            text.append(f"Диагностика — {price}. Пришлём ссылку, когда будет готова.")
    if limit is not None:
        text.append(f"Лимит допработ: {money(limit)}" if limit else "Каждую допработу согласуем отдельно")
    if editable:
        text.append(LIMIT_HELP)
        selected = None
        if limit is not None:
            selected = "0" if not limit else str(int(limit)) if limit in (1000, 3000, 5000) and not custom else "custom"
        rows.extend(limit_keyboard(order_id, version, selected=selected).inline_keyboard)
    return OrderCardView("\n".join(text), keyboard(*rows) if rows else None, operation_id if link else None)


async def card_view(session, order, fake):
    line = await Orders.diagnostic_line(session, order)
    paid = order.status != OrderStatus.ACCEPTED
    consented = paid or await Billing._latest_client_consent(session, order, Purpose.DIAGNOSTICS) is not None
    limit = await session.get(ClientLimit, order.id)
    grant = await session.get(Approval, limit.consent_id) if limit is not None else None
    operation = None if paid or not consented else await session.scalar(select(PaymentOp).where(
        PaymentOp.work_order_id == order.id, PaymentOp.purpose == Purpose.DIAGNOSTICS,
    ).order_by(PaymentOp.id.desc()).limit(1))
    link = retry = None
    if operation is not None and operation.status == OperationStatus.PENDING:
        link = RulesGuard.checkout_url(operation.result or {})
    if operation is not None and operation.status == OperationStatus.CANCELED:
        retry = operation.id
    return render_order_card(order.id, line.total, ready=order.diagnostics_done_at is not None, consented=consented,
                             paid=paid, limit=(Decimal(0) if limit.unlimited else limit.amount) if limit else None,
                             version=limit.consent_id if limit else 0, custom=bool(grant and grant.details.get("prompt_id")),
                             editable=order.status not in LOCKED_LIMIT_STATES, link=link,
                             operation_id=operation.id if link else None, retry_id=retry, fake=fake)


async def card_callback_is_current(session, order_id, message, bot_id):
    card = await get_order_card(session, order_id)
    if card is None or card.recipient != message.chat.id:
        return False
    data = card.data
    if data.get("message_id") == message.message_id and data.get("chat_id") == message.chat.id:
        return not data.get("replacing")
    if (card.delivery_uncertain_at is not None and data.get("attempted") and isinstance(message, Message)
            and message.from_user is not None and message.from_user.id == bot_id
            and data["attempted"] == _signature(message.text, message.reply_markup)):
        # A callback proves that Telegram accepted a send whose response was lost.
        card.data = {**data, "message_id": message.message_id, "chat_id": message.chat.id,
                     "retire": data.get("message_id"), "attempted": None, "replacing": False, "rendered": None}
        card.delivery_uncertain_at = None
        return True
    return False


class OrderCardDelivery:
    def __init__(self, sessions, bot, fake, retry):
        self.sessions, self.bot, self.fake, self.retry = sessions, bot, fake, retry

    async def prepare(self, session, order, event):
        view = await card_view(session, order, self.fake)
        if view.signature == event.data.get("rendered") and not event.data.get("force"):
            event.delivered_at = now()
            return None
        return view

    async def deliver(self, event, view):
        data = event.data
        old_id = data.get("message_id")
        chat_id = data.get("chat_id", event.recipient)
        if old_id is not None and not data.get("replacing"):
            try:
                await self.bot.edit_message_text(chat_id=chat_id, message_id=old_id, text=view.text,
                                                 reply_markup=view.markup)
            except TelegramRetryAfter as exc:
                await self.retry(event.id, exc.retry_after)
                return
            except Exception as exc:
                if isinstance(exc, TelegramBadRequest) and "message is not modified" in exc.message.casefold():
                    await self._finish(event, view, chat_id, old_id)
                    return
                logger.info("order_card_edit_failed id=%s type=%s", event.id, type(exc).__name__)
            else:
                await self._finish(event, view, chat_id, old_id)
                return

        async with self.sessions.begin() as session:
            current = await session.get(Notification, event.id, with_for_update=True)
            current.data = {**current.data, "attempted": view.signature, "replacing": old_id is not None}
            current.delivery_uncertain_at = now()
        try:
            sent = await self.bot.send_message(event.recipient, view.text, reply_markup=view.markup)
            message_id = sent.message_id
        except TelegramRetryAfter as exc:
            await self.retry(event.id, exc.retry_after)
        except REJECTED_REQUEST_ERRORS:
            await self.retry(event.id)
        except Exception as exc:
            logger.warning("order_card_outcome_unknown id=%s type=%s", event.id, type(exc).__name__)
        else:
            await self._finish(event, view, event.recipient, message_id, retire=old_id)

    async def _finish(self, event, view, chat_id, message_id, *, retire=None):
        async with self.sessions.begin() as session:
            current = await session.get(Notification, event.id, with_for_update=True)
            same_revision = event.data["revision"] == current.data["revision"]
            retire = retire or current.data.get("retire")
            current.data = {**current.data, "chat_id": chat_id, "message_id": message_id, "rendered": view.signature,
                            "replacing": False, "attempted": None, "retire": None,
                            "force": current.data.get("force", False) and not same_revision}
            current.delivery_uncertain_at = None
            if same_revision:
                current.delivered_at = now()
            if view.link_operation is not None:
                order = await session.get(WorkOrder, event.work_order_id)
                await notify(session, order, event.recipient, DIAGNOSTICS_LINK, str(view.link_operation),
                             operation_id=view.link_operation)
        if retire and retire != message_id:
            try:
                await self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=retire)
            except Exception as exc:
                logger.info("old_order_card_keyboard_not_removed id=%s type=%s", event.id, type(exc).__name__)


def is_order_card_update(kind, data):
    return kind in {"diagnostics_offer", "diagnostics_paid_client"} or (
        data.get("purpose") == Purpose.DIAGNOSTICS and kind in {"checkout", "payment_failed_client", "reminder"}
    )
