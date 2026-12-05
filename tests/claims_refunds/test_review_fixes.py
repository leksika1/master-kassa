import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from master_kassa.bot.claims import claim_text_available
from master_kassa.bot.notifications import Delivery, render
from master_kassa.db.models import Approval, Notification, RefundOp, WorkOrder, now
from master_kassa.domain.money import amount_json
from master_kassa.llm.investigation import Investigation
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.orders import FlowError

from .conftest import CLIENT, OWNER, action
from .test_claims import proposal, submit


@pytest.mark.parametrize("status", ["pending", "unknown", "succeeded", "canceled"])
async def test_two_claims_cannot_return_the_same_line_while_reserved(setup, status):
    setup.provider.defer_refunds = status == "pending"
    first = await submit(setup)
    second = await submit(setup, seq=21)
    if status == "unknown":
        setup.provider.fail_next.add("create_refund")
        with pytest.raises(GuardViolation) as error:
            await setup.claims.approve(first, 1, action(OWNER, 22))
        assert error.value.reason == "unknown"
    else:
        if status == "canceled":
            setup.provider.cancel_next.add("create_refund")
        await setup.claims.approve(first, 1, action(OWNER, 22))
    if status == "canceled":
        assert (await setup.claims.approve(second, 1, action(OWNER, 23)))["status"] == "succeeded"
        assert setup.provider.calls["create_refund"] == 2
    else:
        with pytest.raises(GuardViolation) as error:
            await setup.claims.approve(second, 1, action(OWNER, 23))
        assert error.value.reason == "refund_lines"
        assert setup.provider.calls["create_refund"] == 1


async def test_second_claim_is_denied_while_first_provider_request_is_in_flight(setup):
    first = await submit(setup)
    second = await submit(setup, seq=21)
    entered, release = asyncio.Event(), asyncio.Event()
    request = setup.provider.request

    async def blocked_request(tool, args):
        if tool == "create_refund":
            entered.set()
            await release.wait()
        return await request(tool, args)

    setup.provider.request = blocked_request
    task = asyncio.create_task(setup.claims.approve(first, 1, action(OWNER, 22)))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(GuardViolation) as error:
            await setup.claims.approve(second, 1, action(OWNER, 23))
        assert error.value.reason == "refund_lines"
    finally:
        release.set()
        await task
    assert setup.provider.calls["create_refund"] == 1


async def test_pre_reservation_rejection_reopens_claim_for_new_consent(setup):
    setup.stub.output = {"line_indexes": [1], "warranty_category": "labor"}
    claim = await submit(setup)
    setup.provider.refunds["external"] = {
        "id": "external", "payment_id": setup.payment.payment_id,
        "status": "succeeded", "amount": amount_json(Decimal("5500")),
    }
    with pytest.raises(GuardViolation) as error:
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert error.value.reason == "refund_balance"
    assert setup.provider.calls["create_refund"] == 0
    notice = await proposal(setup, 2)
    assert notice.data["state"] == "review"
    assert "остаток" in notice.data["owner_text"]
    with pytest.raises(FlowError, match="изменилось"):
        await setup.claims.approve(claim, 1, action(OWNER, 22))
    await setup.claims.change(claim, 2, action(OWNER, 23), [0])
    result = await setup.claims.approve(claim, 3, action(OWNER, 24))
    async with setup.sessions() as session:
        old, new = list(await session.scalars(select(Approval).where(
            Approval.type == "owner_refund",
        ).order_by(Approval.id)))
        refund = await session.scalar(select(RefundOp))
        assert old.valid_until and old.details["version"] == 1
        assert new.valid_until is None and new.details["version"] == 3
        assert refund.approval_id == new.id
    assert result["amount"]["value"] == "5175.00"
    assert setup.provider.calls["create_refund"] == 1


