"""Pruebas SQLite aisladas: cada caso crea su DB bajo tmp_path."""

import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

import comun.base_datos as base_datos
from comun.base_datos import (
    AccountNotInitializedError,
    Database,
    InsufficientCashError,
    InsufficientPositionError,
    ValidationError,
    resolve_db_path,
)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "quantlab_test.db", timeout=5)
    database.initialize()
    database.initialize_account(1_000_000)
    return database


def test_default_and_environment_path(monkeypatch, tmp_path):
    target = tmp_path / "alternate.db"
    monkeypatch.setenv("QUANTLAB_DB_PATH", str(target))
    assert resolve_db_path() == target.resolve()
    assert resolve_db_path(tmp_path / "explicit.db") == (tmp_path / "explicit.db").resolve()


def test_schema_contains_required_tables(db):
    with closing(db.connect()) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"prices", "candles", "signals", "positions", "operations", "system_state", "accounts"} <= names
    assert "historical_backfill_runs" in names


def test_historical_candle_insert_is_idempotent_and_preserves_existing_rows(tmp_path):
    database = Database(tmp_path / "historical_insert.db")
    database.initialize()
    candle = {
        "timestamp": "2026-01-01T00:00:00Z", "open": 100, "high": 102,
        "low": 99, "close": 101, "volume": 4,
    }
    assert database.add_historical_candles("BTCUSDT", [candle]) == (1, 0)
    changed = {**candle, "close": 100.5, "source": "should-not-overwrite"}
    assert database.add_historical_candles("BTCUSDT", [changed]) == (0, 1)
    stored = database.get_candles("BTCUSDT")
    assert len(stored) == 1
    assert stored[0]["close"] == pytest.approx(101)
    assert stored[0]["source"] == "MEXC_SPOT_REST"


def test_historical_insert_never_closes_existing_websocket_open_candle(tmp_path):
    database = Database(tmp_path / "historical_open.db")
    database.initialize()
    timestamp = "2026-01-01T00:00:00Z"
    database.add_candle("ETHUSDT", "Min1", timestamp, 10, 11, 9, 10, 3,
                        closed=False, source="MEXC_SPOT_WS")
    historical = {"timestamp": timestamp, "open": 10, "high": 12,
                  "low": 9, "close": 11, "volume": 5}
    assert database.add_historical_candles("ETHUSDT", [historical]) == (0, 1)
    stored = database.get_candles("ETHUSDT", closed_only=False)
    assert len(stored) == 1
    assert stored[0]["closed"] == 0
    assert stored[0]["source"] == "MEXC_SPOT_WS"


def test_historical_batch_is_atomic_when_validation_fails(tmp_path):
    database = Database(tmp_path / "historical_atomic.db")
    database.initialize()
    good = {"timestamp": "2026-01-01T00:00:00Z", "open": 10,
            "high": 11, "low": 9, "close": 10, "volume": 1}
    bad = {**good, "timestamp": "2026-01-01T00:01:00Z", "close": float("inf")}
    with pytest.raises(ValidationError):
        database.add_historical_candles("BTCUSDT", [good, bad])
    assert database.get_candles("BTCUSDT", closed_only=False) == []


def test_historical_batch_rolls_back_after_sqlite_insert_failure(tmp_path):
    database = Database(tmp_path / "historical_sqlite_rollback.db")
    database.initialize()
    with database.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER fail_second_historical_insert BEFORE INSERT ON candles "
            "WHEN NEW.timestamp='2026-01-01T00:01:00Z' "
            "BEGIN SELECT RAISE(ABORT, 'injected sqlite failure'); END"
        )
    batch = [
        {"timestamp": "2026-01-01T00:00:00Z", "open": 10, "high": 11,
         "low": 9, "close": 10, "volume": 1},
        {"timestamp": "2026-01-01T00:01:00Z", "open": 10, "high": 11,
         "low": 9, "close": 10, "volume": 1},
    ]
    with pytest.raises(sqlite3.IntegrityError, match="injected sqlite failure"):
        database.add_historical_candles("BTCUSDT", batch)
    assert database.get_candles("BTCUSDT", closed_only=False) == []


