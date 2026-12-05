from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from master_kassa.db.models import Approval, EstimateLine, RefundOp

from master_kassa.services.analytics import Period

NOVEMBER = Period(date(2026, 11, 1), date(2026, 12, 1))
DECEMBER = Period(date(2026, 12, 1), date(2027, 1, 1))
EMPTY = Period(date(2025, 1, 1), date(2025, 1, 2))


async def test_work_orders_and_date_filter(seed):
    results = await seed.analytics.work_orders(DECEMBER)
    assert results.data["by_status"] == {"accepted": 1}
    assert (await seed.analytics.work_orders(NOVEMBER, "done")).data["count"] == 2
    assert (await seed.analytics.work_orders(DECEMBER, "closed")).data["count"] == 0


async def test_extra_work_uses_client_decision_date_and_counts_done_as_approved(seed):
    accepted = await seed.analytics.extra_work(NOVEMBER, "approved")
    declined = await seed.analytics.extra_work(DECEMBER, "declined")
    assert accepted.data["count"] == 2
    assert accepted.data["total_rub"] == Decimal("3456.78")
    assert declined.data["lines"][0]["order_id"] == seed.main_order
    assert declined.data["total_rub"] == 900
    assert (await seed.analytics.extra_work(NOVEMBER, "declined")).data["count"] == 0


async def test_partial_decline_counts_only_the_removed_quantity_and_ignores_drafts(seed, at):
    async with seed.sessions.begin() as session:
        master = Approval(work_order_id=seed.main_order, type="master_estimate", purpose="extra",
                          actor_tg_id=44, tg_message_id=6, event_key=str(uuid4()), raw_text="",
                          created_at=at, details={})
        session.add(master)
        await session.flush()
        reduced = EstimateLine(work_order_id=seed.main_order, approval_id=master.id, code="OIL",
                               name="Моторное масло", unit="л", quantity=4, unit_price=500, total=2000,
                               vat_code=1, payment_subject="commodity", kind="extra", status="declined")
        draft = EstimateLine(work_order_id=seed.main_order, code="FILTER", name="Фильтр из черновика",
                             unit="шт", quantity=1, unit_price=700, total=700, vat_code=1,
                             payment_subject="commodity", kind="extra", status="declined")
        session.add_all((reduced, draft))
        await session.flush()
        session.add(Approval(work_order_id=seed.main_order, type="client_extra", purpose="extra",
                             actor_tg_id=33, tg_message_id=7, event_key=str(uuid4()), raw_text="",
                             created_at=at, details={"classification": "partial", "master_approval_id": master.id,
                                                     "selection": [{"line_id": reduced.id, "quantity": "3"}]}))
    result = await seed.analytics.extra_work(DECEMBER, "declined")
    assert result.data["count"] == 2
    assert result.data["total_rub"] == 1400
    assert "Моторное масло (объём сокращён) · 500,00 ₽" in result.text
    assert "Фильтр из черновика" not in result.text


async def test_consents_include_declines_but_exclude_inconclusive_replies(seed):
    outcomes = await seed.analytics.consents(DECEMBER)
    assert outcomes.data["by_outcome"] == {"approved": 6, "declined": 1}
    assert "PRIVATE" not in outcomes.text
    declined = await seed.analytics.consents(DECEMBER, "declined")
    assert declined.data["decisions"] == [{"order_id": seed.main_order, "type": "client_extra", "outcome": "declined"}]


async def test_unpaid_strictly_older_than_threshold(seed, at):
    result = await seed.analytics.unpaid(3, at)
    assert result.data["orders"] == [{"order_id": seed.unpaid_order, "client": "Борис", "amount_rub": 6500,
                                      "obligations": [{"purpose": "final", "amount_rub": 6500,
                                                       "link_status": "active", "link_expires_at": None}]}]
    assert result.data["total_rub"] == 6500
    assert "79001234567" not in result.text
    assert (await seed.analytics.unpaid(2, at)).data["count"] == 2
    assert (await seed.analytics.unpaid(40, at)).data["count"] == 0


async def test_refunds_count_only_succeeded_and_group_by_reason(seed):
    result = await seed.analytics.refunds_by_reason(DECEMBER)
    assert result.data == {"count": 1, "total_rub": 300,
                           "reasons": [{"reason": "Гарантия", "count": 1, "amount_rub": 300}]}
    assert (await seed.analytics.refunds_by_reason(EMPTY)).data["count"] == 0


async def test_legacy_claim_refund_without_reason_does_not_use_generic_warranty(seed, at):
    async with seed.sessions.begin() as session:
        claim = Approval(work_order_id=seed.main_order, type="client_claim", purpose="refund",
                         actor_tg_id=33, tg_message_id=123, event_key="claim-demo",
                         raw_text="PRIVATE_PHONE", created_at=at,
                         details={"warranty": {"conditions": "Подтверждён дефект установленной детали."}})
        session.add(claim)
        await session.flush()
        refund = await session.scalar(select(RefundOp).where(RefundOp.refund_id == "r-good"))
        approval = await session.get(Approval, refund.approval_id)
        approval.details = {"description": "Возврат по претензии", "claim_id": claim.id}
    report = await seed.analytics.refunds_by_reason(DECEMBER)
    assert report.data["reasons"][0]["reason"] == "Причина не указана"
    assert "Подтверждён дефект установленной детали." not in report.text
    assert "PRIVATE_PHONE" not in report.text


async def test_revenue_by_purpose_category_master_and_average(seed):
    analytics = seed.analytics
    extra = await analytics.revenue(NOVEMBER, "extra", "category")
    assert extra.data["by_time"]["reconciliation"] == {
        "count": 1, "total_rub": Decimal("3456.78"), "average_check_rub": Decimal("3456.78"),
        "groups": [{"group": "labor", "amount_rub": 2000}, {"group": "parts", "amount_rub": Decimal("1456.78")}],
    }
    part = await analytics.revenue(NOVEMBER, "extra", "master", "parts")
    assert part.data["by_time"]["reconciliation"]["groups"] == [{"group": 44, "amount_rub": Decimal("1456.78")}]
    diagnostics = await analytics.revenue(DECEMBER, "diagnostics", "master")
    bucket = diagnostics.data["by_time"]["reconciliation"]
    assert bucket["groups"] == [{"group": 44, "amount_rub": 1500}, {"group": 45, "amount_rub": 2300}]
    assert bucket["average_check_rub"] == 1900
    assert (await analytics.revenue(EMPTY)).data["by_time"]["provider"]["average_check_rub"] is None


async def test_voice_average_uses_only_valid_samples(seed):
    result = await seed.analytics.voice_to_payment_link(DECEMBER)
    assert result.data == {"count": 2, "average_seconds": Decimal("45.00")}
    assert (await seed.analytics.voice_to_payment_link(EMPTY)).data["average_seconds"] is None


async def test_reminders_are_queue_records_for_this_service(seed):
    result = await seed.analytics.unpaid_reminders(DECEMBER)
    assert result.data == {"client_reminders": 1, "master_alerts": 1, "waiting": 1}
