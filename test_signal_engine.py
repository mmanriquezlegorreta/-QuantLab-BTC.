"""Pruebas de análisis técnico con velas cerradas en SQLite bajo tmp_path."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from comun.base_datos import Database, utc_now
from servicios.risk_manager import RiskManager
from servicios.signal_engine import (
    SignalEngine,
    StrategyConfig,
    calculate_indicators,
    evaluate_signal,
)


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "signals.db")
    db.initialize()
    return db


def test_indicators_match_defined_periods():
    closes = [float(value) for value in range(1, 31)]
    values = calculate_indicators(closes)
    assert values["sma_20"] == pytest.approx(20.5)
    assert values["ema_9"] == pytest.approx(26.0)
    assert values["ema_21"] == pytest.approx(20.0)
    assert values["rsi_14"] == pytest.approx(100.0)
    assert values["momentum_10"] == pytest.approx(30 / 20 - 1)
    assert values["historical_volatility_20"] is not None


def test_indicators_reject_nan_infinite_and_boolean_closes():
    for closes in ([1.0, float("nan")], [1.0, float("inf")], [1.0, True]):
        with pytest.raises(ValueError):
            calculate_indicators(closes)


def test_indicator_overflow_is_rejected():
    with pytest.raises(ValueError, match="overflow"):
        calculate_indicators([1e308] * 30)


def test_signal_rules_emit_explicit_buy_sell_and_hold():
    config = StrategyConfig(
        sma_period=3, ema_fast_period=2, ema_slow_period=4,
        rsi_period=3, volatility_period=3, momentum_period=2,
        buy_rsi_min=30, buy_rsi_max=100, sell_rsi_min=0, sell_rsi_max=70,
        max_volatility=1.0,
    )
    buy = evaluate_signal([100, 98.5374569764, 99.9068664527, 100.9609822779,
                           99.9718434079, 99.9535888975, 99.7516469237,
                           100.3565128714], config)
    sell = evaluate_signal([100, 101.1548934045, 99.5115697963, 97.6341744759,
                            98.9454604254, 98.6793646886, 99.7146299649,
                            97.7287375388], config)
    neutral = evaluate_signal([10, 10, 10, 10, 10, 10, 10, 10], config)
    assert buy.signal == "BUY"
    assert buy.reason == "cruce_ema_alcista_confirmado_por_sma_rsi_momentum"
    assert sell.signal == "SELL"
    assert sell.reason == "cruce_ema_bajista_confirmado_por_sma_rsi_momentum"
    assert neutral.signal == "HOLD"


def _seed_closed_candles(db, symbol="BTCUSDT", count=24, close=100.0):
    now = datetime.now(timezone.utc)
    current_minute = int(now.timestamp() // 60) * 60
    first = datetime.fromtimestamp(current_minute - count * 60, timezone.utc)
    for index in range(count):
        timestamp = (first + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        db.add_candle(symbol, "Min1", timestamp, close, close, close, close,
                      1.0, closed=True, source="test")
    return now


def _connected_state(now):
    return {"connected": True, "status": "connected",
            "last_update_utc": now.isoformat().replace("+00:00", "Z")}


def test_analyzes_only_closed_candles_and_deduplicates(database):
    now = _seed_closed_candles(database)
    latest_start = int(now.timestamp() // 60) * 60 - 60
    database.add_candle("BTCUSDT", "Min1",
                        datetime.fromtimestamp(latest_start + 60, timezone.utc).isoformat(),
                        100, 1_000_000, 1, 1_000_000, 9, closed=False, source="test")
    engine = SignalEngine(database)
    states = {"BTCUSDT": _connected_state(now)}
    first = asyncio.run(engine.analyze_once(["BTCUSDT"], states, now=now))
    second = asyncio.run(engine.analyze_once(["BTCUSDT"], states, now=now))
    assert first["BTCUSDT"]["signal"] == "HOLD"
    assert first["BTCUSDT"]["price"] == pytest.approx(100)
    assert second["BTCUSDT"]["duplicate"] is True
    assert len(database.list_signals()) == 1
    assert database.list_signals()[0]["details"]["indicators"]["sma_20"] == pytest.approx(100)


def test_no_signal_for_disconnected_stale_or_missing_candles(database):
    now = datetime.now(timezone.utc)
    _seed_closed_candles(database)
    engine = SignalEngine(database, max_quote_age_seconds=5)
    disconnected = {"BTCUSDT": {"connected": False, "status": "disconnected",
                                "last_update_utc": utc_now()}}
    stale = {"BTCUSDT": {"connected": True, "status": "connected",
                         "last_update_utc": (now - timedelta(minutes=1)).isoformat()}}
    assert asyncio.run(engine.analyze_once(["BTCUSDT"], disconnected, now=now)) == {}
    assert asyncio.run(engine.analyze_once(["BTCUSDT"], stale, now=now)) == {}
    assert database.list_signals() == []

    # Open-only candle history must not be analyzed as a completed bar.
    fresh = datetime.now(timezone.utc)
    stamp = (fresh - timedelta(minutes=1)).isoformat()
    database.add_candle("ETHUSDT", "Min1", stamp, 100, 101, 99, 100, 1,
                        closed=False, source="test")
    assert asyncio.run(engine.analyze_once(["ETHUSDT"],
                                           {"ETHUSDT": _connected_state(fresh)},
                                           now=fresh)) == {}


@pytest.mark.parametrize("quality", ["LOW_ACTIVITY", "STALE", "DISCONNECTED"])
def test_non_fresh_market_quality_cannot_generate_or_authorize_signal(database, quality, monkeypatch):
    now = _seed_closed_candles(database)
    engine = SignalEngine(database)
    monkeypatch.setattr(engine.risk_manager, "evaluate_signal",
                        lambda *_args, **_kwargs: pytest.fail("Risk Manager no debe recibir señal"))
    state = {**_connected_state(now), "data_quality_status": quality}
    result = asyncio.run(engine.analyze_once(["BTCUSDT"], {"BTCUSDT": state}, now=now))
    assert result == {}
    assert database.list_signals() == []


def test_future_closed_candle_is_rejected(database):
    now = datetime.now(timezone.utc)
    future_start = datetime.fromtimestamp(int(now.timestamp() // 60) * 60 + 60,
                                          timezone.utc).isoformat()
    database.add_candle("BTCUSDT", "Min1", future_start, 100, 100, 100, 100,
                        1, closed=True, source="test")
    engine = SignalEngine(database)
    assert asyncio.run(engine.analyze_once(["BTCUSDT"],
                                           {"BTCUSDT": _connected_state(now)},
                                           now=now)) == {}


def test_signal_is_hold_during_indicator_warmup_and_records_reason(database):
    now = _seed_closed_candles(database, symbol="SOLUSDT", count=3)
    engine = SignalEngine(database)
    result = asyncio.run(engine.analyze_once(["SOLUSDT"],
                                             {"SOLUSDT": _connected_state(now)},
                                             now=now))
    assert result["SOLUSDT"]["signal"] == "HOLD"
    assert result["SOLUSDT"]["reason"].startswith("historial_insuficiente")
    saved = database.list_signals()[0]
    assert saved["details"]["reason"].startswith("historial_insuficiente")
    assert saved["details"]["price"] == pytest.approx(100)


def test_historical_rest_rows_are_analyzed_only_after_closed_and_contiguous(database):
    now = datetime.now(timezone.utc)
    current_minute = int(now.timestamp() // 60) * 60
    closes = [100.0, 101.0, 99.5]
    for index, close in enumerate(closes):
        timestamp = datetime.fromtimestamp(current_minute - (3 - index) * 60,
                                           timezone.utc).isoformat().replace("+00:00", "Z")
        database.add_candle("BTCUSDT", "Min1", timestamp, close, close + 1,
                            close - 1, close, 2, closed=True, source="MEXC_SPOT_REST")
    open_timestamp = datetime.fromtimestamp(current_minute, timezone.utc).isoformat().replace("+00:00", "Z")
    database.add_candle("BTCUSDT", "Min1", open_timestamp, 99, 103, 98, 102, 4,
                        closed=False, source="MEXC_SPOT_WS")

    engine = SignalEngine(database)
    result = asyncio.run(engine.analyze_once(
        ["BTCUSDT"], {"BTCUSDT": _connected_state(now)}, now=now,
    ))

    assert result["BTCUSDT"]["signal"] == "HOLD"
    assert result["BTCUSDT"]["reason"].startswith("historial_insuficiente")
    assert result["BTCUSDT"]["price"] == pytest.approx(closes[-1])


def test_database_signal_idempotency_survives_repeated_call(database):
    candle_close = "2026-11-19T00:01:00Z"
    payload = {"candle_timestamp": candle_close, "reason": "test"}
    first = database.add_signal_once("BTCUSDT", "HOLD", model="technical_v1",
                                     candle_timestamp=candle_close, details=payload)
    second = database.add_signal_once("BTCUSDT", "BUY", model="technical_v1",
                                      candle_timestamp=candle_close, details=payload)
    assert first is not None
    assert second is None
    assert len(database.list_signals()) == 1


def test_database_signal_idempotency_is_safe_under_concurrency(database):
    candle_close = "2026-11-19T00:02:00Z"
    payload = {"candle_timestamp": candle_close, "reason": "concurrent-test"}
    def write(_):
        return database.add_signal_once("ETHUSDT", "HOLD", model="technical_v1",
                                        candle_timestamp=candle_close, details=payload)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(write, range(8)))
    assert sum(result is not None for result in results) == 1
    assert len(database.list_signals()) == 1


def test_buy_signal_is_sent_through_risk_manager_without_execution(database):
    now = datetime.now(timezone.utc)
    now_minute = int(now.timestamp() // 60) * 60
    closes = [100.0, 98.5374569764, 99.9068664527, 100.9609822779,
              99.9718434079, 99.9535888975, 99.7516469237, 100.3565128714]
    first = datetime.fromtimestamp(now_minute - len(closes) * 60, timezone.utc)
    for index, close in enumerate(closes):
        timestamp = (first + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        database.add_candle("BTCUSDT", "Min1", timestamp,
                            close, close, close, close, 1, closed=True, source="test")
    database.initialize_account(10_000)
    RiskManager(database).set_emergency_mode("NORMAL", reason="fixture de BUY de señal")
    stamp = now.isoformat().replace("+00:00", "Z")
    database.record_market_update("BTCUSDT", closes[-1], timestamp=stamp,
                                  received_at=stamp,
                                  details={"status": "connected", "connected": True})
    config = StrategyConfig(
        sma_period=3, ema_fast_period=2, ema_slow_period=4,
        rsi_period=3, volatility_period=3, momentum_period=2,
        buy_rsi_min=30, buy_rsi_max=100, sell_rsi_min=0, sell_rsi_max=70,
        max_volatility=1.0,
    )
    engine = SignalEngine(database, config=config)
    result = asyncio.run(engine.analyze_once(
        ["BTCUSDT"],
        {"BTCUSDT": {"connected": True, "status": "connected",
                     "last_update_utc": stamp}},
        now=now,
    ))
    assert result["BTCUSDT"]["signal"] == "BUY"
    assert result["BTCUSDT"]["risk_decision"]["decision"] == "AUTHORIZED"
    assert database.list_operations() == []
    assert database.get_account_summary()["cash"] == pytest.approx(10_000)
