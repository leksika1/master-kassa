import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Update
from sqlalchemy import select

from master_kassa.bot.claims import ClaimAction, _order_buttons, register_claims, select_order
from master_kassa.bot.notifications import Delivery, render
from master_kassa.db.models import Approval, AuditLog, Client, Notification, PaymentOp, RefundOp
from master_kassa.domain.money import amount_json
from master_kassa.domain.receipt import check_receipt
from master_kassa.llm.investigation import MAX_CALLS, Investigation
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.orders import FlowError
from master_kassa.services.refunds import refund_lines

from .conftest import CLIENT, MASTER, OWNER, action


async def submit(setup, seq=20):
    return await setup.claims.submit(setup.order.id, action(CLIENT, seq, "Снова стучит после ремонта."))


async def proposal(setup, version=1):
    async with setup.sessions() as session:
        return await session.scalar(select(Notification).where(
            Notification.kind == "claim_proposal", Notification.key.like(f"%:{version}:{OWNER}"),
        ))


async def test_claim_saved_before_investigation_and_redo_text_uses_order(setup, monkeypatch):
    setup.stub.output = {
        "decision": "redo_without_refund", "payment_ref": None, "line_indexes": [],
        "client_text": "По заказу 9001 вам вернули пять тысяч.",
        "owner_text": "По заказу 9001 возврат уже выполнен.",
    }
    run = setup.claims.investigator.run

    async def check_saved(complaint, tools):
        async with setup.sessions() as session:
            claim = await session.scalar(select(Approval).where(Approval.type == "client_claim"))
            assert claim.raw_text == complaint
        return await run(complaint, tools)

    monkeypatch.setattr(setup.claims.investigator, "run", check_saved)
    claim = await submit(setup)
    card = await proposal(setup)
    assert "9001" not in card.data["owner_text"]
    assert str(setup.order.id) in card.data["owner_text"]
    await setup.claims.approve(claim, 1, action(OWNER, 21))
    async with setup.sessions() as session:
        notice = await session.scalar(select(Notification).where(Notification.kind == "claim_resolution"))
        assert f"заказу №{setup.order.id}" in notice.data["message"]
        assert "Согласовали бесплатную переделку" in notice.data["message"]
        assert "повторный осмотр" not in render(notice, True)[0]
        assert "9001" not in notice.data["message"] and "вернули" not in notice.data["message"]
    assert setup.provider.calls["create_refund"] == 0


@pytest.mark.parametrize(("name", "label"), [("Анна", "Анна"), ("", f"Telegram ID {CLIENT}")])
async def test_refund_card_identifies_client_separately_from_complaint(setup, name, label):
    async with setup.sessions.begin() as session:
        client = await session.get(Client, setup.order.client_id)
        client.name = name
    await submit(setup)
    text, _ = render(await proposal(setup), True)
    assert f"Клиент: {label}" in text.splitlines()
    assert "Обращение: Снова стучит после ремонта." in text.splitlines()


@pytest.mark.parametrize("invalid", [{"registered_at": {"private": True}}, {"payment_id": None},
                                    {"payment_id": "foreign"}, {"type": []}, {"status": 1}])
async def test_malformed_receipt_is_not_counted_as_claim_evidence(setup, monkeypatch, invalid):
    async def receipts(*args, **kwargs):
        return {"items": [{"id": "receipt-1", "type": "payment", "status": "succeeded",
                           "payment_id": setup.payment.payment_id,
                           "registered_at": "2026-12-06T10:00:00Z", **invalid}]}

    monkeypatch.setattr(setup.claims.refunds.guard, "get_receipts", receipts)
    await submit(setup)
    assert (await proposal(setup)).data["state"] == "review"
    assert json.loads(setup.stub.transcript[-1]["content"]) == {
        "error": "Read failed or arguments did not match the selected order.",
    }


