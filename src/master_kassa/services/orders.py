import re
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from secrets import token_urlsafe

from sqlalchemy import select, update

from master_kassa.codifier import Catalog
from master_kassa.db.models import Approval, Asset, Business, Client, EstimateLine, PaymentOp, WorkOrder, now
from master_kassa.db.repositories import locked_order, notify, order_lines, snapshot
from master_kassa.domain.estimate import check_draft_quantities, estimate, total_amount
from master_kassa.domain.receipt import ReceiptCustomer
from master_kassa.domain.states import ConsentType, LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.llm.parser import EstimateParser
from master_kassa.rules.consent import HumanAction, from_action
from master_kassa.services.request_limits import ExpensiveRequests


class FlowError(ValueError):
    pass


def decode_contact(value: str) -> dict:
    value = value.strip()
    if "@" in value:
        contact = {"email": value}
    else:
        if not re.fullmatch(r"[+0-9() -]+", value):
            raise FlowError("Введите телефон или email для чека.")
        phone = re.sub(r"[^0-9]", "", value)
        if len(phone) == 11 and phone.startswith("8") and not value.startswith("+"):
            phone = "7" + phone[1:]
        contact = {"phone": phone}
    try:
        ReceiptCustomer.model_validate(contact)
    except ValueError:
        raise FlowError("Введите телефон с кодом страны или корректный email.") from None
    if len(value) > 254:
        raise FlowError("Контакт слишком длинный.")
    return contact


async def bootstrap(sessions, settings, catalog):
    async with sessions.begin() as session:
        business = await session.scalar(select(Business).where(Business.key == settings.business_key))
        if business is None:
            business = Business(key=settings.business_key)
            session.add(business)
        business.name = catalog.business.name
        business.codifier_file = str(settings.codifier_path)
        business.tax_system_code = catalog.business.tax_system_code
        business.default_limit = catalog.business.default_limit
        business.owner_tg_ids = settings.owner_tg_ids
        business.master_tg_ids = settings.master_tg_ids
        await session.flush()
        return business


