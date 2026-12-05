from collections import Counter
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

from .types import MCPError, ReadTool, WriteTool


class FakeYooKassaMCP:
    def __init__(self):
        self.payments: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.refunds: dict[str, dict] = {}
        self.receipts: dict[str, dict] = {}
        self.calls: Counter = Counter()
        self.fail_next: set[str] = set()
        self.cancel_next: set[str] = set()

    async def request(self, tool: ReadTool | WriteTool, arguments: dict) -> dict:
        self.calls[tool] += 1
        if tool in self.fail_next:
            self.fail_next.remove(tool)
            raise MCPError("Simulated transport failure")
        try:
            return deepcopy(getattr(self, f"_{tool}")(arguments))
        except (KeyError, ValueError):
            raise MCPError("Simulated resource or arguments unavailable") from None

    def _object(self, table: dict, args: dict, tool: str) -> dict:
        object_id = str(uuid4())
        status = "canceled" if tool in self.cancel_next else "pending"
        self.cancel_next.discard(tool)
        value = {"id": object_id, "status": status, **deepcopy(args)}
        table[object_id] = value
        return value

    def _create_payment(self, args: dict) -> dict:
        result = self._object(self.payments, args, "create_payment")
        if result["status"] == "pending":
            if args.get("payment_method_id"):
                self.pay(result["id"])
            else:
                result["confirmation_url"] = f"https://demo.invalid/pay/{result['id']}"
        return result

    def _get_payment(self, args: dict) -> dict:
        return self.payments[args["id"]]

    def _get_payments_list(self, args: dict) -> dict:
        return self._list(self.payments, args, "next_cursor")

    def _create_invoice(self, args: dict) -> dict:
        invoice = self._object(self.invoices, args, "create_invoice")
        invoice["url"] = f"https://demo.invalid/invoice/{invoice['id']}"
        return invoice

    def _get_invoice(self, args: dict) -> dict:
        invoice = self.invoices[args["id"]]
        if invoice["status"] == "pending" and "expires_at" in invoice:
            expiry = datetime.fromisoformat(invoice["expires_at"])
            if datetime.now(expiry.tzinfo) >= expiry:
                invoice["status"] = "canceled"
        return invoice

    def _create_refund(self, args: dict) -> dict:
        refund = self._object(self.refunds, args, "create_refund")
        if refund["status"] == "pending":
            refund["status"] = "succeeded"
            self._receipt(refund, "refund")
        return refund

    def _get_refund(self, args: dict) -> dict:
        return self.refunds[args["id"]]

    def _get_refunds_list(self, args: dict) -> dict:
        return self._list(self.refunds, args, "next_cursor")

    def _get_receipts(self, args: dict) -> dict:
        if args.get("payment_id") and args.get("refund_id"):
            raise ValueError("Select one filter")
        return self._list(self.receipts, args, "cursor")

    @staticmethod
    def _list(table: dict, args: dict, cursor_key: str) -> dict:
        items = [
            value for value in table.values()
            if all(key not in args or value.get(key) == args[key] for key in (
                "payment_id", "refund_id", "status", "payment_method"
            ))
        ]
        offset = int(args.get(cursor_key, 0))
        limit = args.get("limit", 10)
        page = {"items": items[offset:offset + limit]}
        if offset + limit < len(items):
            page["next_cursor"] = str(offset + limit)
        return page

    def _receipt(self, obj: dict, kind: str) -> None:
        receipt_id = str(uuid4())
        self.receipts[receipt_id] = {
            **deepcopy(obj["receipt"]), "id": receipt_id, "status": "succeeded", "type": kind,
            "payment_id": obj["id"] if kind == "payment" else obj["payment_id"],
            "fiscal_document_number": str(len(self.receipts) + 1),
        }
        if kind == "refund":
            self.receipts[receipt_id]["refund_id"] = obj["id"]

    def pay(self, object_id: str, *, save_card: bool = True) -> str:
        if object_id in self.invoices:
            invoice = self._get_invoice({"id": object_id})
            if invoice["status"] == "succeeded":
                return invoice["payment_details"]["id"]
            if invoice["status"] != "pending":
                raise ValueError("Invoice unavailable")
            payment = self._object(self.payments, {
                "amount": invoice["amount"], "receipt": invoice["receipt"],
            }, "invoice_payment")
            self.pay(payment["id"], save_card=False)
            invoice["status"] = "succeeded"
            invoice["payment_details"] = {"id": payment["id"], "status": payment["status"]}
            return payment["id"]
        payment = self.payments[object_id]
        if payment["status"] == "succeeded":
            return object_id
        if payment["status"] != "pending":
            raise ValueError("Payment unavailable")
        payment["status"] = "succeeded"
        if save_card and payment.get("save_payment_method") == "optional":
            payment["payment_method_id"] = f"card-{object_id}"
            payment["payment_method"] = {"saved": True, "card": {"last4": "1234"}, "title": "Visa *1234"}
        self._receipt(payment, "payment")
        return object_id

    def cancel(self, object_id: str) -> None:
        obj = self.payments.get(object_id) or self.invoices[object_id]
        if obj["status"] != "pending":
            raise ValueError("Only pending operations can be canceled")
        obj["status"] = "canceled"
