from asyncio import gather
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from master_kassa.db.models import Business, Client, Notification, PaymentOp, WorkOrder
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import Billing
from master_kassa.services.debtors import Debtors, QUIET_KIND, REMINDER_KIND, ReminderResult
from master_kassa.services.orders import FlowError, Orders, bootstrap

pytestmark = pytest.mark.postgres
MASTER, CLIENT, OWNER, OTHER_OWNER = 101, 202, 303, 404


@pytest.fixture
async def debtors(postgres_sessions, core_catalog, core_action):
    settings = SimpleNamespace(business_key="test", codifier_path="auto_service.yaml",
                               owner_tg_ids=[OWNER, OTHER_OWNER], master_tg_ids=[MASTER])
    business = await bootstrap(postgres_sessions, settings, core_catalog)
    guard = RulesGuard(postgres_sessions, FakeYooKassaMCP())
    orders = Orders(postgres_sessions, business.id, core_catalog, EstimateParser())
    billing = Billing(orders, guard)

    async def order(client, event, *, delivered=True):
        result = await orders.create(MASTER, "Клиент", "customer@example.invalid", "Kia Rio")
        await orders.bind(result.order_token, client)
        await billing.accept_checkout(result.id, core_action(client, event))
        await billing.diagnostics_ready(result.id, core_action(MASTER, event + 1))
        if delivered:
            async with postgres_sessions.begin() as session:
                checkout = await session.scalar(select(Notification).where(
                    Notification.work_order_id == result.id, Notification.kind == "checkout",
                ))
                checkout.delivered_at = datetime.now(UTC)
                checkout.delivered_parts = 1
        return result.id

    return Debtors(postgres_sessions, business.id, guard), order


async def test_two_owners_and_restarted_service_share_rolling_cooldown(debtors, core_action):
    service, new_order = debtors
    await new_order(CLIENT, 1)
    first = await service.preview(core_action(OWNER, 3))
    second = await service.preview(core_action(OTHER_OWNER, 4))
    send = AsyncMock()
    restarted = Debtors(service.sessions, service.business_id, service.guard)

    results = await gather(service.confirm(OWNER, first.id, send), restarted.confirm(OTHER_OWNER, second.id, send))
    assert sum(result.sent for result in results) == 1
    assert sum(result.failed for result in results) == 0
    assert send.await_count == 1
    assert await restarted.confirm(OWNER, first.id, send) is None
    assert await restarted.count() == 1

    async with service.sessions.begin() as session:
        record = await session.scalar(select(Notification).where(Notification.kind == REMINDER_KIND))
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        record.created_at = record.delivered_at = cutoff + timedelta(minutes=1)
    during_cooldown = await restarted.preview(core_action(OWNER, 5))
    assert await restarted.confirm(OWNER, during_cooldown.id, send) == ReminderResult(0, 0)
    assert send.await_count == 1
    async with service.sessions.begin() as session:
        record = await session.scalar(select(Notification).where(Notification.kind == REMINDER_KIND))
        record.created_at = record.delivered_at = cutoff
    after_cooldown = await restarted.preview(core_action(OWNER, 6))
    assert await restarted.confirm(OWNER, after_cooldown.id, send) == ReminderResult(1, 0)
    assert send.await_count == 2


async def test_rechecks_owner_recipient_and_quiet_list_at_confirmation(debtors, core_action):
    service, new_order = debtors
    wrong_client = await new_order(CLIENT, 1)
    quiet = await new_order(CLIENT + 1, 3)
    valid = await new_order(CLIENT + 2, 5)
    preview = await service.preview(core_action(OWNER, 7))
    assert {debtor.order_id for debtor in preview.debtors} == {wrong_client, quiet, valid}
    async with service.sessions.begin() as session:
        business = await session.get(Business, service.business_id)
        business.owner_tg_ids = [OTHER_OWNER]
        order = await session.get(WorkOrder, wrong_client)
        client = await session.get(Client, order.client_id)
        client.tg_id = CLIENT + 10
        session.add(Notification(key=uuid4().hex, work_order_id=quiet, recipient=CLIENT + 1,
                                 recipient_role="client", kind=QUIET_KIND, delivered_at=datetime.now(UTC)))
    send = AsyncMock()
    with pytest.raises(FlowError, match="владельцу"):
        await service.confirm(OWNER, preview.id, send)
    assert await service.confirm(OTHER_OWNER, preview.id, send) is None
    assert send.await_count == 0

    async with service.sessions.begin() as session:
        business = await session.get(Business, service.business_id)
        business.owner_tg_ids = [OWNER, OTHER_OWNER]
    assert await service.confirm(OWNER, preview.id, send) == ReminderResult(1, 0)
    assert send.await_args.args[0].recipient == CLIENT + 2
    assert await service.count() == 1


async def test_reports_failure_and_never_uses_unverified_payment_status(debtors, core_action):
    service, new_order = debtors
    failed = await new_order(CLIENT, 1)
    await new_order(CLIENT + 1, 3)
    preview = await service.preview(core_action(OWNER, 5))
    async with service.sessions() as session:
        payment = await session.scalar(select(PaymentOp).where(PaymentOp.work_order_id == failed))
    service.guard._transport.payments[payment.payment_id]["amount"] = {"value": "1.00", "currency": "RUB"}
    send = AsyncMock()
    assert await service.confirm(OWNER, preview.id, send) == ReminderResult(1, 1)
    assert send.await_args.args[0].recipient == CLIENT + 1


async def test_diagnostics_checkout_must_have_been_sent(debtors, core_action):
    service, new_order = debtors
    await new_order(CLIENT, 1, delivered=False)
    sent = await new_order(CLIENT + 1, 3)
    preview = await service.preview(core_action(OWNER, 5))
    assert [debtor.order_id for debtor in preview.debtors] == [sent]
