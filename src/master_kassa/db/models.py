from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from master_kassa.domain.states import LineStatus, OperationStatus, OrderStatus


def now() -> datetime:
    return datetime.now(UTC)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


MONEY = Numeric(14, 2)
TIMESTAMP = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class HandledTelegramUpdate(Base):
    __tablename__ = "handled_telegram_updates"

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)


class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    codifier_file: Mapped[str] = mapped_column(String(500))
    tax_system_code: Mapped[int]
    default_limit: Mapped[Decimal] = mapped_column(MONEY)
    owner_tg_ids: Mapped[list[int]] = mapped_column(JSON)
    master_tg_ids: Mapped[list[int]] = mapped_column(JSON)


class BusinessParticipant(Base):
    __tablename__ = "business_participants"
    __table_args__ = (UniqueConstraint("business_id", "tg_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"))
    tg_id: Mapped[int] = mapped_column(BigInteger)


class DigestDelivery(Base):
    __tablename__ = "digest_deliveries"

    participant_id: Mapped[int] = mapped_column(ForeignKey("business_participants.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(40))
    retry_at: Mapped[int | None] = mapped_column(BigInteger)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    tg_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(128))
    phone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(254))


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    description: Mapped[str] = mapped_column(String(500))


class WorkOrder(Base):
    __tablename__ = "work_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"))
    master_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    order_token: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(32), default=OrderStatus.ACCEPTED)
    tax_system_code: Mapped[int]
    revision: Mapped[int] = mapped_column(default=0)
    draft_has_unmatched: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)
    diagnostics_done_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    done_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    voice_received_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    voice_link_logged_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        UniqueConstraint("work_order_id", "type", "event_key"),
        Index("ix_approvals_consent_reminder_at", "consent_reminder_at",
              postgresql_where=text("consent_reminder_at IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_orders.id"), index=True)
    type: Mapped[str] = mapped_column(String(32))
    purpose: Mapped[str] = mapped_column(String(16))
    amount: Mapped[Decimal | None] = mapped_column(MONEY)
    actor_tg_id: Mapped[int] = mapped_column(BigInteger)
    tg_message_id: Mapped[int] = mapped_column(BigInteger)
    event_key: Mapped[str] = mapped_column(String(100))
    raw_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)
    valid_until: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    consent_reminder_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class EstimateLine(Base):
    __tablename__ = "estimate_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_orders.id"), index=True)
    approval_id: Mapped[int | None] = mapped_column(ForeignKey("approvals.id"))
    revision: Mapped[int] = mapped_column(default=0)
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(128))
    quantity: Mapped[Decimal] = mapped_column(Numeric(8, 3))
    unit: Mapped[str] = mapped_column(String(16))
    unit_price: Mapped[Decimal] = mapped_column(MONEY)
    total: Mapped[Decimal] = mapped_column(MONEY)
    vat_code: Mapped[int]
    payment_subject: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), default="base")
    status: Mapped[str] = mapped_column(String(16), default=LineStatus.PROPOSED)


class ClientLimit(Base):
    __tablename__ = "client_limits"

    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_orders.id"), primary_key=True)
    consent_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"), unique=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    unlimited: Mapped[bool] = mapped_column(Boolean, default=False)


class SavedPaymentMethod(Base):
    __tablename__ = "saved_payment_methods"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), unique=True)
    payment_method_id: Mapped[str] = mapped_column(String(128))
    last4: Mapped[str | None] = mapped_column(String(4))
    title: Mapped[str | None] = mapped_column(String(128))


class Operation:
    id: Mapped[int] = mapped_column(primary_key=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_orders.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(16))
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"))
    amount: Mapped[Decimal] = mapped_column(MONEY)
    status: Mapped[str] = mapped_column(String(24), default=OperationStatus.RESERVED, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(36), unique=True)
    receipt_status: Mapped[str | None] = mapped_column(String(24))
    receipt: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)


class PaymentOp(Operation, Base):
    __tablename__ = "payment_ops"
    __table_args__ = (UniqueConstraint("work_order_id", "purpose", "approval_id"),)

    payment_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    invoice_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    candidate_provider_id: Mapped[str | None] = mapped_column(String(128))
    master_approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"))
    limit_consent_id: Mapped[int | None] = mapped_column(ForeignKey("approvals.id"))
    mode: Mapped[str] = mapped_column(String(16))
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    provider_paid_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    reminded_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class RefundOp(Operation, Base):
    __tablename__ = "refund_ops"
    __table_args__ = (UniqueConstraint("work_order_id", "purpose", "approval_id"),)

    payment_op_id: Mapped[int] = mapped_column(ForeignKey("payment_ops.id"), index=True)
    refund_id: Mapped[str | None] = mapped_column(String(128), unique=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_order_id: Mapped[int | None] = mapped_column(Integer, index=True)
    tool: Mapped[str] = mapped_column(String(40))
    allowed: Mapped[bool]
    reason: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(140), unique=True)
    work_order_id: Mapped[int] = mapped_column(ForeignKey("work_orders.id"))
    recipient: Mapped[int] = mapped_column(BigInteger)
    recipient_role: Mapped[str | None] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)
    delivered_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, index=True)
    next_attempt_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=now)
    delivery_uncertain_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    delivered_parts: Mapped[int] = mapped_column(default=0, server_default="0")
