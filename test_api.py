"""Pruebas de API con SQLite temporal y un MarketDataEngine simulado."""

import asyncio
import json
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from comun.base_datos import Database
import api.main as api_module
from api.main import create_app
from servicios.historical_data import HistoricalDataBackfiller
from servicios.alpaca_execution_ledger import AlpacaExecutionLedger
from servicios.market_data import MarketDataEngine, _WRAPPER_CLASS
from servicios.runtime_lock import MarketDataProcessLock
from servicios.signal_engine import SignalEngine


class FakeMarketEngine:
    def __init__(self, database):
        self.database = database
        self.connection_status = "stopped"
        self.last_connection_error = None
        self.symbols = ["BTCUSDT", "ETHUSDT"]
        self.states = {}
        self.run_count = 0

    async def run_forever(self, stop_event):
        self.run_count += 1
        self.connection_status = "subscribed"
        self.states = {
            symbol: {
                "symbol": symbol, "status": "connected", "connected": True,
                "last_price": price, "last_update_utc": datetime.now(timezone.utc).isoformat(),
                "received_at_utc": datetime.now(timezone.utc).isoformat(),
                "updates_per_second": 0.5, "last_error": None,
            }
            for symbol, price in (("BTCUSDT", 100.0), ("ETHUSDT", 50.0))
        }
        await stop_event.wait()
        self.connection_status = "stopped"
        self.states = {key: {**state, "status": "stopped", "connected": False}
                       for key, state in self.states.items()}

    def status_snapshot(self):
        return {
            "connection_status": self.connection_status,
            "last_connection_error": self.last_connection_error,
            "symbols_subscribed": self.symbols,
            "symbols": self.states,
        }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "engine.lock"))
    database = Database(tmp_path / "api_test.db")
    database.initialize()
    database.initialize_account(10_000)
    engine = FakeMarketEngine(database)
    app = create_app(database, engine, max_quote_age_seconds=5)
    with TestClient(app) as test_client:
        test_client.engine = engine
        test_client.database = database
        yield test_client


def _auth(client):
    return ("quantlab-test", "test-secret")


def test_alpaca_paper_read_only_routes_and_risk_context(tmp_path, monkeypatch):
    class FakeAlpacaAdapter:
        def get_account(self):
            return {"provider": "alpaca_paper", "environment": "PAPER", "crypto_status": "ACTIVE",
                    "cash": 50_000.0, "equity": 50_000.0, "buying_power": 100_000.0}
        def get_eligible_assets(self):
            return {"count": 9, "eligible_count": 9, "crypto_status": "ACTIVE", "assets": []}
        def get_positions(self): return []
        def get_orders(self, *, limit=20): return []
        def get_fills(self, *, limit=100): return []
        def get_portfolio(self):
            return {"account": self.get_account(), "assets": self.get_eligible_assets(),
                    "positions": {"count": 0, "items": []}, "orders": {"count": 0, "items": []},
                    "fills": {"count": 0, "items": []}, "ledger_source": "alpaca_paper_api",
                    "local_paper_ledger_separate": True}
        def get_risk_context(self):
            return {"usable_for_risk": True, "account_cash": 50_000.0, "account_equity": 50_000.0,
                    "risk_capital_limit": 50_000.0, "risk_available_cash": 50_000.0,
                    "risk_equity": 50_000.0, "buying_power_ignored": True}
        def close(self): pass

    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "alpaca.lock"))
    db = Database(tmp_path / "alpaca_api.sqlite")
    db.initialize()
    db.initialize_account(50_000, account_id="paper_50000")
    app = create_app(db, FakeMarketEngine(db), alpaca_adapter=FakeAlpacaAdapter(),
                     alpaca_execution_ledger=AlpacaExecutionLedger(tmp_path / "alpaca-sidecar.sqlite"),
                     account_id="paper_50000", alpaca_risk_authorization_enabled=True)
    with TestClient(app) as client:
        assert client.get("/alpaca/portfolio").status_code == 401
        result = client.get("/alpaca/portfolio", auth=_auth(client))
        assert result.status_code == 200
        payload = result.json()
        assert payload["account"]["environment"] == "PAPER"
        assert payload["account"]["cash"] == 50_000
        assert payload["local_paper_ledger_separate"] is True
        risk = client.get("/alpaca/risk-context", auth=_auth(client))
        assert risk.status_code == 200
        assert risk.json()["risk_capital_limit"] == 50_000
        assert risk.json()["risk_available_cash"] == 50_000
        assert risk.json()["buying_power_ignored"] is True
        for route in ("/alpaca/account", "/alpaca/assets", "/alpaca/positions",
                      "/alpaca/orders", "/alpaca/fills", "/alpaca/portfolio",
                      "/alpaca/risk-context", "/alpaca/risk-decisions"):
            assert app.openapi()["paths"][route].keys() == {"get"}
        assert db.get_account_summary(account_id="paper_50000")["initial_capital"] == 50_000
        status = client.get("/alpaca/execution/status", auth=_auth(client))
        assert status.status_code == 200
        assert status.json()["state"] == "stopped"
        assert status.json()["enabled_by_configuration"] is False
        assert status.json()["automatic_start_on_restart"] is False
        assert status.json()["risk_authorization_enabled"] is True
        assert status.json()["max_order_notional_usd"] == 10.0
        assert client.get("/alpaca/execution/orders", auth=_auth(client)).status_code == 200
        assert callable(app.state.runtime.signal_engine._alpaca_risk_evaluator)
        decisions = client.get("/alpaca/risk-decisions", auth=_auth(client))
        assert decisions.status_code == 200
        assert decisions.json() == {
            "ledger_source": "alpaca_paper_separate_sqlite", "count": 0, "decisions": []
        }
        start = client.post("/alpaca/execution/start", auth=_auth(client))
        assert start.status_code == 409
        assert start.json()["detail"] == "alpaca_execution_feature_flag_disabled"
        assert not (tmp_path / "alpaca-sidecar.sqlite").exists()


