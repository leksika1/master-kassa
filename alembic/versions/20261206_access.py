"""Record notification roles and keep owner delivery state out of the audit journal."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_access"
down_revision = "20261206_delivery_attempts"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("notifications", sa.Column("recipient_role", sa.String(8)))
    op.create_table(
        "business_participants",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("business_id", sa.Integer, sa.ForeignKey("businesses.id"), nullable=False),
        sa.Column("tg_id", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("business_id", "tg_id"),
    )
    op.create_table(
        "digest_deliveries",
        sa.Column("participant_id", sa.Integer, sa.ForeignKey("business_participants.id"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("state", sa.String(40), nullable=False),
        sa.Column("retry_at", sa.BigInteger),
    )
    # Replay the journal in ID order so the last entry for each participant and day wins.
    op.execute("""
        DO $$
        DECLARE
            entry record;
            target_business integer;
            target_actor bigint;
            target_day date;
            retry_epoch bigint;
            member_id integer;
            new_reason text;
        BEGIN
            FOR entry IN
                SELECT a.id, a.tool, a.reason, w.business_id
                FROM audit_log AS a LEFT JOIN work_orders AS w ON w.id = a.work_order_id
                WHERE a.tool IN ('owner_digest', 'owner_digest_attempt', 'owner_digest_rejected', 'owner_digest_unknown')
                   OR (a.tool = 'reconcile_payment' AND starts_with(a.reason, 'owner_verified:'))
                ORDER BY a.id
            LOOP
                new_reason := 'participant_unavailable';
                BEGIN
                    target_day := NULL;
                    retry_epoch := NULL;
                    IF entry.tool = 'reconcile_payment' THEN
                        target_business := entry.business_id;
                        target_actor := substr(entry.reason, length('owner_verified:') + 1)::bigint;
                    ELSE
                        target_business := split_part(entry.reason, ':', 1)::integer;
                        target_actor := split_part(entry.reason, ':', 2)::bigint;
                        IF split_part(entry.reason, ':', 3) !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
                            RAISE invalid_datetime_format;
                        END IF;
                        target_day := split_part(entry.reason, ':', 3)::date;
                        IF entry.tool = 'owner_digest_rejected' THEN
                            retry_epoch := split_part(entry.reason, ':', 4)::bigint;
                        END IF;
                    END IF;
                    IF EXISTS (SELECT 1 FROM businesses WHERE id = target_business) THEN
                        INSERT INTO business_participants (business_id, tg_id)
                        VALUES (target_business, target_actor)
                        ON CONFLICT (business_id, tg_id) DO UPDATE SET tg_id = EXCLUDED.tg_id
                        RETURNING id INTO member_id;
                        new_reason := 'participant:' || member_id;
                        IF target_day IS NULL THEN
                            new_reason := 'owner_verified:' || new_reason;
                        ELSE
                            INSERT INTO digest_deliveries (participant_id, day, state, retry_at)
                            VALUES (member_id, target_day, entry.tool, retry_epoch)
                            ON CONFLICT (participant_id, day) DO UPDATE
                            SET state = EXCLUDED.state, retry_at = EXCLUDED.retry_at;
                        END IF;
                    END IF;
                EXCEPTION WHEN invalid_text_representation OR invalid_datetime_format
                               OR datetime_field_overflow OR numeric_value_out_of_range THEN
                    new_reason := 'participant_unavailable';
                END;
                UPDATE audit_log SET reason = new_reason WHERE id = entry.id;
            END LOOP;
        END
        $$;
    """)


def downgrade() -> None:
    op.execute("""
        INSERT INTO audit_log (tool, allowed, reason, created_at)
        SELECT d.state, d.state IN ('owner_digest', 'owner_digest_attempt'),
               concat(p.business_id, ':', p.tg_id, ':', to_char(d.day, 'YYYY-MM-DD'),
                      CASE WHEN d.state = 'owner_digest_rejected' THEN ':' || coalesce(d.retry_at::text, 'None') END),
               now()
        FROM digest_deliveries AS d JOIN business_participants AS p ON p.id = d.participant_id
    """)
    op.execute("""
        UPDATE audit_log AS a SET reason = 'owner_verified:' || p.tg_id
        FROM business_participants AS p
        WHERE a.tool = 'reconcile_payment' AND a.reason = 'owner_verified:' || 'participant:' || p.id
    """)
    op.drop_table("digest_deliveries")
    op.drop_table("business_participants")
    op.drop_column("notifications", "recipient_role")
