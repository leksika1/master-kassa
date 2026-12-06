import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from master_kassa.bot import notifications
from master_kassa.db.models import Approval, EstimateLine, Notification, PaymentOp, RefundOp, WorkOrder, now
from master_kassa.domain.money import amount_json
from master_kassa.domain.states import LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.llm.extra_work import ExplanationWriter, ReplyClassifier
from master_kassa.llm.investigation import Investigation
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.mcp.types import MCPError, MCPNotSent
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.billing import Billing
from master_kassa.services.claims import Claims
from master_kassa.services.extra_work import ExtraWork
from master_kassa.services.extra_work_payments import ExtraWorkGuard, ExtraWorkPoller
from master_kassa.services.orders import FlowError, Orders, bootstrap
from master_kassa.services.refunds import Refunds, refund_lines
from master_kassa.services.request_limits import ExpensiveRequests
from master_kassa.workers.poller import RESERVATION_TIMEOUT
from master_kassa.workers import poller

pytestmark = pytest.mark.postgres

MASTER, CLIENT, OWNER = 101, 202, 303
ATTEMPTS = 20
BASE_LINES = [
    ("OIL_5W30", Decimal("4.125")), ("ALIGNMENT", Decimal("2")), ("LABOR_HOUR", Decimal("1")),
]


class Provider(FakeYooKassaMCP):
    def _create_refund(self, arguments):
        refund = super()._create_refund(arguments)
        refund["created_at"] = now().isoformat()
        return refund


@dataclass
class Shop:
    orders: Orders
    billing: Billing
    extra: ExtraWork
    claims: Claims
    poller: ExtraWorkPoller
    provider: Provider

    @property
    def sessions(self):
        return self.orders.sessions

    async def payments(self, order_id, purpose):
        async with self.sessions() as session:
            return list(await session.scalars(select(PaymentOp).where(
                PaymentOp.work_order_id == order_id, PaymentOp.purpose == purpose,
            ).order_by(PaymentOp.id)))


@pytest.fixture
def action():
    events = count(1)

    def next_action(actor, text="Confirmed"):
        number = next(events)
        return HumanAction(actor, number, f"event:{number}", text)

    return next_action


@pytest.fixture
async def shop(postgres_sessions, core_catalog):
    business = await bootstrap(postgres_sessions, SimpleNamespace(
        business_key="postgres", codifier_path="codifiers/auto_service.yaml",
        master_tg_ids=[MASTER], owner_tg_ids=[OWNER],
    ), core_catalog)
    orders = Orders(postgres_sessions, business.id, core_catalog, EstimateParser())
    provider = Provider()
    guard = ExtraWorkGuard(postgres_sessions, provider)
    billing = Billing(orders, guard)
    extra = ExtraWork(billing, ReplyClassifier(None), ExplanationWriter(None))
    claims = Claims(orders, Refunds(guard), Investigation(None))
    return Shop(orders, billing, extra, claims, ExtraWorkPoller(extra, business.id), provider)


async def race(*attempts):
    async with asyncio.timeout(30):
        return await asyncio.gather(*attempts, return_exceptions=True)


def assert_denials(results, *, reasons=()):
    for result in results:
        if isinstance(result, GuardViolation):
            assert result.reason in reasons, result.reason
        elif isinstance(result, BaseException):
            raise result


def assert_money(amount, data, receipt):
    assert isinstance(amount, Decimal) and amount.as_tuple().exponent == -2
    assert data["amount"] == {"value": str(amount), "currency": "RUB"}
    total = Decimal("0.00")
    for item in receipt["items"]:
        assert type(item["quantity"]) is int and item["quantity"] > 0
        assert item["measure"] == "piece" and item["payment_mode"] == "full_payment"
        price = Decimal(item["amount"]["value"])
        assert price.as_tuple().exponent == -2 and item["amount"]["currency"] == "RUB"
        total += price * item["quantity"]
    assert total == amount


def assert_payment(provider, payment):
    entry = provider.payments[payment.payment_id]
    assert payment.status == OperationStatus.SUCCEEDED and entry["status"] == "succeeded"
    assert payment.receipt_status == "succeeded"
    receipt, = [row for row in provider.receipts.values()
                if row["payment_id"] == payment.payment_id and row["type"] == "payment"]
    assert receipt["items"] == payment.receipt["items"]
    assert_money(payment.amount, entry, receipt)


