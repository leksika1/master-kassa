import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from master_kassa.bot.notifications import Delivery
from master_kassa.db.models import Approval, ClientLimit, Notification, PaymentOp, WorkOrder, now
from master_kassa.domain.estimate import total_amount
from master_kassa.domain.states import Purpose
from master_kassa.llm.parser import EstimateParser
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.orders import FlowError

MASTER, CLIENT = 101, 202


@pytest.mark.parametrize("with_llm", [True, False], ids=["structured", "offline"])
async def test_slide_one_voice_estimate_v1(core_db, core_action, with_llm):
    transcript = "колодосы передние, масло четыре литра, работа два часа"

    class Chat:
        async def complete(self, system, request, schema, **options):
            assert json.loads(request)["transcript"] == transcript
            return json.dumps({"items": [
                {"code": "PAD_FRONT", "source_phrase": "колодосы передние", "confidence": 0.99},
                {"code": "OIL_5W30", "source_phrase": "масло четыре литра", "confidence": 0.99},
                {"code": "LABOR_HOUR", "source_phrase": "работа два часа", "confidence": 0.99},
            ], "unmatched": []})

    core = core_db
    order = await core.orders.create(MASTER, "Клиент", "+79991234567", "Kia Rio")
    await core.orders.bind(order.order_token, CLIENT)
    await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
    payment = await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    core.fake.pay(payment["id"])
    await core.poller.tick()
    core.orders.parser = EstimateParser(Chat() if with_llm else None)

    revision, lines, unmatched = await core.orders.propose_transcript(order.id, MASTER, transcript, now())

    assert revision == 1
    assert not unmatched
    assert [(line.code, line.name, line.quantity, line.unit, line.unit_price, line.total) for line in lines] == [
        ("PAD_FRONT", "Комплект тормозных колодок передней оси", 1, "комплект", 3400, 3400),
        ("OIL_5W30", "Масло моторное 5W-30", 4, "л", 800, 3200),
        ("LABOR_HOUR", "Слесарные работы, нормо-час", 2, "н/ч", 2000, 4000),
    ]
    assert total_amount(lines) == Decimal("10600.00")


@pytest.mark.parametrize(("quantity", "confidence", "transcript"), [
    (45, 0.2, "масло 4,5 л"),
    (6, 0.99, "масло 4,5 л"),
    (4.5, 0.99, "масло 4,5 кг"),
    (4.5, 0.2, "масло 4,5 л"),
])
async def test_estimate_requires_manual_quantity_after_unreliable_transcript(
    core_db, core_action, quantity, confidence, transcript,
):
    class Chat:
        async def complete(self, system, request, schema, **options):
            return json.dumps({"items": [{
                "code": "OIL_5W30", "quantity": quantity, "source_phrase": transcript, "confidence": confidence,
            }], "unmatched": []})

    core = core_db
    order = await core.orders.create(MASTER, "Клиент", "+79991234567", "Kia Rio")
    await core.orders.bind(order.order_token, CLIENT)
    await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
    payment = await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    core.fake.pay(payment["id"], save_card=False)
    await core.poller.tick()
    core.orders.parser = EstimateParser(Chat())

    revision, lines, unmatched = await core.orders.propose_transcript(order.id, MASTER, transcript)
    assert not lines and unmatched == [transcript]
    with pytest.raises(FlowError, match="нераспознанные"):
        await core.orders.confirm(order.id, revision, core_action(MASTER, 3))
    with pytest.raises(ValueError, match="количество"):
        await core.orders.propose(order.id, MASTER, [("OIL_5W30", Decimal("45"))])
    corrected, _, _ = await core.orders.propose(order.id, MASTER, [("OIL_5W30", Decimal("4.5"))])
    await core.orders.confirm(order.id, corrected, core_action(MASTER, 4))
    await core.orders.begin_work(order.id, MASTER)
    invoice = await core.billing.finish_work(order.id, core_action(MASTER, 5))
    assert core.fake.invoices[invoice["id"]]["cart"][0]["price"]["value"] == "3600.00"


async def test_old_unconfirmed_draft_is_checked_against_current_quantity_limits(core_db, core_action):
    core = core_db
    order = await core.orders.create(MASTER, "Клиент", "+79991234567", "Kia Rio")
    await core.orders.bind(order.order_token, CLIENT)
    await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
    diagnostic = await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    core.fake.pay(diagnostic["id"], save_card=False)
    await core.poller.tick()

    oil = core.catalog.by_code["OIL_5W30"]
    limit = oil.max_quantity
    oil.max_quantity = Decimal(100)
    revision, _, _ = await core.orders.propose(order.id, MASTER, [("OIL_5W30", Decimal(45))])
    oil.max_quantity = limit
    with pytest.raises(FlowError, match="количество"):
        await core.orders.confirm(order.id, revision, core_action(MASTER, 3))


