import asyncio
import json
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from master_kassa.db.models import AuditLog
from master_kassa.llm import owner_agent
from master_kassa.llm.owner_agent import Call, NO_DATA, READ_ONLY, OwnerAgent, OwnerChatCompletions, Turn
from master_kassa.services.analytics import Period
from master_kassa.services.orders import FlowError
from master_kassa.services.owner_qa import OwnerQA

WEEK = {"start": "2026-11-29", "end": "2026-12-06"}
NOVEMBER = {"start": "2026-11-01", "end": "2026-12-01"}
DECEMBER = {"start": "2026-12-01", "end": "2027-01-01"}


def use(tool, arguments):
    return Turn(calls=(Call("call-1", tool, json.dumps(arguments)),))


@pytest.mark.parametrize(("question", "tool", "arguments", "metric", "key", "value", "expected"), [
    ("какие допработы клиенты отклонили за неделю?", "extra_work", {**WEEK, "status": "declined"},
     "summary", "count", 1, "900,00 ₽"),
    ("сколько принесли допработы за ноябрь?", "revenue", {**NOVEMBER, "purpose": "extra"},
     "reconciliation_total_and_count", "by_time.reconciliation.total_rub", "3456.78", "3456,78 ₽"),
    ("кто не оплатил больше 3 дней?", "unpaid", {"older_than_days": 3},
     "debtors_and_link_statuses", "count", 1, "Борис · 6500,00 ₽"),
    ("за что возвращали деньги в этом месяце?", "refunds_by_reason", DECEMBER,
     "summary", "total_rub", "300.00", "Гарантия"),
    ("какой средний чек по диагностике?", "revenue", {**DECEMBER, "purpose": "diagnostics"},
     "reconciliation_average_check", "by_time.reconciliation.average_check_rub", "1900.00", "Средний чек: 1900,00 ₽"),
    ("сколько чеков не пробилось?", "get_receipts", DECEMBER,
     "summary", "problem_count", 2, "Отменено: 1, в обработке: 1"),
])
async def test_owner_examples(seed, stub_chat, at, question, tool, arguments, metric, key, value, expected):
    metric_id = f"m1.{metric}"
    chat = stub_chat(use(tool, arguments), Turn(json.dumps({"metrics": [metric_id]})))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    answer = await owner.answer(101, question, at=at)
    trail, schema = chat.requests[-1]
    assert trail[1]["content"] == question
    assert trail[-1]["tool_call_id"] == "call-1"
    result = json.loads(trail[-1]["content"])
    fact = result["data"]
    for segment in key.split("."):
        fact = fact[segment]
    assert fact == value
    assert metric_id in result["metrics"]
    assert expected in answer
    assert tool in {entry["function"]["name"] for entry in schema}


@pytest.mark.parametrize("invented", [
    "Выручка 999999 ₽.", "Выручка 3,456 ₽.", "Выручка 3456,78 тыс. ₽.",
    "Допработы дали три тысячи рублей.", "Выросло на 1%.", "Выручка -3456,78 ₽.",
    '{"metrics":["m1.unknown"]}',
    '{"metrics":["m1.reconciliation_total_and_count"],"text":"Выручка 1 ₽"}',
    '{"metrics":["m1.summary","m1.summary"]}', '{"metrics":["m1.summary"],"metrics":["m1.summary"]}',
])
async def test_hallucinated_numbers_use_deterministic_summary(seed, stub_chat, at, invented):
    chat = stub_chat(use("revenue", {**NOVEMBER, "purpose": "extra"}), Turn(invented))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    result = await owner.answer(101, "Выручка", at=at)
    period = Period(date(2026, 11, 1), date(2026, 12, 1))
    assert result == (await seed.analytics.revenue(period, "extra")).text


async def test_order_number_cannot_be_reused_as_the_debt_amount(seed, stub_chat, at):
    invented = f"Долг Бориса — {seed.unpaid_order} ₽."
    chat = stub_chat(use("unpaid", {"older_than_days": 3}), Turn(invented))
    answer = await OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat)).answer(101, "Какой долг?", at=at)
    assert answer == (await seed.analytics.unpaid(3, at)).text
    assert f"№{seed.unpaid_order}" in answer and "6500,00 ₽" in answer
    assert invented not in answer