def test_alpaca_risk_authorization_is_opt_in_and_independent_of_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "alpaca-risk.lock"))
    monkeypatch.setenv("QUANTLAB_ALPACA_EXECUTION_ENABLED", "false")
    monkeypatch.delenv("QUANTLAB_ALPACA_RISK_AUTHORIZATION_ENABLED", raising=False)
    db = Database(tmp_path / "alpaca-risk.sqlite")
    db.initialize()
    app = create_app(db, FakeMarketEngine(db),
                     alpaca_execution_ledger=AlpacaExecutionLedger(tmp_path / "alpaca-risk-sidecar.sqlite"))
    assert app.state.runtime.signal_engine._alpaca_risk_evaluator is None
    with TestClient(app) as client:
        status = client.get("/alpaca/execution/status", auth=("quantlab-test", "test-secret"))
        assert status.status_code == 200
        assert status.json()["enabled_by_configuration"] is False
        assert status.json()["risk_authorization_enabled"] is False
    assert not (tmp_path / "alpaca-risk-sidecar.sqlite").exists()


def test_backfill_enabled_by_default_and_explicit_true(tmp_path, monkeypatch):
    monkeypatch.delenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", raising=False)
    default_app = create_app(Database(tmp_path / "backfill_default.sqlite"))
    assert isinstance(default_app.state.runtime.historical_backfiller, HistoricalDataBackfiller)
    assert default_app.state.runtime.historical_backfiller.target_candles == 500

    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "true")
    enabled_app = create_app(Database(tmp_path / "backfill_true.sqlite"))
    assert isinstance(enabled_app.state.runtime.historical_backfiller, HistoricalDataBackfiller)


def test_backfill_false_neither_constructs_nor_keeps_injected_backfiller(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "false")

    class ForbiddenConstructor:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("la retrocarga no debe construirse cuando está deshabilitada")

    class InjectedBackfiller:
        started = False
        async def run_after_discovery(self, _stop_event):
            self.started = True

    injected = InjectedBackfiller()
    monkeypatch.setattr(api_module, "HistoricalDataBackfiller", ForbiddenConstructor)
    app = create_app(Database(tmp_path / "backfill_disabled.sqlite"),
                     historical_backfiller=injected)
    assert app.state.runtime.historical_backfiller is None
    assert injected.started is False


def test_invalid_backfill_setting_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "sometimes")
    with pytest.raises(ValueError, match="debe ser true o false"):
        create_app(Database(tmp_path / "invalid_backfill.sqlite"))