@pytest.mark.parametrize("case", ["match", "legacy", "ambiguous", "outside_window"])
async def test_unknown_refund_reconciliation_uses_payment_amount_description_and_time(setup, case):
    claim = await submit(setup)
    setup.provider.lose_refund_response = True
    with pytest.raises(GuardViolation) as error:
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert error.value.reason == "unknown"
    provider_id, row = next(iter(setup.provider.refunds.items()))
    if case == "legacy":
        async with setup.sessions.begin() as session:
            approval = await session.scalar(select(Approval).where(Approval.type == "owner_refund"))
            row["description"] = approval.details["description"]
            approval.details = {key: value for key, value in approval.details.items()
                                if key != "refund_description_sent"}
    if case == "ambiguous":
        setup.provider.refunds["second"] = {**row, "id": "second"}
    elif case == "outside_window":
        row["created_at"] = (now() - timedelta(hours=1)).isoformat()
    else:
        for key, changes in (
            ("different_amount", {"amount": amount_json(Decimal("1"))}),
            ("different_description", {"description": "Другой возврат"}),
            ("different_payment", {"payment_id": "unrelated"}),
            ("different_time", {"created_at": (now() + timedelta(hours=1)).isoformat()}),
        ):
            setup.provider.refunds[key] = {**row, **changes, "id": key}
    await setup.poller.tick()
    await setup.poller.tick()
    async with setup.sessions() as session:
        operation = await session.scalar(select(RefundOp))
        notices = list(await session.scalars(select(Notification).where(
            Notification.kind.in_(("refund_status", "refund_manual")),
        )))
        saved_claim = await session.get(Approval, claim)
        assert saved_claim.details["state"] == "approved" and saved_claim.details["version"] == 1
        if case in {"match", "legacy"}:
            assert operation.refund_id == provider_id and operation.status == "succeeded"
            assert {(row.kind, row.recipient) for row in notices} == {("refund_status", CLIENT), ("refund_status", OWNER)}
        else:
            assert operation.refund_id is None and operation.status == "unknown"
            assert [(row.kind, row.recipient) for row in notices] == [("refund_manual", OWNER)]
    assert setup.provider.calls["create_refund"] == 1
    assert any(args.get("payment_id") == setup.payment.payment_id and "created_at_gte" in args
               for name, args in setup.provider.requests if name == "get_refunds_list")


async def test_single_provider_refund_cannot_be_attributed_to_two_legacy_reservations(setup):
    claim = await submit(setup)
    setup.provider.lose_refund_response = True
    with pytest.raises(GuardViolation, match="сверка"):
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    row = next(iter(setup.provider.refunds.values()))
    async with setup.sessions.begin() as session:
        first = await session.scalar(select(RefundOp))
        approval = await session.get(Approval, first.approval_id)
        row["description"] = "Возврат по заказу"
        details = {"payment_op_id": first.payment_op_id, "line_indexes": [0]}
        approval.details = details
        second = Approval(
            work_order_id=first.work_order_id, type="owner_refund", purpose="refund", amount=first.amount,
            actor_tg_id=OWNER, tg_message_id=22, event_key="legacy:second", raw_text="Возврат", details=details,
        )
        session.add(second)
        await session.flush()
        session.add(RefundOp(
            work_order_id=first.work_order_id, purpose="refund", approval_id=second.id,
            payment_op_id=first.payment_op_id, amount=first.amount, status="unknown",
            receipt=first.receipt, idempotency_key=str(uuid4()), created_at=first.created_at,
        ))
    await setup.poller.tick()
    async with setup.sessions() as session:
        refunds = list(await session.scalars(select(RefundOp)))
        assert len(refunds) == 2 and all(op.status == "unknown" and op.refund_id is None for op in refunds)
        notices = list(await session.scalars(select(Notification).where(Notification.kind == "refund_manual")))
        assert [notice.recipient for notice in notices] == [OWNER, OWNER]


@pytest.mark.parametrize("age", [100, None])
async def test_warranty_status_is_per_line_and_requires_explicit_exception(setup, age):
    async with setup.sessions.begin() as session:
        order = await session.get(WorkOrder, setup.order.id)
        order.done_at = now() - timedelta(days=age) if age else None
    setup.stub.output = {"decision": "refund_full", "line_indexes": []}
    claim = await submit(setup)
    notice = await proposal(setup)
    text, markup = render(notice, fake=True)
    coverage = notice.data["line_warranties"]
    assert [coverage[str(index)]["within_warranty_window"] for index in (0, 1)] == (
        [True, False] if age else [None, None]
    )
    assert ("Вне срока" if age else "Срок неизвестен") in text
    assert "parts" in text and "labor" in text
    assert all(setup.catalog.warranty[category].conditions in text for category in ("parts", "labor"))
    assert markup.inline_keyboard[0][0].text == "Подтвердить с исключением"
    with pytest.raises(FlowError, match="Явно подтвердите"):
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert setup.provider.calls["create_refund"] == 0
    result = await setup.claims.approve(claim, 1, action(OWNER, 22), accept_warranty_exception=True)
    assert result["status"] == "succeeded"
    async with setup.sessions() as session:
        consent = await session.scalar(select(Approval).where(Approval.type == "owner_refund"))
        assert consent.details["warranty_exception"] is True