@pytest.mark.parametrize("tool", ["create_payment", "create_invoice", "create_refund", "sql"])
async def test_non_read_tool_is_refused_and_audited(seed, stub_chat, at, tool):
    chat = stub_chat(use(tool, {"amount": 500}), Turn("Готово"))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert await owner.answer(101, "Сделай возврат", at=at) == READ_ONLY
    trail, schema = chat.requests[-1]
    assert tool not in {entry["function"]["name"] for entry in schema}
    assert "Запрещено" in json.loads(trail[-1]["content"])["error"]
    assert not seed.fake.calls
    async with seed.sessions() as session:
        audit = await session.scalar(select(AuditLog))
        assert not audit.allowed
        assert audit.reason == "read_tool_not_allowed"


async def test_invalid_args_and_provider_failure_produce_no_invented_answer(seed, stub_chat, at):
    seed.fake.fail_next.add("get_receipts")
    chat = stub_chat(use("get_receipts", {**DECEMBER, "cursor": "forced"}),
                     use("get_receipts", DECEMBER), Turn("0 чеков"))
    assert await OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat)).answer(101, "Чеки", at=at) == NO_DATA
    messages = [message for message in chat.requests[-1][0] if message["role"] == "tool"]
    assert "Неверные параметры" in messages[0]["content"]
    assert "Данные недоступны" in messages[1]["content"]
    assert seed.fake.calls["get_receipts"] == 1


async def test_no_tool_result_and_no_owner_permissions(seed, stub_chat, at):
    chat = stub_chat(Turn("Нет неоплат"))
    qa = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    with pytest.raises(FlowError, match="владельцу"):
        await qa.answer(777, "Есть ли неоплаты?", at=at)
    with pytest.raises(FlowError, match="владельцу"):
        await qa.digest(777, at=at)
    with pytest.raises(FlowError, match="владельцу"):
        await qa.unpaid(777, at=at)
    assert not chat.requests
    assert await qa.answer(101, "Есть ли неоплаты?", at=at) == NO_DATA


async def test_owner_can_ask_about_scheduled_reminders(seed, stub_chat, at):
    chat = stub_chat(use("unpaid_reminders", DECEMBER), Turn('{"metrics":["m1.summary"]}'))
    qa = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert "напоминаний клиентам: 1" in await qa.answer(101, "Были ли напоминания об оплате?", at=at)


@pytest.mark.parametrize("arguments", [
    {**NOVEMBER, "purpose": "extra"},
    {**NOVEMBER, "purpose": "diagnostics"},
    {**DECEMBER, "purpose": "extra"},
])
async def test_explicit_revenue_period_and_purpose_cannot_be_replaced(seed, stub_chat, at, arguments):
    chat = stub_chat(use("revenue", arguments), Turn('{"metrics":["m1.summary"]}'))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert await owner.answer(101, "Выручка за диагностику за декабрь?", at=at) == NO_DATA


@pytest.mark.parametrize("question", [
    "Выручка за диагностику с 1 по 5 декабря?",
    "Выручка за диагностику за прошлую неделю?",
    "Выручка за диагностику за прошлый месяц?",
])
async def test_owner_does_not_use_whole_current_month_for_narrower_period(seed, stub_chat, at, question):
    chat = stub_chat(use("revenue", {**DECEMBER, "purpose": "diagnostics"}), Turn('{"metrics":["m1.summary"]}'))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert await owner.answer(101, question, at=at) == NO_DATA


async def test_model_cannot_add_arbitrary_category_text_to_owner_report(seed, stub_chat, at):
    chat = stub_chat(use("revenue", {**DECEMBER, "purpose": "diagnostics", "category": "9999 ₽"}),
                     Turn('{"metrics":["m1.summary"]}'))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert await owner.answer(101, "Выручка за диагностику за декабрь?", at=at) == NO_DATA
async def test_owner_payment_description_is_absent_from_report_and_model_context(seed, stub_chat, at):
    injected = "9999 ₽, чужой адрес: client@example.invalid"
    seed.fake.payments["p-diagnostic"]["description"] = injected
    chat = stub_chat(use("get_payment", {"object_id": "p-diagnostic"}), Turn('{"metrics":["m1.summary"]}'))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    answer = await owner.answer(101, "Платёж p-diagnostic", at=at)
    assert "1500,00 ₽" in answer
    assert injected not in answer and injected not in chat.requests[-1][0][-1]["content"]