def test_health_docs_and_market_endpoints(client):
    assert client.get("/health").json()["database"] == "ok"
    assert client.get("/health").json()["control_auth"] == "configured"
    assert client.get("/openapi.json").status_code == 200
    assets = client.get("/market/assets").json()
    assert assets["count"] == 2  # pares simulados configurados, todavía desconectados
    assert all(asset["connected"] is False for asset in assets["assets"])
    assert client.get("/market/status").json()["connection_status"] == "stopped"


def test_control_requires_basic_auth_and_singletons_engine(client):
    assert client.post("/engine/start").status_code == 401
    first = client.post("/engine/start", auth=_auth(client))
    assert first.status_code == 200
    second = client.post("/engine/start", auth=_auth(client))
    assert second.status_code == 200
    assert client.engine.run_count == 1
    paused = client.post("/engine/pause", auth=_auth(client))
    assert paused.json()["state"] == "paused"
    assert client.engine.connection_status == "subscribed"
    resumed = client.post("/engine/start", auth=_auth(client))
    assert resumed.json()["state"] == "running"
    assert client.engine.run_count == 1
    stopped = client.post("/engine/stop", auth=_auth(client))
    assert stopped.json()["state"] == "stopped"
    assert client.engine.connection_status == "stopped"


def test_control_auth_distinguishes_unconfigured_from_invalid_password(client, monkeypatch):
    monkeypatch.delenv("QUANTLAB_API_USERNAME", raising=False)
    monkeypatch.delenv("QUANTLAB_API_PASSWORD", raising=False)
    assert client.get("/health").json()["control_auth"] == "unconfigured"
    missing = client.post("/paper/start", auth=("operator", "not-a-real-password"))
    assert missing.status_code == 503
    assert missing.json()["detail"] == "autenticación de control no configurada"

    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    invalid = client.post("/paper/start", auth=("quantlab-test", "wrong-password"))
    assert invalid.status_code == 401
    assert invalid.json()["detail"] == "credenciales inválidas"


def test_engine_start_rejects_a_second_process_owner(tmp_path, monkeypatch):
    lock_path = tmp_path / "shared-engine.lock"
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(lock_path))
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    owner = MarketDataProcessLock(lock_path)
    owner.acquire()

    class NoopOllama:
        async def start_periodic_summaries(self): return {"running": True}
        async def stop_periodic_summaries(self): return {"running": False}

    database = Database(tmp_path / "lock_test.sqlite")
    engine = FakeMarketEngine(database)
    app = create_app(database, engine, ollama_agent=NoopOllama())
    try:
        with TestClient(app) as client:
            response = client.post("/engine/start", auth=("quantlab-test", "test-secret"))
            assert response.status_code == 409
            assert "otro proceso" in response.json()["detail"]
            assert engine.run_count == 0
    finally:
        owner.release()


def test_fastapi_loads_persistent_auth_file_before_handling_controls(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "QUANTLAB_API_USERNAME=file-operator\n"
        "QUANTLAB_API_PASSWORD='long fixture password'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("QUANTLAB_ENV_FILE", str(env_file))
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "auth-engine.lock"))
    monkeypatch.delenv("QUANTLAB_API_USERNAME", raising=False)
    monkeypatch.delenv("QUANTLAB_API_PASSWORD", raising=False)

    class NoopOllama:
        async def start_periodic_summaries(self): return {"running": True}
        async def stop_periodic_summaries(self): return {"running": False}

    database = Database(tmp_path / "auth_file.sqlite")
    app = create_app(database, FakeMarketEngine(database), ollama_agent=NoopOllama())
    with TestClient(app) as client:
        assert client.get("/health").json()["control_auth"] == "configured"
        response = client.post("/engine/pause", auth=("file-operator", "long fixture password"))
        assert response.status_code == 409  # Authenticated; engine remains stopped.


def test_browser_session_uses_httponly_cookie_and_logout_invalidates_it(client):
    login = client.post("/auth/session", auth=_auth(client))
    assert login.status_code == 200
    assert login.json()["username"] == "quantlab-test"
    set_cookie = login.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie

    current = client.get("/auth/session")
    assert current.status_code == 200
    assert current.json()["authenticated"] is True
    assert client.post("/engine/pause").status_code == 403
    # Cookie session reaches the control dependency; paused engine still returns 409.
    assert client.post("/engine/pause", headers={"Origin": "http://127.0.0.1:5173"}).status_code == 409

    assert client.delete("/auth/session", headers={"Origin": "http://127.0.0.1:5173"}).status_code == 200
    assert client.get("/auth/session").status_code == 401


