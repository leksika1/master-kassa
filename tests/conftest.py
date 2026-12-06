from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from master_kassa.codifier import Catalog, load_catalog
from master_kassa.db.models import Base
from master_kassa.db.session import Sessions, connect
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import Billing
from master_kassa.services.orders import Orders, bootstrap
from master_kassa.workers.poller import Poller

ROOT = Path(__file__).resolve().parents[1]
MASTER, CUSTOMER, OWNER = 101, 202, 303


@pytest.fixture(autouse=True)
def isolate_wall_clock_quiet_hours(monkeypatch):
    # Delivery tests that exercise quiet hours supply their own service clock.
    monkeypatch.setenv("QUIET_HOURS", "00:00-00:00")


@dataclass
class Core:
    sessions: Sessions
    catalog: Catalog
    guard: RulesGuard
    fake: FakeYooKassaMCP
    orders: Orders
    billing: Billing
    poller: Poller


@pytest.fixture
def core_action():
    return lambda actor, number, text="Подтверждаю": HumanAction(actor, number, f"test:{number}", text)


@pytest.fixture
def core_catalog():
    return load_catalog(ROOT / "codifiers" / "auto_service.yaml")


@pytest.fixture
def core_tmp_path(tmp_path):
    # Honors TMP/TEMP, so sandboxed runs can point it at a writable folder.
    return tmp_path


@pytest.fixture
async def core_db(core_tmp_path, core_catalog):
    url = f"sqlite+aiosqlite:///{(core_tmp_path / 'test.sqlite3').as_posix()}"
    engine, sessions = connect(url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        settings = SimpleNamespace(
            business_key="test", codifier_path=ROOT / "codifiers" / "auto_service.yaml",
            owner_tg_ids=[OWNER], master_tg_ids=[MASTER],
        )
        business = await bootstrap(sessions, settings, core_catalog)
        fake = FakeYooKassaMCP()
        guard = RulesGuard(sessions, fake)
        orders = Orders(sessions, business.id, core_catalog, EstimateParser())
        yield Core(sessions, core_catalog, guard, fake, orders, Billing(orders, guard),
                   Poller(sessions, guard, business.id))
    finally:
        await engine.dispose()