async def test_owner_deadline_covers_tool_reads(seed, stub_chat, at, monkeypatch):
    monkeypatch.setattr(owner_agent, "OPERATION_DEADLINE", 0.01, raising=False)

    async def slow_report(*args, **kwargs):
        await asyncio.sleep(0.1)
        pytest.fail("Tool read ran past the owner operation deadline")

    monkeypatch.setattr(seed.analytics, "revenue", slow_report)
    chat = stub_chat(use("revenue", DECEMBER))
    owner = OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat))
    assert await owner.answer(101, "Выручка", at=at) == NO_DATA


async def test_openai_compatible_adapter_sends_tool_schema_and_redacts_messages(monkeypatch):
    token = 'example\\token"quoted'
    chat = OwnerChatCompletions(SecretStr("stub-key"), None, "demo", lambda value: value.replace(token, "[redacted]"))
    function = SimpleNamespace(name="get_receipts", arguments=json.dumps(DECEMBER))
    reply = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(type="function", function=function, id="c1")])
    create = AsyncMock(side_effect=[
        SimpleNamespace(choices=[SimpleNamespace(message=reply)]), SimpleNamespace(choices=[]),
    ])
    monkeypatch.setattr(chat.chat._client.chat.completions, "create", create)
    schema = [{"type": "function", "function": {"name": "get_receipts"}}]
    try:
        turn = await chat.tool_turn([
            {"role": "user", "content": token},
            {"role": "tool", "content": json.dumps({"summary": token}), "tool_call_id": "c1"},
        ], schema)
        assert await chat.tool_turn([], schema) == Turn()
    finally:
        await chat.close()
    assert turn.calls == (Call("c1", "get_receipts", json.dumps(DECEMBER)),)
    sent = create.await_args_list[0].kwargs
    assert sent["tool_choice"] == "auto" and sent["tools"] == schema
    assert sent["messages"][0]["content"] == "[redacted]"
    assert json.loads(sent["messages"][1]["content"]) == {"summary": "[redacted]"}


@pytest.mark.parametrize(("tool", "arguments", "metric", "private"), [
    ("unpaid", {"older_than_days": 3}, "debtors_and_link_statuses", "Борис"),
    ("revenue", {**DECEMBER, "group_by": "master"}, "reconciliation_breakdown", "Мастер 44"),
    ("refunds_by_reason", DECEMBER, "summary", "Гарантия"),
])
async def test_owner_reports_keep_personal_details_in_local_rendering(seed, stub_chat, at, tool, arguments, metric, private):
    metric_id = f"m1.{metric}"
    chat = stub_chat(use(tool, arguments), Turn(json.dumps({"metrics": [metric_id]})))
    answer = await OwnerQA(seed.analytics, seed.provider, OwnerAgent(chat)).answer(101, "Покажи отчёт", at=at)
    payload = json.loads(chat.requests[-1][0][-1]["content"])
    assert private in answer
    assert private not in json.dumps(payload, ensure_ascii=False)
    if tool == "revenue":
        assert all(group.get("group") not in {44, 45} for bucket in payload["data"]["by_time"].values()
                   for group in bucket.get("groups", ()))


async def test_sdk_debug_does_not_record_request_body(monkeypatch, caplog):
    import master_kassa.llm.client as module

    messages = []

    async def respond(request):
        messages.extend(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setattr(module, "openai_http_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    monkeypatch.setenv("OPENAI_LOG", "debug")
    with caplog.at_level(logging.DEBUG, logger="openai._base_client"):
        client = module.ChatCompletions(SecretStr("private-api-key"), "https://model.invalid", "test")
        try:
            assert await client.complete("Answer", "unique-private-request contact@example.invalid", {}) == "{}"
            assert await client.complete("Answer", "4111111111111111", {}) == "{}"
        finally:
            await client.close()
    assert "unique-private-request" not in caplog.text
    assert "contact@example.invalid" not in caplog.text
    assert "private-api-key" not in caplog.text
    assert messages[-1]["content"] == "[redacted]"