@pytest.mark.parametrize("stage", ["create", "poll"])
@pytest.mark.parametrize("bad_status", ["expired", "paid", "waiting_for_capture"])
async def test_refund_rejects_payment_only_statuses(setup, stage, bad_status):
    claim = await submit(setup)
    setup.provider.defer_refunds = True
    request = setup.provider.request

    async def bad_request(tool, args):
        result = await request(tool, args)
        expected_tool = "create_refund" if stage == "create" else "get_refund"
        return {**result, "status": bad_status} if tool == expected_tool else result

    setup.provider.request = bad_request
    if stage == "create":
        with pytest.raises(GuardViolation) as error:
            await setup.claims.approve(claim, 1, action(OWNER, 21))
        assert error.value.reason == "unknown"
    else:
        await setup.claims.approve(claim, 1, action(OWNER, 21))
        await setup.poller.tick()
    async with setup.sessions() as session:
        operation = await session.scalar(select(RefundOp))
        assert operation.status == ("unknown" if stage == "create" else "pending")
        assert await session.scalar(select(Notification).where(Notification.kind == "refund_status")) is None


@pytest.mark.parametrize("receipt_status", ["succeeded", "canceled"])
async def test_late_receipt_outcome_is_delivered_once_per_recipient(setup, receipt_status):
    claim = await submit(setup)
    result = await setup.claims.approve(claim, 1, action(OWNER, 21))
    receipt = next(row for row in setup.provider.receipts.values() if row.get("refund_id") == result["id"])
    receipt["status"] = "pending"
    await setup.poller.tick()
    async with setup.sessions() as session:
        assert await session.scalar(select(Notification).where(Notification.kind == "refund_receipt")) is None
        assert len((await session.scalars(select(Notification).where(Notification.kind == "refund_status"))).all()) == 2
    receipt.update(status=receipt_status, fiscal_document_number="123" if receipt_status == "succeeded" else None)
    await setup.poller.tick()
    await setup.poller.tick()
    async with setup.sessions() as session:
        notices = list(await session.scalars(select(Notification).where(Notification.kind == "refund_receipt")))
        assert sorted(notice.recipient for notice in notices) == [CLIENT, OWNER]
        assert all(notice.data["status"] == receipt_status for notice in notices)
        for notice in notices:
            text, _ = render(notice, fake=True)
            assert ("№123" in text) if receipt_status == "succeeded" else ("ошибке регистрации" in text)


async def test_delivery_splits_oversized_card_and_keeps_buttons_on_last_message(setup):
    await submit(setup)
    async with setup.sessions.begin() as session:
        notice = await session.scalar(select(Notification).where(Notification.kind == "claim_proposal"))
        coverage = notice.data["line_warranties"]["0"]
        notice.data = {
            **notice.data, "complaint": "🚗" * 700, "owner_text": "Б" * 500,
            "warranty_rules": {"parts": {**notice.data["warranty"], "conditions": "В" * 2000}},
            "line_indexes": list(range(8)),
            "line_warranties": {str(index): {**coverage, "description": f"{index}." + "Д" * 126}
                                for index in range(8)},
        }
    card_messages = []

    async def send(recipient, text, reply_markup=None):
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        if recipient == OWNER:
            card_messages.append((text, reply_markup))

    delivery = Delivery(setup.sessions, setup.orders.business_id, SimpleNamespace(send_message=send), fake=True)
    await delivery.tick()
    await delivery.tick()
    assert len(card_messages) > 1 and "7." in "".join(text for text, _ in card_messages)
    assert all(markup is None for _, markup in card_messages[:-1])
    assert card_messages[-1][1].inline_keyboard[0][0].text == "Подтвердить"
    async with setup.sessions() as session:
        notice = await session.scalar(select(Notification).where(Notification.kind == "claim_proposal"))
        assert notice.delivered_at


async def test_investigation_accepts_structured_reply_from_shared_client(setup):
    class StructuredClient:
        async def tool_turn(self, messages, tools):
            result = await setup.stub.tool_turn(messages, tools)
            return SimpleNamespace(content=result.get("content"), calls=tuple(
                SimpleNamespace(id=call["id"], **call["function"]) for call in result.get("tool_calls", ())
            ))

    setup.claims.investigator = Investigation(StructuredClient())
    await submit(setup)
    assert (await proposal(setup)).data["state"] == "proposed"


async def test_claim_text_predicate_allows_integrator_to_exclude_other_dialogs():
    async def active_state():
        return "LimitInput:amount"

    async def idle_state():
        return None

    async def other_dialog(message, state, runtime):
        return message.reply_to_message is not None

    message = SimpleNamespace(reply_to_message=None)
    assert not await claim_text_available(message, SimpleNamespace(get_state=active_state), None)
    state = SimpleNamespace(get_state=idle_state)
    assert await claim_text_available(message, state, None, other_dialog)
    assert not await claim_text_available(SimpleNamespace(reply_to_message=object()), state, None, other_dialog)