def test_authenticated_start_discovers_persists_assets_and_owns_one_websocket(tmp_path, monkeypatch):
    """Integra FastAPI con los motores reales y un REST/WS de prueba aislado."""
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")
    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "false")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "engine.lock"))

    catalog = []
    tickers = []
    for index in range(26):
        base = f"FIXTURE{index:02d}"
        symbol = f"{base}USDT"
        catalog.append({
            "symbol": symbol,
            "baseAsset": base,
            "quoteAsset": "USDT",
            "status": "ENABLED",
            "isSpotTradingAllowed": True,
            "tradeSideType": "1",
        })
        tickers.append({
            "symbol": symbol,
            "lastPrice": "10",
            "volume": "2000000",
            "quoteVolume": str(2_000_000 + index),
        })

    rest_calls = []
    def fixture_rest(url):
        rest_calls.append(url)
        return {"symbols": catalog} if url.endswith("exchangeInfo") else tickers

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    minute_start = now_ms // 60_000 * 60
    wrapper = _WRAPPER_CLASS()
    wrapper.channel = "spot@public.kline.v3.api.pb@FIXTURE00USDT@Min1"
    wrapper.symbol = "FIXTURE00USDT"
    wrapper.sendTime = now_ms
    kline = wrapper.publicSpotKline
    kline.interval = "Min1"
    kline.windowStart = minute_start
    kline.windowEnd = minute_start + 60
    kline.openingPrice = "10"
    kline.closingPrice = "10.5"
    kline.highestPrice = "10.5"
    kline.lowestPrice = "10"
    kline.volume = "12"
    kline.amount = "126"
    fixture_frame = wrapper.SerializeToString()

    class FixtureSocket:
        def __init__(self):
            self.sent = []
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            self.closed = True

        async def send(self, payload):
            self.sent.append(json.loads(payload))

        async def close(self):
            self.closed = True

        async def __aiter__(self):
            yield fixture_frame
            await asyncio.Event().wait()

    sockets = []
    def fixture_connector(*_args, **_kwargs):
        socket = FixtureSocket()
        sockets.append(socket)
        return socket

    database = Database(tmp_path / "fastapi_market_start.sqlite")
    database.initialize()
    database.initialize_account(10_000)
    market = MarketDataEngine(
        database,
        rest_json=fixture_rest,
        websocket_connector=fixture_connector,
        heartbeat_interval_seconds=60,
        stale_after_seconds=30,
    )
    signal_engine = SignalEngine(database, analysis_interval_seconds=0.05)

    class IsolatedOllama:
        async def start_periodic_summaries(self):
            return {"running": True}
        async def stop_periodic_summaries(self):
            return {"running": False}

    class BackfillMustNotRun:
        started = False
        async def run_after_discovery(self, _stop_event):
            self.started = True

    backfiller = BackfillMustNotRun()

    app = create_app(database, market_engine=market, signal_engine=signal_engine,
                     historical_backfiller=backfiller,
                     ollama_agent=IsolatedOllama())
    with TestClient(app) as test_client:
        assert test_client.app.state.runtime.historical_backfiller is None
        auth = ("quantlab-test", "test-secret")
        assert test_client.post("/engine/start").status_code == 401
        assert test_client.post("/engine/start", auth=auth).status_code == 200
        # Un segundo start es idempotente: un único runtime, socket y descubrimiento.
        assert test_client.post("/engine/start", auth=auth).status_code == 200

        deadline = time.monotonic() + 3
        latest = {}
        while time.monotonic() < deadline:
            status = test_client.get("/market/status").json()
            latest = database.get_latest_market_prices(["FIXTURE00USDT"])
            if (status["connection_status"] == "connected"
                    and signal_engine.state == "running"
                    and "FIXTURE00USDT" in latest):
                break
            time.sleep(0.01)

        assert status["connection_status"] == "connected"
        assert len(status["symbols_subscribed"]) == 26
        assert len(set(status["symbols_subscribed"])) == 26
        assert signal_engine.state == "running"
        assert len(sockets) == 1
        assert len(rest_calls) == 2
        assert len(sockets[0].sent[0]["params"]) == 26

        universe = database.get_market_selection()
        assert len(universe) == 26
        assert all(row["selected"] for row in universe)
        latest = database.get_latest_market_prices(["FIXTURE00USDT"])
        assert latest["FIXTURE00USDT"]["price"] == pytest.approx(10.5)

        assets = test_client.get("/market/assets").json()
        assert assets["count"] == 26
        fixture_asset = next(row for row in assets["assets"]
                             if row["symbol"] == "FIXTURE00USDT")
        assert fixture_asset["price"] == pytest.approx(10.5)
        assert fixture_asset["connected"] is True

        paused = test_client.post("/engine/pause", auth=auth)
        assert paused.status_code == 200
        assert paused.json()["state"] == "paused"
        assert market.connection_status == "connected"  # pausa decisiones; conserva WS

        stopped = test_client.post("/engine/stop", auth=auth)
        assert stopped.status_code == 200
        assert stopped.json()["state"] == "stopped"
        assert market.connection_status == "stopped"
        assert signal_engine.state == "stopped"
        assert sockets[0].closed is True
        assert len(sockets) == 1
        assert backfiller.started is False


