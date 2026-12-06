"""Persist the next extra-work consent reminder."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_consent_reminders"
down_revision = "20261206_telegram_updates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("consent_reminder_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_approvals_consent_reminder_at", "approvals", ["consent_reminder_at"],
        postgresql_where=sa.text("consent_reminder_at IS NOT NULL"),
    )
    op.execute("""
        UPDATE approvals AS draft
        SET consent_reminder_at = notice.delivered_at,
            details = (draft.details::jsonb ||
                       jsonb_build_object('consent_requested_at', notice.delivered_at))::json
        FROM notifications AS notice, work_orders AS work
        WHERE draft.type = 'extra_draft' AND draft.details->>'state' = 'awaiting'
          AND work.id = draft.work_order_id AND work.closed_at IS NULL AND work.status <> 'closed'
          AND notice.work_order_id = draft.work_order_id AND notice.kind = 'extra_work'
          AND notice.key LIKE draft.work_order_id || ':extra_work:offer:%'
          AND notice.delivered_at IS NOT NULL
          AND (notice.delivered_parts > 0 OR notice.data->>'message_id' IS NOT NULL)
          AND notice.data->>'offer' = draft.id || '.' || (draft.details->>'offer_version')
          AND NOT EXISTS (
              SELECT 1 FROM approvals AS reply
              WHERE reply.work_order_id = draft.work_order_id AND reply.type = 'client_extra'
                AND reply.details->>'draft_id' = draft.id::text
                AND reply.details->>'offer_version' = draft.details->>'offer_version'
          )
    """)


def downgrade() -> None:
    op.drop_index("ix_approvals_consent_reminder_at", table_name="approvals")
    op.drop_column("approvals", "consent_reminder_at")