def test_historical_batch_is_safe_under_concurrent_replay(tmp_path):
    database = Database(tmp_path / "historical_concurrent.db", timeout=5)
    database.initialize()
    batch = [{"timestamp": f"2026-01-01T00:{minute:02d}:00Z", "open": 10,
              "high": 11, "low": 9, "close": 10.5, "volume": 1}
             for minute in range(10)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: database.add_historical_candles("BTCUSDT", batch), range(8)))
    assert sum(inserted for inserted, _ in results) == 10
    assert sum(duplicates for _, duplicates in results) == 70
    assert len(database.get_candles("BTCUSDT")) == 10


def test_multiactive_account_valuation_uses_updated_prices(tmp_path):
    database = Database(tmp_path / "multi_asset.db")
    database.initialize()
    database.initialize_account(10_000)
    database.buy("BTCUSDT", 0.5, 100, commission_rate=0.01, slippage_rate=0.02)
    database.buy("ETHUSDT", 2, 50, commission_rate=0.01, slippage_rate=0.02)

    summary = database.get_account_summary(prices={"BTCUSDT": 110, "ETHUSDT": 60})

    assert summary["cash"] == pytest.approx(9_845.47)
    assert summary["invested"] == pytest.approx(154.53)
    assert summary["market_value"] == pytest.approx(175)
    assert summary["unrealized_pnl"] == pytest.approx(20.47)
    assert summary["total_value"] == pytest.approx(10_020.47)


def test_missing_market_price_values_position_at_average_cost(tmp_path):
    database = Database(tmp_path / "missing_price.db")
    database.initialize()
    database.initialize_account(1_000)
    database.buy("SOLUSDT", 2, 50, commission_rate=0.02)

    summary = database.get_account_summary()

    assert summary["invested"] == pytest.approx(102)
    assert summary["market_value"] == pytest.approx(102)
    assert summary["unrealized_pnl"] == pytest.approx(0)
    assert summary["total_value"] == pytest.approx(1_000)


def _financial_snapshot(database):
    return {
        "account": database.get_account_summary(),
        "positions": {
            symbol: database.get_position(symbol)
            for symbol in ("BTCUSDT", "ETHUSDT")
        },
        "operations": database.list_operations(),
    }


def test_valuation_rejects_nonfinite_market_value_without_mutation(tmp_path):
    database = Database(tmp_path / "valuation_overflow.db")
    database.initialize()
    database.initialize_account(1_000)
    database.buy("BTCUSDT", 2, 10)
    before = _financial_snapshot(database)

    with pytest.raises(ValidationError):
        database.get_account_summary(prices={"BTCUSDT": 1e308})

    assert _financial_snapshot(database) == before
    _assert_no_nonfinite_financial_values(database)


def test_valuation_rejects_nonfinite_sum_across_assets_without_mutation(tmp_path):
    database = Database(tmp_path / "valuation_sum_overflow.db")
    database.initialize()
    database.initialize_account(100)
    database.buy("BTCUSDT", 0.9, 1)
    database.buy("ETHUSDT", 0.9, 1)
    before = _financial_snapshot(database)

    with pytest.raises(ValidationError):
        database.get_account_summary(prices={"BTCUSDT": 1e308, "ETHUSDT": 1e308})

    assert _financial_snapshot(database) == before
    _assert_no_nonfinite_financial_values(database)


def test_valuation_rejects_overflow_in_invested_sum_without_mutation(tmp_path):
    database = Database(tmp_path / "invested_sum_overflow.db")
    database.initialize()
    database.initialize_account(100)
    # Simula posiciones históricas/importadas con valores finitos individuales
    # cuya suma desborda; la API de compra no podría financiarlas con este saldo.
    with database.transaction() as conn:
        conn.executemany(
            "INSERT INTO positions(symbol, quantity, cost_basis, status, opened_at, updated_at) "
            "VALUES (?, ?, ?, 'OPEN', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            [("BTCUSDT", 1e308, 1e308), ("ETHUSDT", 1e308, 1e308)],
        )
    before = _raw_financial_snapshot(database)

    with pytest.raises(ValidationError):
        database.get_account_summary(prices={"BTCUSDT": 0.5, "ETHUSDT": 0.5})

    assert _raw_financial_snapshot(database) == before
    _assert_no_nonfinite_financial_values(database)


