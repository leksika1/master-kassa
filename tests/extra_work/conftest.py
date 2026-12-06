import json
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from itertools import count

import pytest

from master_kassa.codifier import load_catalog
from master_kassa.config import Settings
from master_kassa.db.models import Approval, Base, ClientLimit
from master_kassa.db.session import connect
from master_kassa.llm.extra_work import ExplanationWriter, ReplyClassifier
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.consent import HumanAction
from master_kassa.services.billing import Billing
from master_kassa.services.extra_work import ExtraWork
from master_kassa.services.extra_work_payments import ExtraWorkGuard, ExtraWorkPoller
from master_kassa.services.orders import Orders, bootstrap

MASTER = 11
CLIENT = 22


class StubLLM:
    def __init__(self):
        self.responses = deque()
        self.requests = []

    async def complete(self, system, request, schema, **options):
        self.requests.append((system, json.loads(request), schema))
        value = self.responses.popleft()
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


@dataclass
class Shop:
    sessions: object
    orders: Orders
    billing: Billing
    extra: ExtraWork
    poller: ExtraWorkPoller
    fake: FakeYooKassaMCP
    llm: StubLLM
    action: object

    async def start(self, limit, *, card=True, unlimited=False):
        order = await self.orders.create(MASTER, "Клиент", "user@example.test", "Автомобиль")
        await self.orders.bind(order.order_token, CLIENT)
        await self.billing.diagnostics_ready(order.id, self.action())
        payment = await self.billing.accept_checkout(order.id, self.action(CLIENT, "Оплатить диагностику"))
        if limit is not None:
            await self.billing.set_limit(order.id, self.action(CLIENT, "Разрешаю оплату в пределах лимита"),
                                         Decimal(limit))
            if unlimited:
                async with self.sessions.begin() as session:
                    legacy = await session.get(ClientLimit, order.id)
                    grant = await session.get(Approval, legacy.consent_id)
                    legacy.unlimited = True
                    grant.details = {**grant.details, "unlimited": True}
        self.fake.pay(payment["id"], save_card=card)
        await self.poller.tick()
        revision, _, _ = await self.orders.propose(order.id, MASTER, [("LABOR_HOUR", Decimal(1))])
        await self.orders.confirm(order.id, revision, self.action())
        await self.orders.begin_work(order.id, MASTER)
        return order

    async def propose(self, order, text="антифриз x 1", *, explanation=None):
        draft_id, _, _ = await self.extra.propose(order.id, self.action(text=text))
        self.llm.responses.append({"reason": "general"} if explanation is None else explanation)
        outcome = await self.extra.confirm(order.id, draft_id, self.action())
        self.llm.responses.clear()
        return draft_id, outcome


@pytest.fixture
def llm():
    return StubLLM()


@pytest.fixture
def catalog():
    return load_catalog(Settings().codifier_path)


@pytest.fixture
async def shop(llm, catalog, tmp_path):
    engine, sessions = connect(f"sqlite+aiosqlite:///{(tmp_path / 'extra.sqlite3').as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    business = await bootstrap(sessions, Settings(master_tg_ids=[MASTER]), catalog)
    orders = Orders(sessions, business.id, catalog, EstimateParser())
    fake = FakeYooKassaMCP()
    billing = Billing(orders, ExtraWorkGuard(sessions, fake))
    extra = ExtraWork(billing, ReplyClassifier(llm), ExplanationWriter(llm))
    poller = ExtraWorkPoller(extra, business.id)
    serial = count(1)

    def action(actor=MASTER, text="Подтверждаю"):
        message = next(serial)
        return HumanAction(actor, message, f"msg:{message}", text)

    try:
        yield Shop(sessions, orders, billing, extra, poller, fake, llm, action)
    finally:
        await engine.dispose()
