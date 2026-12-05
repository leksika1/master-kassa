from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from master_kassa.codifier import load_catalog
from master_kassa.db.models import Approval, Asset, Base, Business, Client, EstimateLine, Notification, PaymentOp, RefundOp, WorkOrder
from master_kassa.db.session import Sessions, connect
from master_kassa.domain.money import amount_json
from master_kassa.llm.owner_agent import Turn
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.analytics import Analytics
from master_kassa.services.owner_mcp import OwnerMCP


AT = datetime(2026, 12, 5, 13, tzinfo=UTC)


@pytest.fixture
def at():
    return AT


class StubChat:
    def __init__(self, *turns: Turn):
        self.turns = deque(turns)
        self.requests = []

    async def tool_turn(self, messages, tools):
        self.requests.append((list(messages), tools))
        return self.turns.popleft()


@pytest.fixture
def stub_chat():
    return StubChat


@dataclass
class Seed:
    sessions: Sessions
    analytics: Analytics
    provider: OwnerMCP
    guard: RulesGuard
    fake: FakeYooKassaMCP
    main_order: int
    unpaid_order: int


@pytest.fixture
async def seed():
    catalog = load_catalog(Path(__file__).resolve().parents[2] / "codifiers" / "auto_service.yaml")
    engine, sessions = connect("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    fake = FakeYooKassaMCP()
    guard = RulesGuard(sessions, fake)

    async with sessions.begin() as session:
        async def order(key, name, created_at, *, master=44, status="done"):
            business = Business(key=key, name=name, codifier_file="auto_service.yaml", tax_system_code=1,
                                default_limit=1000, owner_tg_ids=[101], master_tg_ids=[master])
            existing = businesses.get(key)
            if existing is None:
                session.add(business)
                await session.flush()
                businesses[key] = business.id
            client = Client(business_id=businesses[key], name=name, tg_id=33, phone="79001234567")
            session.add(client)
            await session.flush()
            asset = Asset(client_id=client.id, description="Автомобиль")
            session.add(asset)
            await session.flush()
            row = WorkOrder(business_id=businesses[key], client_id=client.id, asset_id=asset.id,
                            master_tg_id=master, order_token=str(uuid4()), status=status,
                            tax_system_code=1, created_at=created_at)
            session.add(row)
            await session.flush()
            return row

        async def approval(order, purpose, created_at, *, kind="master_estimate", **details):
            row = Approval(work_order_id=order.id, type=kind, purpose=purpose, actor_tg_id=44,
                           tg_message_id=5, event_key=str(uuid4()), raw_text="PRIVATE",
                           created_at=created_at, details=details)
            session.add(row)
            await session.flush()
            return row.id

        def line(order, approval_id, item, amount, kind, status):
            session.add(EstimateLine(work_order_id=order.id, approval_id=approval_id, code=item.code,
                                     name=item.name, unit=item.unit, quantity=1, unit_price=amount, total=amount,
                                     vat_code=item.vat_code, payment_subject=item.payment_subject,
                                     kind=kind, status=status))

        async def payment(order, purpose, at, provider_id, amount, *, status="succeeded", invoice_id=None):
            master_approval = await approval(order, purpose, at)
            url = {"confirmation_url": "https://example.invalid/pay"}
            row = PaymentOp(work_order_id=order.id, purpose=purpose, approval_id=master_approval,
                            master_approval_id=master_approval, amount=amount, status=status,
                            mode="link", payment_id=provider_id, invoice_id=invoice_id,
                            receipt={}, result=url, receipt_status="succeeded" if status == "succeeded" else None,
                            created_at=at, reconciled_at=at if status == "succeeded" else None,
                            idempotency_key=str(uuid4()))
            session.add(row)
            await session.flush()
            data = {**url, "amount": amount_json(Decimal(amount)), "status": status,
                    "created_at": at.isoformat(), "payment_method_id": "PRIVATE_CARD"}
            fake.payments[provider_id] = {"id": provider_id, **data}
            if invoice_id:
                fake.invoices[invoice_id] = {"id": invoice_id, **data}
            return row

        businesses = {}
        november = AT.replace(month=11, day=25)
        yesterday = AT - timedelta(days=1)
        main = await order("main", "Анна", november)
        unpaid = await order("main", "Борис", AT - timedelta(days=8), master=45)
        boundary = await order("main", "Граница", yesterday, status="accepted")
        foreign = await order("other", "Другой сервис", yesterday)
        labor = next(item for item in catalog.items if item.category == "labor")
        diagnostics = catalog.diagnostics
        parts = next(item for item in catalog.items if item.category == "parts")

        extra_payment = await payment(main, "extra", november, "p-extra", "3456.78")
        line(main, extra_payment.master_approval_id, labor, Decimal("2000.00"), "extra", "done")
        line(main, extra_payment.master_approval_id, parts, Decimal("1456.78"), "extra", "done")
        previous_master = await approval(main, "extra", november)
        await approval(main, "extra", yesterday, kind="client_extra",
                       classification="no", master_approval_id=previous_master)
        line(main, previous_master, parts, 900, "extra", "declined")
        await approval(main, "extra", yesterday, kind="client_extra", classification="question")
        diag = await payment(main, "diagnostics", yesterday, "p-diagnostic", 1500, invoice_id="invoice-a")
        line(main, diag.master_approval_id, diagnostics, 1500, "base", "done")
        second_diag = await payment(unpaid, "diagnostics", yesterday, "p-second", 2300)
        line(unpaid, second_diag.master_approval_id, diagnostics, 2300, "base", "done")
        await payment(unpaid, "final", AT - timedelta(days=4), "p-unpaid", 6500, status="pending")
        await payment(boundary, "final", AT - timedelta(days=3), "p-boundary", 1700, status="pending")
        await payment(foreign, "diagnostics", yesterday, "p-foreign", 8000)
        foreign_approval = await approval(foreign, "extra", yesterday, kind="client_extra", classification="no")
        line(foreign, foreign_approval, labor, 4000, "extra", "declined")

        for refund_id, order_row, source, status in (
            ("r-good", main, diag, "succeeded"), ("r-pending", unpaid, second_diag, "pending"),
        ):
            consent = await approval(order_row, "refund", yesterday, kind="owner_refund", description="Гарантия")
            session.add(RefundOp(work_order_id=order_row.id, payment_op_id=source.id, purpose="refund",
                                 approval_id=consent, amount=300, status=status, receipt={}, refund_id=refund_id,
                                 created_at=yesterday, idempotency_key=str(uuid4())))
            fake.refunds[refund_id] = {"id": refund_id, "payment_id": source.payment_id, "status": status,
                                       "description": "Гарантия", "amount": amount_json(Decimal(300)),
                                       "created_at": yesterday.isoformat()}

        for index, (object_id, kind, status, created_at) in enumerate((
            ("p-diagnostic", "payment", "canceled", yesterday), ("r-good", "refund", "pending", yesterday),
            ("p-second", "payment", "succeeded", yesterday), ("p-foreign", "payment", "canceled", yesterday),
            ("p-extra", "payment", "canceled", november),
        )):
            row = {"id": str(index), "type": kind, "status": status, "created_at": created_at.isoformat(),
                   "customer": {"phone": "PRIVATE"}}
            row[f"{kind}_id"] = object_id
            fake.receipts[row["id"]] = row

        for row, duration in ((main, 30), (unpaid, 60), (foreign, 120), (boundary, -15)):
            row.voice_received_at = yesterday - timedelta(seconds=duration)
            row.voice_link_logged_at = yesterday
        session.add_all([
            Notification(key="a", work_order_id=unpaid.id, recipient=33, kind="reminder", created_at=yesterday),
            Notification(key="b", work_order_id=unpaid.id, recipient=44, kind="overdue",
                         created_at=yesterday, delivered_at=yesterday),
            Notification(key="c", work_order_id=foreign.id, recipient=33, kind="reminder", created_at=yesterday),
        ])

    analytics = Analytics(sessions, main.business_id, catalog)
    try:
        yield Seed(sessions, analytics, OwnerMCP(sessions, main.business_id, guard), guard, fake, main.id, unpaid.id)
    finally:
        await engine.dispose()
