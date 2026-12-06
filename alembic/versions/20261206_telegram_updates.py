"""Remember handled Telegram updates until their offset is acknowledged."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_telegram_updates"
down_revision = "20261206_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "handled_telegram_updates",
        sa.Column("bot_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("update_id", sa.BigInteger, primary_key=True, autoincrement=False),
    )


def downgrade() -> None:
    op.drop_table("handled_telegram_updates")
