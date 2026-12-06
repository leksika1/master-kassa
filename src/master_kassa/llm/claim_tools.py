import json
from datetime import timedelta
from decimal import DecimalException

from sqlalchemy import select

from master_kassa.db.models import Approval, EstimateLine, PaymentOp, WorkOrder, utc
from master_kassa.db.repositories import order_lines, snapshot
from master_kassa.domain.money import amount_json, parse_amount
from master_kassa.domain.receipt import receipt_for
from master_kassa.domain.states import Purpose
from master_kassa.mcp.responses import object_id, page_object, refund_object, timestamp
from master_kassa.mcp.types import MCPError
from master_kassa.rules.guard import RulesGuard


def _function(name, description, *, payment=False):
    properties = {"payment_ref": {"type": "integer"}} if payment else {}
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties), "additionalProperties": False},
    }}


READ_TOOLS = (
    _function("get_order", "Find the selected work order, dates and its payments and receipt lines."),
    _function("get_warranty", "Read the business warranty rules for this complaint."),
    _function("get_payment", "Read the live status and date of an order payment.", payment=True),
    _function("get_refunds_list", "Read the next page of prior refunds for this payment.", payment=True),
    _function("get_receipts", "Read the next page of receipt statuses for this payment.", payment=True),
)
READ_NAMES = {tool["function"]["name"] for tool in READ_TOOLS}
AUDIT_NAMES = READ_NAMES | {"create_payment", "create_invoice", "create_refund"}


