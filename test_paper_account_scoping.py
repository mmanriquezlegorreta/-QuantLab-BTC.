from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from comun.base_datos import AccountNotInitializedError, Database, ValidationError
from api.main import create_app
from servicios.paper_trading import PaperTradingEngine
from servicios.risk_manager import RiskManager


PAPER_ACCOUNT = "paper_50000"


def test_named_account_is_isolated_and_uses_50000_for_risk_and_paper(tmp_path):
    db = Database(tmp_path / "accounts.sqlite")
    db.initialize()
    db.initialize_account(100_000)
    db.buy("BTCUSDT", 1, 100, account_id="default")
    legacy_before = db.get_account_summary(account_id="default")
    legacy_positions = db.list_open_positions(account_id="default")
    legacy_operations = db.list_operations(account_id="default")

    db.ensure_account(50_000, account_id=PAPER_ACCOUNT)
    db.ensure_account(50_000, account_id=PAPER_ACCOUNT)
    with pytest.raises(ValidationError):
        db.ensure_account(25_000, account_id=PAPER_ACCOUNT)

    risk = RiskManager(db, account_id=PAPER_ACCOUNT)
    paper = PaperTradingEngine(db, risk_manager=risk, account_id=PAPER_ACCOUNT)
    risk.set_emergency_mode("NORMAL")
    now = datetime.now(timezone.utc)
    db.record_market_update("BTCUSDT", 100, timestamp=now.isoformat(),
                            received_at=now.isoformat(), details={})
    signal_id = db.add_signal("BTCUSDT", "BUY", model="test",
                              details={"indicators": {"historical_volatility_20": 0.01}},
                              timestamp=now.isoformat())
    authorization = risk.evaluate_signal(signal_id, now=now)
    assert authorization["decision"] == "AUTHORIZED"
    assert authorization["values"]["initial_capital"] == pytest.approx(50_000)
    assert authorization["values"]["max_order_notional_usd"] == pytest.approx(10)
    assert authorization["values"]["authorized_notional"] == pytest.approx(10 / 1.01)

    result = paper.execute_authorization(authorization["risk_decision_id"], now=now)
    assert result["status"] == "EXECUTED"
    assert paper.status_snapshot()["account_id"] == PAPER_ACCOUNT
    assert db.get_account_summary(account_id=PAPER_ACCOUNT)["initial_capital"] == pytest.approx(50_000)
    assert db.get_position("BTCUSDT", account_id=PAPER_ACCOUNT) is not None
    assert len(db.list_operations(account_id=PAPER_ACCOUNT)) == 1

    assert db.get_account_summary(account_id="default") == legacy_before
    assert db.list_open_positions(account_id="default") == legacy_positions
    assert db.list_operations(account_id="default") == legacy_operations


def test_migration_assigns_existing_rows_to_default_and_keeps_daily_history(tmp_path):
    db = Database(tmp_path / "migration.sqlite")
    db.initialize()
    db.initialize_account(100_000)
    db.buy("BTCUSDT", 1, 100)
    with db.transaction() as conn:
        conn.execute("INSERT INTO risk_daily(utc_date,start_equity,updated_at) VALUES('2026-01-01',100000,'2026-01-01T00:00:00Z')")
    db.initialize()
    conn = db.connect()
    try:
        assert conn.execute("SELECT account_id FROM positions").fetchone()[0] == "default"
        assert conn.execute("SELECT account_id FROM risk_daily_accounts WHERE utc_date='2026-01-01'").fetchone()[0] == "default"
        assert conn.execute("SELECT COUNT(*) FROM risk_daily WHERE utc_date='2026-01-01'").fetchone()[0] == 1
    finally:
        conn.close()
    db.ensure_account(50_000, account_id=PAPER_ACCOUNT)
    db.buy("BTCUSDT", 2, 100, account_id=PAPER_ACCOUNT)
    assert db.get_position("BTCUSDT", account_id="default")["quantity"] == pytest.approx(1)
    assert db.get_position("BTCUSDT", account_id=PAPER_ACCOUNT)["quantity"] == pytest.approx(2)


def test_fastapi_autostarts_market_and_signal_once_but_not_paper(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "operator")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-only-password")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "market.lock"))

    class IsolatedMarket:
        def __init__(self):
            self.database = Database(tmp_path / "runtime.sqlite")
            self.connection_status = "stopped"
            self.last_connection_error = None
            self.symbols = []
            self.states = {}
            self.run_count = 0

        async def run_forever(self, stop_event):
            self.run_count += 1
            self.connection_status = "connected"
            await stop_event.wait()
            self.connection_status = "stopped"

        def status_snapshot(self):
            return {"connection_status": self.connection_status,
                    "symbols_subscribed": self.symbols, "symbols": {}}

    class IsolatedOllama:
        async def start_periodic_summaries(self): return {"running": True}
        async def stop_periodic_summaries(self): return {"running": False}

    market = IsolatedMarket()
    db = market.database
    app = create_app(db, market_engine=market, ollama_agent=IsolatedOllama(),
                     account_id=PAPER_ACCOUNT, account_initial_capital=50_000,
                     auto_start_engine=True)
    with TestClient(app) as client:
        assert client.get("/health").json()["engine"]["state"] == "running"
        assert market.run_count == 1
        assert client.get("/account").json()["initial_capital"] == pytest.approx(50_000)
        assert client.get("/account").json()["account_id"] == PAPER_ACCOUNT
        assert client.get("/paper/status", auth=("operator", "test-only-password")).json()["state"] == "stopped"
        started = client.post("/engine/start", auth=("operator", "test-only-password"))
        assert started.status_code == 200
        assert market.run_count == 1


def test_legacy_account_reads_remain_default_and_missing_named_account_fails(tmp_path):
    db = Database(tmp_path / "compat.sqlite")
    db.initialize()
    db.initialize_account(100_000)
    assert db.get_account_summary()["initial_capital"] == pytest.approx(100_000)
    with pytest.raises(AccountNotInitializedError):
        db.get_account_summary(account_id=PAPER_ACCOUNT)
