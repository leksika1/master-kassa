import json
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url

from master_kassa.bot.client import change_limit
from master_kassa.bot.keyboards import Action, limit_keyboard
from master_kassa.bot.notifications import render
from master_kassa.config import Settings
from master_kassa.db.models import AuditLog, ClientLimit, Notification, PaymentOp, WorkOrder
from master_kassa.domain.states import Purpose
from master_kassa.mcp.arguments import ToolArguments
from master_kassa.mcp.real import YooKassaMCP
from master_kassa.mcp.types import MCPError
from master_kassa.rules.errors import GuardViolation
from master_kassa.services.billing import LimitOutdated
from master_kassa.services.orders import FlowError

ROOT = Path(__file__).resolve().parents[2]
MASTER, CLIENT, OWNER = 101, 202, 303


def test_compose_requires_password_and_keeps_host_port_in_dev_override():
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    dev = yaml.safe_load((ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    postgres = base["services"]["postgres"]
    assert "ports" not in postgres
    assert dev["services"]["postgres"]["ports"] == ["127.0.0.1:5432:5432"]
    assert postgres["environment"]["POSTGRES_PASSWORD"].startswith("${POSTGRES_PASSWORD:?")
    assert postgres["environment"]["POSTGRES_HOST_AUTH_METHOD"] == "scram-sha-256"
    acl = (ROOT / "docker/postgres/pg_hba.conf").read_text(encoding="utf-8")
    assert all(rule.split()[-1] == "scram-sha-256" for rule in acl.splitlines())


def test_database_password_is_escaped_and_explicit_url_is_preserved(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    settings = Settings(_env_file=None, postgres_password="dev@:/%", database_host="postgres")
    url = make_url(settings.database_connection_url)
    assert url.host == "postgres" and url.password == "dev@:/%"
    explicit = Settings(_env_file=None, database_url="sqlite+aiosqlite://", postgres_password="unused")
    assert explicit.database_connection_url == "sqlite+aiosqlite://"


async def new_order(core, action, base=0):
    order = await core.orders.create(MASTER, "Клиент", "user@example.invalid", "Kia Rio")
    await core.orders.bind(order.order_token, CLIENT)
    await core.billing.accept_checkout(order.id, action(CLIENT, base + 1))
    return order


async def prepare_final(core, action, *, save_card=False, base=0):
    order = await new_order(core, action, base)
    diag = await core.billing.diagnostics_ready(order.id, action(MASTER, base + 2))
    core.fake.pay(diag["id"], save_card=save_card)
    await core.poller.tick()
    revision, _, _ = await core.orders.propose_transcript(order.id, MASTER, "масло x 4,5")
    await core.orders.confirm(order.id, revision, action(MASTER, base + 3))
    await core.orders.begin_work(order.id, MASTER)
    return order, diag["id"]


async def status(core, order_id):
    async with core.sessions() as session:
        return (await session.get(WorkOrder, order_id)).status


async def operation(core, order_id, purpose=Purpose.DIAGNOSTICS):
    async with core.sessions() as session:
        return await session.scalar(select(PaymentOp).where(
            PaymentOp.work_order_id == order_id, PaymentOp.purpose == purpose,
        ).order_by(PaymentOp.id.desc()).limit(1))


async def notice(core, order_id, kind):
    async with core.sessions() as session:
        return await session.scalar(select(Notification).where(
            Notification.work_order_id == order_id, Notification.kind == kind,
        ).order_by(Notification.id.desc()).limit(1))


@pytest.mark.parametrize("known_id", [False, True])
async def test_unknown_payment_recovers_without_a_second_charge(core_db, core_action, monkeypatch, known_id):
    core = core_db
    order = await new_order(core, core_action)
    request = core.fake.request

    async def lost_response(tool, args):
        if tool == "create_payment":
            result = await request(tool, args)
            core.fake.pay(result["id"])
            if known_id:
                return {**result, "status": "invalid"}
            raise MCPError("lost response")
        return await request(tool, args)

    monkeypatch.setattr(core.fake, "request", lost_response)
    with pytest.raises(GuardViolation, match="не подтвердила"):
        await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    assert (await operation(core, order.id)).status == "unknown"
    assert await core.billing.diagnostics_ready(order.id, core_action(MASTER, 3)) is None
    await core.poller.tick()
    await core.poller.tick()
    assert await status(core, order.id) == "diagnostics_paid"
    transaction = await operation(core, order.id)
    assert transaction.result["id"] == transaction.payment_id
    assert (await notice(core, order.id, "paid_client")).data["fiscal"] == "1"
    assert core.fake.calls["create_payment"] == 1
    assert (core.fake.calls["get_payments_list"] == 0) is known_id


@pytest.mark.parametrize("invoice", [False, True])
async def test_final_review_foreign_candidate_does_not_settle_order(core_db, core_action, monkeypatch, invoice):
    core = core_db
    order = (await prepare_final(core, core_action))[0] if invoice else await new_order(core, core_action)
    request = core.fake.request
    target = "create_invoice" if invoice else "create_payment"

    async def foreign_response(tool, args):
        if tool == target:
            foreign = await request(tool, {**args, "description": "Foreign", "metadata": {}})
            core.fake.pay(foreign["id"])
            return {**foreign, "status": "malformed"}
        return await request(tool, args)

    monkeypatch.setattr(core.fake, "request", foreign_response)
    with pytest.raises(GuardViolation, match="не подтвердила"):
        if invoice:
            await core.billing.finish_work(order.id, core_action(MASTER, 4))
        else:
            await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    await core.poller.tick()
    transaction = await operation(core, order.id, Purpose.FINAL if invoice else Purpose.DIAGNOSTICS)
    assert transaction.status == "unknown"
    assert transaction.payment_id is None and transaction.invoice_id is None
    assert transaction.candidate_provider_id in (core.fake.invoices if invoice else core.fake.payments)
    assert (await notice(core, order.id, "owner_reconciliation")) is not None
    assert await status(core, order.id) == ("done" if invoice else "accepted")


async def test_final_review_failed_session_allows_a_payment_retry(core_db, core_action, monkeypatch):
    core = core_db
    order = await new_order(core, core_action)
    transport = YooKassaMCP(SecretStr("offline"))

    @asynccontextmanager
    async def unavailable():
        raise OSError("Connection refused before tool call")
        yield

    monkeypatch.setattr(transport, "_session", unavailable)
    monkeypatch.setattr(core.guard, "_transport", transport)
    with pytest.raises(GuardViolation):
        await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    assert (await operation(core, order.id)).status == "not_sent"
    monkeypatch.setattr(core.guard, "_transport", core.fake)
    assert (await core.billing.diagnostics_ready(order.id, core_action(MASTER, 3)))["status"] == "pending"
    assert core.fake.calls["create_payment"] == 1


async def test_ambiguous_correlation_preserves_reservation(core_db, core_action, monkeypatch):
    core = core_db
    order = await new_order(core, core_action)
    request = core.fake.request

    async def ambiguous_response(tool, args):
        if tool == "create_payment":
            created = await request(tool, args)
            core.fake.pay(created["id"])
            other = await request(tool, args)
            core.fake.cancel(other["id"])
            raise MCPError("lost response")
        if tool == "get_payments_list":
            args = {**args, "limit": 1}
        return await request(tool, args)

    monkeypatch.setattr(core.fake, "request", ambiguous_response)
    with pytest.raises(GuardViolation):
        await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    await core.poller.tick()
    original = await operation(core, order.id)
    assert original.payment_id is None and original.status == "unknown"
    assert core.fake.calls["get_payments_list"] == 2
    canceled_id = next(row["id"] for row in core.fake.payments.values() if row["status"] == "canceled")
    with pytest.raises(FlowError, match="сопоставление"):
        await core.poller.reconcile_for_owner(original.id, OWNER, canceled_id)
    assert (await operation(core, order.id)).status == "unknown"
    assert await status(core, order.id) == "accepted"


async def test_unknown_invoice_owner_can_confirm_exact_match_and_release_canceled_reservation(
    core_db, core_action, monkeypatch,
):
    core = core_db
    order, _ = await prepare_final(core, core_action)
    request = core.fake.request

    async def lose_invoice(tool, args):
        result = await request(tool, args)
        if tool == "create_invoice":
            raise MCPError("lost response")
        return result

    monkeypatch.setattr(core.fake, "request", lose_invoice)
    with pytest.raises(GuardViolation):
        await core.billing.finish_work(order.id, core_action(MASTER, 4))
    original = await operation(core, order.id, Purpose.FINAL)
    provider_id = next(iter(core.fake.invoices))
    await core.poller.tick()
    owner_message = await notice(core, order.id, "owner_reconciliation")
    assert owner_message.recipient == OWNER
    assert f"/reconcile {original.id} ID" in render(owner_message, True)[0]
    with pytest.raises(FlowError, match="владельцу"):
        await core.poller.reconcile_for_owner(original.id, MASTER, provider_id)
    wrong = await request("create_invoice", {
        "amount": core.fake.invoices[provider_id]["amount"], "description": "Другой заказ",
    })
    core.fake.cancel(wrong["id"])
    with pytest.raises(FlowError, match="сопоставление"):
        await core.poller.reconcile_for_owner(original.id, OWNER, wrong["id"])
    assert (await operation(core, order.id, Purpose.FINAL)).status == "unknown"
    with pytest.raises(GuardViolation, match="действующая"):
        await core.billing.choose_checkout(order.id, core_action(CLIENT, 5), Purpose.FINAL, "invoice")
    assert await core.poller.reconcile_for_owner(original.id, OWNER, provider_id) == "pending"
    with pytest.raises(GuardViolation, match="действующая"):
        await core.billing.choose_checkout(order.id, core_action(CLIENT, 6), Purpose.FINAL, "invoice")
    core.fake.cancel(provider_id)
    await core.poller.tick()
    assert (await operation(core, order.id, Purpose.FINAL)).status == "canceled"
    monkeypatch.setattr(core.fake, "request", request)
    retry = await core.billing.choose_checkout(order.id, core_action(CLIENT, 7),
                                               Purpose.FINAL, "invoice", retry_of=original.id)
    assert retry["id"] != provider_id
    async with core.sessions() as session:
        audit = await session.scalar(select(AuditLog).where(AuditLog.tool == "reconcile_payment"))
        assert audit.reason.startswith("owner_verified:participant:")
        assert audit.reason != f"owner_verified:participant:{OWNER}"


async def test_stale_limit_button_and_unlimited_confirmation_cannot_restore_consent(core_db, core_action):
    core = core_db
    order = await new_order(core, core_action)
    await core.billing.set_limit(order.id, core_action(CLIENT, 2), Decimal(5000), expected_version=0)
    version = await core.billing.limit_version(order.id, CLIENT)
    old_keyboard = limit_keyboard(order.id, version)
    labels = [item.text for row in old_keyboard.inline_keyboard for item in row]
    assert labels == ["1 000 ₽", "3 000 ₽", "5 000 ₽", "Своя сумма", "Спрашивать каждый раз"]
    old_amount = Action.unpack(old_keyboard.inline_keyboard[0][-1].callback_data)
    withdrawal = core_action(CLIENT, 3)
    await core.billing.set_limit(order.id, withdrawal, Decimal(0), expected_version=version)
    await core.billing.set_limit(order.id, withdrawal, Decimal(0), expected_version=version)
    with pytest.raises(LimitOutdated):
        await core.billing.set_limit(order.id, core_action(CLIENT, 4), Decimal(2500), expected_version=version)

    replies, refreshes = [], []
    async def refresh_card(order_id, actor, *, force=False):
        refreshes.append((order_id, actor, force))
    async def clear():
        return None
    state = SimpleNamespace(clear=clear)
    runtime = SimpleNamespace(billing=core.billing, delivery=SimpleNamespace(refresh_card=refresh_card))
    current_version = await core.billing.limit_version(order.id, CLIENT)
    for index, (verb, arg) in enumerate([
        (old_amount.verb, old_amount.arg), ("lim", "5000"),
        ("lim", f"{current_version}.unlimited"), ("limitok", f"{current_version}.unlimited"),
        ("lim", f"{version}.unlimited"), ("limitok", f"{version}.unlimited"),
    ], start=5):
        callback = SimpleNamespace(
            id=f"old:{index}", from_user=SimpleNamespace(id=CLIENT),
            message=SimpleNamespace(message_id=index),
        )
        replies.append(await change_limit(callback, state, runtime, verb, order.id, arg))
    assert all("устарел" in reply or "изменились" in reply for reply in replies[:2])
    assert all("больше недоступен" in reply for reply in replies[2:])
    assert refreshes == [(order.id, CLIENT, True)] * len(replies)
    async with core.sessions() as session:
        updated = await session.get(ClientLimit, order.id)
        assert updated.amount == 0 and updated.unlimited is False
        assert updated.consent_id != version


async def test_refund_receipt_cannot_complete_sale_receipt(core_db, core_action):
    core = core_db
    order = await new_order(core, core_action)
    checkout = await core.billing.diagnostics_ready(order.id, core_action(MASTER, 2))
    core.fake.pay(checkout["id"])
    sale = next(iter(core.fake.receipts.values()))
    sale["status"] = "pending"
    core.fake.receipts["refund-receipt"] = {
        **sale, "id": "refund-receipt", "type": "refund", "refund_id": "refund",
        "status": "succeeded", "fiscal_document_number": "99",
    }
    await core.poller.tick()
    assert (await operation(core, order.id)).receipt_status == "pending"
    assert await notice(core, order.id, "paid_client") is None
    sale["status"] = "succeeded"
    await core.poller.tick()
    assert (await notice(core, order.id, "paid_client")).data["fiscal"] == "1"


async def test_invalid_invoice_and_receipt_list_do_not_stop_following_orders(
    core_db, core_action, monkeypatch,
):
    core = core_db
    broken, _ = await prepare_final(core, core_action)
    invoice = await core.billing.finish_work(broken.id, core_action(MASTER, 5))
    core.fake.invoices[invoice["id"]]["payment_details"] = "invalid"
    first = await new_order(core, core_action, 10)
    second = await new_order(core, core_action, 20)
    first_payment = await core.billing.diagnostics_ready(first.id, core_action(MASTER, 11))
    second_payment = await core.billing.diagnostics_ready(second.id, core_action(MASTER, 21))
    core.fake.pay(first_payment["id"])
    core.fake.pay(second_payment["id"])
    request = core.fake.request

    async def broken_receipt(tool, args):
        if tool == "get_receipts" and args.get("payment_id") == first_payment["id"]:
            return {"items": ["invalid"]}
        return await request(tool, args)

    monkeypatch.setattr(core.fake, "request", broken_receipt)
    await core.poller.tick()
    assert (await operation(core, broken.id, Purpose.FINAL)).status == "pending"
    assert (await operation(core, first.id)).receipt_status is None
    assert await status(core, first.id) == await status(core, second.id) == "diagnostics_paid"
    assert (await operation(core, second.id)).receipt_status == "succeeded"


@pytest.mark.parametrize("outcome", ["card", "invoice"])
async def test_requests_match_strict_documented_input_schema(core_db, core_action, monkeypatch, outcome):
    configured_path = os.environ.get("MCP_TOOLS_SCHEMA")
    path = Path(configured_path) if configured_path else ROOT / "docs/mcp_write_contract.json"
    schemas = json.loads(path.read_text(encoding="utf-8"))
    validators = {
        tool["name"]: Draft202012Validator(
            {**tool["inputSchema"], "$defs": {**schemas.get("$defs", {}), **tool["inputSchema"].get("$defs", {})}},
            format_checker=Draft202012Validator.FORMAT_CHECKER,
        )
        for tool in schemas["tools"]
        if tool["name"] in {"create_payment", "create_invoice", "create_refund"}
    }
    assert {"create_payment", "create_invoice"} <= validators.keys()
    core = core_db
    core.guard.tool_arguments = ToolArguments(path)
    request = core.fake.request
    writes = []

    async def strict(tool, args):
        if tool in validators:
            validators[tool].validate(args)
            writes.append(tool)
        return await request(tool, args)

    monkeypatch.setattr(core.fake, "request", strict)
    order, _ = await prepare_final(core, core_action, save_card=outcome == "card")
    await core.billing.finish_work(order.id, core_action(MASTER, 5))
    if outcome == "card":
        offer = await notice(core, order.id, "final_offer")
        await core.billing.choose_checkout(order.id, core_action(CLIENT, 6), Purpose.FINAL, "card",
                                           card=offer.data["card"])
    assert writes == ["create_payment", "create_payment" if outcome == "card" else "create_invoice"]


def test_mcp_tools_list_snapshot_enables_flags_per_tool(core_tmp_path):
    path = core_tmp_path / "tools.json"
    path.write_text(json.dumps({"tools": [
        {"name": "create_payment", "inputSchema": {"properties": {"metadata": {}, "capture": {}}}},
        {"name": "create_invoice", "inputSchema": {"properties": {"locale": {}}}},
    ]}), encoding="utf-8")
    argument_map = ToolArguments(path)
    request = {"amount": {}, "metadata": {}, "capture": True, "confirmation": {}}
    assert argument_map.build("create_payment", request) == {"amount": {}, "metadata": {}, "capture": True}
    request = {"cart": [], "metadata": {}, "locale": "ru_RU", "delivery_method": "self"}
    assert argument_map.build("create_invoice", request) == {"cart": [], "locale": "ru_RU"}


async def test_saved_id_without_mask_offers_payment_and_keeps_explicit_confirmation(
    core_db, core_action, monkeypatch,
):
    core = core_db
    request = core.fake.request

    async def id_only(tool, args):
        record = await request(tool, args)
        if tool == "get_payment":
            record.pop("payment_method", None)
        return record

    monkeypatch.setattr(core.fake, "request", id_only)
    order, _ = await prepare_final(core, core_action, save_card=True)
    assert await core.billing.finish_work(order.id, core_action(MASTER, 5)) is None
    offer = await notice(core, order.id, "final_offer")
    assert offer.data["last4"] is None
    text, markup = render(offer, True)
    assert "Списать сохранённым способом оплаты?" in text
    assert {Action.unpack(row[0].callback_data).verb for row in markup.inline_keyboard} == {"card", "invoice"}
    assert core.fake.calls["create_payment"] == 1
    core.fake.cancel_next.add("create_payment")
    await core.billing.choose_checkout(order.id, core_action(CLIENT, 6), Purpose.FINAL, "card",
                                       card=offer.data["card"])
    await core.poller.tick()
    failure = await notice(core, order.id, "payment_failed_client")
    retry_markup = render(failure, True)[1]
    assert Action.unpack(retry_markup.inline_keyboard[0][0].callback_data).verb == "retrycard"
    await core.billing.choose_checkout(order.id, core_action(CLIENT, 7), Purpose.FINAL, "card",
                                       card=offer.data["card"], retry_of=failure.data["operation_id"])
    await core.poller.tick()
    assert await status(core, order.id) == "paid"
