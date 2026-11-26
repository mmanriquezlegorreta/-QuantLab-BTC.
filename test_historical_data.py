"""Pruebas de retrocarga MEXC aisladas con tmp_path y transporte simulado."""

from __future__ import annotations

import asyncio
import time
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from comun.base_datos import AccountNotInitializedError, Database
from servicios.historical_data import HistoricalDataBackfiller, find_gap_periods
from servicios.market_data import MarketDataEngine


def _minute_clock(count: int = 30):
    server_ms = 1_800_000_000_000
    current_minute = server_ms // 60_000 * 60_000
    # MEXC serverTime se fija a 30s dentro del minuto actual.
    server_ms = current_minute + 30_000
    starts = [current_minute - (count - index) * 60_000 for index in range(count)]
    return server_ms, starts


def _row(open_ms: int, *, close: float = 100.0, close_ms: int | None = None):
    return [open_ms, "99", "102", "98", str(close), "12.5",
            close_ms if close_ms is not None else open_ms + 60_000, "1250"]


class FakeMexc:
    def __init__(self, server_ms: int, rows_by_symbol: dict[str, list], *, page_cap: int | None = None,
                 fail_symbols: set[str] | None = None):
        self.server_ms = server_ms
        self.rows_by_symbol = rows_by_symbol
        self.page_cap = page_cap
        self.fail_symbols = fail_symbols or set()
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float):
        self.calls.append((url, time.monotonic()))
        parsed = urlparse(url)
        if parsed.path.endswith("/time"):
            return {"serverTime": self.server_ms}
        params = parse_qs(parsed.query)
        symbol = params["symbol"][0]
        if symbol in self.fail_symbols:
            raise urllib.error.URLError("temporalmente no disponible")
        start = int(params["startTime"][0])
        end = int(params["endTime"][0])
        limit = int(params["limit"][0])
        rows = [row for row in self.rows_by_symbol.get(symbol, [])
                if start <= int(row[0]) <= end]
        cap = min(limit, self.page_cap or limit)
        return rows[:cap]


class FakeRuntimeEngine:
    def __init__(self, database: Database, symbols=None):
        self.database = database
        self.symbols = symbols or ["BTCUSDT"]
        self._open_candles = {}
        self._pending_closed_candles = set()
        self._candle_lock = asyncio.Lock()
        self.connection_status = "stopped"
        self.last_connection_error = None

    async def persist_historical_candles(self, symbol, candles):
        async with self._candle_lock:
            inserted, duplicates = await asyncio.to_thread(
                self.database.add_historical_candles, symbol, candles, interval="Min1",
            )
            return inserted, duplicates, 0

    async def run_forever(self, stop_event):
        self.connection_status = "connected"
        await stop_event.wait()
        self.connection_status = "stopped"

    def status_snapshot(self):
        return {"connection_status": self.connection_status,
                "last_connection_error": None, "symbols_subscribed": self.symbols,
                "symbols": {}}


class FakeOllama:
    async def start_periodic_summaries(self):
        return None

    async def stop_periodic_summaries(self):
        return None


def _make_backfiller(db, engine, transport, **kwargs):
    return HistoricalDataBackfiller(
        db, engine, request_json=transport, target_candles=kwargs.pop("target_candles", 25),
        minimum_request_interval_seconds=kwargs.pop("minimum_request_interval_seconds", 0.1),
        retry_backoff_seconds=0.001, **kwargs,
    )


