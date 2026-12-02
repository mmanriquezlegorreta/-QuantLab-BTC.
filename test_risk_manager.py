"""Tests del Risk Manager con DB SQLite temporal; no ejecuta operaciones."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from comun.base_datos import Database, AccountNotInitializedError
from servicios.risk_manager import RiskConfig, RiskManager


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "risk_test.db")
    database.initialize()
    return database


def _market(db, symbol="BTCUSDT", price=100.0, now=None, *, connected=True):
    now = now or datetime.now(timezone.utc)
    timestamp = now.isoformat().replace("+00:00", "Z")
    db.record_market_update(
        symbol, price, timestamp=timestamp, received_at=timestamp,
        details={"status": "connected" if connected else "disconnected",
                 "connected": connected, "updates_per_second": 1.0},
    )
    if not connected:
        db.record_market_status(
            symbol, {"status": "disconnected", "connected": False,
                     "last_update_utc": timestamp}, timestamp=timestamp,
        )


def _signal(db, symbol="BTCUSDT", side="BUY", now=None):
    now = now or datetime.now(timezone.utc)
    return db.add_signal(symbol, side, model="test_signal",
                         details={"reason": "unit-test",
                                  "indicators": {"historical_volatility_20": 0.01}},
                         timestamp=now.isoformat().replace("+00:00", "Z"))


def _account_and_market(db, *, capital=10_000.0, symbol="BTCUSDT", price=100.0, now=None):
    db.initialize_account(capital)
    _market(db, symbol, price, now)
    # Los casos de riesgo ordinarios ejercitan límites financieros; el modo
    # operativo queda explícitamente NORMAL en vez de depender de un default.
    RiskManager(db).set_emergency_mode("NORMAL", reason="fixture de límites")


def test_buy_is_authorized_with_conservative_sizing_without_execution(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    signal_id = _signal(db, now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "AUTHORIZED"
    assert result["values"]["authorized_notional"] == pytest.approx(10 / 1.01)
    assert result["values"]["authorized_quantity"] == pytest.approx((10 / 1.01) / 100)
    assert result["values"]["stop_loss"] < result["values"]["planned_entry_price"] < result["values"]["take_profit"]
    assert result["values"]["risk_amount_usd"] <= result["values"]["risk_budget_usd"]
    assert result["reserved_cash"] == pytest.approx(10)
    assert db.get_account_summary()["cash"] == pytest.approx(10_000)
    assert db.list_operations() == []
    assert db.get_position("BTCUSDT") is None


def test_buy_rejects_missing_or_invalid_volatility_for_protection(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    signal_id = db.add_signal("BTCUSDT", "BUY", model="test_signal",
                              details={"reason": "fixture_without_volatility"},
                              timestamp=now.isoformat())
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "proteccion_sl_tp_no_disponible_o_invalida"
    assert db.list_operations() == []
    assert db.get_position("BTCUSDT") is None


def test_risk_sizing_obeys_trade_order_exposure_and_loss_budget(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, capital=50_000, now=now)
    signal_id = _signal(db, now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    values = result["values"]
    assert result["decision"] == "AUTHORIZED"
    assert values["authorized_notional"] <= 10
    assert values["authorized_quantity"] * values["planned_entry_price"] <= 10
    assert values["risk_amount_usd"] <= values["risk_budget_usd"]
    assert values["asset_exposure"] + values["authorized_notional"] <= values["asset_exposure_limit"]
    assert values["portfolio_exposure"] + values["authorized_notional"] <= values["portfolio_exposure_limit"]


def test_proposed_notional_exceeding_asset_exposure_is_rejected(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, capital=10_000, now=now)
    config = RiskConfig(max_asset_exposure_fraction=0.01,
                        max_risk_fraction_per_trade=0.5,
                        max_trade_fraction_equity=0.5,
                        max_order_notional_usd=500)
    manager = RiskManager(db, config=config)
    first = _signal(db, now=now)
    assert manager.evaluate_signal(first, proposed_notional=90, now=now)["decision"] == "AUTHORIZED"
    second = _signal(db, now=now + timedelta(seconds=1))
    _market(db, now=now + timedelta(seconds=1))
    result = manager.evaluate_signal(second, proposed_notional=20, now=now + timedelta(seconds=1))
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "exposicion_maxima_por_activo_excedida"


def test_insufficient_cash_is_rejected(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, capital=100, now=now)
    signal_id = _signal(db, now=now)
    result = RiskManager(db, config=RiskConfig(
        max_trade_fraction_equity=1.0, max_risk_fraction_per_trade=1.0,
        max_order_notional_usd=200)).evaluate_signal(
        signal_id, proposed_notional=100, now=now,
    )
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "efectivo_disponible_insuficiente"
    assert result["values"]["cash"] == pytest.approx(100)
    logged = RiskManager(db).list_decisions()[0]
    assert logged["symbol"] == "BTCUSDT"
    assert logged["original_signal"] == "BUY"
    assert logged["reason"] == "efectivo_disponible_insuficiente"
    assert logged["values"]["evaluated_at_utc"].endswith("Z")


def test_asset_exposure_limit_rejects_excessive_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 9, 100)
    signal_id = _signal(db, now=now)
    config = RiskConfig(max_trade_fraction_equity=0.05, max_order_notional_usd=500)
    result = RiskManager(db, config=config).evaluate_signal(
        signal_id, proposed_notional=200, now=now,
    )
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "posicion_abierta_no_admite_apilar_otra_entrada"
    assert result["values"]["asset_exposure"] == pytest.approx(900)


def test_total_portfolio_exposure_limit_rejects_excessive_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, symbol="ETHUSDT", now=now)
    db.buy("ETHUSDT", 50, 100)
    _market(db, "BTCUSDT", 100, now)
    signal_id = _signal(db, "BTCUSDT", now=now)
    config = RiskConfig(max_trade_fraction_equity=0.1, max_order_notional_usd=500,
                        max_asset_exposure_fraction=0.5,
                        max_portfolio_exposure_fraction=0.5)
    result = RiskManager(db, config=config).evaluate_signal(
        signal_id, proposed_notional=100, now=now,
    )
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "exposicion_total_del_portafolio_excedida"


def test_maximum_open_positions_is_enforced(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, symbol="ETHUSDT", now=now)
    db.buy("ETHUSDT", 1, 100)
    _market(db, "BTCUSDT", 100, now)
    signal_id = _signal(db, "BTCUSDT", now=now)
    result = RiskManager(db, config=RiskConfig(max_open_positions=1)).evaluate_signal(
        signal_id, now=now,
    )
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "maximo_de_posiciones_abiertas_alcanzado"


@pytest.mark.parametrize("mode,expected", [
    ("stale", "cotizacion_atrasada"),
    ("disconnected", "activo_desconectado"),
])
def test_stale_or_disconnected_quote_is_rejected(db, mode, expected):
    now = datetime.now(timezone.utc)
    db.initialize_account(10_000)
    _market(db, price=100, now=now - timedelta(seconds=60) if mode == "stale" else now,
            connected=mode != "disconnected")
    signal_id = _signal(db, now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == expected


def test_low_activity_market_state_is_rejected_by_existing_risk_gate(db):
    now = datetime.now(timezone.utc)
    db.initialize_account(10_000)
    _market(db, price=100, now=now)
    stamp = now.isoformat().replace("+00:00", "Z")
    db.record_market_status("BTCUSDT", {
        "status": "low_activity", "connected": False,
        "data_quality_status": "LOW_ACTIVITY",
        "data_quality_reason": "intervalo_largo_con_actividad_confirmada",
        "last_update_utc": stamp,
    }, timestamp=stamp)
    signal_id = _signal(db, now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "activo_desconectado"


def test_daily_loss_limit_blocks_new_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 12, 100)
    first_id = _signal(db, now=now)
    config = RiskConfig(max_daily_loss_fraction=0.02,
                        max_unrealized_loss_fraction=0.5,
                        max_cumulative_realized_loss_fraction=0.5)
    manager = RiskManager(db, config=config)
    manager.evaluate_signal(first_id, now=now)
    later = now + timedelta(seconds=1)
    _market(db, price=70, now=later)
    second_id = _signal(db, now=later)
    result = manager.evaluate_signal(second_id, now=later)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "limite_perdida_diaria_alcanzado"
    assert result["values"]["daily_loss_fraction"] > 0.02


def test_drawdown_limit_blocks_new_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 12, 100)
    first_id = _signal(db, now=now)
    config = RiskConfig(max_daily_loss_fraction=1.0,
                        max_drawdown_fraction=0.05,
                        max_unrealized_loss_fraction=1.0,
                        max_cumulative_realized_loss_fraction=1.0)
    manager = RiskManager(db, config=config)
    manager.evaluate_signal(first_id, now=now)
    later = now + timedelta(seconds=1)
    _market(db, price=40, now=later)
    second_id = _signal(db, now=later)
    result = manager.evaluate_signal(second_id, now=later)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "drawdown_maximo_alcanzado"
    assert result["values"]["drawdown_fraction"] > 0.05


def test_cumulative_realized_loss_blocks_new_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 1, 100)
    db.sell("BTCUSDT", 1, 50)
    signal_id = _signal(db, now=now)
    config = RiskConfig(max_daily_loss_fraction=1.0,
                        max_drawdown_fraction=1.0,
                        max_unrealized_loss_fraction=1.0,
                        max_cumulative_realized_loss_fraction=0.004)
    result = RiskManager(db, config=config).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "limite_perdida_realizada_alcanzado"
    assert result["values"]["realized_loss_fraction"] == pytest.approx(0.005)


def test_unrealized_loss_limit_blocks_new_buy(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 10, 100)
    manager = RiskManager(db, config=RiskConfig(
        max_daily_loss_fraction=1.0, max_drawdown_fraction=1.0,
        max_unrealized_loss_fraction=0.05,
        max_cumulative_realized_loss_fraction=1.0,
    ))
    manager.refresh_metrics(now=now)
    later = now + timedelta(seconds=1)
    _market(db, price=40, now=later)
    signal_id = _signal(db, now=later)
    result = manager.evaluate_signal(signal_id, now=later)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "limite_perdida_no_realizada_alcanzado"
    assert result["values"]["unrealized_loss_fraction"] == pytest.approx(0.06)


def test_emergency_stop_blocks_all_new_authorizations(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 1, 100)
    manager = RiskManager(db)
    manager.set_emergency_stop(True, reason="manual test")
    assert RiskManager(db).emergency_status()["enabled"] is True
    buy_id = _signal(db, side="BUY", now=now)
    rejected = manager.evaluate_signal(buy_id, now=now)
    assert rejected["decision"] == "REJECTED"
    assert rejected["reason"] == "interruptor_de_emergencia_activo"

    later = now + timedelta(seconds=1)
    _market(db, now=later)
    sell_id = _signal(db, side="SELL", now=later)
    rejected_sell = manager.evaluate_signal(sell_id, now=later)
    assert rejected_sell["decision"] == "REJECTED"
    assert rejected_sell["reason"] == "interruptor_de_emergencia_activo"
    assert len(db.list_operations()) == 1


def test_valid_position_exit_is_authorized_without_creating_operation(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    db.buy("BTCUSDT", 1, 100)
    signal_id = _signal(db, side="SELL", now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "AUTHORIZED"
    assert result["values"]["authorized_quantity"] == pytest.approx(1)
    assert result["values"]["authorized_notional"] == pytest.approx(100)
    assert len(db.list_operations()) == 1


def test_duplicate_authorization_survives_manager_restart(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    signal_id = _signal(db, now=now)
    first = RiskManager(db).evaluate_signal(signal_id, now=now)
    restarted = RiskManager(db).evaluate_signal(signal_id, now=now + timedelta(seconds=1))
    assert first["decision"] == "AUTHORIZED"
    assert restarted["decision"] == "AUTHORIZED"
    assert restarted["duplicate"] is True
    assert len(RiskManager(db).list_decisions()) == 1
    assert db.get_account_summary()["cash"] == pytest.approx(10_000)


def test_concurrent_evaluation_cannot_duplicate_authorization(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, now=now)
    signal_id = _signal(db, now=now)
    def evaluate(_):
        return RiskManager(db).evaluate_signal(signal_id, now=now)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(evaluate, range(8)))
    assert sum(not result["duplicate"] for result in results) == 1
    assert len(RiskManager(db).list_decisions()) == 1


def test_concurrent_distinct_buys_reserve_cash_before_authorizing_next(db):
    now = datetime.now(timezone.utc)
    _account_and_market(db, capital=100, symbol="BTCUSDT", now=now)
    _market(db, "ETHUSDT", 100, now)
    signal_ids = [_signal(db, "BTCUSDT", now=now), _signal(db, "ETHUSDT", now=now)]
    manager = RiskManager(db, config=RiskConfig(
        max_trade_fraction_equity=0.9,
            max_risk_fraction_per_trade=1.0,
            max_order_notional_usd=90,
        max_asset_exposure_fraction=1.0,
        max_portfolio_exposure_fraction=1.0,
    ))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda signal_id: manager.evaluate_signal(signal_id, now=now),
                                signal_ids))
    assert sum(result["decision"] == "AUTHORIZED" for result in results) == 2
    assert sum(result["reserved_cash"] for result in results) <= 100
    assert db.get_account_summary()["cash"] == pytest.approx(100)


def test_uninitialized_account_is_not_created_implicitly(db):
    now = datetime.now(timezone.utc)
    _market(db, now=now)
    signal_id = _signal(db, now=now)
    result = RiskManager(db).evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "cuenta_no_inicializada"
    with pytest.raises(AccountNotInitializedError):
        db.get_account_summary()
