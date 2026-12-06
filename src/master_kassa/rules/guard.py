import asyncio
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, DecimalException
from hashlib import sha256
from typing import Literal, TypedDict, Unpack
from uuid import uuid4

from sqlalchemy import select

from master_kassa.config import ConsentSettings
from master_kassa.db.models import (
    Approval, AuditLog, Business, Client, ClientLimit, EstimateLine, PaymentOp,
    RefundOp, SavedPaymentMethod, WorkOrder, now,
)
from master_kassa.db.repositories import approval_for_event, contact_of, locked_order, notify, order_lines, snapshot
from master_kassa.db.session import Sessions
from master_kassa.domain.estimate import total_amount
from master_kassa.domain.money import amount_json, parse_amount
from master_kassa.domain.receipt import cart_for, check_receipt, receipt_for
from master_kassa.domain.states import ConsentType, LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.mcp.arguments import ToolArguments, operation_reference
from master_kassa.mcp.responses import invoice_payment_id, money_object, object_id, page_object, refund_object, refund_page
from master_kassa.mcp.types import (
    DateFilters, MCPError, MCPNotSent, MCPTransport, MoneyResult, Page, PaymentFilters, ReadTool, RefundFilters,
    WriteTool,
)

from .consent import extra_consent_expiry, from_action, recorded
from .errors import GuardViolation
from .extra_limit import limit_used

NON_CANCELED = (
    OperationStatus.RESERVED, OperationStatus.UNKNOWN, OperationStatus.PENDING, OperationStatus.SUCCEEDED
)
EXTERNAL_REFUND_RECONCILIATION = "external_refund_reconciliation"


class ReceiptFilters(DateFilters, total=False):
    payment_id: str
    refund_id: str
    cursor: str


@dataclass(frozen=True)
class Charge:
    order_id: int
    purpose: Purpose
    approval_id: int
    master_approval_id: int
    amount: Decimal
    receipt: dict
    mode: Literal["link", "card", "invoice"]


@dataclass(frozen=True)
class Refund:
    order_id: int
    approval_id: int
    payment_op_id: int
    amount: Decimal
    receipt: dict


class ExtraConsentExpired(GuardViolation):
    def __init__(self):
        super().__init__("client")