def test_backfill_uses_pagination_and_respects_1000_candle_request_cap(tmp_path):
    server_ms, starts = _minute_clock(1005)
    transport = FakeMexc(server_ms, {"BTCUSDT": [_row(value) for value in starts]})
    db = Database(tmp_path / "pagination.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport, target_candles=1005)

    result = asyncio.run(backfiller.backfill_once(["BTCUSDT"]))["results"]["BTCUSDT"]

    klines = [url for url, _ in transport.calls if "/klines?" in url]
    assert len(klines) == 2
    assert [int(parse_qs(urlparse(url).query)["limit"][0]) for url in klines] == [1000, 6]
    assert all(parse_qs(urlparse(url).query)["interval"] == ["1m"] for url in klines)
    assert result["inserted"] == 1005
    assert len(db.get_candles("BTCUSDT", limit=2000)) == 1005


def test_replay_is_idempotent_and_persists_per_symbol_counts(tmp_path):
    server_ms, starts = _minute_clock(25)
    transport = FakeMexc(server_ms, {"BTCUSDT": [_row(value) for value in starts]})
    db = Database(tmp_path / "duplicate.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport)

    first = asyncio.run(backfiller.backfill_once(["BTCUSDT"]))["results"]["BTCUSDT"]
    second = asyncio.run(backfiller.backfill_once(["BTCUSDT"]))["results"]["BTCUSDT"]

    assert first["inserted"] == 25
    assert second["inserted"] == 0
    assert second["duplicates"] == 25
    assert len(db.get_candles("BTCUSDT")) == 25
    saved = db.list_historical_backfill_runs()
    assert len(saved) == 2
    assert saved[0]["inserted"] == 0 and saved[0]["duplicates"] == 25


def test_incomplete_current_candle_is_discarded_and_not_marked_closed(tmp_path):
    server_ms, starts = _minute_clock(22)
    current_start = server_ms // 60_000 * 60_000
    rows = [_row(value) for value in starts] + [_row(current_start, close=101.5,
                                                         close_ms=current_start + 60_000)]
    transport = FakeMexc(server_ms, {"ETHUSDT": rows})
    db = Database(tmp_path / "incomplete.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport)

    result = asyncio.run(backfiller.backfill_once(["ETHUSDT"]))["results"]["ETHUSDT"]

    assert result["inserted"] == 22
    assert result["incomplete"] == 1
    assert all(candle["closed"] == 1 for candle in db.get_candles("ETHUSDT", closed_only=False))
    assert db.get_candles("ETHUSDT")[-1]["timestamp"] == datetime.fromtimestamp(
        starts[-1] / 1000, timezone.utc
    ).isoformat().replace("+00:00", "Z")


def test_invalid_rows_are_discarded_and_internal_gaps_are_recorded_without_filling(tmp_path):
    server_ms, starts = _minute_clock(25)
    rows = [_row(value) for i, value in enumerate(starts) if i != 12]
    rows.append([starts[0] + 1, "1", "1", "1", "1", "1", starts[0] + 60_001, "1"])
    rows.append([starts[-1] + 60_000, "1", "1", "1", "1", "1",
                 starts[-1] + 120_000, "1"])  # minuto actual, incompleto
    transport = FakeMexc(server_ms, {"SOLUSDT": rows})
    db = Database(tmp_path / "gaps.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport)

    result = asyncio.run(backfiller.backfill_once(["SOLUSDT"]))["results"]["SOLUSDT"]

    assert result["invalid"] == 1
    assert result["gap_count"] == 1
    assert result["gaps"][0]["missing"] == 1
    assert len(db.get_candles("SOLUSDT")) == 24
    assert find_gap_periods(starts[:2] + starts[4:5])[0]["missing"] == 2


def test_active_websocket_open_candle_is_protected_during_rest_coordination(tmp_path):
    db = Database(tmp_path / "coordination.db")
    db.initialize()
    engine = MarketDataEngine(db)
    old_stamp = "2026-01-01T00:00:00Z"
    next_stamp = "2026-01-01T00:01:00Z"
    db.add_candle("BTCUSDT", "Min1", old_stamp, 100, 101, 99, 100, 2,
                  closed=False, source="MEXC_SPOT_WS")
    engine._open_candles["BTCUSDT"] = {
        "symbol": "BTCUSDT", "interval": "Min1", "timestamp": old_stamp,
        "open": 100, "high": 101, "low": 99, "close": 100, "volume": 2,
    }
    candidate = {"timestamp": old_stamp, "open": 100, "high": 103,
                 "low": 98, "close": 102, "volume": 9}

    inserted, duplicates, protected = asyncio.run(
        engine.persist_historical_candles("BTCUSDT", [candidate])
    )

    assert (inserted, duplicates, protected) == (0, 0, 1)
    stored = db.get_candles("BTCUSDT", closed_only=False)
    assert len(stored) == 1
    assert stored[0]["closed"] == 0
    assert stored[0]["source"] == "MEXC_SPOT_WS"
    assert next_stamp > stored[0]["timestamp"]


def test_rest_and_pending_websocket_close_are_serialized_without_conflict(tmp_path):
    db = Database(tmp_path / "rest_ws_race.db")
    db.initialize()
    engine = MarketDataEngine(db)
    stamp = "2026-01-01T00:00:00Z"
    next_stamp = "2026-01-01T00:01:00Z"
    db.add_candle("BTCUSDT", "Min1", stamp, 100, 101, 99, 100, 2,
                  closed=False, source="MEXC_SPOT_WS")
    engine._open_candles["BTCUSDT"] = {
        "symbol": "BTCUSDT", "interval": "Min1", "timestamp": next_stamp,
        "open": 101, "high": 102, "low": 100, "close": 101, "volume": 1,
    }
    engine._pending_closed_candles.add(("BTCUSDT", stamp))
    historical = {"timestamp": stamp, "open": 100, "high": 104,
                  "low": 98, "close": 103, "volume": 7}
    market_item = (
        "BTCUSDT", 101, "2026-01-01T00:01:01Z", "2026-01-01T00:01:01Z", {},
        [("BTCUSDT", "Min1", stamp, 100, 101, 99, 100.5, 2, True)],
    )

    async def run_race():
        return await asyncio.gather(
            engine.persist_historical_candles("BTCUSDT", [historical]),
            engine._persist_market_item(market_item),
        )

    asyncio.run(run_race())

    closed = db.get_candles("BTCUSDT")
    assert len(closed) == 1
    assert closed[0]["closed"] == 1
    assert closed[0]["close"] == pytest.approx(100.5)
    assert closed[0]["source"] == "MEXC_SPOT_WS"
    assert ("BTCUSDT", stamp) not in engine._pending_closed_candles


def test_connection_error_is_isolated_to_one_symbol(tmp_path):
    server_ms, starts = _minute_clock(25)
    transport = FakeMexc(server_ms, {"BTCUSDT": [_row(value) for value in starts]},
                         fail_symbols={"BADUSDT"})
    db = Database(tmp_path / "partial.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport, max_retries=1)

    results = asyncio.run(backfiller.backfill_once(["BTCUSDT", "BADUSDT"]))["results"]

    assert results["BTCUSDT"]["inserted"] == 25
    assert results["BTCUSDT"]["error"] is None
    assert "error de conexión" in results["BADUSDT"]["error"]
    assert len(db.get_candles("BTCUSDT")) == 25
    assert db.get_candles("BADUSDT") == []
    assert len(db.list_historical_backfill_runs()) == 2


@pytest.mark.parametrize("http_status", [418, 429])
def test_retry_after_blocks_all_following_requests(tmp_path, http_status):
    server_ms, starts = _minute_clock(22)
    calls: list[tuple[str, float]] = []
    failed_once = False

    def transport(url: str, timeout: float):
        nonlocal failed_once
        calls.append((url, time.monotonic()))
        parsed = urlparse(url)
        if parsed.path.endswith("/time"):
            return {"serverTime": server_ms}
        if not failed_once:
            failed_once = True
            headers = Message()
            headers["Retry-After"] = "0.05"
            raise urllib.error.HTTPError(url, http_status, "rate limit", headers, None)
        params = parse_qs(parsed.query)
        return [_row(value) for value in starts
                if int(params["startTime"][0]) <= value <= int(params["endTime"][0])]

    db = Database(tmp_path / "retry_after.db")
    db.initialize()
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport, max_retries=1,
                                  minimum_request_interval_seconds=0.1)

    result = asyncio.run(backfiller.backfill_once(["BTCUSDT"]))["results"]["BTCUSDT"]

    klines = [(url, when) for url, when in calls if "/klines?" in url]
    assert result["inserted"] == 22
    assert len(klines) == 2
    assert klines[1][1] - klines[0][1] >= 0.095


def test_fastapi_restart_keeps_history_and_replay_has_no_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "history-test")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "temporary-test-secret")
    monkeypatch.setenv("QUANTLAB_MARKET_DATA_LOCK_PATH", str(tmp_path / "restart-engine.lock"))
    db_path = tmp_path / "api_restart.db"
    server_ms, starts = _minute_clock(25)
    transport = FakeMexc(server_ms, {"BTCUSDT": [_row(value) for value in starts]})

    def one_api_cycle():
        database = Database(db_path)
        database.initialize()
        engine = FakeRuntimeEngine(database)
        backfiller = _make_backfiller(database, engine, transport)
        app = create_app(database, engine, ollama_agent=FakeOllama(),
                         historical_backfiller=backfiller)
        return database, engine, app

    for expected_inserted in (25, 0):
        database, _, app = one_api_cycle()
        with TestClient(app) as client:
            previous_run_count = len(database.list_historical_backfill_runs())
            response = client.post("/engine/start", auth=("history-test", "temporary-test-secret"))
            assert response.status_code == 200
            deadline = time.monotonic() + 5
            while len(database.list_historical_backfill_runs()) <= previous_run_count and time.monotonic() < deadline:
                time.sleep(0.01)
            runs = database.list_historical_backfill_runs()
            assert len(runs) > previous_run_count
            assert runs[0]["inserted"] == expected_inserted
            stopped = client.post("/engine/stop", auth=("history-test", "temporary-test-secret"))
            assert stopped.status_code == 200
        reopened = Database(db_path)
        assert len(reopened.get_candles("BTCUSDT")) == 25
        assert reopened.list_historical_backfill_runs()
        assert reopened.list_operations() == []
        with pytest.raises(AccountNotInitializedError):
            reopened.get_account_summary()


def test_runtime_reconnect_reconciles_only_missing_closed_candles_idempotently(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", "true")
    db = Database(tmp_path / "reconnect_reconciliation.sqlite")
    db.initialize()
    server_ms, starts = _minute_clock(25)
    rows = [_row(value) for value in starts]
    transport = FakeMexc(server_ms, {"BTCUSDT": rows})
    engine = MarketDataEngine(db)
    backfiller = _make_backfiller(db, engine, transport, target_candles=25)
    # Existing closed candles remain authoritative, even if REST returns a
    # different value for the same minute.
    existing = [{
        "timestamp": datetime.fromtimestamp(starts[index] / 1000, timezone.utc)
        .isoformat().replace("+00:00", "Z"),
        "open": 99.0, "high": 102.0, "low": 98.0,
        "close": 99.0, "volume": 12.5,
    } for index in range(18)]
    db.add_historical_candles("BTCUSDT", existing)
    app = create_app(db, engine, historical_backfiller=backfiller, ollama_agent=FakeOllama())
    runtime = app.state.runtime

    async def reconcile_twice():
        # EngineRuntime installs this same callback on MarketDataEngine; the
        # reconnect path schedules it without awaiting REST on the WS reader.
        engine._reconnect_handler(["BTCUSDT"])
        first_task = runtime._reconciliation_task
        assert first_task is not None
        await first_task
        first = db.list_historical_backfill_runs(limit=1)[0]
        assert first["inserted"] == 7
        assert first["duplicates"] == 18
        assert first["gap_count"] == 0
        assert len(db.get_candles("BTCUSDT", closed_only=True)) == 25
        assert db.get_candles("BTCUSDT", closed_only=True)[0]["close"] == pytest.approx(99.0)

        engine._reconnect_handler(["BTCUSDT"])
        second_task = runtime._reconciliation_task
        assert second_task is not None
        await second_task
        second = db.list_historical_backfill_runs(limit=1)[0]
        assert second["inserted"] == 0
        assert second["duplicates"] == 25
        assert second["gap_count"] == 0
        assert len(db.get_candles("BTCUSDT", closed_only=True)) == 25
        assert db.list_operations() == []

    asyncio.run(reconcile_twice())

