from decimal import Decimal, DecimalException

from master_kassa.domain.money import parse_amount
from master_kassa.domain.receipt import check_receipt
from master_kassa.rules.errors import GuardViolation
from master_kassa.rules.guard import Refund


def refund_lines(payment, indexes: list[int]) -> tuple[Decimal, dict]:
    try:
        items = payment.receipt["items"]
        if (not indexes or any(type(index) is not int or not 0 <= index < len(items) for index in indexes)
                or len(indexes) != len(set(indexes))):
            raise ValueError("Invalid receipt index selection")
        receipt = {**payment.receipt, "items": [items[index] for index in indexes]}
        amount = sum(
            (parse_amount(item["amount"]) * item["quantity"] for item in receipt["items"]), Decimal("0.00")
        )
        check_receipt(receipt, amount)
    except (ValueError, KeyError, TypeError, DecimalException):
        raise GuardViolation("receipt") from None
    return amount, receipt


class Refunds:
    def __init__(self, guard):
        self.guard = guard

    async def preview(self, session, order, payment, indexes):
        try:
            if payment is None or payment.work_order_id != order.id:
                raise GuardViolation("refund_payment")
            amount, receipt = refund_lines(payment, indexes)
            await self.guard.check_refund_balance(session, order, payment, amount, indexes)
        except GuardViolation as exc:
            self.guard._audit(session, "refund_preview", order.id, False, exc.reason)
            raise
        self.guard._audit(session, "refund_preview", order.id, True, "refund_balance_checked")
        return amount, receipt

    async def issue(self, order_id, approval, payment):
        amount, receipt = refund_lines(payment, approval.details["line_indexes"])
        return await self.guard.create_refund(Refund(order_id, approval.id, payment.id, amount, receipt))
