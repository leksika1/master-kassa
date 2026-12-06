import asyncio
from io import StringIO

import pytest
from alembic import command
from alembic.config import Config

from .postgres import ROOT, connect, database

pytestmark = pytest.mark.e2e


async def test_offline_upgrade_and_downgrade_preserve_digest_state(postgres_template, monkeypatch):
    admin_url, _ = postgres_template
    before_access = "20261206_delivery_attempts"
    async with database(admin_url) as (url, _):
        monkeypatch.setenv("DATABASE_URL", url)
        output = StringIO()
        config = Config(str(ROOT / "alembic.ini"), output_buffer=output)
        await asyncio.to_thread(command.upgrade, config, before_access)
        connection = await connect(url)
        try:
            await connection.execute("""
                INSERT INTO businesses
                    (id, key, name, codifier_file, tax_system_code, default_limit, owner_tg_ids, master_tg_ids)
                VALUES (7, 'test', 'Test service', 'test.yaml', 2, 0, '[303]', '[]');
                INSERT INTO audit_log (tool, allowed, reason, created_at) VALUES
                    ('owner_digest_attempt', true, '7:303:2026-12-05', now()),
                    ('owner_digest_rejected', false, '7:303:2026-12-05:1796500020', now()),
                    ('owner_digest', true, '7:303:2026-12-06', now()),
                    ('owner_digest', true, '7:303:2026-02-30', now()),
                    ('owner_digest', true, '8:303:2026-12-06', now());
            """)
            command.upgrade(config, f"{before_access}:head", sql=True)
            await connection.execute(output.getvalue())
            deliveries = await connection.fetch("""
                SELECT tg_id, day::text, state, retry_at
                FROM digest_deliveries JOIN business_participants ON id = participant_id ORDER BY day
            """)
            assert [tuple(row) for row in deliveries] == [
                (303, "2026-12-05", "owner_digest_rejected", 1796500020),
                (303, "2026-12-06", "owner_digest", None),
            ]
            assert await connection.fetchval(
                "SELECT count(*) FROM audit_log WHERE reason = 'participant_unavailable'",
            ) == 2
            output.seek(0)
            output.truncate()
            command.downgrade(config, f"head:{before_access}", sql=True)
            await connection.execute(output.getvalue())
            assert await connection.fetchval("SELECT version_num FROM alembic_version") == before_access
            assert await connection.fetchval(
                "SELECT count(*) FROM audit_log WHERE reason = '7:303:2026-12-05:1796500020'",
            ) == 1
        finally:
            await connection.close()