class RulesGuard:
    def __init__(self, sessions: Sessions, transport: MCPTransport, return_url: str = "https://t.me/",
                 *, tool_arguments: ToolArguments | None = None, consent_settings: ConsentSettings | None = None):
        self.sessions = sessions
        self._transport = transport
        self.return_url = return_url
        self.tool_arguments = tool_arguments or ToolArguments()
        self.consent_settings = consent_settings or ConsentSettings()

    @staticmethod
    def _audit(session, tool, order_id, allowed, reason):
        session.add(AuditLog(tool=tool, work_order_id=order_id, allowed=allowed, reason=reason))

    async def _read(self, tool: ReadTool, arguments: dict, order_id: int | None, session=None) -> dict:
        if session is not None:
            self._audit(session, tool, order_id, True, "read")
        else:
            async with self.sessions.begin() as journal:
                self._audit(journal, tool, order_id, True, "read")
        result = await self._transport.request(tool, arguments)
        if tool in {"get_payment", "get_invoice"}:
            money_object(result)
            if tool == "get_invoice":
                invoice_payment_id(result)
        elif tool in {"get_payments_list", "get_receipts"}:
            page_object(result)
        elif tool == "get_refund":
            refund_object(result)
        elif tool == "get_refunds_list":
            refund_page(result)
        return result

    async def get_payment(self, payment_id: str, *, order_id: int | None = None) -> MoneyResult:
        return await self._read("get_payment", {"id": payment_id}, order_id)

    async def get_payments_list(self, **filters: Unpack[PaymentFilters]) -> Page:
        return await self._read("get_payments_list", filters, None)

    async def get_invoice(self, invoice_id: str, *, order_id: int | None = None) -> MoneyResult:
        return await self._read("get_invoice", {"id": invoice_id}, order_id)

    async def get_refund(self, refund_id: str, *, order_id: int | None = None) -> MoneyResult:
        return await self._read("get_refund", {"id": refund_id}, order_id)

    async def get_refunds_list(self, *, order_id: int | None = None, **filters: Unpack[RefundFilters]) -> Page:
        return await self._read("get_refunds_list", filters, order_id)

    async def get_receipts(self, *, order_id: int | None = None, **filters: Unpack[ReceiptFilters]) -> Page:
        return await self._read("get_receipts", filters, order_id)

    async def create_payment(self, charge: Charge) -> MoneyResult:
        return await self._execute("create_payment", charge)

    async def create_invoice(self, charge: Charge) -> MoneyResult:
        return await self._execute("create_invoice", charge)

    async def create_refund(self, refund: Refund) -> MoneyResult:
        return await self._execute("create_refund", refund)

    async def _execute(self, tool: WriteTool, command: Charge | Refund) -> MoneyResult:
        model = RefundOp if isinstance(command, Refund) else PaymentOp
        purpose = Purpose.REFUND if isinstance(command, Refund) else command.purpose
        denial = None
        arguments = None
        async with self.sessions.begin() as session:
            order = await locked_order(session, command.order_id)
            op = await session.scalar(select(model).where(
                model.work_order_id == command.order_id, model.purpose == purpose,
                model.approval_id == command.approval_id,
            ))
            try:
                if order is None:
                    raise GuardViolation("order")
                if isinstance(command, Charge) and (
                    purpose not in {Purpose.DIAGNOSTICS, Purpose.FINAL, Purpose.EXTRA}
                    or command.mode not in {"link", "invoice", "card"}
                    or (tool == "create_invoice") != (command.mode == "invoice")
                    or (purpose == Purpose.DIAGNOSTICS and command.mode != "link")
                    or (purpose == Purpose.EXTRA and command.mode == "invoice")
                ):
                    raise GuardViolation("mode")
                self._validate_receipt(command)
                if op is None:
                    if isinstance(command, Charge):
                        op, arguments = await self._reserve_charge(session, order, command)
                    else:
                        op, arguments = await self._reserve_refund(session, order, command)
                    session.add(op)
                    await session.flush()
                elif op.amount != command.amount or op.receipt != command.receipt:
                    raise GuardViolation("amount")
                elif isinstance(command, Charge) and (
                    op.mode != command.mode or op.master_approval_id != command.master_approval_id
                ):
                    raise GuardViolation("mode")
                elif isinstance(command, Refund) and op.payment_op_id != command.payment_op_id:
                    raise GuardViolation("refund_payment")
                elif op.status == OperationStatus.NOT_SENT:
                    if isinstance(command, Charge):
                        reservation, arguments = await self._reserve_charge(session, order, command)
                        op.limit_consent_id = reservation.limit_consent_id
                    else:
                        reservation, arguments = await self._reserve_refund(session, order, command)
                    op.idempotency_key = reservation.idempotency_key
                    op.created_at = now()
                    op.status = OperationStatus.RESERVED
            except GuardViolation as exc:
                self._audit(session, tool, command.order_id, False, exc.reason)
                denial = exc
            else:
                self._audit(session, tool, command.order_id, True,
                            "reserved" if arguments is not None else "duplicate")
        if denial is not None:
            raise denial
        if arguments is None:
            return await self._stored_result(model, op.id, op.result, op.status)

        raw = None
        try:
            raw = await self._transport.request(tool, arguments)
            result = self._result(tool, raw, op.amount, op.mode if isinstance(op, PaymentOp) else None)
            if isinstance(op, RefundOp) and result.get("payment_id") != arguments["payment_id"]:
                raise MCPError("Unexpected refund payment")
        except MCPError as exc:
            reason = "unknown"
            async with self.sessions.begin() as session:
                await locked_order(session, command.order_id)
                current = await session.get(model, op.id, with_for_update=True)
                if current.status == OperationStatus.RESERVED:
                    if isinstance(exc, MCPNotSent) and raw is None:
                        current.status = OperationStatus.NOT_SENT
                        reason = "not_sent"
                    else:
                        current.status = OperationStatus.UNKNOWN
                    if isinstance(current, PaymentOp) and isinstance(raw, dict):
                        try:
                            identifier = object_id(raw.get("id"))
                        except MCPError:
                            pass
                        else:
                            current.candidate_provider_id = identifier
                self._audit(session, tool, command.order_id, False, f"provider_{reason}")
            raise GuardViolation(reason) from None

        async with self.sessions.begin() as session:
            await locked_order(session, command.order_id)
            current = await session.get(model, op.id, with_for_update=True)
            if current.status != OperationStatus.RESERVED:
                if current.result is None:
                    raise GuardViolation("unknown")
                return current.result
            current.result = result
            if isinstance(current, RefundOp):
                current.refund_id = result["id"]
                current.status = self.refund_status_of(result)
            elif tool == "create_invoice":
                current.invoice_id = result["id"]
                current.status = OperationStatus.PENDING
            else:
                current.payment_id = result["id"]
                current.status = OperationStatus.PENDING
        return result

    async def _stored_result(self, model, op_id, result, status) -> MoneyResult:
        for _ in range(20):
            if result is not None:
                return result
            if status in (OperationStatus.UNKNOWN, OperationStatus.NOT_SENT):
                raise GuardViolation(status)
            await asyncio.sleep(0.05)
            async with self.sessions() as session:
                operation = await session.get(model, op_id)
                result, status = operation.result, operation.status
        raise GuardViolation("in_flight")

    @staticmethod
    def _validate_receipt(command) -> None:
        try:
            parse_amount(amount_json(command.amount))
            if not isinstance(command.amount, Decimal) or command.amount != command.amount.quantize(Decimal(".01")):
                raise ValueError("Invalid amount")
        except (ValueError, TypeError, DecimalException):
            raise GuardViolation("amount") from None
        try:
            check_receipt(command.receipt, command.amount)
        except (ValueError, DecimalException):
            raise GuardViolation("receipt") from None

    async def _reserve_charge(self, session, order, command):
        if order.status == OrderStatus.CLOSED:
            raise GuardViolation("order")
        business = await session.get(Business, order.business_id)
        client = await session.get(Client, order.client_id)
        master = await session.get(Approval, command.master_approval_id)
        consent = await session.get(Approval, command.approval_id)
        at = now()
        if not (
            recorded(master, order, at) and master.type == ConsentType.MASTER_ESTIMATE
            and master.purpose == command.purpose
            and master.actor_tg_id == order.master_tg_id
            and master.actor_tg_id in business.master_tg_ids
        ):
            raise GuardViolation("master")
        if master.amount != command.amount:
            raise GuardViolation("amount")
        await self._completed_receipt(session, order, client, command, master)
        if command.purpose == Purpose.EXTRA:
            expiry = extra_consent_expiry(consent, self.consent_settings.consent_ttl_hours)
            if expiry is not None and expiry <= at:
                raise ExtraConsentExpired()
        if not recorded(consent, order, at) or consent.actor_tg_id != client.tg_id:
            raise GuardViolation("client")

        limit_consent_id = None
        if command.purpose == Purpose.EXTRA and consent.type == ConsentType.CLIENT_LIMIT:
            limit_consent_id = await self._check_limit(session, order, command, consent)
        elif (
            consent.type != (ConsentType.CLIENT_EXTRA if command.purpose == Purpose.EXTRA
                             else ConsentType.CLIENT_PAYMENT)
            or consent.purpose != command.purpose
            or consent.details.get("mode") != command.mode
        ):
            raise GuardViolation("client")
        elif not (
            command.mode == "invoice" and command.purpose == Purpose.FINAL
            and consent.details.get("standing") is True and consent.amount is None
        ) and (
            consent.amount != command.amount
            or (command.purpose != Purpose.DIAGNOSTICS
                and consent.details.get("master_approval_id") != master.id)
        ):
            raise GuardViolation("client")

        active = select(PaymentOp.id).where(
            PaymentOp.work_order_id == order.id, PaymentOp.purpose == command.purpose,
            PaymentOp.status.in_(NON_CANCELED),
        )
        if command.purpose == Purpose.EXTRA:
            active = active.where(PaymentOp.master_approval_id == master.id)
        if await session.scalar(active.limit(1)) is not None:
            raise GuardViolation("active")

        key = str(uuid4())
        description = f"Заказ №{order.id} · " + {
            Purpose.DIAGNOSTICS: "диагностика", Purpose.FINAL: "ремонт", Purpose.EXTRA: "допработы",
        }[command.purpose]
        arguments = {
            "amount": amount_json(command.amount), "receipt": command.receipt,
            "description": description + operation_reference(key),
            "metadata": {"operation_key": key, "work_order_id": str(order.id)},
        }
        if command.mode == "invoice":
            arguments.update(cart=cart_for(command.receipt), delivery_method="self", locale="ru_RU",
                             expires_at=(at + timedelta(days=3)).isoformat(timespec="seconds"))
        else:
            arguments["capture"] = True
            if command.mode == "card":
                method = await session.scalar(select(SavedPaymentMethod).where(
                    SavedPaymentMethod.client_id == client.id
                ))
                if method is None or method.payment_method_id != consent.details.get("payment_method_id"):
                    raise GuardViolation("client")
                arguments["payment_method_id"] = method.payment_method_id
            else:
                arguments["confirmation"] = {"type": "redirect", "return_url": self.return_url}
                if command.purpose == Purpose.DIAGNOSTICS:
                    arguments["save_payment_method"] = "optional"
        tool = "create_invoice" if command.mode == "invoice" else "create_payment"
        return PaymentOp(
            work_order_id=order.id, purpose=command.purpose, approval_id=consent.id,
            master_approval_id=master.id, amount=command.amount, receipt=command.receipt,
            limit_consent_id=limit_consent_id, mode=command.mode, idempotency_key=key,
        ), self.tool_arguments.build(tool, arguments)

    @staticmethod
    async def _completed_receipt(session, order, client, command, master):
        if (command.purpose == Purpose.DIAGNOSTICS and order.diagnostics_done_at is None
                or command.purpose == Purpose.FINAL and (
                    order.status != OrderStatus.DONE or order.done_at is None
                )):
            raise GuardViolation("work")
        lines = await order_lines(session, order.id, EstimateLine.approval_id == master.id)
        expected_kind = {Purpose.DIAGNOSTICS: "base", Purpose.FINAL: "base", Purpose.EXTRA: "extra"}
        if not lines or any(line.status != LineStatus.DONE or line.kind != expected_kind[command.purpose]
                            for line in lines):
            raise GuardViolation("work")
        snapshots = [snapshot(line) for line in lines]
        if total_amount(snapshots) != command.amount:
            raise GuardViolation("amount")
        try:
            expected = receipt_for(snapshots, contact_of(client), order.tax_system_code)
        except ValueError:
            raise GuardViolation("receipt") from None
        if command.receipt != expected:
            raise GuardViolation("receipt")

    @staticmethod
    async def _check_limit(session, order, command, consent):
        at = now()
        limit = await session.get(ClientLimit, order.id)
        if limit is None or command.mode != "card":
            raise GuardViolation("limit")
        grant = await session.get(Approval, limit.consent_id)
        if (
            not recorded(grant, order, at) or grant.type != ConsentType.CLIENT_LIMIT
            or grant.purpose != Purpose.EXTRA or consent.purpose != Purpose.EXTRA
            or grant.actor_tg_id != consent.actor_tg_id or limit.amount != grant.amount
            or limit.unlimited != (grant.details.get("unlimited") is True)
            or consent.id == grant.id
            or consent.details.get("limit_consent_id") != grant.id
            or consent.details.get("master_approval_id") != command.master_approval_id
            or consent.amount != command.amount
        ):
            raise GuardViolation("limit")
        used = await limit_used(session, order.id, NON_CANCELED, exclude_master_id=command.master_approval_id)
        if not limit.unlimited and command.amount > limit.amount - used:
            raise GuardViolation("limit")
        return grant.id

    async def _reserve_refund(self, session, order, command):
        business = await session.get(Business, order.business_id)
        approval = await session.get(Approval, command.approval_id)
        if not (
            recorded(approval, order, now()) and approval.type == ConsentType.OWNER_REFUND
            and approval.purpose == Purpose.REFUND and approval.actor_tg_id in business.owner_tg_ids
            and approval.details.get("payment_op_id") == command.payment_op_id
        ):
            raise GuardViolation("owner")
        if approval.amount != command.amount:
            raise GuardViolation("amount")
        payment = await session.get(PaymentOp, command.payment_op_id)
        if (
            payment is None or payment.work_order_id != order.id
            or payment.status != OperationStatus.SUCCEEDED or not payment.payment_id
        ):
            raise GuardViolation("refund_payment")
        indexes = approval.details.get("line_indexes")
        if (
            not isinstance(indexes, list) or not indexes
            or any(type(index) is not int or not 0 <= index < len(payment.receipt["items"]) for index in indexes)
            or len(indexes) != len(set(indexes))
            or command.receipt != {
                **payment.receipt, "items": [payment.receipt["items"][index] for index in indexes],
            }
        ):
            raise GuardViolation("receipt")
        await self.check_refund_balance(session, order, payment, command.amount, indexes)
        key = str(uuid4())
        suffix = f" · MK:{key}"
        description = approval.details.get("description", "Возврат по заказу")
        description = description[:250 - len(suffix)] + suffix
        approval.details = {**approval.details, "refund_description_sent": description}
        return RefundOp(
            work_order_id=order.id, purpose=Purpose.REFUND, payment_op_id=payment.id,
            approval_id=approval.id, amount=command.amount, receipt=command.receipt, idempotency_key=key,
        ), {"payment_id": payment.payment_id, "amount": amount_json(command.amount),
            "receipt": command.receipt, "description": description}

    async def check_refund_balance(self, session, order, payment, amount: Decimal, indexes: list[int]) -> None:
        if (payment is None or payment.work_order_id != order.id
                or payment.status != OperationStatus.SUCCEEDED or not payment.payment_id):
            raise GuardViolation("refund_payment")
        external = await self._external_refunds(session, order, payment)
        local = (await session.execute(select(RefundOp, Approval.details).join(
            Approval, Approval.id == RefundOp.approval_id,
        ).where(
            RefundOp.payment_op_id == payment.id, RefundOp.status.in_(NON_CANCELED),
        ))).all()
        local_ids = {row.refund_id for row, _ in local}
        unlinked = {}
        for refund_id, row in external.items():
            description = row.get("description")
            if refund_id not in local_ids and isinstance(description, str):
                unlinked.setdefault((description, parse_amount(row["amount"])), []).append(refund_id)

        committed = sum((parse_amount(row["amount"]) for row in external.values()), Decimal("0.00"))
        for operation, details in local:
            if operation.refund_id in external:
                continue
            # Provider listings can expose the refund before its ID is committed locally.
            description = details.get("refund_description_sent")
            if (operation.refund_id is None and isinstance(description, str)
                    and description.endswith(f" · MK:{operation.idempotency_key}")):
                matches = unlinked.get((description, operation.amount), ())
                if len(matches) == 1:
                    local_ids.add(matches[0])
                    continue
            committed += operation.amount
        occupied = set()
        unresolved = False
        for refund_id, row in external.items():
            if refund_id in local_ids:
                continue
            event_key = self._external_refund_key(payment.id, refund_id)
            resolution = await approval_for_event(session, order.id, EXTERNAL_REFUND_RECONCILIATION, event_key)
            previous = None
            if (resolution and resolution.amount == parse_amount(row["amount"])
                    and resolution.details.get("payment_op_id") == payment.id
                    and resolution.details.get("refund_id") == refund_id):
                previous = resolution.details.get("line_indexes")
            receipt_indexes = await self._external_refund_lines(session, order, payment, row)
            manual_indexes = previous if self._valid_indexes(payment, previous) else []
            if receipt_indexes is not None or manual_indexes:
                occupied.update(receipt_indexes or ())
                occupied.update(manual_indexes)
                continue
            unresolved = True
            business = await session.get(Business, order.business_id)
            for owner in set(business.owner_tg_ids):
                await notify(session, order, owner, "external_refund_review", f"{event_key}:{owner}",
                             payment_op_id=payment.id, refund_id=refund_id)
        if committed + amount > payment.amount:
            raise GuardViolation("refund_balance")
        if unresolved:
            raise GuardViolation("refund_external_review")
        # The order lock in _execute serializes this check with inserting each reservation.
        selected = set(indexes)
        if selected.intersection(occupied):
            raise GuardViolation("refund_lines")
        for _, details in local:
            previous = details.get("line_indexes")
            if (not isinstance(previous, list) or not previous or
                    any(type(index) is not int or not 0 <= index < len(payment.receipt["items"])
                        for index in previous)):
                raise GuardViolation("refund_read")
            if selected.intersection(previous):
                raise GuardViolation("refund_lines")

    async def _external_refunds(self, session, order, payment):
        refunds: dict[str, dict] = {}
        seen = set()
        filters = {"payment_id": payment.payment_id, "limit": 100}
        try:
            verified = await self._read("get_payment", {"id": payment.payment_id}, order.id, session)
            if (verified["id"] != payment.payment_id or verified["status"] != "succeeded"
                    or parse_amount(verified["amount"]) != payment.amount):
                raise GuardViolation("refund_payment")
            for _ in range(20):
                page = await self._read("get_refunds_list", filters, order.id, session)
                for row in page["items"]:
                    if row["payment_id"] != payment.payment_id or not row["id"]:
                        raise ValueError("Unexpected refund record")
                    if self.refund_status_of(row) != OperationStatus.CANCELED:
                        if row["id"] in refunds and refunds[row["id"]] != row:
                            raise ValueError("Conflicting refund records")
                        refunds[row["id"]] = row
                cursor = page.get("next_cursor")
                if not cursor:
                    return refunds
                if cursor in seen:
                    raise ValueError("Repeated refund cursor")
                seen.add(cursor)
                filters["next_cursor"] = cursor
            raise ValueError("Refund history exceeded its search range")
        except (MCPError, KeyError, ValueError, DecimalException, TypeError):
            raise GuardViolation("refund_read") from None

    @staticmethod
    def _external_refund_key(payment_id, refund_id):
        return f"{payment_id}:{sha256(refund_id.encode()).hexdigest()}"

    @staticmethod
    def _valid_indexes(payment, indexes):
        return (isinstance(indexes, list) and bool(indexes)
                and all(type(index) is int and 0 <= index < len(payment.receipt["items"]) for index in indexes)
                and len(indexes) == len(set(indexes)))

    async def reconcile_external_refund(self, business_id, payment_id, refund_id, indexes, action):
        async with self.sessions.begin() as session:
            payment = await session.get(PaymentOp, payment_id)
            order = await locked_order(session, payment.work_order_id) if payment else None
            business = await session.get(Business, business_id)
            if order is None or business is None or order.business_id != business_id or action.actor not in business.owner_tg_ids:
                raise GuardViolation("owner")
            if payment.status != OperationStatus.SUCCEEDED or not payment.payment_id:
                raise GuardViolation("refund_payment")
            refund = (await self._external_refunds(session, order, payment)).get(refund_id)
            local = await session.scalar(select(RefundOp.id).where(RefundOp.refund_id == refund_id))
            if refund is None or local is not None:
                raise GuardViolation("refund_payment")
            if not self._valid_indexes(payment, indexes):
                raise GuardViolation("receipt")
            indexes = sorted(indexes)
            receipt_indexes = await self._external_refund_lines(session, order, payment, refund)
            if receipt_indexes is not None and receipt_indexes != indexes:
                raise GuardViolation("refund_external_review")
            amount = parse_amount(refund["amount"])
            covered = sum(parse_amount(item["amount"]) * item["quantity"]
                          for item in (payment.receipt["items"][index] for index in indexes))
            if covered < amount:
                raise GuardViolation("amount")
            key = self._external_refund_key(payment.id, refund_id)
            existing = await approval_for_event(session, order.id, EXTERNAL_REFUND_RECONCILIATION, key)
            if existing:
                if existing.amount != amount or existing.details.get("line_indexes") != indexes:
                    raise GuardViolation("refund_external_review")
                return
            approval = from_action(order, action, EXTERNAL_REFUND_RECONCILIATION, Purpose.REFUND, amount,
                                   payment_op_id=payment.id, refund_id=refund_id, line_indexes=indexes)
            approval.event_key = key
            session.add(approval)
            self._audit(session, "refund_reconcile", order.id, True, "owner_mapped_external_refund")

    async def _external_refund_lines(self, session, order, payment, refund):
        filters = {"refund_id": refund["id"], "limit": 100}
        seen = set()
        receipt = None
        try:
            for _ in range(20):
                page = await self._read("get_receipts", filters, order.id, session)
                for row in page["items"]:
                    if (row.get("refund_id") != refund["id"] or row.get("type") != "refund"
                            or row.get("payment_id", payment.payment_id) != payment.payment_id):
                        return None
                    if row.get("status") == "canceled":
                        continue
                    if receipt is not None or row.get("status") not in {"succeeded", "pending"}:
                        return None
                    receipt = row
                cursor = page.get("next_cursor")
                if cursor is None:
                    return self._match_receipt_lines(payment, refund, receipt) if receipt else None
                if not cursor or cursor in seen:
                    return None
                seen.add(cursor)
                filters["cursor"] = cursor
        except (MCPError, KeyError, ValueError, DecimalException, TypeError):
            return None
        return None

    @staticmethod
    def _match_receipt_lines(payment, refund, receipt):
        items = receipt.get("items")
        if not isinstance(items, list) or not items:
            return None
        quantities = {}
        total = Decimal("0.00")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("description"), str):
                return None
            price = parse_amount(item["amount"])
            raw_quantity = item["quantity"]
            if type(raw_quantity) not in (int, float, str, Decimal):
                return None
            quantity = Decimal(str(raw_quantity))
            if not quantity.is_finite() or quantity <= 0:
                return None
            matches = [index for index, original in enumerate(payment.receipt["items"])
                       if original["description"] == item["description"] and parse_amount(original["amount"]) == price]
            if len(matches) != 1:
                return None
            index = matches[0]
            quantities[index] = quantities.get(index, 0) + quantity
            if quantities[index] > payment.receipt["items"][index]["quantity"]:
                return None
            total += price * quantity
        return list(quantities) if total == parse_amount(refund["amount"]) else None

    @staticmethod
    def refund_status_of(result: dict) -> OperationStatus:
        status = result.get("status")
        if status not in (OperationStatus.PENDING, OperationStatus.SUCCEEDED, OperationStatus.CANCELED):
            raise MCPError("Unexpected refund status")
        return OperationStatus(status)

    @staticmethod
    def payment_status_of(result: dict) -> OperationStatus:
        match result.get("status"):
            case "succeeded":
                return OperationStatus.SUCCEEDED
            case "canceled":
                return OperationStatus.CANCELED
            case "pending" | "waiting_for_capture":
                return OperationStatus.PENDING
            case _:
                raise MCPError("Unknown payment status")

    @staticmethod
    def invoice_status_of(result: dict) -> OperationStatus:
        match result.get("status"):
            case "succeeded" | "paid":
                return OperationStatus.SUCCEEDED
            case "canceled" | "expired":
                return OperationStatus.CANCELED
            case "pending":
                return OperationStatus.PENDING
            case _:
                raise MCPError("Unknown invoice status")

    @classmethod
    def _result(cls, tool: WriteTool, raw: dict, expected: Decimal, mode: str | None) -> MoneyResult:
        try:
            object_id(raw.get("id") if isinstance(raw, dict) else None)
            if parse_amount(raw["amount"]) != expected:
                raise ValueError("Invalid provider amount")
            parse_status = {
                "create_refund": cls.refund_status_of,
                "create_invoice": cls.invoice_status_of,
                "create_payment": cls.payment_status_of,
            }[tool]
            status = parse_status(raw)
            url = cls.checkout_url(raw)
            if status == OperationStatus.PENDING and mode in {"invoice", "link"} and not url:
                raise ValueError("Missing payment URL")
            result = {"id": raw["id"], "status": raw["status"], "amount": amount_json(expected)}
            if url:
                result["url" if tool == "create_invoice" else "confirmation_url"] = url
            if tool == "create_refund":
                result["payment_id"] = raw["payment_id"]
            return result
        except (KeyError, TypeError, ValueError, DecimalException):
            raise MCPError("Invalid operation result") from None

    @staticmethod
    def checkout_url(data: dict) -> str | None:
        confirmation = data.get("confirmation")
        url = data.get("url") or data.get("confirmation_url")
        if not url and isinstance(confirmation, dict):
            url = confirmation.get("confirmation_url")
        if isinstance(url, str) and url.startswith("https://") and not any(c.isspace() for c in url):
            return url
        return None
