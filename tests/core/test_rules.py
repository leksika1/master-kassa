import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from master_kassa.db.models import Approval, AuditLog, Client, ClientLimit, EstimateLine, PaymentOp, now
from master_kassa.db.repositories import contact_of, snapshot
from master_kassa.domain.estimate import estimate, total_amount
from master_kassa.domain.money import amount_json
from master_kassa.domain.receipt import receipt_for
from master_kassa.domain.states import ConsentType, LineStatus, Purpose
from master_kassa.mcp.arguments import matches_operation
from master_kassa.rules.consent import from_action
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import Charge, Refund

MASTER, CLIENT, OWNER = 101, 202, 303


@pytest.fixture
async def ready_charge(core_db, core_action):
    order = await core_db.orders.create(MASTER, "Клиент", "user@example.invalid", "Kia Rio")
    await core_db.orders.bind(order.order_token, CLIENT)
    await core_db.billing.diagnostics_ready(order.id, core_action(MASTER, 1))
    async with core_db.sessions.begin() as session:
        line = await core_db.orders.diagnostic_line(session, order)
        client = await session.get(Client, order.client_id)
        consent = from_action(order, core_action(CLIENT, 2), ConsentType.CLIENT_PAYMENT, Purpose.DIAGNOSTICS,
                              line.total, mode="link")
        session.add(consent)
        await session.flush()
        return Charge(order.id, Purpose.DIAGNOSTICS, consent.id, line.approval_id, line.total,
                      receipt_for([snapshot(line)], contact_of(client), order.tax_system_code), "link")


async def test_payment_commit_before_mcp_and_concurrent_duplicate(core_db, ready_charge, monkeypatch):
    reservations, release = asyncio.Event(), asyncio.Event()
    real_request = core_db.fake.request

    async def verify(tool, args):
        async with core_db.sessions() as session:
            operation = await session.scalar(select(PaymentOp))
            assert operation.status == "reserved"
            assert matches_operation(args, operation.idempotency_key)
        reservations.set()
        await release.wait()
        return await real_request(tool, args)

    monkeypatch.setattr(core_db.fake, "request", verify)
    original = asyncio.create_task(core_db.guard.create_payment(ready_charge))
    await asyncio.wait_for(reservations.wait(), 2)
    duplicate = asyncio.create_task(core_db.guard.create_payment(ready_charge))
    release.set()
    first, second = await asyncio.gather(original, duplicate)
    assert first == second == await core_db.guard.create_payment(ready_charge)
    assert core_db.fake.calls["create_payment"] == 1
    async with core_db.sessions() as session:
        rows = (await session.scalars(select(AuditLog).where(AuditLog.tool == "create_payment"))).all()
        assert {log.reason for log in rows if log.allowed} == {"reserved", "duplicate"}


@pytest.mark.parametrize("reason,patch", [
    ("order", {"order_id": 404}), ("master", {"master_approval_id": 404}),
    ("client", {"approval_id": 404}), ("mode", {"mode": "card"}),
    ("amount", {"amount": Decimal("1800.001")}),
])
async def test_basic_guard_denials_are_audited(core_db, ready_charge, reason, patch):
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_payment(replace(ready_charge, **patch))
    assert err.value.reason == reason
    async with core_db.sessions() as session:
        log = await session.scalar(select(AuditLog).where(AuditLog.tool == "create_payment"))
        assert (log.allowed, log.reason) == (False, reason)
    assert core_db.fake.calls["create_payment"] == 0


@pytest.mark.parametrize("case", [
    "contact", "sum", "items", "zero", "fraction", "string_quantity", "bool_quantity", "measure",
    "empty_description", "long_description", "prepayment", "same_amount_different_description", "currency",
])
async def test_invalid_receipts_rejected_independently(core_db, ready_charge, case):
    receipt = deepcopy(ready_charge.receipt)
    item = receipt["items"][0]
    match case:
        case "contact": receipt["customer"] = {}
        case "sum": item["amount"]["value"] = "1900.00"
        case "items": receipt["items"] *= 101
        case "zero": item["quantity"] = 0
        case "fraction": item["quantity"] = 1.5
        case "string_quantity": item["quantity"] = "1"
        case "bool_quantity": item["quantity"] = True
        case "measure": item["measure"] = "liter"
        case "empty_description": item["description"] = ""
        case "long_description": item["description"] = "x" * 129
        case "prepayment": item["payment_mode"] = "prepayment"
        case "same_amount_different_description": item["description"] = "Подменённое описание"
        case "currency": item["amount"]["currency"] = "USD"
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_payment(replace(ready_charge, receipt=receipt))
    assert err.value.reason == "receipt"
    assert not core_db.fake.payments