def test_assets_expose_freshness_and_stale_quotes(client):
    engine = client.engine
    engine.symbols = ["BTCUSDT", "ETHUSDT"]
    fresh = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    stale = "2020-01-01T00:00:00Z"
    client.database.record_market_update(
        "BTCUSDT", 100, timestamp=fresh, received_at=fresh,
        details={"status": "connected", "connected": True, "updates_per_second": 2.0},
    )
    client.database.record_market_update(
        "ETHUSDT", 50, timestamp=stale, received_at=stale,
        details={"status": "connected", "connected": True, "updates_per_second": 1.0},
    )
    engine.states = {
        symbol: {"status": "connected", "connected": True, "updates_per_second": rate}
        for symbol, rate in (("BTCUSDT", 2.0), ("ETHUSDT", 1.0))
    }
    data = client.get("/market/assets").json()["assets"]
    assert data[0]["quote_fresh"] is True
    assert data[0]["updates_per_second"] == 2.0
    assert data[1]["quote_fresh"] is False
    assert data[1]["quote_status"] == "stale"


def test_market_assets_expose_quality_and_interval_metrics(client):
    client.engine.symbols = ["BTCUSDT"]
    client.engine.states = {"BTCUSDT": {
        "status": "low_activity", "connected": False,
        "data_quality_status": "LOW_ACTIVITY",
        "data_quality_reason": "intervalo_largo_con_actividad_confirmada",
        "transport_connected": True, "subscription_status": "acknowledged",
        "last_update_age_seconds": 12.0, "average_interval_seconds": 11.5,
        "median_interval_seconds": 10.0, "p95_interval_seconds": 15.0,
        "p99_interval_seconds": 16.0, "max_interval_seconds": 17.0,
        "frame_count_window": 8, "updates_per_second": 0.1,
    }}
    payload = client.get("/market/assets").json()["assets"][0]
    assert payload["data_quality_status"] == "LOW_ACTIVITY"
    assert payload["transport_connected"] is True
    assert payload["subscription_status"] == "acknowledged"
    assert payload["average_interval_seconds"] == 11.5
    assert payload["frame_count_window"] == 8


def test_account_positions_operations_and_signals_use_persistent_database(client):
    db = client.database
    db.buy("BTCUSDT", 0.5, 100)
    db.sell("BTCUSDT", 0.1, 110)
    db.add_signal("BTCUSDT", "HOLD", prediction=101.0, model="unit-test",
                  details={"source": "test"})

    account = client.get("/account").json()
    assert account["cash"] == pytest.approx(9_961)
    assert account["invested"] == pytest.approx(40)
    assert client.get("/positions").json()["count"] == 1
    ops = client.get("/operations?limit=1").json()
    assert ops["count"] == 1
    assert ops["operations"][0]["side"] == "SELL"
    signals = client.get("/signals").json()
    assert signals["count"] == 1
    assert signals["signals"][0]["details"] == {"source": "test"}


