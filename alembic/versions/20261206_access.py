"""Record notification roles and keep owner delivery state out of the audit journal."""

from datetime import date, datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "20261206_access"
down_revision = "20261206_delivery_attempts"
branch_labels = None
depends_on = None

DIGEST = ("owner_digest", "owner_digest_attempt", "owner_digest_rejected", "owner_digest_unknown")
REJECTED = "owner_digest_rejected"
PARTICIPANT = "participant:"
VERIFIED = "owner_verified:"

audit = sa.table("audit_log", sa.column("id", sa.Integer), sa.column("tool", sa.String),
                 sa.column("allowed", sa.Boolean), sa.column("reason", sa.String),
                 sa.column("work_order_id", sa.Integer), sa.column("created_at", sa.DateTime(timezone=True)))
orders = sa.table("work_orders", sa.column("id", sa.Integer), sa.column("business_id", sa.Integer))
businesses = sa.table("businesses", sa.column("id", sa.Integer))


def upgrade() -> None:
    op.add_column("notifications", sa.Column("recipient_role", sa.String(8)))
    participants = op.create_table(
        "business_participants",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("business_id", sa.Integer, sa.ForeignKey("businesses.id"), nullable=False),
        sa.Column("tg_id", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("business_id", "tg_id"),
    )
    deliveries = op.create_table(
        "digest_deliveries",
        sa.Column("participant_id", sa.Integer, sa.ForeignKey("business_participants.id"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("state", sa.String(40), nullable=False),
        sa.Column("retry_at", sa.BigInteger),
    )
    connection = op.get_bind()
    business_ids = set(connection.scalars(sa.select(businesses.c.id)))
    members = {}
    states = {}
    rows = connection.execute(sa.select(audit, orders.c.business_id).outerjoin(
        orders, audit.c.work_order_id == orders.c.id,
    ).where(sa.or_(audit.c.tool.in_(DIGEST), sa.and_(audit.c.tool == "reconcile_payment",
                audit.c.reason.startswith(VERIFIED)))).order_by(audit.c.id)).all()
    for row in rows:
        reason = "participant_unavailable"
        try:
            if row.tool in DIGEST:
                business, actor, day, *retry = row.reason.split(":")
                business_id, tg_id, target_day = int(business), int(actor), date.fromisoformat(day)
                retry_at = int(retry[0]) if row.tool == REJECTED else None
            else:
                business_id, tg_id = row.business_id, int(row.reason.removeprefix(VERIFIED))
                target_day = None
            if business_id in business_ids:
                key = business_id, tg_id
                if key not in members:
                    members[key] = connection.execute(participants.insert().values(
                        business_id=business_id, tg_id=tg_id,
                    ).returning(participants.c.id)).scalar_one()
                member = members[key]
                if target_day is not None:
                    states[member, target_day] = {"participant_id": member, "day": target_day,
                                                   "state": row.tool, "retry_at": retry_at}
                reason = f"{PARTICIPANT}{member}" if row.tool in DIGEST else f"{VERIFIED}{PARTICIPANT}{member}"
        except (ValueError, IndexError):
            pass
        connection.execute(audit.update().where(audit.c.id == row.id).values(reason=reason))
    if states:
        connection.execute(deliveries.insert(), list(states.values()))


def downgrade() -> None:
    participants = sa.table("business_participants", sa.column("id", sa.Integer),
                            sa.column("business_id", sa.Integer), sa.column("tg_id", sa.BigInteger))
    deliveries = sa.table("digest_deliveries", sa.column("participant_id", sa.Integer),
                          sa.column("day", sa.Date), sa.column("state", sa.String), sa.column("retry_at", sa.BigInteger))
    connection = op.get_bind()
    rows = connection.execute(sa.select(deliveries, participants.c.business_id, participants.c.tg_id).join(
        participants, deliveries.c.participant_id == participants.c.id,
    )).all()
    for row in rows:
        key = f"{row.business_id}:{row.tg_id}:{row.day.isoformat()}"
        if row.state == REJECTED:
            key += f":{row.retry_at}"
        connection.execute(audit.insert().values(tool=row.state, allowed=row.state in DIGEST[:2], reason=key,
                                                  created_at=datetime.now(timezone.utc)))
    for member in connection.execute(sa.select(participants)).all():
        connection.execute(audit.update().where(audit.c.tool == "reconcile_payment",
                           audit.c.reason == f"{VERIFIED}{PARTICIPANT}{member.id}").values(
                               reason=f"{VERIFIED}{member.tg_id}"))
    op.drop_table("digest_deliveries")
    op.drop_table("business_participants")
    op.drop_column("notifications", "recipient_role")