def _raw_financial_snapshot(database):
    conn = database.connect()
    try:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
            for table in ("accounts", "positions", "operations")
        }
    finally:
        conn.close()


def test_buy_records_fee_position_and_utc(db):
    op_id = db.buy("btc-usdt", 2, 100, commission_rate=0.01, slippage_rate=0.02,
                   metadata={"strategy": "test"})
    pos = db.get_position("BTC-USDT")
    op = db.list_operations()[0]
    assert op_id == op["id"]
    assert op["executed_price"] == pytest.approx(102)
    assert op["commission"] == pytest.approx(2.04)
    assert pos["quantity"] == pytest.approx(2)
    assert pos["cost_basis"] == pytest.approx(206.04)
    account = db.get_account_summary()
    assert account["cash"] == pytest.approx(1_000_000 - 206.04)
    assert account["invested"] == pytest.approx(206.04)
    assert account["total_value"] == pytest.approx(1_000_000)
    assert op["timestamp"].endswith("Z")
    assert json.loads(op["metadata_json"]) == {"strategy": "test"}


def test_partial_sale_then_full_close_preserves_cost_and_pnl(db):
    db.buy("BTCUSDT", 4, 100, commission_rate=0.01)
    partial_id = db.sell("BTCUSDT", 1, 120, commission_rate=0.01, slippage_rate=0.01)
    pos = db.get_position("BTCUSDT")
    partial = next(op for op in db.list_operations() if op["id"] == partial_id)
    assert pos["quantity"] == pytest.approx(3)
    assert pos["cost_basis"] == pytest.approx(303)
    assert partial["commission"] == pytest.approx(1.188)
    assert partial["cost_basis_closed"] == pytest.approx(101)
    assert partial["pnl"] == pytest.approx(16.612)
    account_after_partial = db.get_account_summary()
    assert account_after_partial["cash"] == pytest.approx(1_000_000 - 404 + 117.612)
    assert account_after_partial["invested"] == pytest.approx(303)
    assert account_after_partial["realized_pnl"] == pytest.approx(16.612)
    assert account_after_partial["unrealized_pnl"] == pytest.approx(0)

    close_id = db.sell("BTCUSDT", 3, 90, commission_rate=0.01)
    close = next(op for op in db.list_operations() if op["id"] == close_id)
    assert db.get_position("BTCUSDT") is None
    assert close["quantity"] == pytest.approx(3)
    assert close["cost_basis_closed"] == pytest.approx(303)
    assert close["pnl"] == pytest.approx(-35.7)
    account_after_close = db.get_account_summary()
    assert account_after_close["cash"] == pytest.approx(1_000_000 - 404 + 117.612 + 267.3)
    assert account_after_close["invested"] == pytest.approx(0)
    assert account_after_close["realized_pnl"] == pytest.approx(-19.088)


def test_account_summary_marks_unrealized_pnl(db):
    db.buy("BTCUSDT", 2, 100, commission_rate=0.01)
    summary = db.get_account_summary(prices={"btcusdt": 120})
    assert summary["market_value"] == pytest.approx(240)
    assert summary["unrealized_pnl"] == pytest.approx(38)
    assert summary["total_value"] == pytest.approx(1_000_000 + 38)


def test_buy_rejects_insufficient_cash(db):
    database = Database(db.path.parent / "small_account.db")
    database.initialize()
    database.initialize_account(100)
    with pytest.raises(InsufficientCashError):
        database.buy("BTCUSDT", 1, 100, commission_rate=0.01)
    assert database.get_position("BTCUSDT") is None
    assert database.list_operations() == []
    assert database.get_account_summary()["cash"] == pytest.approx(100)