async def test_concurrent_consent_workers_send_each_reminder_once(shop, action, monkeypatch):
    order_id = await start_work(shop, action, limit=Decimal("0.00"))
    draft_id, _, _ = await shop.extra.propose(order_id, action(MASTER, "антифриз x 1"))
    assert await shop.extra.confirm(order_id, draft_id, action(MASTER)) == "awaiting"
    at = datetime(2030, 1, 1, 7, tzinfo=UTC)
    monkeypatch.setattr(notifications, "now", lambda: at)
    monkeypatch.setattr(poller, "now", lambda: at)
    sent = []

    async def send(chat, text, **_kwargs):
        sent.append((chat, text))
        return SimpleNamespace(message_id=len(sent))

    delivery = notifications.Delivery(shop.sessions, shop.orders.business_id,
                                      SimpleNamespace(send_message=send), fake=True)
    await delivery.tick()
    restarted = ExtraWorkPoller(shop.extra, shop.orders.business_id)
    at += timedelta(hours=3)
    results = await race(shop.poller._poll_consent_reminders(), restarted._poll_consent_reminders())
    assert_denials(results)
    results = await race(delivery.tick(), delivery.tick())
    assert_denials(results)
    assert sum(chat == CLIENT and "Если будет удобно" in text for chat, text in sent) == 2
    assert sum(chat == MASTER and "Клиент не ответил" in text for chat, text in sent) == 1
    async with shop.sessions() as session:
        rows = list(await session.scalars(select(Notification).where(Notification.data["consent_slot"]
                                                                   .as_string().is_not(None))))
        assert {row.data["consent_slot"] for row in rows} == {"first", "second", "handoff"}
        assert len(rows) == 3 and all(row.delivered_parts == 1 for row in rows)


async def start_work(shop, action, *, limit=None):
    order = await shop.orders.create(MASTER, "Test client", "client@example.test", "Test vehicle")
    await shop.orders.bind(order.order_token, CLIENT)
    await shop.billing.diagnostics_ready(order.id, action(MASTER))
    diagnostic = await shop.billing.accept_checkout(order.id, action(CLIENT))
    if limit is not None:
        await shop.billing.set_limit(order.id, action(CLIENT), limit)
    shop.provider.pay(diagnostic["id"])
    await shop.poller.tick()
    revision, _, _ = await shop.orders.propose(order.id, MASTER, BASE_LINES)
    await shop.orders.confirm(order.id, revision, action(MASTER))
    await shop.orders.begin_work(order.id, MASTER)
    return order.id


async def ready_for_checkout(shop, action):
    order_id = await start_work(shop, action)
    assert await shop.billing.finish_work(order_id, action(MASTER)) is None
    async with shop.sessions() as session:
        offer = await session.scalar(select(Notification).where(
            Notification.work_order_id == order_id, Notification.kind == "final_offer",
        ))
    return order_id, offer.data["card"]


async def confirm_card(shop, order_id, card, consent):
    return await shop.billing.choose_checkout(order_id, consent, Purpose.FINAL, "card", card=card)


async def prepare_claim(shop, action, payment, indexes):
    claim = await shop.claims.submit(payment.work_order_id, action(CLIENT, "Repair failed"))
    await shop.claims.select_payment(claim, 1, action(OWNER), payment.id)
    await shop.claims.change(claim, 2, action(OWNER), indexes)
    return claim


async def approve_claim(shop, claim, consent):
    return await shop.claims.approve(claim, 3, consent, accept_warranty_exception=True)


async def paid_final(shop, action):
    order_id, card = await ready_for_checkout(shop, action)
    await confirm_card(shop, order_id, card, action(CLIENT))
    await shop.poller.tick()
    await shop.orders.close(order_id, MASTER)
    payment, = await shop.payments(order_id, Purpose.FINAL)
    return payment