async def test_receipt_internet_requires_boolean_true_before_reservation(core_db, ready_charge):
    receipt = {**ready_charge.receipt, "internet": 1}
    with pytest.raises(GuardViolation, match="чек"):
        await core_db.guard.create_payment(replace(ready_charge, receipt=receipt))
    assert core_db.fake.calls["create_payment"] == 0
    async with core_db.sessions() as session:
        assert await session.scalar(select(PaymentOp.id)) is None


@pytest.mark.parametrize("change,reason", [
    ("uncompleted", "work"), ("different_amount", "amount"), ("expired", "client"),
    ("foreign_client", "client"), ("different_amount_client", "client"), ("foreign_master", "master"),
])
async def test_stored_authority_controls_operation(core_db, ready_charge, change, reason):
    async with core_db.sessions.begin() as session:
        master = await session.get(Approval, ready_charge.master_approval_id)
        client = await session.get(Approval, ready_charge.approval_id)
        line = await session.scalar(select(EstimateLine))
        match change:
            case "uncompleted": line.status = LineStatus.APPROVED
            case "different_amount": master.amount += 1
            case "expired": client.valid_until = now() - timedelta(seconds=1)
            case "foreign_client": client.actor_tg_id = 999
            case "different_amount_client": client.amount -= 1
            case "foreign_master": master.actor_tg_id = 999
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_payment(ready_charge)
    assert err.value.reason == reason


async def test_different_approval_cannot_charge_same_work_while_pending(core_db, ready_charge, core_action):
    await core_db.guard.create_payment(ready_charge)
    async with core_db.sessions.begin() as session:
        row = await session.get(Approval, ready_charge.approval_id)
        other = Approval(work_order_id=row.work_order_id, type=row.type, purpose=row.purpose,
                         amount=row.amount, actor_tg_id=CLIENT, tg_message_id=3, event_key="other",
                         raw_text="Подтверждаю ещё раз", details=row.details)
        session.add(other)
        await session.flush()
    with pytest.raises(GuardViolation, match="действующая ссылка"):
        await core_db.guard.create_payment(replace(ready_charge, approval_id=other.id))
    assert core_db.fake.calls["create_payment"] == 1


async def test_unknown_result_is_never_retried_and_master_is_notified(core_db, ready_charge):
    core_db.fake.fail_next.add("create_payment")
    for _ in range(2):
        with pytest.raises(GuardViolation) as err:
            await core_db.guard.create_payment(ready_charge)
        assert err.value.reason == "unknown"
    await core_db.poller.tick()
    assert core_db.fake.calls["create_payment"] == 1
    from master_kassa.db.models import Notification
    async with core_db.sessions() as session:
        operation = await session.scalar(select(PaymentOp))
        assert operation.status == "unknown"
        assert await session.scalar(select(Notification.id).where(Notification.kind == "provider_unknown"))


async def test_read_tools_are_always_authorized_and_audited(core_db):
    from master_kassa.mcp.types import MCPError
    for get in (core_db.guard.get_payment, core_db.guard.get_invoice, core_db.guard.get_refund):
        with pytest.raises(MCPError):
            await get("unknown")
    assert await core_db.guard.get_payments_list() == {"items": []}
    assert await core_db.guard.get_refunds_list() == {"items": []}
    assert await core_db.guard.get_receipts(payment_id="unknown") == {"items": []}
    async with core_db.sessions() as session:
        rows = (await session.scalars(select(AuditLog))).all()
        assert len(rows) == 6 and all(row.allowed and row.reason == "read" for row in rows)


async def extra_charge(core_db, core_action, ready_charge, number, item, *, use_limit=True):
    from master_kassa.db.models import WorkOrder
    estimates = estimate(core_db.catalog, [(item, Decimal(1))])
    async with core_db.sessions.begin() as session:
        order = await session.get(WorkOrder, ready_charge.order_id)
        client = await session.get(Client, order.client_id)
        limit = await session.get(ClientLimit, order.id)
        method = await core_db.billing._method(session, client.id)
        amount = total_amount(estimates)
        master = from_action(order, core_action(MASTER, number), ConsentType.MASTER_ESTIMATE, Purpose.EXTRA, amount)
        session.add(master)
        await session.flush()
        session.add_all(EstimateLine(work_order_id=order.id, approval_id=master.id, kind="extra",
                                    status=LineStatus.DONE, **asdict(line)) for line in estimates)
        consent = from_action(
            order, core_action(CLIENT, number + 1), ConsentType.CLIENT_LIMIT if use_limit else ConsentType.CLIENT_EXTRA,
            Purpose.EXTRA, amount, mode="card", payment_method_id=method.payment_method_id,
            master_approval_id=master.id, limit_consent_id=limit.consent_id,
        )
        session.add(consent)
        await session.flush()
        return Charge(order.id, Purpose.EXTRA, consent.id, master.id, amount,
                      receipt_for(estimates, contact_of(client), order.tax_system_code), "card")