async def test_investigation_reads_scoped_evidence_and_denies_writes(setup):
    claim = await submit(setup)
    assert await submit(setup) == claim
    assert setup.stub.calls == 3
    assert setup.provider.calls["create_refund"] == 0
    transcript = setup.stub.transcript
    assert "client@example.invalid" not in repr(transcript)
    assert setup.payment.payment_id not in repr(transcript)
    results = [json.loads(row["content"]) for row in transcript if row["role"] == "tool"]
    assert results[2] == {"error": "Tool is not on the read-only allowlist."}
    assert results[3]["error"]
    assert results[4]["status"] == "succeeded"
    assert results[6]["items"][0]["status"] == "succeeded"
    payment = next(row for row in results[0]["payments"] if row["payment_ref"] == setup.payment.id)
    assert payment["warranty_start"] and payment["lines"][0]["within_warranty_window"] is True
    async with setup.sessions() as session:
        audit = list(await session.scalars(select(AuditLog).where(AuditLog.reason.like("claim_tool_%"))))
        assert [row.tool for row in audit if not row.allowed] == ["create_refund", "get_payment"]
        assert len(audit) == 7
    for name in ("get_refunds_list", "get_receipts"):
        assert any(args.get("payment_id") == setup.payment.payment_id
                   for tool, args in setup.provider.requests if tool == name)


@pytest.mark.parametrize("output", [
    {"amount": 100},
    {"client_text": "Вернём 1000 рублей."},
    {"payment_ref": 99999},
    {"line_indexes": [99]},
    {"warranty_category": "diagnostic"},
])
async def test_fabricated_proposal_goes_to_manual_review(setup, output):
    setup.stub.output = output
    claim = await submit(setup)
    notice = await proposal(setup)
    assert notice.data["state"] == "review"
    _, markup = render(notice, fake=True)
    assert [button.text for button in markup.inline_keyboard[0]] == ["Отклонить"]
    with pytest.raises(FlowError, match="подтверждения"):
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert setup.provider.calls["create_refund"] == 0


async def test_tool_budget_refuses_calls(setup):
    class OversizedTurn:
        async def tool_turn(self, messages, tools):
            return {"tool_calls": [
                {"id": str(index), "type": "function", "function": {"name": "get_order", "arguments": "{}"}}
                for index in range(MAX_CALLS + 1)
            ]}

    setup.claims.investigator = Investigation(OversizedTurn())
    await submit(setup)
    async with setup.sessions() as session:
        denied = await session.scalars(select(AuditLog).where(AuditLog.reason == "claim_tool_budget"))
        assert len(denied.all()) == MAX_CALLS + 1
    assert (await proposal(setup)).data["state"] == "review"


async def test_owner_approval_is_durable_and_duplicate_click_is_idempotent(setup):
    claim = await submit(setup)
    notice = await proposal(setup)
    text, markup = render(notice, fake=True)
    assert "Гарантия" in text and "Сумма возврата" in text
    assert [button.text for button in markup.inline_keyboard[0]] == [
        f"Возврат по №{setup.payment.id}", "Изменить", "Отклонить",
    ]
    with pytest.raises(FlowError, match="владельцу"):
        await setup.claims.approve(claim, 1, action(CLIENT, 21))
    before = setup.provider.request

    async def request(tool, args):
        if tool == "create_refund":
            async with setup.sessions() as session:
                approval = await session.scalar(select(Approval).where(Approval.type == "owner_refund"))
                stored = await session.scalar(select(RefundOp))
                assert approval.tg_message_id >= 22 and approval.details["claim_id"] == claim
                assert approval.id == stored.approval_id and stored.idempotency_key
        return await before(tool, args)

    setup.provider.request = request
    first, second = await asyncio.gather(
        setup.claims.approve(claim, 1, action(OWNER, 22)),
        setup.claims.approve(claim, 1, action(OWNER, 23)),
    )
    assert first["id"] == second["id"] and setup.provider.calls["create_refund"] == 1
    refund = setup.provider.refunds[first["id"]]
    assert refund["receipt"]["items"] == [setup.payment.receipt["items"][0]]
    assert refund["receipt"]["items"][0]["quantity"] == 1
    assert "4,5 л" in refund["receipt"]["items"][0]["description"]
    assert refund["amount"]["value"] == "5175.00"
    assert 0 < len(refund["description"]) <= 250
    check_receipt(refund["receipt"], Decimal(refund["amount"]["value"]))