async def test_one_final_charge_across_checkout_modes_and_canceled_payment_retries(shop, action):
    order_id, card = await ready_for_checkout(shop, action)
    shop.provider.cancel_next.add("create_payment")
    await confirm_card(shop, order_id, card, action(CLIENT))
    await shop.poller.tick()
    canceled, = await shop.payments(order_id, Purpose.FINAL)
    assert canceled.status == OperationStatus.CANCELED
    before = shop.provider.calls.copy()

    repeated = action(CLIENT)
    results = await race(
        *(shop.billing.choose_checkout(
            order_id, repeated if i % 3 == 0 else action(CLIENT), Purpose.FINAL,
            ("card", "link", "invoice")[i % 3], card=card, retry_of=canceled.id if i % 2 == 0 else None,
        ) for i in range(ATTEMPTS)),
        *(shop.poller.tick() for _ in range(4)),
    )
    assert_denials(results, reasons={"active"})
    assert any(isinstance(result, dict) for result in results)
    writes = shop.provider.calls - before
    assert writes["create_payment"] + writes["create_invoice"] == 1

    _, winner = await shop.payments(order_id, Purpose.FINAL)
    shop.provider.pay(winner.invoice_id or winner.payment_id)
    assert_denials(await race(*(shop.poller.tick() for _ in range(ATTEMPTS))))
    _, winner = await shop.payments(order_id, Purpose.FINAL)
    assert_payment(shop.provider, winner)
    assert winner.master_approval_id == canceled.master_approval_id
    assert winner.amount == Decimal("13100.00")
    async with shop.sessions() as session:
        assert (await session.get(WorkOrder, order_id)).status == OrderStatus.PAID
        notices = list(await session.scalars(select(Notification.kind).where(
            Notification.work_order_id == order_id, Notification.data["purpose"].as_string() == Purpose.FINAL,
            Notification.kind.in_(("paid_master", "paid_client")),
        )))
    assert Counter(notices) == {"paid_master": 1, "paid_client": 1}


async def test_extra_approvals_and_completion_share_remaining_limit(shop, action):
    limit = Decimal("2500.00")
    order_id = await start_work(shop, action, limit=limit)

    async def propose():
        draft, lines, unmatched = await shop.extra.propose(order_id, action(MASTER, "антифриз x 1"))
        assert not unmatched and lines[0].total == Decimal("700.00")
        return draft

    already_paid = await propose()
    assert await shop.extra.confirm(order_id, already_paid, action(MASTER)) == "approved"
    await shop.extra.complete(order_id, already_paid, action(MASTER))
    await shop.poller.tick()
    first, = await shop.payments(order_id, Purpose.EXTRA)
    assert_payment(shop.provider, first)

    drafts = [await propose() for _ in range(5)]
    # The chat replaces a previous draft. Restore the prepared drafts to test concurrent approvals
    # of distinct estimates competing for the same remaining order limit.
    async with shop.sessions.begin() as session:
        for draft_id in drafts[:-1]:
            draft = await session.get(Approval, draft_id)
            assert draft.details["state"] == "superseded"
            draft.details = {**draft.details, "state": "draft"}
        await session.execute(update(EstimateLine).where(
            EstimateLine.work_order_id == order_id, EstimateLine.kind == "extra", EstimateLine.revision.in_(drafts),
        ).values(status=LineStatus.PROPOSED))

    before = shop.provider.calls.copy()
    approvals = await race(*(shop.extra.confirm(order_id, drafts[i % len(drafts)], action(MASTER))
                             for i in range(ATTEMPTS)))
    assert_denials(approvals)
    outcome = dict(zip(drafts, approvals[:len(drafts)], strict=True))
    assert Counter(outcome.values()) == {"approved": 2, "awaiting": 3}
    assert approvals == [outcome[drafts[i % len(drafts)]] for i in range(ATTEMPTS)]
    completions = await race(
        *(shop.extra.complete(order_id, drafts[i % len(drafts)], action(MASTER)) for i in range(ATTEMPTS)),
        *(shop.poller.tick() for _ in range(4)),
    )
    for i, result in enumerate(completions[:ATTEMPTS]):
        if outcome[drafts[i % len(drafts)]] == "approved":
            assert isinstance(result, dict), result
        else:
            assert isinstance(result, FlowError), result
    assert_denials(completions[ATTEMPTS:])
    await shop.poller.tick()

    payments = await shop.payments(order_id, Purpose.EXTRA)
    assert len(payments) == 3 and len({payment.master_approval_id for payment in payments}) == 3
    assert {payment.limit_consent_id for payment in payments} == {first.limit_consent_id}
    assert first.limit_consent_id is not None
    remaining = limit - first.amount
    new_total = sum(payment.amount for payment in payments[1:])
    assert new_total == Decimal("1400.00") <= remaining
    assert remaining - new_total == Decimal("400.00")
    assert (shop.provider.calls - before)["create_payment"] == 2
    for payment in payments:
        assert_payment(shop.provider, payment)