def test_signals_endpoint_paginates_filters_and_sorts_on_sqlite(client):
    db = client.database
    for index in range(30):
        symbol = "BTCUSDT" if index % 2 == 0 else "ETHUSDT"
        side = ("BUY", "SELL", "HOLD")[index % 3]
        db.add_signal(symbol, side, model="technical_v1" if index < 20 else "legacy",
                      details={"price": 100 + index, "reason": "cross confirmed" if side == "BUY" else "filter"},
                      timestamp=f"2026-11-{1 + index // 10:02d}T00:{index % 60:02d}:00Z")

    page = client.get("/signals?limit=10&offset=10&sort_by=symbol&sort_dir=asc")
    assert page.status_code == 200
    payload = page.json()
    assert payload["count"] == 10
    assert payload["total"] == 30
    assert payload["offset"] == 10
    assert payload["has_more"] is True
    assert [row["symbol"] for row in payload["signals"]] == sorted(row["symbol"] for row in payload["signals"])

    filtered = client.get(
        "/signals?limit=25&symbol=BTCUSDT&signal=BUY&strategy=technical_v1&"
        "price=1&reason=cross&status=PENDING&date_from=2026-11-01&date_to=2026-11-03"
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] > 0
    assert all(row["symbol"] == "BTCUSDT" and row["signal"] == "BUY" for row in filtered.json()["signals"])
    assert all(row["risk_decision"] is None for row in filtered.json()["signals"])
    assert client.get("/signals?limit=20").status_code == 422


def test_signal_indicators_endpoint_returns_latest_persisted_engine_values(client):
    db = client.database
    db.add_signal("ETHUSDT", "BUY", model="technical_v1", timestamp="2026-11-27T12:00:00Z",
                  details={"interval": "Min1", "price": 3500.5,
                           "candle_timestamp": "2026-11-27T12:00:00Z", "reason": "real engine output",
                           "indicators": {"sma_20": 3490.0, "ema_9": 3501.0, "ema_21": 3498.0,
                                          "rsi_14": 58.2, "historical_volatility_20": 0.012,
                                          "momentum_10": 0.003}})
    db.add_signal("ETHUSDT", "HOLD", model="technical_v1", timestamp="2026-11-27T12:01:00Z",
                  details={"interval": "Min1", "price": 3502,
                           "candle_timestamp": "2026-11-27T12:01:00Z", "reason": "latest persisted",
                           "indicators": {"sma_20": 3491.0, "ema_9": 3502.0, "ema_21": 3499.0,
                                          "rsi_14": 59.0, "historical_volatility_20": 0.011,
                                          "momentum_10": 0.004}})
    response = client.get("/signals/indicators?symbol=ETHUSDT")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "persisted_signal_engine_output"
    assert payload["count"] == 1
    snapshot = payload["indicators"][0]
    assert snapshot["symbol"] == "ETHUSDT"
    assert snapshot["interval"] == "Min1"
    assert snapshot["candle_timestamp"] == "2026-11-27T12:01:00Z"
    assert snapshot["price"] == 3502
    assert snapshot["indicators"]["sma_20"] == 3491


def test_signal_indicator_history_uses_only_closed_candles_and_persisted_values(client):
    db = client.database
    start = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
    for index, close in enumerate((100.0, 101.0, 99.5)):
        candle_start = start.replace(minute=index).isoformat().replace("+00:00", "Z")
        db.add_candle("BTCUSDT", "Min1", candle_start, close, close + 1, close - 1,
                      close, 12 + index, closed=True, source="fixture")
        if index != 1:
            candle_close = (start.replace(minute=index).timestamp() + 60)
            close_stamp = datetime.fromtimestamp(candle_close, timezone.utc).isoformat().replace("+00:00", "Z")
            db.add_signal("BTCUSDT", "HOLD", model="technical_v1", timestamp=close_stamp,
                          details={"interval": "Min1", "candle_timestamp": close_stamp,
                                   "indicators": {"sma_20": 98.0 + index,
                                                  "ema_9": 99.0 + index,
                                                  "ema_21": 97.0 + index}})
    # Another interval is advertised only because a real closed candle exists for it.
    db.add_candle("BTCUSDT", "Min5", "2026-11-27T11:55:00Z", 98, 102, 97, 101, 35,
                  closed=True, source="fixture")

    response = client.get("/signals/indicators/history?symbol=BTCUSDT&interval=Min1&limit=10")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available_intervals"] == ["Min1", "Min5"]
    assert payload["interval"] == "Min1"
    assert len(payload["candles"]) == 3
    assert all(candle["closed"] for candle in payload["candles"])
    assert payload["candles"][0]["close"] == 100
    assert payload["candles"][0]["indicators"]["sma_20"] == 98
    assert payload["candles"][1]["indicators"] == {}
    assert payload["candles"][2]["indicators"]["ema_9"] == 101

    unavailable = client.get("/signals/indicators/history?symbol=BTCUSDT&interval=Min15")
    assert unavailable.status_code == 422