class ClaimTools:
    def __init__(self, guard, business_id, order_id, catalog, reported_at):
        self.guard, self.sessions = guard, guard.sessions
        self.business_id, self.order_id = business_id, order_id
        self.catalog, self.reported_at = catalog, reported_at
        self.payments = {}
        self.categories = {}
        self.line_warranties = {}
        self.order_read = False
        self.warranty_read = False
        self.payment_reads = {}
        self.cursors = {}

    async def call(self, name, arguments):
        handler = {
            "get_order": self._order, "get_warranty": self._warranty,
            "get_payment": self._payment, "get_refunds_list": self._refunds, "get_receipts": self._receipts,
        }.get(name)
        allowed, reason = False, "claim_tool_not_allowed"
        try:
            if handler is None:
                return {"error": "Tool is not on the read-only allowlist."}
            params = json.loads(arguments)
            if name in {"get_order", "get_warranty"}:
                if params != {}:
                    raise ValueError("Unexpected arguments")
                result = await handler()
            else:
                if (not isinstance(params, dict) or set(params) != {"payment_ref"}
                        or type(params["payment_ref"]) is not int or params["payment_ref"] not in self.payments):
                    raise ValueError("Unknown payment reference")
                result = await handler(params["payment_ref"])
            allowed, reason = True, "claim_tool_read"
            return result
        except (MCPError, DecimalException, KeyError, TypeError, ValueError):
            reason = "claim_tool_failed"
            return {"error": "Read failed or arguments did not match the selected order."}
        finally:
            await self._audit(name, allowed, reason)

    async def deny(self, name, reason):
        await self._audit(name, False, reason)

    async def _audit(self, name, allowed, reason):
        async with self.sessions.begin() as session:
            RulesGuard._audit(session, name if name in AUDIT_NAMES else "claim_tool",
                              self.order_id, allowed, reason)

    async def _order(self):
        async with self.sessions() as session:
            order = await session.get(WorkOrder, self.order_id)
            if order is None or order.business_id != self.business_id:
                raise ValueError("Unknown order")
            return await self.load_order(session, order)

    async def load_order(self, session, order):
        if order.id != self.order_id or order.business_id != self.business_id:
            raise ValueError("Unknown order")
        payments = await session.scalars(select(PaymentOp).where(
            PaymentOp.work_order_id == order.id,
        ).order_by(PaymentOp.id))
        completions = await session.scalars(select(Approval).where(
            Approval.work_order_id == order.id, Approval.type == "extra_completion", Approval.purpose == Purpose.EXTRA,
        ).order_by(Approval.created_at))
        completed_at = {}
        for completion in completions:
            master_id = completion.details.get("master_approval_id")
            if type(master_id) is int:
                completed_at.setdefault(master_id, completion.created_at)
        result = []
        catalog_items = self.catalog.by_code
        for payment in payments:
            if not payment.payment_id:
                continue
            lines = await order_lines(session, order.id, EstimateLine.approval_id == payment.master_approval_id)
            items = payment.receipt["items"]
            mapped = bool(lines) and receipt_for(
                [snapshot(line) for line in lines], payment.receipt["customer"],
                payment.receipt["tax_system_code"],
            )["items"] == items
            warranty_start = order.done_at
            if payment.purpose == Purpose.DIAGNOSTICS:
                warranty_start = order.diagnostics_done_at
            elif payment.purpose == Purpose.EXTRA:
                warranty_start = completed_at.get(payment.master_approval_id)
            self.payments[payment.id] = payment
            self.categories[payment.id] = category_map = {}
            self.line_warranties[payment.id] = warranties = {}
            receipt_lines = []
            for index, item in enumerate(items):
                catalog_item = catalog_items.get(lines[index].code) if mapped else None
                category = catalog_item.category if catalog_item else None
                category_map[index] = category
                rule = self.catalog.warranty.get(category)
                start = utc(warranty_start) if warranty_start is not None else None
                end = start + timedelta(days=rule.days) if rule and start is not None else None
                warranty = {
                    "category": category,
                    "warranty_days": rule.days if rule else None,
                    "warranty_start": start.isoformat() if start else None,
                    "warranty_end": end.isoformat() if end else None,
                    "within_warranty_window": start <= self.reported_at <= end if end else None,
                    "description": item["description"],
                }
                warranties[str(index)] = warranty
                receipt_lines.append({
                    "index": index, **warranty,
                })
            result.append({
                "payment_ref": payment.id, "purpose": payment.purpose, "local_status": payment.status,
                "charge_created_at": utc(payment.created_at).isoformat(),
                "warranty_start": utc(warranty_start).isoformat() if warranty_start else None,
                "lines": receipt_lines,
            })
        self.order_read = True
        return {
            "order": order.id, "status": order.status, "created_at": utc(order.created_at).isoformat(),
            "reported_at": self.reported_at.isoformat(), "payments": result,
        }

    async def _warranty(self):
        self.warranty_read = True
        return {key: rule.model_dump() for key, rule in self.catalog.warranty.items()}

    async def _payment(self, ref):
        payment = self.payments[ref]
        result = await self.guard.get_payment(payment.payment_id, order_id=self.order_id)
        if result["id"] != payment.payment_id or parse_amount(result["amount"]) != payment.amount:
            raise ValueError("Payment mismatch")
        status = self.guard.payment_status_of(result)
        dates = {field: timestamp(result[field]).isoformat() for field in ("created_at", "captured_at")
                 if field in result}
        self.payment_reads[ref] = status
        return {"status": status, **dates}

    async def _refunds(self, ref):
        return await self._page("get_refunds_list", ref, "next_cursor")

    async def _receipts(self, ref):
        return await self._page("get_receipts", ref, "cursor")

    async def _page(self, name, ref, cursor_key):
        key = (name, ref)
        cursors = self.cursors.setdefault(key, [])
        if cursors and cursors[-1] is None:
            return {"items": [], "has_more": False}
        payment_id = self.payments[ref].payment_id
        args = {"payment_id": payment_id, "limit": 25}
        if cursors:
            args[cursor_key] = cursors[-1]
        page = page_object(await getattr(self.guard, name)(order_id=self.order_id, **args))
        items = []
        for item in page["items"]:
            if item.get("payment_id") != payment_id:
                raise ValueError("Unexpected payment")
            if name == "get_receipts":
                object_id(item.get("id"))
                if item.get("type") not in ("payment", "refund") or item.get("status") not in (
                    "pending", "succeeded", "canceled",
                ):
                    raise ValueError("Invalid receipt type or status")
                if item["type"] == "refund":
                    object_id(item.get("refund_id"))
                elif "refund_id" in item:
                    raise ValueError("Unexpected refund reference")
                receipt = {"type": item["type"], "status": item["status"]}
                if "registered_at" in item:
                    receipt["registered_at"] = timestamp(item["registered_at"]).isoformat()
                items.append(receipt)
            else:
                refund = refund_object(item)
                result = {"status": refund["status"], "amount": amount_json(parse_amount(refund["amount"]))}
                if "created_at" in refund:
                    result["created_at"] = timestamp(refund["created_at"]).isoformat()
                items.append(result)
        cursor = page.get("next_cursor")
        if cursor is not None and (not isinstance(cursor, str) or not cursor or cursor in cursors):
            raise ValueError("Invalid cursor")
        cursors.append(cursor)
        return {"items": items, "has_more": cursor is not None}

    def examined(self, ref):
        return (
            ref in self.payment_reads and all(
                self.cursors.get((name, ref), [])[-1:] == [None]
                for name in ("get_receipts", "get_refunds_list")
            )
        )