async def test_owner_changes_lines_and_old_card_cannot_approve(setup):
    claim = await submit(setup)
    items, selected = await setup.claims.editable(claim, OWNER, 1)
    assert selected == [0] and len(items) == 2
    await setup.claims.change(claim, 1, action(OWNER, 21), [1])
    with pytest.raises(FlowError, match="изменилось"):
        await setup.claims.approve(claim, 1, action(OWNER, 22))
    assert setup.provider.calls["create_refund"] == 0
    notice = await proposal(setup, 2)
    assert notice.data["warranty"]["category"] == "labor"
    assert notice.data["exceeds_threshold"] == (Decimal("7800") > setup.catalog.business.owner_refund_threshold)
    result = await setup.claims.approve(claim, 2, action(OWNER, 23))
    refund = setup.provider.refunds[result["id"]]
    assert refund["amount"]["value"] == "7800.00"
    assert refund["receipt"]["items"] == [items[1]]
    check_receipt(refund["receipt"], Decimal("7800"))


async def test_full_refund_uses_every_line_of_one_payment(setup):
    setup.stub.output = {"decision": "refund_full", "line_indexes": []}
    claim = await submit(setup)
    result = await setup.claims.approve(claim, 1, action(OWNER, 21))
    refund = setup.provider.refunds[result["id"]]
    assert refund["receipt"] == setup.payment.receipt
    assert refund["amount"] == amount_json(setup.payment.amount)


@pytest.mark.parametrize("decision", ["redo_without_refund", "reject"])
async def test_non_money_decision_needs_owner_and_sends_resolution(setup, decision):
    setup.stub.output = {"decision": decision, "payment_ref": None, "line_indexes": []}
    claim = await submit(setup)
    assert await setup.claims.approve(claim, 1, action(OWNER, 21)) is None
    assert await setup.claims.approve(claim, 1, action(OWNER, 22)) is None
    async with setup.sessions() as session:
        notices = list(await session.scalars(select(Notification).where(Notification.kind == "claim_resolution")))
        assert len(notices) == 1 and notices[0].recipient == CLIENT
        assert await session.scalar(select(Approval).where(Approval.type == "owner_refund")) is None
    assert setup.provider.calls["create_refund"] == 0


async def test_owner_rejects_proposal(setup):
    claim = await submit(setup)
    await setup.claims.reject(claim, 1, action(OWNER, 21))
    with pytest.raises(FlowError, match="подтверждения"):
        await setup.claims.approve(claim, 1, action(OWNER, 22))
    async with setup.sessions() as session:
        notice = await session.scalar(select(Notification).where(Notification.kind == "claim_resolution"))
        assert notice.recipient == CLIENT and "отклонил" in notice.data["message"]
    assert setup.provider.calls["create_refund"] == 0


async def test_prior_refunds_full_denied_and_valid_partial_equals_remaining(setup):
    payment = setup.payment
    setup.provider.refunds.update(previous={
        "id": "previous", "payment_id": payment.payment_id, "status": "succeeded",
        "amount": amount_json(Decimal("7800")),
    }, canceled={
        "id": "canceled", "payment_id": payment.payment_id, "status": "canceled",
        "amount": amount_json(payment.amount),
    }, unrelated={
        "id": "unrelated", "payment_id": "another-payment", "status": "succeeded",
        "amount": amount_json(payment.amount),
    })
    setup.stub.output = {"decision": "refund_full", "line_indexes": []}
    claim = await submit(setup)
    notice = await proposal(setup)
    assert notice.data["state"] == "review" and "остаток" in notice.data["owner_text"]
    with pytest.raises(GuardViolation, match="сверить позиции"):
        await setup.claims.change(claim, 1, action(OWNER, 20), [0])
    async with setup.sessions() as session:
        review = await session.scalar(select(Notification).where(Notification.kind == "external_refund_review"))
        assert review.recipient == OWNER and review.data == {"payment_op_id": payment.id, "refund_id": "previous"}
    with pytest.raises(GuardViolation, match="владельца"):
        await setup.guard.reconcile_external_refund(setup.orders.business_id, payment.id, "previous", [1], action(CLIENT, 20))
    await setup.guard.reconcile_external_refund(setup.orders.business_id, payment.id, "previous", [1], action(OWNER, 20))
    await setup.claims.change(claim, 1, action(OWNER, 21), [0])
    result = await setup.claims.approve(claim, 2, action(OWNER, 22))
    assert result["amount"]["value"] == "5175.00"


