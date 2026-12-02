"""Autotrading E2E con motores reales y fixtures locales; nunca usa MEXC real."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from comun.base_datos import Database
from servicios.alpaca_execution_ledger import AlpacaExecutionLedger
from servicios.market_data import MarketDataEngine, _WRAPPER_CLASS
from servicios.paper_trading import PaperTradingConfig, PaperTradingEngine
from servicios.risk_manager import RiskManager
from servicios.signal_engine import SignalEngine, evaluate_signal


# Cierres sintéticos elegidos para producir los cruces definidos por la
# estrategia actual. No son observaciones ni datos descargados de un exchange.
BUY_CLOSES_FIXTURE = [
    100.0, 100.27676928, 100.39170432, 100.15351599, 100.39292143,
    100.13335783, 100.30610312, 99.74904682, 99.84946312, 100.25785309,
    100.41967299, 99.91061722, 99.58992904, 99.6771939, 99.83240429,
    100.41423268, 99.94538135, 99.85316412, 100.09128996, 99.90243142,
    100.08104308, 101.15718367,
]
SELL_CLOSES_FIXTURE = [
    100.0, 100.10439553, 99.97002203, 100.06307668, 100.48495896,
    100.31028996, 100.29773878, 100.14047488, 100.26148754, 100.50114354,
    100.47588537, 101.18204062, 101.31990138, 100.99951974, 100.70535094,
    100.59335488, 100.6647168, 100.63527413, 100.60229163, 100.14647319,
    100.44824118, 99.37320823,
]
FIXTURE_SOURCE = "test_fixture_synthetic_not_exchange_data"


def _utc_minute(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_closed_candles(db: Database, symbol: str, closes: list[float], last_start: int) -> None:
    assert len(closes) == 22
    for index, close in enumerate(closes):
        start = last_start - (len(closes) - 1 - index) * 60
        db.add_candle(
            symbol, "Min1", _utc_minute(start), close, close, close, close, 10.0,
            closed=True, source=FIXTURE_SOURCE,
        )


def _market_frame(symbol: str, price: float, send_time_ms: int) -> bytes:
    wrapper = _WRAPPER_CLASS()
    wrapper.channel = f"spot@public.kline.v3.api.pb@{symbol}@Min1"
    wrapper.symbol = symbol
    wrapper.sendTime = send_time_ms
    kline = wrapper.publicSpotKline
    kline.interval = "Min1"
    kline.windowStart = send_time_ms // 60_000 * 60
    kline.windowEnd = kline.windowStart + 60
    kline.openingPrice = str(price)
    kline.closingPrice = str(price)
    kline.highestPrice = str(price)
    kline.lowestPrice = str(price)
    kline.volume = "12"
    kline.amount = str(price * 12)
    return wrapper.SerializeToString()


def _fixture_catalog():
    bases = ["BTC", "ETH", "HOLDCOIN"] + [f"FIXTURE{i:02d}" for i in range(22)]
    symbols = []
    tickers = []
    for index, base in enumerate(bases):
        symbol = f"{base}USDT"
        symbols.append({
            "symbol": symbol, "baseAsset": base, "quoteAsset": "USDT",
            "status": "ENABLED", "isSpotTradingAllowed": True, "tradeSideType": "1",
        })
        tickers.append({
            "symbol": symbol, "lastPrice": "100", "volume": "3000000",
            "quoteVolume": str(3_000_000 + index),
        })
    return {"symbols": symbols}, tickers


def _wait_until(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("se agotó el tiempo esperando al ciclo automático")


def test_signal_risk_paper_poller_runs_buy_sell_and_recovers(tmp_path, monkeypatch):
    """Prueba el poller real con MEXC simulado, DB temporal y finanzas aisladas."""
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "autotrading-fixture")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "fixture-secret")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "autotrading-engine.lock"))
    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "false")

    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    current_minute = now_ms // 60_000 * 60
    last_closed_start = current_minute - 60

    assert evaluate_signal(BUY_CLOSES_FIXTURE).signal == "BUY"
    assert evaluate_signal(SELL_CLOSES_FIXTURE).signal == "SELL"
    assert evaluate_signal([10.0] * 22).signal == "HOLD"

    db = Database(tmp_path / "autotrading_e2e.sqlite")
    db.initialize()
    db.initialize_account(100_000.0)
    risk = RiskManager(db)
    risk.set_emergency_mode("NORMAL", reason=FIXTURE_SOURCE)
    # La posición inicial es un fixture necesario para que la estrategia pueda
    # producir una SELL válida. Se crea solo en esta SQLite temporal.
    db.buy("ETHUSDT", 1.0, 100.0, 0.0, metadata={"fixture": FIXTURE_SOURCE})

    # Give risk evaluation a fresh fixture quote while the isolated websocket
    # performs discovery and delivers its first frame. This removes a startup
    # scheduling race without changing production strategy or risk rules.
    seed_timestamp = (now - timedelta(seconds=1)).isoformat()
    for symbol, price in (("BTCUSDT", BUY_CLOSES_FIXTURE[-1]),
                          ("ETHUSDT", SELL_CLOSES_FIXTURE[-1]),
                          ("HOLDCOINUSDT", 10.0)):
        db.record_market_update(symbol, price, timestamp=seed_timestamp,
                                received_at=seed_timestamp,
                                details={"fixture": FIXTURE_SOURCE,
                                         "data_quality_status": "FRESH"})

    _seed_closed_candles(db, "BTCUSDT", BUY_CLOSES_FIXTURE, last_closed_start)
    _seed_closed_candles(db, "ETHUSDT", SELL_CLOSES_FIXTURE, last_closed_start)
    _seed_closed_candles(db, "HOLDCOINUSDT", [10.0] * 22, last_closed_start)

    exchange_info, tickers = _fixture_catalog()
    def fixture_rest(url):
        return exchange_info if url.endswith("exchangeInfo") else tickers

    fixture_frames = [
        _market_frame("BTCUSDT", BUY_CLOSES_FIXTURE[-1], now_ms),
        _market_frame("ETHUSDT", SELL_CLOSES_FIXTURE[-1], now_ms),
        _market_frame("HOLDCOINUSDT", 10.0, now_ms),
    ]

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
            for frame in fixture_frames:
                yield frame
            await asyncio.Event().wait()

    sockets = []
    def fixture_connector(*_args, **_kwargs):
        socket = FixtureSocket()
        sockets.append(socket)
        return socket

    market = MarketDataEngine(
        db, rest_json=fixture_rest, websocket_connector=fixture_connector,
        heartbeat_interval_seconds=60, stale_after_seconds=20,
    )
    signal_engine = SignalEngine(db, risk_manager=risk, analysis_interval_seconds=0.05)
    paper = PaperTradingEngine(
        db, risk_manager=risk,
        config=PaperTradingConfig(poll_interval_seconds=0.05),
    )

    class IsolatedOllama:
        async def start_periodic_summaries(self): return {"running": True}
        async def stop_periodic_summaries(self): return {"running": False}

    class NoNetworkAlpacaAdapter:
        """Hace fallar de forma explícita cualquier petición del fixture a Alpaca."""
        def __init__(self):
            self.calls = 0

        def _unexpected_request(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("la prueba local no debe consultar Alpaca")

        get_account = _unexpected_request
        get_eligible_assets = _unexpected_request
        get_risk_context = _unexpected_request
        get_latest_crypto_quotes = _unexpected_request

        def close(self):
            pass

    alpaca_adapter = NoNetworkAlpacaAdapter()
    alpaca_ledger = AlpacaExecutionLedger(tmp_path / "alpaca_paper_ledger.sqlite")

    app = create_app(
        db, market_engine=market, signal_engine=signal_engine, risk_manager=risk,
        paper_engine=paper, ollama_agent=IsolatedOllama(),
        # Esta prueba valida el flujo local RM → Paper. No debe heredar el
        # opt-in Alpaca del .env del desarrollador, que enruta decisiones a su
        # ledger independiente y deja vacío risk_decisions local.
        alpaca_risk_authorization_enabled=False,
        alpaca_execution_enabled=False,
        alpaca_adapter=alpaca_adapter,
        alpaca_execution_ledger=alpaca_ledger,
    )
    auth = ("autotrading-fixture", "fixture-secret")

    with TestClient(app) as client:
        # FastAPI no inicia Paper automáticamente.
        assert client.get("/paper/status", auth=auth).json()["state"] == "stopped"
        assert client.get("/health").json()["engine"]["state"] == "stopped"

        assert client.post("/engine/start", auth=auth).status_code == 200
        def ready():
            found_decisions = risk.list_decisions(limit=100)
            found_signals = db.list_signals(limit=100)
            symbols = {row["symbol"] for row in found_signals}
            if (len(found_decisions) >= 2
                    and {"BTCUSDT", "ETHUSDT", "HOLDCOINUSDT"}.issubset(symbols)):
                return found_decisions, found_signals
            return None

        decisions, signals = _wait_until(ready)
        by_symbol = {row["symbol"]: row for row in decisions}
        assert by_symbol["BTCUSDT"]["original_signal"] == "BUY"
        assert by_symbol["BTCUSDT"]["decision"] == "AUTHORIZED"
        assert by_symbol["ETHUSDT"]["original_signal"] == "SELL"
        assert by_symbol["ETHUSDT"]["decision"] == "AUTHORIZED"

        signals = {row["symbol"]: row for row in signals}
        assert signals["BTCUSDT"]["signal"] == "BUY"
        assert signals["ETHUSDT"]["signal"] == "SELL"
        assert signals["HOLDCOINUSDT"]["signal"] == "HOLD"
        assert len(risk.list_decisions(limit=100)) == 2  # HOLD nunca se autoriza
        pending = db.list_pending_risk_authorizations()
        assert {row["symbol"] for row in pending} == {"BTCUSDT", "ETHUSDT"}

        assets = client.get("/market/assets").json()
        assert assets["count"] == 25
        assert client.get("/market/status").json()["connection_status"] == "connected"
        assert len(sockets) == 1

        # El usuario activa Paper explícitamente; el poller consume la cola.
        assert client.post("/paper/start", auth=auth).status_code == 200
        assert client.post("/paper/start", auth=auth).status_code == 200
        executions = _wait_until(lambda: (
            rows if len(rows := db.list_paper_executions(limit=20)) == 2 else None
        ))
        assert {row["status"] for row in executions} == {"EXECUTED"}
        execution_by_symbol = {row["symbol"]: row for row in executions}

        # Cálculo financiero independiente contra resultados del ejecutor.
        buy_decision = by_symbol["BTCUSDT"]
        buy_quantity = buy_decision["values"]["authorized_quantity"]
        buy_price = BUY_CLOSES_FIXTURE[-1]
        buy_exec_price = buy_price * (1 + paper.config.slippage_rate)
        buy_fee = buy_quantity * buy_exec_price * paper.config.commission_rate
        buy_debit = buy_quantity * buy_exec_price + buy_fee
        buy_execution = execution_by_symbol["BTCUSDT"]
        assert buy_execution["quantity"] == pytest.approx(buy_quantity)
        assert buy_execution["reference_price"] == pytest.approx(buy_price)
        assert buy_execution["executed_price"] == pytest.approx(buy_exec_price)
        assert buy_execution["commission"] == pytest.approx(buy_fee)

        sell_decision = by_symbol["ETHUSDT"]
        sell_quantity = sell_decision["values"]["authorized_quantity"]
        sell_price = SELL_CLOSES_FIXTURE[-1]
        sell_exec_price = sell_price * (1 - paper.config.slippage_rate)
        sell_fee = sell_quantity * sell_exec_price * paper.config.commission_rate
        sell_net = sell_quantity * sell_exec_price - sell_fee
        expected_realized_pnl = sell_net - 100.0
        sell_execution = execution_by_symbol["ETHUSDT"]
        assert sell_execution["quantity"] == pytest.approx(sell_quantity)
        assert sell_execution["executed_price"] == pytest.approx(sell_exec_price)
        assert sell_execution["commission"] == pytest.approx(sell_fee)

        assert db.get_position("BTCUSDT")["quantity"] == pytest.approx(buy_quantity)
        assert db.get_position("ETHUSDT") is None
        summary = db.get_account_summary(prices={"BTCUSDT": buy_price})
        assert summary["cash"] == pytest.approx(100_000.0 - 100.0 - buy_debit + sell_net)
        assert summary["realized_pnl"] == pytest.approx(expected_realized_pnl)
        assert summary["invested"] == pytest.approx(buy_debit)
        assert summary["market_value"] == pytest.approx(buy_quantity * buy_price)
        assert summary["unrealized_pnl"] == pytest.approx(buy_quantity * buy_price - buy_debit)
        assert summary["total_value"] == pytest.approx(summary["cash"] + summary["market_value"])
        assert len(db.list_paper_executions(limit=20)) == 2
        paper_operations = [
            row for row in db.list_operations(limit=20)
            if json.loads(row["metadata_json"]).get("paper_only") is True
        ]
        assert len(paper_operations) == 2

        # Reconsumir autorizaciones devuelve el registro anterior y no opera otra vez.
        for decision in by_symbol.values():
            duplicate = paper.execute_authorization(decision["risk_decision_id"])
            assert duplicate["duplicate"] is True
        assert len(db.list_paper_executions(limit=20)) == 2
        assert len(paper_operations) == 2

        paused = client.post("/paper/pause", auth=auth)
        assert paused.json()["state"] == "paused"
        # Una autorización nueva permanece pendiente durante la pausa.
        pending_time = datetime.now(timezone.utc)
        pending_stamp = pending_time.isoformat().replace("+00:00", "Z")
        db.record_market_update("SOLUSDT", 100.0, timestamp=pending_stamp,
                                received_at=pending_stamp,
                                details={"source": FIXTURE_SOURCE,
                                         "connected": True, "status": "connected",
                                         "data_quality_status": "FRESH"})
        pending_signal = db.add_signal(
            "SOLUSDT", "BUY", model="pause-resume-fixture",
            timestamp=pending_stamp,
            details={"source": FIXTURE_SOURCE,
                     "indicators": {"historical_volatility_20": 0.01}},
        )
        paused_auth = risk.evaluate_signal(pending_signal)
        assert paused_auth["decision"] == "AUTHORIZED"
        time.sleep(0.12)
        assert db.get_paper_execution(paused_auth["risk_decision_id"]) is None

        # Start actúa también como reanudación del poller pausado.
        resumed = client.post("/paper/start", auth=auth)
        assert resumed.json()["state"] == "running"
        _wait_until(lambda: db.get_paper_execution(paused_auth["risk_decision_id"]))
        stopped = client.post("/paper/stop", auth=auth)
        assert stopped.json()["state"] == "stopped"
        assert len(sockets) == 1  # una sola conexión de mercado en el runtime
        assert alpaca_adapter.calls == 0

    # Simula reiniciar FastAPI sobre el mismo archivo SQLite.
    restarted_market = MarketDataEngine(db, rest_json=fixture_rest,
                                        websocket_connector=fixture_connector)
    restarted_signal = SignalEngine(db, risk_manager=risk, analysis_interval_seconds=0.05)
    restarted_paper = PaperTradingEngine(
        db, risk_manager=risk,
        config=PaperTradingConfig(poll_interval_seconds=0.05),
    )
    restarted_app = create_app(
        db, market_engine=restarted_market, signal_engine=restarted_signal,
        risk_manager=risk, paper_engine=restarted_paper,
        ollama_agent=IsolatedOllama(), alpaca_risk_authorization_enabled=False,
        alpaca_execution_enabled=False, alpaca_adapter=alpaca_adapter,
        alpaca_execution_ledger=alpaca_ledger,
    )
    with TestClient(restarted_app) as client:
        assert client.get("/paper/status", auth=auth).json()["state"] == "stopped"
        persisted_before = db.get_account_summary(prices={"BTCUSDT": BUY_CLOSES_FIXTURE[-1]})
        operation_count = len(db.list_operations(limit=20))
        execution_count = len(db.list_paper_executions(limit=20))
        assert client.post("/paper/start", auth=auth).status_code == 200
        time.sleep(0.15)
        assert len(db.list_operations(limit=20)) == operation_count
        assert len(db.list_paper_executions(limit=20)) == execution_count
        assert db.get_account_summary(prices={"BTCUSDT": BUY_CLOSES_FIXTURE[-1]}) == persisted_before
        assert db.get_position("BTCUSDT") is not None
        assert db.get_position("ETHUSDT") is None
        assert client.post("/paper/stop", auth=auth).status_code == 200
        assert alpaca_adapter.calls == 0