def test_account_must_be_initialized_before_trade(db):
    uninitialized = Database(db.path.parent / "uninitialized.db")
    uninitialized.initialize()
    with pytest.raises(AccountNotInitializedError):
        uninitialized.buy("BTCUSDT", 1, 10)


def test_oversell_is_rejected_without_changes(db):
    db.buy("BTCUSDT", 1, 100)
    before = db.list_operations()
    with pytest.raises(InsufficientPositionError):
        db.sell("BTCUSDT", 1.01, 110)
    assert db.get_position("BTCUSDT")["quantity"] == pytest.approx(1)
    assert db.list_operations() == before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 0, -1])
def test_buy_rejects_invalid_quantity_or_price(db, value):
    with pytest.raises(ValidationError):
        db.buy("BTCUSDT", value, 100)
    with pytest.raises(ValidationError):
        db.buy("BTCUSDT", 1, value)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", ["quantity", "price", "commission_rate", "slippage_rate"])
def test_buy_rejects_boolean_numeric_inputs(db, field, value):
    kwargs = {field: value}
    with pytest.raises(ValidationError):
        db.buy("BTCUSDT", kwargs.pop("quantity", 1), kwargs.pop("price", 100),
               kwargs.pop("commission_rate", 0),
               slippage_rate=kwargs.pop("slippage_rate", 0))


@pytest.mark.parametrize("field", ["quantity", "price", "commission_rate", "slippage_rate"])
@pytest.mark.parametrize("value", [True, False])
def test_sell_rejects_boolean_numeric_inputs(db, field, value):
    db.buy("BTCUSDT", 2, 100)
    kwargs = {field: value}
    with pytest.raises(ValidationError):
        db.sell("BTCUSDT", kwargs.pop("quantity", 1), kwargs.pop("price", 100),
                kwargs.pop("commission_rate", 0),
                slippage_rate=kwargs.pop("slippage_rate", 0))


@pytest.mark.parametrize("rate", [float("nan"), float("inf"), -0.01, 1.01])
def test_rejects_invalid_rates(db, rate):
    with pytest.raises(ValidationError):
        db.buy("BTCUSDT", 1, 100, commission_rate=rate)


def test_json_rejects_nan_and_invalid_objects(db):
    with pytest.raises(ValidationError):
        db.add_signal("BTCUSDT", "BUY", details={"bad": math.nan})
    with pytest.raises(ValidationError):
        db.set_system_state("bad", {"x": math.inf})
    assert db.list_operations() == []


def test_candle_closed_is_immutable_but_open_can_be_updated(db):
    args = ("BTCUSDT", "1d", "2026-01-01T00:00:00Z", 10, 12, 9, 11, 100)
    db.add_candle(*args, closed=False)
    db.add_candle("BTCUSDT", "1d", "2026-01-01T00:00:00Z", 10, 13, 9, 12, 120,
                  closed=True)
    with pytest.raises(ValidationError, match="vela cerrada"):
        db.add_candle("BTCUSDT", "1d", "2026-01-01T00:00:00Z", 10, 14, 9, 13, 140)
    conn = db.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE candles SET close=99 WHERE symbol='BTCUSDT'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM candles WHERE symbol='BTCUSDT'")
    finally:
        conn.close()


def test_timestamps_require_timezone_and_normalize_to_utc(db):
    db.add_price("BTCUSDT", 10, timestamp="2026-01-01T03:00:00+03:00")
    conn = db.connect()
    try:
        assert conn.execute("SELECT timestamp FROM prices").fetchone()[0] == "2026-01-01T00:00:00Z"
    finally:
        conn.close()
    with pytest.raises(ValidationError):
        db.add_price("BTCUSDT", 10, timestamp="2026-01-01T00:00:00")