@pytest.mark.parametrize("outcome", ["invoice", "card", "canceled_card"])
async def test_core_through_services_and_polling(core_db, core_action, outcome, caplog):
    core = core_db
    order = await core.orders.create(MASTER, "Клиент", "+7 (999) 123-45-67", "Kia Rio, 2019")
    with pytest.raises(FlowError):
        await core.orders.bind(order.order_token, MASTER)
    await core.orders.bind(order.order_token, CLIENT)
    with pytest.raises(FlowError):
        await core.orders.bind(order.order_token, 999)
    if outcome == "invoice":
        await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
        assert not core.fake.payments
        diagnostic = await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    else:
        await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
        assert not core.fake.payments
        diagnostic = await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
    payment = core.fake.payments[diagnostic["id"]]
    assert payment["save_payment_method"] == "optional"
    assert payment["receipt"]["customer"] == {"phone": "79991234567"}
    await core.billing.set_limit(order.id, core_action(CLIENT, 3, "Лимит 3000 ₽"), Decimal(3000))
    with pytest.raises(FlowError):
        await core.orders.propose_transcript(order.id, MASTER, "развал")
    core.fake.pay(diagnostic["id"], save_card=outcome != "invoice")
    await core.poller.tick()
    async with core.sessions() as session:
        limit = await session.get(ClientLimit, order.id)
        consent = await session.get(Approval, limit.consent_id)
        assert consent.raw_text == "Лимит 3000 ₽" and consent.actor_tg_id == CLIENT
    revision, _, unmatched = await core.orders.propose_transcript(
        order.id, MASTER, "масло х 4,5; неизвестная работа", now(),
    )
    assert unmatched == ["неизвестная работа"]
    with pytest.raises(FlowError, match="нераспознанные"):
        await core.orders.confirm(order.id, revision, core_action(MASTER, 4))
    next_revision, lines, _ = await core.orders.propose(
        order.id, MASTER, [("OIL_5W30", Decimal("4.5")), ("ALIGNMENT", Decimal(1))],
        expected_revision=revision,
    )
    assert lines[0].total == Decimal("3600")
    with pytest.raises(FlowError):
        await core.orders.confirm(order.id, revision, core_action(MASTER, 5))
    await core.orders.confirm(order.id, next_revision, core_action(MASTER, 6))
    with pytest.raises(FlowError):
        await core.billing.finish_work(order.id, core_action(MASTER, 7))
    await core.orders.begin_work(order.id, MASTER)
    final = await core.billing.finish_work(order.id, core_action(MASTER, 8))
    if outcome != "invoice":
        assert final is None and not core.fake.invoices and len(core.fake.payments) == 1
        async with core.sessions() as session:
            offer = await session.scalar(select(Notification).where(Notification.kind == "final_offer"))
        assert offer.data["last4"] == "1234"
        with pytest.raises(FlowError, match="Карта"):
            await core.billing.choose_checkout(order.id, core_action(CLIENT, 9), Purpose.FINAL, "card", card="old")
        if outcome == "canceled_card":
            core.fake.cancel_next.add("create_payment")
        await core.billing.choose_checkout(
            order.id, core_action(CLIENT, 10), Purpose.FINAL, "card", card=offer.data["card"],
        )
        if outcome == "canceled_card":
            with pytest.raises(GuardViolation, match="действующая"):
                await core.billing.choose_checkout(order.id, core_action(CLIENT, 11), Purpose.FINAL, "invoice")
            await core.poller.tick()
            async with core.sessions() as session:
                failure = await session.scalar(select(Notification).where(
                    Notification.kind == "payment_failed_client",
                ))
            final = await core.billing.choose_checkout(
                order.id, core_action(CLIENT, 12), Purpose.FINAL, "invoice", retry_of=failure.data["operation_id"],
            )

    messages = []
    async def send(recipient, text, **kwargs):
        messages.append((recipient, text))
    delivery = Delivery(core.sessions, core.orders.business_id, SimpleNamespace(send_message=send), fake=True)

    if final is not None:
        invoice = core.fake.invoices[final["id"]]
        assert final["amount"]["value"] == "7500.00"
        assert len(invoice["cart"]) == 2 and invoice["receipt"]["items"][0]["quantity"] == 1
        assert "4,5 л" in invoice["receipt"]["items"][0]["description"]
        with caplog.at_level("INFO", logger="master_kassa.bot.notifications"):
            await delivery.tick()
        assert "voice_to_payment_link_seconds=" in caplog.text
        final_payment = core.fake.pay(final["id"])
    else:
        final_payment = next(key for key in core.fake.payments if key != diagnostic["id"])

    receipt = next(row for row in core.fake.receipts.values() if row["payment_id"] == final_payment)
    receipt["status"] = "pending"
    await core.poller.tick()
    async with core.sessions() as session:
        operation = await session.scalar(select(PaymentOp).where(PaymentOp.payment_id == final_payment))
        assert operation.status == "succeeded" and operation.receipt_status == "pending"
    receipt["status"] = "succeeded"
    await core.poller.tick()
    await core.poller.tick()
    await delivery.tick()
    assert any(recipient == CLIENT and "Масло моторное" in msg and "Фискальный документ" in msg
               for recipient, msg in messages)
    assert sum(recipient == MASTER and "Оплачено" in msg for recipient, msg in messages) == 2
    await core.orders.close(order.id, MASTER)
    async with core.sessions() as session:
        current = await session.get(WorkOrder, order.id)
        assert current.status == "closed"
        assert all(row.valid_until for row in await session.scalars(select(Approval)))


async def test_unpaid_reminder_then_escalation(core_db, core_action):
    core = core_db
    order = await core.orders.create(MASTER, "Клиент", "user@example.invalid", "Kia Rio")
    await core.orders.bind(order.order_token, CLIENT)
    await core.billing.accept_checkout(order.id, core_action(CLIENT, 1))
    await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    async with core.sessions.begin() as session:
        op = await session.scalar(select(PaymentOp))
        op.created_at = now() - timedelta(hours=25)
    await core.poller.tick()
    await core.poller.tick()
    async with core.sessions.begin() as session:
        op = await session.scalar(select(PaymentOp))
        op.created_at = now() - timedelta(days=4)
    await core.poller.tick()
    await core.poller.tick()
    async with core.sessions() as session:
        kinds = [row.kind for row in await session.scalars(select(Notification))]
        assert kinds.count("reminder") == kinds.count("overdue") == 1