async def test_parallel_refunds_respect_payment_total_and_already_refunded_lines(shop, action, monkeypatch):
    # Admit all test claims so the race is decided by the refund guard.
    shop.orders.expensive = ExpensiveRequests(per_user=ATTEMPTS + 3)
    payment = await paid_final(shop, action)
    claims = [await prepare_claim(shop, action, payment, [i % 3]) for i in range(ATTEMPTS)]
    over_balance = await prepare_claim(shop, action, payment, [0, 1, 2])
    repeat_external = await prepare_claim(shop, action, payment, [0])
    repeat_local = await prepare_claim(shop, action, payment, [2])
    external_amount, external_receipt = refund_lines(payment, [0])

    request = shop.provider.request
    refund_visible = asyncio.Event()
    finish_first_refund = asyncio.Event()

    async def delay_first_refund_response(tool, arguments):
        result = await request(tool, arguments)
        if tool == "create_refund" and not refund_visible.is_set():
            refund_visible.set()
            await finish_first_refund.wait()
        return result

    monkeypatch.setattr(shop.provider, "request", delay_first_refund_response)
    first_claim = claims.pop(2)
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(approve_claim(shop, first_claim, action(OWNER)))
        try:
            await asyncio.wait_for(refund_visible.wait(), timeout=10)
            external = await request("create_refund", {
                "payment_id": payment.payment_id, "amount": amount_json(external_amount), "receipt": external_receipt,
            })
            for claim, reason in ((over_balance, "refund_balance"), (repeat_external, "refund_lines"),
                                  (repeat_local, "refund_lines")):
                with pytest.raises(GuardViolation) as denied:
                    await approve_claim(shop, claim, action(OWNER))
                assert denied.value.reason == reason
            results = await race(
                *(approve_claim(shop, claim, action(OWNER)) for claim in claims),
                *(shop.poller.tick() for _ in range(4)),
            )
        finally:
            finish_first_refund.set()

    results.append(first.result())
    assert_denials(results, reasons={"refund_lines", "refund_balance"})
    assert sum(isinstance(result, dict) for result in results) == 2
    assert sum(isinstance(result, GuardViolation) for result in results) == ATTEMPTS - 2
    await shop.poller.tick()
    async with shop.sessions() as session:
        operations = (await session.execute(select(RefundOp, Approval).join(
            Approval, Approval.id == RefundOp.approval_id,
        ).where(RefundOp.payment_op_id == payment.id))).all()

    assert len(operations) == 2 and shop.provider.calls["create_refund"] == 3
    assert set(shop.provider.refunds) == {external["id"], *(operation.refund_id for operation, _ in operations)}
    assert Counter(index for _, approval in operations for index in approval.details["line_indexes"]) == {1: 1, 2: 1}
    assert sum(operation.amount for operation, _ in operations) + external_amount == payment.amount
    receipts = {row["refund_id"]: row for row in shop.provider.receipts.values() if row["type"] == "refund"}
    assert set(receipts) == set(shop.provider.refunds)
    assert_money(external_amount, external, receipts[external["id"]])
    for operation, _ in operations:
        assert operation.status == OperationStatus.SUCCEEDED and operation.receipt_status == "succeeded"
        assert receipts[operation.refund_id]["items"] == operation.receipt["items"]
        assert_money(operation.amount, shop.provider.refunds[operation.refund_id], receipts[operation.refund_id])