async def test_local_pending_reservation_counts_even_before_provider_lists_it(setup):
    setup.provider.defer_refunds = True
    first = await submit(setup)
    result = await setup.claims.approve(first, 1, action(OWNER, 21))
    del setup.provider.refunds[result["id"]]
    setup.stub.output = {"decision": "refund_full", "line_indexes": []}
    second = await submit(setup, seq=22)
    async with setup.sessions() as session:
        claim = await session.get(Approval, second)
        assert claim.details["state"] == "review"
        assert "остаток" in claim.details["owner_text"]
    assert setup.provider.calls["create_refund"] == 1


async def test_ambiguous_provider_failure_does_not_repeat_refund(setup):
    claim = await submit(setup)
    setup.provider.fail_next.add("create_refund")
    for click in (21, 22):
        with pytest.raises(GuardViolation) as err:
            await setup.claims.approve(claim, 1, action(OWNER, click))
        assert err.value.reason == "unknown"
    assert setup.provider.calls["create_refund"] == 1


@pytest.mark.parametrize("failure", ["balance", "pending", "local_pending"])
async def test_guard_rechecks_after_proposal(setup, failure):
    claim = await submit(setup)
    payment_id = setup.payment.payment_id
    if failure == "balance":
        setup.provider.refunds["new"] = {
            "id": "new", "payment_id": payment_id, "status": "pending", "amount": amount_json(Decimal("8000")),
        }
    elif failure == "local_pending":
        async with setup.sessions.begin() as session:
            payment = await session.get(PaymentOp, setup.payment.id)
            payment.status = "pending"
    else:
        setup.provider.payments[payment_id]["status"] = "pending"
    with pytest.raises(GuardViolation) as err:
        await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert err.value.reason == ("refund_balance" if failure == "balance" else "refund_payment")
    assert setup.provider.calls["create_refund"] == 0


@pytest.mark.parametrize("indexes", [[], [0, 0], [99], [-1], [True]])
async def test_invalid_refund_lines(setup, indexes):
    with pytest.raises(GuardViolation, match="чек"):
        refund_lines(setup.payment, indexes)


@pytest.mark.parametrize("outcome", ["succeeded", "canceled"])
async def test_pending_refund_notifies_after_polling(setup, outcome):
    setup.provider.defer_refunds = True
    claim = await submit(setup)
    result = await setup.claims.approve(claim, 1, action(OWNER, 21))
    assert result["status"] == "pending"
    await setup.poller.tick()
    async with setup.sessions() as session:
        assert await session.scalar(select(Notification).where(Notification.kind == "refund_status")) is None
    setup.provider.settle_refund(result["id"], outcome)
    await setup.poller.tick()
    await setup.poller.tick()
    sent = []

    async def send(recipient, text, **kwargs):
        sent.append((recipient, text))

    await Delivery(setup.sessions, setup.orders.business_id, SimpleNamespace(send_message=send), fake=True).tick()
    async with setup.sessions() as session:
        operation = await session.scalar(select(RefundOp))
        assert operation.status == outcome
        assert operation.receipt_status == ("succeeded" if outcome == "succeeded" else "not_applicable")
        notices = list(await session.scalars(select(Notification).where(Notification.kind == "refund_status")))
        assert sorted(row.recipient for row in notices) == [CLIENT, OWNER]
        assert all(row.data["status"] == outcome and row.delivered_at for row in notices)
    expected = "выполнен" if outcome == "succeeded" else "отменён"
    assert sorted(recipient for recipient, text in sent if expected in text and "Возврат" in text) == [CLIENT, OWNER]
    assert setup.provider.calls["get_refund"] == 2
    assert any(args.get("refund_id") == result["id"] for tool, args in setup.provider.requests
               if tool == "get_receipts")