async def test_limit_exact_boundary_remaining_and_explicit_extra(core_db, core_action, ready_charge):
    result = await core_db.guard.create_payment(ready_charge)
    core_db.fake.pay(result["id"])
    await core_db.poller.tick()
    await core_db.billing.set_limit(ready_charge.order_id, core_action(CLIENT, 3), Decimal("2000"))
    for number, item in [(10, "FILTER_AIR"), (20, "PLUG")]:
        charge = await extra_charge(core_db, core_action, ready_charge, number, item)
        assert (await core_db.guard.create_payment(charge))["status"] == "succeeded"
    next_charge = await extra_charge(core_db, core_action, ready_charge, 30, "WHEEL_BALANCE")
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_payment(next_charge)
    assert err.value.reason == "limit"
    approved = await extra_charge(core_db, core_action, ready_charge, 40, "WHEEL_BALANCE", use_limit=False)
    assert (await core_db.guard.create_payment(approved))["status"] == "succeeded"


@pytest.mark.parametrize("expired", [False, True])
async def test_legacy_unlimited_requires_explicit_consent(core_db, core_action, ready_charge, expired):
    result = await core_db.guard.create_payment(ready_charge)
    core_db.fake.pay(result["id"])
    await core_db.poller.tick()
    await core_db.billing.set_limit(ready_charge.order_id, core_action(CLIENT, 3), Decimal(0))
    async with core_db.sessions.begin() as session:
        limit = await session.get(ClientLimit, ready_charge.order_id)
        grant = await session.get(Approval, limit.consent_id)
        limit.unlimited = True
        grant.details = {**grant.details, "unlimited": True}
        if expired:
            grant.valid_until = now() - timedelta(seconds=1)
    charge = await extra_charge(core_db, core_action, ready_charge, 10, "TIMING_WORK")
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_payment(charge)
    assert err.value.reason == "limit"
    assert core_db.fake.calls["create_payment"] == 1
    approved = await extra_charge(core_db, core_action, ready_charge, 20, "TIMING_WORK", use_limit=False)
    assert (await core_db.guard.create_payment(approved))["status"] == "succeeded"


async def refund_command(core_db, core_action, ready_charge, *, actor=OWNER, number=30):
    async with core_db.sessions.begin() as session:
        payment = await session.scalar(select(PaymentOp))
        consent = Approval(
            work_order_id=ready_charge.order_id, type=ConsentType.OWNER_REFUND, purpose=Purpose.REFUND,
            amount=payment.amount, actor_tg_id=actor, tg_message_id=number, event_key=f"refund:{number}",
            raw_text="Подтверждаю возврат", details={"payment_op_id": payment.id, "line_indexes": [0]},
        )
        session.add(consent)
        await session.flush()
        return Refund(payment.work_order_id, consent.id, payment.id, payment.amount, payment.receipt)


async def test_refund_owner_success_pending_and_duplicate(core_db, core_action, ready_charge):
    result = await core_db.guard.create_payment(ready_charge)
    refund = await refund_command(core_db, core_action, ready_charge)
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(refund)
    assert err.value.reason == "refund_payment"
    core_db.fake.pay(result["id"])
    await core_db.poller.tick()
    wrong_actor = await refund_command(core_db, core_action, ready_charge, actor=MASTER, number=31)
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(wrong_actor)
    assert err.value.reason == "owner"
    raw = await core_db.guard.create_refund(refund)
    assert raw["status"] == "succeeded"
    assert raw == await core_db.guard.create_refund(refund)
    await core_db.poller.tick()
    next_refund = await refund_command(core_db, core_action, ready_charge, number=32)
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(next_refund)
    assert err.value.reason == "refund_balance"
    assert core_db.fake.calls["create_refund"] == 1


async def test_refund_uses_provider_status_and_previous_refunds(core_db, core_action, ready_charge):
    result = await core_db.guard.create_payment(ready_charge)
    core_db.fake.pay(result["id"])
    await core_db.poller.tick()
    refund = await refund_command(core_db, core_action, ready_charge)
    core_db.fake.payments[result["id"]]["status"] = "pending"
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(refund)
    assert err.value.reason == "refund_payment"
    core_db.fake.payments[result["id"]]["status"] = "succeeded"
    core_db.fake.fail_next.add("get_refunds_list")
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(refund)
    assert err.value.reason == "refund_read"
    core_db.fake.refunds["external"] = {"id": "external", "payment_id": result["id"],
                                        "status": "pending", "amount": amount_json(Decimal("0.01"))}
    with pytest.raises(GuardViolation) as err:
        await core_db.guard.create_refund(refund)
    assert err.value.reason == "refund_balance"
