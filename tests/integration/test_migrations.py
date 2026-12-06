from io import StringIO

import pytest
from alembic import command
from alembic.config import Config


@pytest.mark.parametrize("revisions", [
    "head",
    "20261205_core:head",
    "20261205_owner_qa:head",
    "20261206_final_review:head",
    "20261206_delivery_attempts:head",
    "20261206_access:head",
])
def test_generate_offline_upgrade_sql(monkeypatch, revisions):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres@localhost/master_kassa")
    output = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), revisions, sql=True)
    sql = output.getvalue()
    if revisions != "20261206_access:head":
        assert "CREATE TABLE digest_deliveries" in sql
        assert "INSERT INTO digest_deliveries" in sql
    assert "CREATE TABLE handled_telegram_updates" in sql
    assert "ADD COLUMN consent_reminder_at" in sql
    assert "CREATE INDEX ix_approvals_consent_reminder_at" in sql
    assert "COMMIT;" in sql