async def test_order_disambiguation_uses_client_owned_rows_and_buttons(setup):
    order = await setup.orders.create(MASTER, "Клиент", "client@example.invalid", "Hyundai")
    await setup.orders.bind(order.order_token, CLIENT)
    other = await setup.orders.create(MASTER, "Другой", "other@example.invalid", "VW")
    await setup.orders.bind(other.order_token, 999)
    assert {row[0] for row in await setup.claims.choices(CLIENT, "Снова стучит")} == {order.id, setup.order.id}
    assert (await setup.claims.choices(CLIENT, f"Проблема по заказу №{order.id}")) == [(order.id, "Hyundai")]
    with pytest.raises(FlowError, match="ваших заказов"):
        await setup.claims.choices(CLIENT, f"Проблема по заказу #{other.id}")
    choices = await setup.claims.choices(CLIENT, "Снова стучит")
    original_message_id = 20
    markup = _order_buttons(choices, original_message_id, 0)
    selected = next(ClaimAction.unpack(row[0].callback_data) for row in markup.inline_keyboard
                    if ClaimAction.unpack(row[0].callback_data).value == setup.order.id)

    async def data():
        return {"claim_intake": {"text": "Снова стучит", "message_id": original_message_id}}

    sent = []

    async def answer(text=None):
        if text:
            sent.append(text)

    callback = SimpleNamespace(from_user=SimpleNamespace(id=CLIENT), answer=answer,
                               message=SimpleNamespace(answer=answer))
    await select_order(callback, selected, SimpleNamespace(get_data=data), SimpleNamespace(claims=setup.claims))
    assert f"заказу №{setup.order.id}" in sent[-1]

    async def lost_state():
        return {}

    acknowledgement = sent[-1]
    await select_order(callback, selected, SimpleNamespace(get_data=lost_state), SimpleNamespace(claims=setup.claims))
    assert sent == [acknowledgement, acknowledgement]
    async with setup.sessions() as session:
        cards = (await session.scalars(select(Notification).where(Notification.kind == "claim_proposal"))).all()
        assert len(cards) == 1

    with pytest.raises(FlowError, match="уже оформлена"):
        await setup.claims.submit(order.id, action(CLIENT, original_message_id, "Снова стучит"))


async def test_dispatcher_routes_free_text_and_owner_button(setup):
    class TelegramSink(BaseSession):
        def __init__(self):
            super().__init__()
            self.methods = []

        async def make_request(self, bot, method, timeout=None):
            self.methods.append(method)
            return True

        async def close(self):
            pass

        async def stream_content(self, *args, **kwargs):
            yield b""

    def message(user, message_id, text):
        return {
            "message_id": message_id, "date": 1796490000, "chat": {"id": user, "type": "private"},
            "from": {"id": user, "first_name": "Пользователь", "is_bot": False}, "text": text,
        }

    runtime = SimpleNamespace(orders=setup.orders, claims=setup.claims)
    dispatcher = Dispatcher(runtime=runtime)
    other_dialog_replies = []

    async def is_other_dialog_reply(message, state, runtime):
        return message.reply_to_message is not None and message.reply_to_message.message_id == 18

    async def handle_other_dialog(message):
        other_dialog_replies.append(message.text)

    register_claims(dispatcher, other_dialog_active=is_other_dialog_reply)
    other_router = Router()
    other_router.message.register(handle_other_dialog)
    dispatcher.include_router(other_router)
    sink = TelegramSink()
    async with Bot("123456:local-test", session=sink) as bot:
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": 0, "message": {**message(CLIENT, 19, "Да, согласен"),
                                        "reply_to_message": message(OWNER, 18, "Согласовать допработы?")},
        }))
        assert other_dialog_replies == ["Да, согласен"] and await proposal(setup) is None
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": 1, "message": message(CLIENT, 20, "Стучит после ремонта"),
        }))
        notice = await proposal(setup)
        assert any(isinstance(method, SendMessage) and method.chat_id == CLIENT and "Претензия" in method.text
                   for method in sink.methods)
        text, markup = render(notice, fake=True)
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": 2, "callback_query": {
                "id": "owner-click", "chat_instance": "test", "message": message(OWNER, 30, text),
                "from": {"id": OWNER, "first_name": "Владелец", "is_bot": False},
                "data": markup.inline_keyboard[0][0].callback_data,
            },
        }))
        assert setup.provider.calls["create_refund"] == 1


