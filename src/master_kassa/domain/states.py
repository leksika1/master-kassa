from enum import StrEnum


class OrderStatus(StrEnum):
    ACCEPTED = "accepted"
    DIAGNOSTICS_PAID = "diagnostics_paid"
    ESTIMATE_CONFIRMED = "estimate_confirmed"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    PAID = "paid"
    CLOSED = "closed"


class Purpose(StrEnum):
    DIAGNOSTICS = "diagnostics"
    EXTRA = "extra"
    FINAL = "final"
    REFUND = "refund"


class ConsentType(StrEnum):
    MASTER_ESTIMATE = "master_estimate"
    CLIENT_PAYMENT = "client_payment"
    CLIENT_LIMIT = "client_limit"
    CLIENT_EXTRA = "client_extra"
    OWNER_REFUND = "owner_refund"


class LineStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    DECLINED = "declined"
    DONE = "done"


class OperationStatus(StrEnum):
    RESERVED = "reserved"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"