@pytest.mark.parametrize("failure", ["unknown", "not_sent"])
async def test_only_a_definitely_unsent_charge_can_be_retried(shop, action, monkeypatch, failure):
    order_id, card = await ready_for_checkout(shop, action)
    consent = action(CLIENT)
    request = shop.provider.request
    money_attempts = 0
    before = shop.provider.calls.copy()

    async def request_with_failure(tool, arguments):
        nonlocal money_attempts
        if tool == "create_payment":
            money_attempts += 1
            if money_attempts == 1:
                if failure == "not_sent":
                    raise MCPNotSent("Transport failed before dispatch")
                await request(tool, arguments)
                raise MCPError("Provider accepted the charge, but the response was lost")
        return await request(tool, arguments)

    monkeypatch.setattr(shop.provider, "request", request_with_failure)
    with pytest.raises(GuardViolation) as denied:
        await confirm_card(shop, order_id, card, consent)
    assert denied.value.reason == failure
    reserved, = await shop.payments(order_id, Purpose.FINAL)
    assert reserved.status == failure and reserved.payment_id is None
    assert (shop.provider.calls - before)["create_payment"] == (failure == "unknown")

    results = await race(*(confirm_card(shop, order_id, card, consent) for _ in range(ATTEMPTS)))
    if failure == "unknown":
        assert all(isinstance(result, GuardViolation) and result.reason == "unknown" for result in results)
    else:
        assert_denials(results)
        assert len({result["id"] for result in results}) == 1

    assert_denials(await race(*(shop.poller.tick() for _ in range(ATTEMPTS))))
    settled, = await shop.payments(order_id, Purpose.FINAL)
    assert_payment(shop.provider, settled)
    assert settled.id == reserved.id
    assert (settled.idempotency_key == reserved.idempotency_key) == (failure == "unknown")
    assert money_attempts == (1 if failure == "unknown" else 2)
    assert (shop.provider.calls - before)["create_payment"] == 1


@pytest.mark.parametrize("tool", ["create_payment", "create_refund"])
async def test_restarted_poller_recovers_cancellation_after_provider_acceptance(shop, action, monkeypatch, tool):
    refund = tool == "create_refund"
    if refund:
        payment = await paid_final(shop, action)
        order_id = payment.work_order_id
        claim = await prepare_claim(shop, action, payment, [0])

        async def submit():
            return await approve_claim(shop, claim, action(OWNER))

        async def operations():
            async with shop.sessions() as session:
                return list(await session.scalars(select(RefundOp).where(RefundOp.payment_op_id == payment.id)))
    else:
        order_id, card = await ready_for_checkout(shop, action)
        consent = action(CLIENT)

        async def submit():
            return await confirm_card(shop, order_id, card, consent)

        async def operations():
            return await shop.payments(order_id, Purpose.FINAL)

    request = shop.provider.request
    accepted = asyncio.Event()
    keep_waiting = asyncio.Event()
    provider_id = None
    before = shop.provider.calls.copy()

    async def interrupted_response(name, arguments):
        nonlocal provider_id
        result = await request(name, arguments)
        if name == tool and provider_id is None:
            provider_id = result["id"]
            accepted.set()
            await keep_waiting.wait()
        return result

    monkeypatch.setattr(shop.provider, "request", interrupted_response)
    task = asyncio.create_task(submit())
    try:
        await asyncio.wait_for(accepted.wait(), timeout=10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    reserved, = await operations()
    assert reserved.status == OperationStatus.RESERVED and reserved.result is None
    assert (reserved.refund_id if refund else reserved.payment_id) is None
    restarted = ExtraWorkPoller(shop.extra, shop.orders.business_id)
    await restarted.tick()
    still_reserved, = await operations()
    assert still_reserved.status == OperationStatus.RESERVED

    after_timeout = now() + RESERVATION_TIMEOUT + timedelta(seconds=1)
    monkeypatch.setattr("master_kassa.workers.poller.now", lambda: after_timeout)
    results = await race(*(restarted.tick() for _ in range(ATTEMPTS)), *(submit() for _ in range(ATTEMPTS)))
    assert_denials(results, reasons={"unknown", "in_flight"})
    settled, = await operations()
    assert settled.id == reserved.id and settled.idempotency_key == reserved.idempotency_key
    assert settled.status == OperationStatus.SUCCEEDED and settled.receipt_status == "succeeded"
    assert (shop.provider.calls - before)[tool] == 1
    if refund:
        assert settled.refund_id == provider_id
        receipt, = [row for row in shop.provider.receipts.values() if row.get("refund_id") == provider_id]
        assert_money(settled.amount, shop.provider.refunds[provider_id], receipt)
    else:
        assert settled.payment_id == provider_id
        assert_payment(shop.provider, settled)
