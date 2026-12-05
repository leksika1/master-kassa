"""Store the provider-confirmed payment time."""

from alembic import op
import sqlalchemy as sa

revision = "20261205_owner_qa"
down_revision = "20261205_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_ops", sa.Column("provider_paid_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("payment_ops", "provider_paid_at")
