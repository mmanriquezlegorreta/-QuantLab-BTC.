"""Pruebas E2E de señales, riesgo y paper trading sobre SQLite temporal.

Los precios y las velas se generan determinísticamente como fixtures Phase 9;
no son datos de mercado ni se abre ningún proveedor externo.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from comun.base_datos import AccountNotInitializedError, Database
from servicios.paper_trading import PaperTradingEngine
from servicios.risk_manager import RiskManager
from servicios.signal_engine import SignalEngine


FIXTURE_SOURCE = "PHASE9_TEST_FIXTURE_SYNTHETIC"
SYMBOL = "BTCUSDT"


class IsolatedMarketEngine:
    """Stub de lifecycle: jamás abre sockets ni genera cotizaciones."""

    connection_status = "stopped"
    last_connection_error = None

    def __init__(self, database):
        self.database = database
        self.run_count = 0
        self.symbols = [SYMBOL]

    async def run_forever(self, stop_event):
        self.run_count += 1
        self.connection_status = "connected"
        await stop_event.wait()
        self.connection_status = "stopped"

    def status_snapshot(self):
        return {"connection_status": self.connection_status,
                "last_connection_error": None,
                "symbols_subscribed": self.symbols, "symbols": {}}


class IsolatedOllama:
    """Stub sin conexión local ni tareas de resumen de fondo."""

    async def start_periodic_summaries(self):
        return {"running": False}

    async def stop_periodic_summaries(self):
        return {"running": False}

    async def status(self):
        return {"status": "disabled_for_test"}


@pytest.fixture
def stack(tmp_path):
    db = Database(tmp_path / "phase9.sqlite")
    db.initialize()
    db.initialize_account(10_000.0)
    risk = RiskManager(db)
    risk.set_emergency_mode("NORMAL", reason="fixture explícita")
    paper = PaperTradingEngine(db, risk_manager=risk)
    signal_engine = SignalEngine(db, risk_manager=risk)
    return db, risk, paper, signal_engine


def _synthetic_closes():
    """Random walk fijo que activa BUY en barra 41 y SELL en barra 62
    con StrategyConfig predeterminada. Sus valores son fixtures, no mercado.
    """
    rng = random.Random(1)
    price = 100.0
    values = []
    for index in range(63):
        drift = 0.0 if index < 28 else (
            0.0008 if index < 43 else (
                -0.0001 if index < 55 else (-0.0008 if index < 70 else 0.0001)
            )
        )
        price *= 1 + drift + rng.uniform(-0.003, 0.003)
        values.append(price)
    return values


def _seed_bars(db, closes, from_index, to_index, first_start):
    for index in range(from_index, to_index + 1):
        stamp = (first_start + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        close = closes[index]
        # Fixture OHLC consistente, cerrada e inequívocamente sintética.
        db.add_candle(SYMBOL, "Min1", stamp, close, close, close, close, 1.0,
                      closed=True, source=FIXTURE_SOURCE)


def _quote(db, price, now, *, symbol=SYMBOL):
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    db.record_market_update(symbol, price, timestamp=stamp, received_at=stamp,
                            details={"status": "connected", "connected": True,
                                     "source": FIXTURE_SOURCE})
    return {symbol: {"connected": True, "status": "connected",
                     "last_update_utc": stamp}}


def _make_buy_signal(db, risk, now, *, symbol=SYMBOL):
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    signal_id = db.add_signal(symbol, "BUY", model=FIXTURE_SOURCE,
                              details={"source": FIXTURE_SOURCE,
                                       "indicators": {"historical_volatility_20": 0.01}}, timestamp=stamp)
    return risk.evaluate_signal(signal_id, now=now)


def test_end_to_end_synthetic_buy_sell_and_independent_financial_math(stack):
    db, risk, paper, signals = stack
    closes = _synthetic_closes()
    now_real = datetime.now(timezone.utc)
    minute = int(now_real.timestamp() // 60) * 60
    # La vela de índice 41 termina en el minuto actual; SELL se presenta 21m
    # después mediante reloj de prueba, sin leer ni solicitar datos externos.
    first_start = datetime.fromtimestamp(minute - 42 * 60, timezone.utc)
    buy_now = now_real
    _seed_bars(db, closes, 0, 41, first_start)
    buy_states = _quote(db, closes[41], buy_now)
    buy = asyncio.run(signals.analyze_once([SYMBOL], buy_states, now=buy_now))[SYMBOL]

    assert buy["signal"] == "BUY"
    assert buy["risk_decision"]["decision"] == "AUTHORIZED"
    assert buy["risk_decision"]["signal_id"] == buy["signal_id"]
    buy_auth_id = buy["risk_decision"]["risk_decision_id"]
    buy_quantity = buy["risk_decision"]["values"]["authorized_quantity"]
    buy_execution = paper.execute_authorization(buy_auth_id, now=buy_now)
    assert buy_execution["status"] == "EXECUTED"

    # Independiente del simulador: aplica las tasas configuradas a la cantidad
    # autorizada y al último precio de fixture.
    fee_rate = paper.config.commission_rate
    slip_rate = paper.config.slippage_rate
    expected_buy_price = closes[41] * (1 + slip_rate)
    expected_buy_fee = buy_quantity * expected_buy_price * fee_rate
    expected_cost = buy_quantity * expected_buy_price + expected_buy_fee
    cash_after_buy = 10_000.0 - expected_cost
    buy_op = db.list_operations()[-1]
    assert buy_execution["executed_price"] == pytest.approx(expected_buy_price)
    assert buy_execution["quantity"] == pytest.approx(buy_quantity)
    assert buy_execution["commission"] == pytest.approx(expected_buy_fee)
    assert buy_op["executed_price"] == pytest.approx(expected_buy_price)
    assert buy_op["commission"] == pytest.approx(expected_buy_fee)
    assert buy_op["side"] == "BUY"
    position_after_buy = db.get_position(SYMBOL)
    assert position_after_buy["quantity"] == pytest.approx(buy_quantity)
    assert position_after_buy["cost_basis"] == pytest.approx(expected_cost)
    assert db.get_account_summary()["cash"] == pytest.approx(cash_after_buy)

    _seed_bars(db, closes, 42, 62, first_start)
    sell_candle_end = first_start + timedelta(minutes=63)
    sell_now = sell_candle_end + timedelta(seconds=2)
    sell_states = _quote(db, closes[62], sell_now)
    sell = asyncio.run(signals.analyze_once([SYMBOL], sell_states, now=sell_now))[SYMBOL]
    assert sell["signal"] == "SELL"
    assert sell["risk_decision"]["decision"] == "AUTHORIZED"
    sell_auth_id = sell["risk_decision"]["risk_decision_id"]
    sell_quantity = sell["risk_decision"]["values"]["authorized_quantity"]
    assert sell_quantity == pytest.approx(buy_quantity)
    sell_execution = paper.execute_authorization(sell_auth_id, now=sell_now)
    assert sell_execution["status"] == "EXECUTED"

    expected_sell_price = closes[62] * (1 - slip_rate)
    expected_sell_fee = sell_quantity * expected_sell_price * fee_rate
    expected_net_proceeds = sell_quantity * expected_sell_price - expected_sell_fee
    expected_realized_pnl = expected_net_proceeds - expected_cost
    expected_cash = cash_after_buy + expected_net_proceeds
    sell_op = db.list_operations()[-1]
    summary = db.get_account_summary()
    assert sell_execution["executed_price"] == pytest.approx(expected_sell_price)
    assert sell_execution["commission"] == pytest.approx(expected_sell_fee)
    assert sell_op["executed_price"] == pytest.approx(expected_sell_price)
    assert sell_op["commission"] == pytest.approx(expected_sell_fee)
    assert sell_op["pnl"] == pytest.approx(expected_realized_pnl)
    assert db.get_position(SYMBOL) is None
    assert summary["cash"] == pytest.approx(expected_cash)
    assert summary["realized_pnl"] == pytest.approx(expected_realized_pnl)
    assert len(db.list_operations()) == 2
    assert [row["signal"] for row in reversed(db.list_signals())
            if row["symbol"] == SYMBOL] == ["BUY", "SELL"]


def test_authorization_is_idempotent_under_concurrent_consumption(stack):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    _quote(db, 100.0, now)
    auth = _make_buy_signal(db, risk, now)
    assert auth["decision"] == "AUTHORIZED"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: paper.execute_authorization(
            auth["risk_decision_id"], now=now), range(2)))
    assert sum(result["status"] == "EXECUTED" and not result["duplicate"]
               for result in results) == 1
    assert sum(result["duplicate"] for result in results) == 1
    assert len(db.list_operations()) == 1
    assert len(db.list_paper_executions()) == 1


@pytest.mark.parametrize("mode", ["NORMAL", "BLOCK_BUYS", "HALT_ALL"])
def test_emergency_modes_and_authorizations_issued_before_mode_change(stack, mode):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    _quote(db, 100.0, now)
    # BUY autorizado bajo NORMAL y luego cambia el estado antes de Paper.
    risk.set_emergency_mode("NORMAL")
    buy_auth = _make_buy_signal(db, risk, now, symbol="BTCUSDT")
    assert buy_auth["decision"] == "AUTHORIZED"

    # Posición fixture para probar SELL sin generar capital/órdenes reales.
    # Se registra por la API de DB en la misma SQLite temporal.
    db.buy("ETHUSDT", 1.0, 100.0, timestamp=now.isoformat())
    _quote(db, 100.0, now, symbol="ETHUSDT")
    sell_signal_id = db.add_signal("ETHUSDT", "SELL", model=FIXTURE_SOURCE,
                                   timestamp=now.isoformat(), details={"source": FIXTURE_SOURCE})
    sell_auth = risk.evaluate_signal(sell_signal_id, now=now)
    assert sell_auth["decision"] == "AUTHORIZED"

    risk.set_emergency_mode(mode)
    buy_result = paper.execute_authorization(buy_auth["risk_decision_id"], now=now)
    sell_result = paper.execute_authorization(sell_auth["risk_decision_id"], now=now)
    if mode == "NORMAL":
        assert buy_result["status"] == "EXECUTED"
        assert sell_result["status"] == "EXECUTED"
    elif mode == "BLOCK_BUYS":
        assert buy_result["status"] == "REJECTED"
        assert buy_result["reason"] == "interruptor_emergencia_block_buys"
        assert sell_result["status"] == "EXECUTED"
    else:
        assert buy_result["status"] == "REJECTED"
        assert sell_result["status"] == "REJECTED"
        assert sell_result["reason"] == "interruptor_emergencia_halt_all"

    # Una señal BUY nueva se evalúa con el modo actual en el propio Risk Manager.
    quote_time = now + timedelta(seconds=1)
    _quote(db, 100.0, quote_time, symbol="SOLUSDT")
    new_buy = _make_buy_signal(db, risk, quote_time, symbol="SOLUSDT")
    if mode == "NORMAL":
        assert new_buy["decision"] == "AUTHORIZED"
    else:
        assert new_buy["decision"] == "REJECTED"
        assert new_buy["reason"] == "interruptor_de_emergencia_activo"

    # Bajo BLOCK_BUYS las ventas reductoras sí se autorizan; HALT_ALL las
    # bloquea por el valor predeterminado allow_risk_reducing_exits=False.
    db.buy("XRPUSDT", 1.0, 100.0, timestamp=quote_time.isoformat())
    _quote(db, 100.0, quote_time, symbol="XRPUSDT")
    sell_signal_id = db.add_signal(
        "XRPUSDT", "SELL", model=FIXTURE_SOURCE,
        timestamp=quote_time.isoformat(), details={"source": FIXTURE_SOURCE},
    )
    current_mode_sell = risk.evaluate_signal(sell_signal_id, now=quote_time)
    if mode in {"NORMAL", "BLOCK_BUYS"}:
        assert current_mode_sell["decision"] == "AUTHORIZED"
    else:
        assert current_mode_sell["decision"] == "REJECTED"
        assert current_mode_sell["reason"] == "interruptor_de_emergencia_activo"


def test_default_block_buys_is_consistent_and_authorization_remains_one_shot(stack):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    _quote(db, 100.0, now)
    # Sin estado persistido, Risk y Paper deben compartir BLOCK_BUYS.
    with db.transaction() as conn:
        conn.execute("DELETE FROM system_state WHERE key IN ('risk.emergency_mode','risk.emergency_stop')")
    assert risk.emergency_status()["mode"] == "BLOCK_BUYS"
    assert paper.status_snapshot()["emergency_mode"] == risk.emergency_status()
    auth = _make_buy_signal(db, risk, now)
    assert auth["decision"] == "REJECTED"
    assert auth["reason"] == "interruptor_de_emergencia_activo"

    # La política de consumo único permanece: autorización BUY emitida en
    # NORMAL, y cambio persistido a BLOCK_BUYS antes de consumirla.
    risk.set_emergency_mode("NORMAL")
    fresh = now + timedelta(seconds=1)
    _quote(db, 100.0, fresh)
    auth = _make_buy_signal(db, risk, fresh)
    assert auth["decision"] == "AUTHORIZED"
    risk.set_emergency_mode("BLOCK_BUYS")
    rejected = paper.execute_authorization(auth["risk_decision_id"], now=fresh)
    assert rejected["status"] == "REJECTED"
    assert rejected["reason"] == "interruptor_emergencia_block_buys"
    retry = paper.execute_authorization(auth["risk_decision_id"], now=fresh)
    assert retry["duplicate"] is True
    assert len(db.list_operations()) == 0
    assert db.list_pending_risk_authorizations() == []


def test_halt_all_rejects_sell_even_when_it_would_reduce_exposure(stack):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    db.buy("BTCUSDT", 1.0, 100.0, timestamp=now.isoformat())
    _quote(db, 100.0, now)
    signal_id = db.add_signal(SYMBOL, "SELL", model=FIXTURE_SOURCE,
                              timestamp=now.isoformat(), details={"source": FIXTURE_SOURCE})
    risk.set_emergency_mode("HALT_ALL")
    decision = risk.evaluate_signal(signal_id, now=now)
    assert decision["decision"] == "REJECTED"
    assert decision["reason"] == "interruptor_de_emergencia_activo"
    assert db.get_position(SYMBOL)["quantity"] == pytest.approx(1.0)
    assert db.list_operations()[0]["side"] == "BUY"


def test_stale_quotes_rejected_before_risk_and_after_authorization(stack):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=11)
    _quote(db, 100.0, old)
    signal_id = db.add_signal(SYMBOL, "BUY", model=FIXTURE_SOURCE,
                              timestamp=old.isoformat(), details={"source": FIXTURE_SOURCE})
    rejected_by_risk = risk.evaluate_signal(signal_id, now=now)
    assert rejected_by_risk["decision"] == "REJECTED"
    assert rejected_by_risk["reason"] == "cotizacion_atrasada"

    _quote(db, 100.0, now)
    _quote(db, 100.0, now, symbol="ETHUSDT")
    fresh_auth = _make_buy_signal(db, risk, now, symbol="ETHUSDT")
    assert fresh_auth["decision"] == "AUTHORIZED"
    result = paper.execute_authorization(
        fresh_auth["risk_decision_id"], now=now + timedelta(seconds=11))
    assert result["status"] == "REJECTED"
    assert result["reason"] == "cotizacion_atrasada_o_timestamp_invalido"
    assert db.get_position("ETHUSDT") is None
    assert db.list_operations() == []


def test_transaction_failure_rolls_back_account_position_and_operation(stack, monkeypatch):
    db, risk, paper, _ = stack
    now = datetime.now(timezone.utc)
    _quote(db, 100.0, now)
    auth = _make_buy_signal(db, risk, now)
    before = db.get_account_summary()
    original = db.buy_in_transaction

    def update_then_fail(conn, *args, **kwargs):
        original(conn, *args, **kwargs)
        raise RuntimeError("PHASE9 injected failure after financial writes")

    monkeypatch.setattr(db, "buy_in_transaction", update_then_fail)
    result = paper.execute_authorization(auth["risk_decision_id"], now=now)
    assert result["status"] == "FAILED"
    assert db.get_account_summary() == before
    assert db.get_position(SYMBOL) is None
    assert db.list_operations() == []
    assert db.get_paper_execution(auth["risk_decision_id"])["status"] == "FAILED"
    retry = paper.execute_authorization(auth["risk_decision_id"], now=now)
    assert retry["duplicate"] is True
    assert len(db.list_paper_executions()) == 1


def test_api_lifecycle_does_not_start_engines_or_initialize_account(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "phase9")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "temporary-test-secret")
    db = Database(tmp_path / "api_lifecycle.sqlite")
    market = IsolatedMarketEngine(db)
    app = create_app(db, market_engine=market, ollama_agent=IsolatedOllama())
    with TestClient(app) as client:
        assert client.get("/health").json()["engine"]["state"] == "stopped"
        assert client.get("/paper/status", auth=("phase9", "temporary-test-secret")).json()["state"] == "stopped"
        assert market.run_count == 0
        with pytest.raises(AccountNotInitializedError):
            db.get_account_summary()
        assert db.list_operations() == []
        assert db.list_open_positions() == []


def test_fastapi_restart_preserves_finance_decisions_executions_and_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "phase9")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "temporary-test-secret")
    db_path = tmp_path / "restart.sqlite"
    db1 = Database(db_path)
    db1.initialize()
    db1.initialize_account(10_000.0)
    risk1 = RiskManager(db1)
    risk1.set_emergency_mode("NORMAL")
    paper1 = PaperTradingEngine(db1, risk_manager=risk1)
    now = datetime.now(timezone.utc)
    _quote(db1, 100.0, now)
    buy_auth = _make_buy_signal(db1, risk1, now)
    paper1.execute_authorization(buy_auth["risk_decision_id"], now=now)
    # Autorización pendiente para verificar que persiste y no se reevalúa ni
    # ejecuta espontáneamente al recrear FastAPI.
    _quote(db1, 100.0, now, symbol="ETHUSDT")
    pending_signal = db1.add_signal("ETHUSDT", "BUY", model=FIXTURE_SOURCE,
                                    timestamp=now.isoformat(), details={"source": FIXTURE_SOURCE,
                                        "indicators": {"historical_volatility_20": 0.01}})
    pending = risk1.evaluate_signal(pending_signal, now=now)
    before = {
        "account": db1.get_account_summary(),
        "positions": db1.list_open_positions(),
        "operations": db1.list_operations(),
        "signals": db1.list_signals(),
        "decisions": risk1.list_decisions(),
        "executions": db1.list_paper_executions(),
        "mode": risk1.emergency_status(),
    }
    # Cerrar el primer ciclo FastAPI y montar otro Runtime/Database sobre el
    # mismo archivo; el stub de mercado impide toda conexión externa.
    with TestClient(create_app(db1, market_engine=IsolatedMarketEngine(db1),
                               ollama_agent=IsolatedOllama())):
        pass
    db2 = Database(db_path)
    risk2 = RiskManager(db2)
    paper2 = PaperTradingEngine(db2, risk_manager=risk2)
    with TestClient(create_app(db2, market_engine=IsolatedMarketEngine(db2),
                               ollama_agent=IsolatedOllama())) as client:
        assert client.get("/health").json()["engine"]["state"] == "stopped"
        assert client.get("/paper/status", auth=("phase9", "temporary-test-secret")).json()["state"] == "stopped"
    after = {
        "account": db2.get_account_summary(),
        "positions": db2.list_open_positions(),
        "operations": db2.list_operations(),
        "signals": db2.list_signals(),
        "decisions": risk2.list_decisions(),
        "executions": db2.list_paper_executions(),
        "mode": risk2.emergency_status(),
    }
    assert after == before
    assert len(after["operations"]) == 1
    assert len(after["executions"]) == 1
    assert [item["id"] for item in db2.list_pending_risk_authorizations()] == [pending["risk_decision_id"]]
    assert paper2.state == "stopped"
    assert db2.get_paper_execution(pending["risk_decision_id"]) is None