class Orders:
    def __init__(self, sessions, business_id: int, catalog: Catalog, parser: EstimateParser):
        self.sessions, self.business_id, self.catalog, self.parser = sessions, business_id, catalog, parser
        self.expensive = ExpensiveRequests()

    async def business(self) -> Business:
        async with self.sessions() as session:
            return await session.get(Business, self.business_id)

    async def master_order(self, session, order_id: int, actor: int) -> WorkOrder:
        order = await locked_order(session, order_id)
        if order is None or order.business_id != self.business_id or order.master_tg_id != actor:
            raise FlowError("Заказ не найден.")
        business = await session.get(Business, self.business_id)
        if actor not in business.master_tg_ids:
            raise FlowError("Действие доступно мастеру.")
        return order

    async def client_order(self, session, order_id: int, actor: int):
        order = await locked_order(session, order_id)
        if order is None or order.business_id != self.business_id:
            raise FlowError("Заказ не найден.")
        client = await session.get(Client, order.client_id)
        if client.tg_id != actor:
            raise FlowError("Заказ не найден.")
        return order, client

    async def has_client_order(self, actor: int) -> bool:
        async with self.sessions() as session:
            return await session.scalar(select(Client.id).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, Client.tg_id == actor,
            ).limit(1)) is not None

    async def create(self, actor: int, name: str, contact: str, asset: str) -> WorkOrder:
        name, asset = name.strip(), asset.strip()
        if not 1 <= len(name) <= 128 or not 1 <= len(asset) <= 500:
            raise FlowError("Введите имя клиента и описание в допустимой длине.")
        contact_data = decode_contact(contact)
        line = estimate(self.catalog, [(self.catalog.diagnostics.code, Decimal(1))])[0]
        async with self.sessions.begin() as session:
            business = await session.get(Business, self.business_id)
            if actor not in business.master_tg_ids:
                raise FlowError("Создать заказ может мастер.")
            client = Client(name=name, business_id=business.id, **contact_data)
            session.add(client)
            await session.flush()
            device = Asset(client_id=client.id, description=asset)
            session.add(device)
            await session.flush()
            order = WorkOrder(
                business_id=business.id, client_id=client.id, asset_id=device.id,
                master_tg_id=actor, tax_system_code=business.tax_system_code,
                order_token=token_urlsafe(24),
            )
            session.add(order)
            await session.flush()
            session.add(EstimateLine(work_order_id=order.id, **asdict(line)))
            return order

    async def bind(self, token: str, actor: int) -> tuple[WorkOrder, Decimal]:
        async with self.sessions.begin() as session:
            order = await session.scalar(select(WorkOrder).where(
                WorkOrder.business_id == self.business_id, WorkOrder.order_token == token,
            ).with_for_update())
            if order is None or order.status == OrderStatus.CLOSED or actor == order.master_tg_id:
                raise FlowError("Ссылка на заказ недействительна.")
            client = await session.get(Client, order.client_id)
            if client.tg_id is not None and client.tg_id != actor:
                raise FlowError("Ссылка на заказ недействительна.")
            client.tg_id = actor
            line = await self.diagnostic_line(session, order)
            return order, line.total

    @staticmethod
    async def diagnostic_line(session, order):
        return await session.scalar(select(EstimateLine).where(
            EstimateLine.work_order_id == order.id, EstimateLine.kind == "base",
            EstimateLine.revision == 0,
        ))

    async def propose_transcript(self, order_id: int, actor: int, transcript: str,
                                 voice_at: datetime | None = None):
        async with self.sessions.begin() as session:
            order = await self.master_order(session, order_id, actor)
            self._editable(order)
            version = order.revision
        parsed = await self.parser.parse(transcript, self.catalog)
        return await self.propose(
            order_id, actor, [(item.code, item.quantity) for item in parsed.items],
            unmatched=parsed.unmatched, voice_at=voice_at, expected_revision=version,
        )

    @staticmethod
    def _editable(order):
        if order.status != OrderStatus.DIAGNOSTICS_PAID:
            raise FlowError("Смету можно подготовить после оплаты диагностики и до её подтверждения.")

    async def propose(self, order_id, actor, items, *, unmatched=(), voice_at=None, expected_revision=None):
        if any(code == self.catalog.diagnostics.code for code, _ in items):
            raise FlowError("Диагностика оплачивается отдельно и в смету ремонта не входит.")
        try:
            lines = estimate(self.catalog, items) if items else []
        except ValueError as exc:
            raise FlowError(str(exc)) from None
        if not lines and not unmatched:
            raise FlowError("Добавьте хотя бы одну позицию в смету.")
        async with self.sessions.begin() as session:
            order = await self.master_order(session, order_id, actor)
            self._editable(order)
            if expected_revision is not None and order.revision != expected_revision:
                raise FlowError("Смета уже обновилась. Откройте последнюю версию.")
            await session.execute(update(EstimateLine).where(
                EstimateLine.work_order_id == order.id, EstimateLine.revision > 0,
                EstimateLine.kind == "base", EstimateLine.status == LineStatus.PROPOSED,
            ).values(status=LineStatus.DECLINED))
            order.revision += 1
            order.draft_has_unmatched = bool(unmatched)
            if voice_at is not None:
                order.voice_received_at = voice_at
            session.add_all(EstimateLine(work_order_id=order.id, revision=order.revision, **asdict(line))
                            for line in lines)
            return order.revision, lines, list(unmatched)

    async def confirm(self, order_id: int, revision: int, action: HumanAction) -> None:
        async with self.sessions.begin() as session:
            order = await self.master_order(session, order_id, action.actor)
            if order.status == OrderStatus.ESTIMATE_CONFIRMED and order.revision == revision:
                return
            self._editable(order)
            if order.revision != revision or order.draft_has_unmatched or revision == 0:
                raise FlowError("Обновите смету и уточните все нераспознанные позиции.")
            rows = await order_lines(session, order.id, EstimateLine.revision == revision,
                                     EstimateLine.kind == "base", EstimateLine.status == LineStatus.PROPOSED)
            if not rows:
                raise FlowError("Добавьте позиции в смету.")
            lines = [snapshot(row) for row in rows]
            try:
                check_draft_quantities(self.catalog, lines)
            except ValueError as exc:
                raise FlowError(str(exc)) from None
            confirmation = from_action(order, action, ConsentType.MASTER_ESTIMATE, Purpose.FINAL,
                                       total_amount(lines))
            session.add(confirmation)
            await session.flush()
            for row in rows:
                row.status, row.approval_id = LineStatus.APPROVED, confirmation.id
            order.status = OrderStatus.ESTIMATE_CONFIRMED

    async def begin_work(self, order_id: int, actor: int) -> None:
        async with self.sessions.begin() as session:
            order = await self.master_order(session, order_id, actor)
            if order.status == OrderStatus.IN_PROGRESS:
                return
            if order.status != OrderStatus.ESTIMATE_CONFIRMED:
                raise FlowError("Сначала подтвердите смету.")
            order.status = OrderStatus.IN_PROGRESS

    async def close(self, order_id: int, actor: int) -> None:
        async with self.sessions.begin() as session:
            order = await self.master_order(session, order_id, actor)
            if order.status != OrderStatus.PAID:
                raise FlowError("Заказ можно закрыть после оплаты.")
            unpaid_extra = select(EstimateLine.id).where(
                EstimateLine.work_order_id == order.id, EstimateLine.kind == "extra",
                EstimateLine.status.in_((LineStatus.APPROVED, LineStatus.DONE)),
                ~select(PaymentOp.id).where(
                    PaymentOp.work_order_id == order.id, PaymentOp.purpose == Purpose.EXTRA,
                    PaymentOp.master_approval_id == EstimateLine.approval_id,
                    PaymentOp.status == OperationStatus.SUCCEEDED,
                ).exists(),
            )
            if await session.scalar(unpaid_extra.limit(1)) is not None:
                raise FlowError("Заказ можно закрыть после оплаты согласованных допработ.")
            order.status, order.closed_at = OrderStatus.CLOSED, now()
            await session.execute(update(Approval).where(
                Approval.work_order_id == order.id,
                (Approval.valid_until.is_(None) | (Approval.valid_until > order.closed_at)),
            ).values(valid_until=order.closed_at))

    async def master_orders(self, actor: int) -> list[WorkOrder]:
        async with self.sessions() as session:
            business = await session.get(Business, self.business_id)
            if business is None or actor not in business.master_tg_ids:
                return []
            return list(await session.scalars(select(WorkOrder).where(
                WorkOrder.business_id == self.business_id, WorkOrder.master_tg_id == actor,
                WorkOrder.status != OrderStatus.CLOSED,
            ).order_by(WorkOrder.id.desc()).limit(30)))
