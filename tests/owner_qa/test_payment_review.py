from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from master_kassa.db.models import Approval, EstimateLine, PaymentOp, WorkOrder
from master_kassa.services.analytics import Period
from master_kassa.workers.poller import Poller

NOVEMBER = Period(date(2026, 11, 1), date(2026, 12, 1))
DECEMBER = Period(date(2026, 12, 1), date(2027, 1, 1))


async def test_expired_invoice_keeps_debt_and_retry_does_not_restart_its_age(seed, at, monkeypatch):
    class FakeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    monkeypatch.setattr("master_kassa.mcp.fake.datetime", FakeClock)
    monkeypatch.setattr("master_kassa.workers.poller.now", lambda: at)
    deadline = at - timedelta(days=1)
    async with seed.sessions.begin() as session:
        original = await session.scalar(select(PaymentOp).where(PaymentOp.payment_id == "p-unpaid"))
        original.invoice_id, original.payment_id, original.mode = "i-unpaid", None, "invoice"
        original_id = original.id
    seed.fake.invoices["i-unpaid"] = {**seed.fake.payments["p-unpaid"], "id": "i-unpaid",
                                      "expires_at": deadline.isoformat()}
    await Poller(seed.sessions, seed.guard, seed.analytics.business_id).tick()
    async with seed.sessions() as session:
        original = await session.get(PaymentOp, original_id)
        assert original.status == "canceled"
    report = await seed.analytics.unpaid(3, at)
    assert report.data["total_rub"] == 6500
    charge = report.data["orders"][0]["obligations"][0]
    assert charge["link_status"] == "expired" and charge["link_expires_at"] == deadline
    assert "срок истёк (до 04.12.2026 16:00 МСК)" in report.text

    async with seed.sessions.begin() as session:
        consent = Approval(work_order_id=original.work_order_id, type="client_payment", purpose="final",
                           actor_tg_id=33, tg_message_id=7, event_key="retry", raw_text="")
        session.add(consent)
        await session.flush()
        retry = PaymentOp(work_order_id=original.work_order_id, purpose=original.purpose, approval_id=consent.id,
                          master_approval_id=original.master_approval_id, amount=original.amount,
                          status="pending", mode="link", payment_id="fresh", receipt={},
                          result={"confirmation_url": "https://example.invalid/fresh"},
                          idempotency_key=str(uuid4()), created_at=at - timedelta(hours=1))
        session.add(retry)
        await session.flush()
        retry_id = retry.id
    renewed = await seed.analytics.unpaid(3, at)
    assert renewed.data["total_rub"] == 6500
    assert renewed.data["orders"][0]["obligations"][0]["link_status"] == "active"
    async with seed.sessions.begin() as session:
        retry = await session.get(PaymentOp, retry_id)
        retry.status = "succeeded"
    assert (await seed.analytics.unpaid(3, at)).data["count"] == 0


async def test_completed_work_without_payment_attempt_is_a_debt(seed, at):
    async with seed.sessions.begin() as session:
        order = await session.get(WorkOrder, seed.main_order)
        order.done_at = at - timedelta(days=5)
        order.revision = 2
        for revision, amount in ((1, 600), (2, 900)):
            session.add(EstimateLine(work_order_id=order.id, revision=revision, code="LABOR",
                                     name="Ремонт", unit="шт", quantity=1, unit_price=amount, total=amount,
                                     vat_code=1, payment_subject="service", kind="base", status="done"))
        approval_id = await session.scalar(select(Approval.id).where(
            Approval.work_order_id == order.id, Approval.type == "master_estimate",
        ).limit(1))
        session.add(Approval(work_order_id=order.id, type="extra_completion", purpose="extra",
                             actor_tg_id=44, tg_message_id=8, event_key="completed", raw_text="", amount=350,
                             created_at=order.done_at, details={"master_approval_id": approval_id + 1000}))
    report = await seed.analytics.unpaid(3, at)
    row = next(item for item in report.data["orders"] if item["order_id"] == seed.main_order)
    assert row["amount_rub"] == 1250
    assert {item["purpose"] for item in row["obligations"]} == {"final", "extra"}
    assert all(item["link_status"] == "not_issued" for item in row["obligations"])


@pytest.mark.parametrize(("fields", "has_provider_time"), [
    ({"captured_at": "2026-11-30T23:59:00+03:00", "paid_at": "2026-12-01T00:00:02+03:00"}, True),
    ({"captured_at": "invalid", "paid_at": "2026-11-30T20:59:00Z"}, True),
    ({"paid_at": "2026-11-30T23:59:00"}, False),
])
async def test_paid_before_midnight_reconciled_after_midnight(seed, monkeypatch, fields, has_provider_time):
    reconciled_at = datetime(2026, 11, 30, 21, 1, tzinfo=UTC)
    monkeypatch.setattr("master_kassa.workers.poller.now", lambda: reconciled_at)
    async with seed.sessions.begin() as session:
        operation = await session.scalar(select(PaymentOp).where(PaymentOp.payment_id == "p-extra"))
        operation.status, operation.reconciled_at, operation.receipt_status = "pending", None, None
        operation_id = operation.id
    seed.fake.payments["p-extra"].update(fields)
    await Poller(seed.sessions, seed.guard, seed.analytics.business_id).tick()
    async with seed.sessions() as session:
        operation = await session.get(PaymentOp, operation_id)
        paid_at = operation.provider_paid_at
        assert operation.reconciled_at.replace(tzinfo=UTC) == reconciled_at
    november = await seed.analytics.revenue(NOVEMBER, "extra")
    december = await seed.analytics.revenue(DECEMBER, "extra")
    if has_provider_time:
        assert paid_at.replace(tzinfo=UTC) == datetime(2026, 11, 30, 20, 59, tzinfo=UTC)
        assert november.data["by_time"]["provider"]["total_rub"] == Decimal("3456.78")
        assert december.data["by_time"]["provider"]["total_rub"] == 0
    else:
        assert paid_at is None
        assert november.data["by_time"]["provider"]["total_rub"] == 0
        assert december.data["by_time"]["reconciliation"]["total_rub"] == Decimal("3456.78")
        assert "подтверждённые при сверке за период" in december.text


async def test_mixed_dating_reports_separate_totals(seed, at):
    async with seed.sessions.begin() as session:
        known = await session.scalar(select(PaymentOp).where(PaymentOp.payment_id == "p-diagnostic"))
        known.provider_paid_at = at - timedelta(days=1)
    report = await seed.analytics.revenue(DECEMBER, "diagnostics")
    assert report.data["by_time"]["provider"]["total_rub"] == 1500
    assert report.data["by_time"]["reconciliation"]["total_rub"] == 2300
    assert "в ЮKassa" in report.metrics["provider_average_check"]
    assert "при сверке" in report.metrics["reconciliation_average_check"]
    assert "3800" not in report.text
