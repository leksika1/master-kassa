"""Persist notification delivery attempts and confirmed parts."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_delivery_attempts"
down_revision = "20261206_final_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column("delivery_uncertain_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notifications", sa.Column("delivered_parts", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("notifications", "delivered_parts")
    op.drop_column("notifications", "delivery_uncertain_at")