def test_explicit_transaction_rolls_back(db):
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            conn.execute("INSERT INTO prices(symbol, price, source, timestamp) VALUES ('BTC', 10, 'test', 't')")
            raise RuntimeError("force rollback")
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM prices").fetchone()[0] == 0


def test_failed_operation_rolls_back_position_and_operation(db):
    account_before = db.get_account_summary()
    with pytest.raises(ValidationError):
        db.buy("BTCUSDT", 1, 100, metadata={"nan": math.nan})
    assert db.get_position("BTCUSDT") is None
    assert db.list_operations() == []
    assert db.get_account_summary() == account_before


def test_failed_sale_after_position_update_rolls_back_everything(db, monkeypatch):
    db.buy("BTCUSDT", 2, 100)
    position_before = db.get_position("BTCUSDT")
    account_before = db.get_account_summary()
    operations_before = db.list_operations()

    def fail_metadata(*_args, **_kwargs):
        raise ValidationError("injected operation insert failure")

    monkeypatch.setattr(base_datos, "_json_object", fail_metadata)
    with pytest.raises(ValidationError, match="injected"):
        db.sell("BTCUSDT", 1, 120)

    assert db.get_position("BTCUSDT") == position_before
    assert db.get_account_summary() == account_before
    assert db.list_operations() == operations_before


@pytest.mark.parametrize("args", [(1e308, 1e308), (1, 1e308)])
def test_buy_overflow_is_rejected_without_nonfinite_storage(db, args):
    with pytest.raises((ValidationError, InsufficientCashError)):
        db.buy("BTCUSDT", args[0], args[1])
    _assert_no_nonfinite_financial_values(db)


def test_sale_overflow_rolls_back_without_nonfinite_storage(db):
    db.buy("BTCUSDT", 2, 10)
    position_before = db.get_position("BTCUSDT")
    account_before = db.get_account_summary()
    operations_before = db.list_operations()
    with pytest.raises(ValidationError):
        db.sell("BTCUSDT", 2, 1e308)
    assert db.get_position("BTCUSDT") == position_before
    assert db.get_account_summary() == account_before
    assert db.list_operations() == operations_before
    _assert_no_nonfinite_financial_values(db)


def _assert_no_nonfinite_financial_values(db):
    conn = db.connect()
    try:
        for table, columns in {
            "accounts": ("initial_capital", "cash", "realized_pnl"),
            "positions": ("quantity", "cost_basis"),
            "operations": ("quantity", "price", "executed_price", "commission", "gross_value",
                           "cost_basis_closed", "pnl"),
        }.items():
            for row in conn.execute(f"SELECT {', '.join(columns)} FROM {table}"):
                for value in row:
                    assert value is None or math.isfinite(value)
    finally:
        conn.close()


def test_sale_tolerance_closes_near_equal_amount_and_rejects_material_oversell(db):
    db.buy("BTCUSDT", 0.1 + 0.2, 10)
    db.sell("BTCUSDT", 0.3, 11)
    assert db.get_position("BTCUSDT") is None
    assert db.list_operations()[-1]["quantity"] == pytest.approx(0.1 + 0.2)

    db.buy("BTCUSDT", 0.3, 10)
    with pytest.raises(InsufficientPositionError):
        db.sell("BTCUSDT", 0.3000000001, 11)


def test_concurrent_buys_are_serialized_and_position_is_consistent(db):
    def buy_one(_):
        return db.buy("BTCUSDT", 1, 10)

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(buy_one, range(20)))
    assert len(set(ids)) == 20
    assert db.get_position("BTCUSDT")["quantity"] == pytest.approx(20)
    assert len(db.list_operations()) == 20


def test_concurrent_sells_cannot_oversell(db):
    db.buy("BTCUSDT", 1, 10)

    def sell_one(_):
        try:
            db.sell("BTCUSDT", 0.6, 11)
            return "sold"
        except InsufficientPositionError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sell_one, range(2)))
    assert sorted(results) == ["rejected", "sold"]
    assert db.get_position("BTCUSDT")["quantity"] == pytest.approx(0.4)
    assert len(db.list_operations()) == 2