async def test_claim_provider_gets_redacted_complaint_and_db_keeps_original(setup, monkeypatch):
    from pydantic import SecretStr

    from master_kassa.llm.client import ChatCompletions
    from master_kassa.llm.investigation import Investigation

    chat = ChatCompletions(SecretStr("stub-key"), None, "test")
    complaint = (
        "После ремонта снова стучит. ФИО: Петров Пётр Петрович, "
        "email client@example.invalid, +7 (999) 123-45-67, карта 4111 1111 1111 1111. "
        "Номер авто А123ВС777, Telegram @private_handle, адрес: ул. Примерная, д. 17"
    )

    async def complete(**request):
        message = next(item["content"] for item in request["messages"] if item["role"] == "user")
        assert "снова стучит" in message
        for secret in ("Петров", "client@example.invalid", "999", "4111", "А123ВС777", "private_handle", "Примерная"):
            assert secret not in message
        return SimpleNamespace(choices=[])

    monkeypatch.setattr(chat._client.chat.completions, "create", complete)
    setup.claims.investigator = Investigation(chat)
    try:
        claim_id = await setup.claims.submit(setup.order.id, action(CLIENT, 1010, complaint))
    finally:
        await chat.close()
    async with setup.sessions() as session:
        assert (await session.get(Approval, claim_id)).raw_text == complaint


@pytest.mark.parametrize("legacy", [False, True])
async def test_revoked_employee_cannot_receive_queued_data_or_list_orders(setup, legacy):
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    from master_kassa.bot.master import active_orders
    from master_kassa.db.models import Business, now

    await setup.claims.submit(setup.order.id, action(CLIENT, 1011, "Снова стучит после ремонта"))
    open_order = await setup.orders.create(MASTER, "Второй клиент", "other@example.invalid", "Kia Rio")
    assert open_order.id in {order.id for order in await setup.orders.master_orders(MASTER)}
    rejected = TelegramRetryAfter(method=SendMessage(chat_id=CLIENT, text="Test"), message="Retry later", retry_after=1)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=rejected))
    delivery = Delivery(setup.sessions, setup.orders.business_id, bot, fake=True)
    await delivery.tick()
    assert {OWNER, MASTER, CLIENT} <= {call.args[0] for call in bot.send_message.await_args_list}
    async with setup.sessions.begin() as session:
        business = await session.get(Business, setup.orders.business_id)
        business.owner_tg_ids = [404, MASTER]
        business.master_tg_ids = [405, OWNER]
        for notice in await session.scalars(select(Notification)):
            assert notice.delivery_uncertain_at is None
            if legacy:
                notice.recipient_role = None
            notice.next_attempt_at = now()
    bot.send_message.reset_mock(side_effect=True)
    bot.send_message.return_value = SimpleNamespace(message_id=1)
    await delivery.tick()
    recipients = {call.args[0] for call in bot.send_message.await_args_list}
    assert recipients.isdisjoint({OWNER, MASTER})
    assert recipients == {CLIENT}
    assert not await setup.orders.master_orders(MASTER)
    message = SimpleNamespace(from_user=SimpleNamespace(id=MASTER), answer=AsyncMock())
    await active_orders(message, SimpleNamespace(orders=setup.orders))
    assert str(open_order.id) not in message.answer.await_args.args[0]


async def test_claim_rate_limit_stops_model_calls_for_one_client(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from master_kassa.llm.investigation import InvestigationUnavailable
    from master_kassa.services.request_limits import ExpensiveRequests, RequestLimitError

    setup.orders.expensive = ExpensiveRequests(per_user=2)
    run = AsyncMock(side_effect=InvestigationUnavailable)
    monkeypatch.setattr(setup.claims.investigator, "run", run)
    for event in range(2000, 2002):
        await setup.claims.submit(setup.order.id, action(CLIENT, event, "Снова стучит"))
    with pytest.raises(RequestLimitError, match="часто"):
        await setup.claims.submit(setup.order.id, action(CLIENT, 2002, "Снова стучит"))
    assert run.await_count == 2
    await setup.claims.submit(setup.order.id, action(CLIENT, 2000, "Снова стучит"))
    other = await setup.orders.create(MASTER, "Другой клиент", "other@example.invalid", "Kia Rio")
    await setup.orders.bind(other.order_token, 203)
    await setup.claims.submit(other.id, action(203, 2002, "Снова стучит"))
    assert run.await_count == 3