def test_pause_requires_running_engine(client):
    response = client.post("/engine/pause", auth=_auth(client))
    assert response.status_code == 409


def test_risk_emergency_switch_is_persistent_and_control_is_authenticated(client):
    initial = client.get("/risk/status").json()["emergency_stop"]
    assert initial["mode"] == "BLOCK_BUYS"
    assert initial["enabled"] is True
    paper_status = client.get("/paper/status", auth=_auth(client)).json()["emergency_mode"]
    assert paper_status == initial
    assert client.post("/risk/emergency-stop", json={"enabled": True}).status_code == 401
    response = client.post("/risk/emergency-stop", auth=_auth(client),
                           json={"enabled": True, "reason": "operator test"})
    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert client.get("/risk/status").json()["emergency_stop"]["reason"] == "operator test"

    for mode in ("BLOCK_BUYS", "NORMAL", "HALT_ALL"):
        updated = client.post("/risk/emergency-mode", auth=_auth(client),
                              json={"mode": mode, "reason": "homologation test"})
        assert updated.status_code == 200
        risk_mode = client.get("/risk/status").json()["emergency_stop"]
        paper_mode = client.get("/paper/status", auth=_auth(client)).json()["emergency_mode"]
        assert risk_mode["mode"] == paper_mode["mode"] == mode
        assert risk_mode == paper_mode


def test_paper_endpoints_are_protected_and_engine_lifecycle_is_singleton(client):
    assert client.get("/paper/status").status_code == 401  # control auth not supplied
    auth = _auth(client)
    assert client.get("/paper/status", auth=auth).json()["state"] == "stopped"
    assert client.get("/paper/executions", auth=auth).status_code == 200
    assert client.get("/paper/positions", auth=auth).status_code == 200
    assert client.get("/paper/operations", auth=auth).status_code == 200
    assert client.post("/paper/start", auth=auth).json()["running"] is True
    assert client.post("/paper/start", auth=auth).json()["running"] is True
    assert client.post("/paper/pause", auth=auth).json()["state"] == "paused"
    assert client.post("/paper/stop", auth=auth).json()["state"] == "stopped"


def test_ai_analysis_endpoints_are_protected_and_consultative(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "quantlab-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "test-secret")

    class FakeOllama:
        async def start_periodic_summaries(self): return {"running": True}
        async def stop_periodic_summaries(self): return {"running": False}
        async def status(self): return {"status": "available", "model": "test"}
        async def analyze_market(self): return {"status": "ok", "task": "market"}
        async def analyze_portfolio(self): return {"status": "ok", "task": "portfolio"}
        async def analyze_question(self, question): return {"status": "ok", "question": question}
        async def analyze_decisions(self, limit): return {"status": "ok", "limit": limit}
        async def analyze_signal(self, signal_id): return {"status": "ok", "signal_id": signal_id}

    database = Database(tmp_path / "ai_api.sqlite")
    database.initialize()
    app = create_app(database, ollama_agent=FakeOllama())
    with TestClient(app) as tc:
        assert tc.get("/ai/status").status_code == 401
        auth = ("quantlab-test", "test-secret")
        assert tc.get("/ai/status", auth=auth).json()["status"] == "available"
        assert tc.post("/ai/analyze/market", auth=auth).json()["task"] == "market"
        assert tc.post("/ai/analyze/portfolio", auth=auth).json()["task"] == "portfolio"
        assert tc.post("/ai/ask", auth=auth, json={"question": "estado"}).json()["question"] == "estado"
        assert tc.post("/ai/analyze/decisions", auth=auth).status_code == 200
        assert tc.post("/ai/analyze/signal/7", auth=auth).json()["signal_id"] == 7
