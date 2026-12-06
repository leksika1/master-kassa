"""Separate unverified provider IDs from linked payment and invoice IDs."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_final_review"
down_revision = "20261205_owner_qa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_ops", sa.Column("candidate_provider_id", sa.String(128), nullable=True))
    op.execute(sa.text("""
        UPDATE payment_ops
        SET candidate_provider_id = CASE WHEN mode = 'invoice' THEN invoice_id ELSE payment_id END,
            payment_id = NULL, invoice_id = NULL
        WHERE status IN ('unknown', 'reserved') AND (payment_id IS NOT NULL OR invoice_id IS NOT NULL)
    """))


def downgrade() -> None:
    op.execute(sa.text("""
        LOCK TABLE payment_ops IN ACCESS EXCLUSIVE MODE;
    """))
    op.execute(sa.text("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM payment_ops WHERE candidate_provider_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Downgrade would lose candidate_provider_id; reconcile candidates first';
            END IF;
        END
        $$;
    """))
    op.drop_column("payment_ops", "candidate_provider_id")
