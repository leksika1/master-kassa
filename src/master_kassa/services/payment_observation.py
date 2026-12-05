from datetime import UTC, datetime

from master_kassa.db.models import PaymentOp
from master_kassa.domain.states import OperationStatus


def provider_time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def checkout_metadata(observed: dict, *, invoice: bool) -> dict:
    confirmation = observed.get("confirmation")
    cancellation = observed.get("cancellation_details")
    expires = observed.get("expires_at") if invoice else (
        confirmation.get("expires_at") if isinstance(confirmation, dict) else None
    )
    expires = provider_time(expires)
    data = {"checkout_expires_at": expires.isoformat()} if expires is not None else {}
    if observed.get("status") == "expired" or (
        isinstance(cancellation, dict) and cancellation.get("reason") == "expired_on_confirmation"
    ):
        data["checkout_expired"] = True
    return data


def record_payment_observation(operation: PaymentOp, status: OperationStatus, payment: dict) -> None:
    if status == OperationStatus.SUCCEEDED and operation.provider_paid_at is None:
        operation.provider_paid_at = provider_time(payment.get("captured_at")) or provider_time(payment.get("paid_at"))
    metadata = {key: payment[key] for key in ("checkout_expires_at", "checkout_expired") if key in payment}
    if metadata:
        operation.result = {**(operation.result or {}), **metadata}
