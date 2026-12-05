from datetime import date

import pytest

from master_kassa.mcp.types import MCPError
from master_kassa.services.analytics import Period
from master_kassa.services.owner_mcp import date_filters, pages

DECEMBER = Period(date(2026, 12, 1), date(2027, 1, 1))


@pytest.mark.parametrize(("tool", "table", "cursor_key", "filters", "expected"), [
    ("get_payments_list", "payments", "next_cursor", {"status": "succeeded"}, 2),
    ("get_refunds_list", "refunds", "next_cursor", {"status": "succeeded"}, 1),
    ("get_receipts", "receipts", "cursor", {"status": "canceled"}, 1),
])
async def test_paginates_fake_with_stable_filters_and_keeps_only_scoped_data(
    seed, monkeypatch, tool, table, cursor_key, filters, expected,
):
    objects = getattr(seed.fake, table)
    sample = next(row for row in objects.values() if row["status"] == filters["status"])
    setattr(seed.fake, table, {
        **{f"out-{index}": {**sample, "id": f"out-{index}", "payment_id": "p-foreign",
                            "refund_id": "r-foreign"} for index in range(101)},
        **objects,
    })
    requests = []
    request = seed.fake.request

    async def record(tool_name, arguments):
        requests.append(arguments.copy())
        return await request(tool_name, arguments)

    monkeypatch.setattr(seed.fake, "request", record)
    result = await getattr(seed.provider, tool)(DECEMBER, **filters)
    assert result.data["count"] == expected
    assert requests == [
        {"limit": 100, **date_filters(DECEMBER), **filters},
        {"limit": 100, **date_filters(DECEMBER), **filters, cursor_key: "100"},
    ]


async def test_filters_and_allowlists_provider_fields(seed):
    result = await seed.provider.get_receipts(DECEMBER)
    assert {key: result.data[key] for key in ("canceled", "pending", "succeeded", "problem_count")} == {
        "canceled": 1, "pending": 1, "succeeded": 1, "problem_count": 2,
    }
    assert "PRIVATE" not in str(result.data)
    assert (await seed.provider.get_receipts(DECEMBER, refund_id="r-good")).data["pending"] == 1
    assert (await seed.provider.get_receipts(DECEMBER, payment_id="p-diagnostic")).data["canceled"] == 1
    with pytest.raises(ValueError):
        await seed.provider.get_receipts(DECEMBER, payment_id="p-diagnostic", refund_id="r-good")
    with pytest.raises(MCPError):
        await seed.provider.get_receipts(DECEMBER, payment_id="p-foreign")


@pytest.mark.parametrize(("tool", "object_id", "amount"), [
    ("get_payment", "p-diagnostic", 1500),
    ("get_invoice", "invoice-a", 1500),
    ("get_refund", "r-good", 300),
])
async def test_provider_objects_are_scoped_and_sanitized(seed, tool, object_id, amount):
    report = await getattr(seed.provider, tool)(object_id)
    assert report.data["order_id"] == seed.main_order
    assert report.data["amount_rub"] == amount
    assert "PRIVATE" not in str(report.data)
    with pytest.raises(MCPError):
        await getattr(seed.provider, tool)("p-foreign")
    assert seed.fake.calls[tool] == 1


async def test_page_suppresses_duplicate_ids_and_detects_repeated_cursor():
    async def read(**filters):
        return {"items": [{"id": "first"}],
                **({"next_cursor": "abc"} if not filters.get("cursor") else {})}

    assert await pages(read, "cursor") == [{"id": "first"}]

    async def broken(**_):
        return {"items": [{"id": "first"}], "next_cursor": "abc"}

    with pytest.raises(MCPError, match="repeated cursor"):
        await pages(broken, "cursor")

    async def malformed(**_):
        return {"items": [{}, None]}

    with pytest.raises(MCPError, match="Invalid list item"):
        await pages(malformed, "cursor")
