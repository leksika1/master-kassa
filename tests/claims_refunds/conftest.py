import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from master_kassa.codifier import load_catalog
from master_kassa.db.models import Base, PaymentOp, now
from master_kassa.db.session import connect
from master_kassa.llm.investigation import Investigation
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.mcp.types import MCPError
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import Billing
from master_kassa.services.claims import Claims
from master_kassa.services.orders import Orders, bootstrap
from master_kassa.services.refunds import Refunds
from master_kassa.workers.poller import Poller

ROOT = Path(__file__).resolve().parents[2]
MASTER, CLIENT, OWNER = 101, 202, 303


def action(actor, number, text="Подтверждаю"):
    return HumanAction(actor, number, f"msg:{number}", text)


class RefundProvider(FakeYooKassaMCP):
    defer_refunds = False
    lose_refund_response = False

    def __init__(self):
        super().__init__()
        self.requests = []

    async def request(self, tool, arguments):
        self.requests.append((tool, arguments.copy()))
        response = await super().request(tool, arguments)
        if tool == "create_refund" and self.lose_refund_response:
            raise MCPError("Refund accepted but response lost")
        return response

    def _create_refund(self, args):
        if self.defer_refunds:
            refund = self._object(self.refunds, args, "create_refund")
        else:
            refund = super()._create_refund(args)
        refund["created_at"] = now().isoformat()
        return refund

    def settle_refund(self, refund_id, status):
        refund = self.refunds[refund_id]
        refund["status"] = status
        if status == "succeeded":
            self._receipt(refund, "refund")


class StubInvestigator:
    def __init__(self):
        self.output = None
        self.transcript = None
        self.calls = 0

    async def tool_turn(self, messages, tools):
        self.calls += 1
        assert {tool["function"]["name"] for tool in tools} == {
            "get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts",
        }
        replies = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        if not replies:
            requested = [
                ("get_order", {}), ("get_warranty", {}), ("create_refund", {}),
            ]
        elif len(replies) == 3:
            payments = replies[0]["payments"]
            ref = next(item["payment_ref"] for item in payments if item["purpose"] == "final")
            requested = [
                ("get_payment", {"payment_ref": -1}),
                ("get_payment", {"payment_ref": ref}),
                ("get_refunds_list", {"payment_ref": ref}),
                ("get_receipts", {"payment_ref": ref}),
            ]
        else:
            self.transcript = messages
            ref = next(row["payment_ref"] for row in replies[0]["payments"] if row["purpose"] == "final")
            proposal = {
                "decision": "refund_partial", "payment_ref": ref, "line_indexes": [0],
                "warranty_category": "parts", "owner_text": "Проверена оплаченная позиция по претензии.",
                "client_text": "Предлагаем возврат за указанную позицию.",
            }
            proposal.update(self.output or {})
            return {"content": json.dumps(proposal)}
        return {"tool_calls": [
            {"id": f"tool{self.calls}_{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(requested)
        ]}


@pytest.fixture
async def setup(tmp_path):
    catalog_path = ROOT / "codifiers" / "auto_service.yaml"
    catalog = load_catalog(catalog_path)
    engine, sessions = connect(f"sqlite+aiosqlite:///{(tmp_path / 'claims.sqlite').as_posix()}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        business = await bootstrap(sessions, SimpleNamespace(
            business_key="claims", codifier_path=catalog_path, owner_tg_ids=[OWNER], master_tg_ids=[MASTER],
        ), catalog)
        provider = RefundProvider()
        guard = RulesGuard(sessions, provider)
        orders = Orders(sessions, business.id, catalog, EstimateParser())
        billing = Billing(orders, guard)
        poller = Poller(sessions, guard, business.id)
        stub = StubInvestigator()
        claims = Claims(orders, Refunds(guard), Investigation(stub))
        order = await orders.create(MASTER, "Клиент", "client@example.invalid", "Kia Rio")
        await orders.bind(order.order_token, CLIENT)
        await billing.accept_checkout(order.id, action(CLIENT, 1))
        diagnostic = await billing.diagnostics_ready(order.id, action(MASTER, 2))
        provider.pay(diagnostic["id"], save_card=False)
        await poller.tick()
        revision, _, _ = await orders.propose(
            order.id, MASTER, [("OIL_5W30", Decimal("4.5")), ("ALIGNMENT", Decimal(2))],
        )
        await orders.confirm(order.id, revision, action(MASTER, 3))
        await orders.begin_work(order.id, MASTER)
        invoice = await billing.finish_work(order.id, action(MASTER, 4))
        payment_id = provider.pay(invoice["id"])
        await poller.tick()
        await orders.close(order.id, MASTER)
        async with sessions() as session:
            payment = await session.scalar(select(PaymentOp).where(PaymentOp.payment_id == payment_id))
        yield SimpleNamespace(
            sessions=sessions, catalog=catalog, orders=orders, provider=provider, guard=guard, order=order,
            payment=payment, claims=claims, stub=stub, poller=poller,
        )
    finally:
        await engine.dispose()
