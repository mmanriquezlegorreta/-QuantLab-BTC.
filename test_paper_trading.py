from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json

import pytest

from comun.base_datos import Database
from servicios.paper_trading import PaperTradingConfig, PaperTradingEngine
from servicios.risk_manager import RiskConfig, RiskManager


@pytest.fixture
def setup(tmp_path):
    db = Database(tmp_path / "paper.sqlite")
    db.initialize()
    db.initialize_account(10_000)
    risk = RiskManager(db, config=RiskConfig(reservation_ttl_seconds=60,
                                             estimated_execution_cost_fraction=.05))
    risk.set_emergency_mode("NORMAL")
    engine = PaperTradingEngine(db, risk_manager=risk,
                                config=PaperTradingConfig(commission_rate=.01, slippage_rate=.02))
    return db, risk, engine


def market(db, symbol, price, now, connected=True):
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    db.record_market_update(symbol, price, timestamp=stamp, received_at=stamp,
                            details={"connected": connected, "status": "connected" if connected else "disconnected",
                                     "data_quality_status": "FRESH" if connected else "DISCONNECTED"})
    if not connected:
        db.record_market_status(symbol, {"connected": False, "status": "disconnected"}, timestamp=stamp)


def authorize(db, risk, side, symbol="BTCUSDT", now=None, **kwargs):
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat().replace("+00:00", "Z")
    signal_id = db.add_signal(symbol, side, model="paper-test",
                              details={"indicators": {"historical_volatility_20": 0.01}},
                              timestamp=stamp)
    decision = risk.evaluate_signal(signal_id, now=now, **kwargs)
    return decision


def test_authorized_buy_applies_commission_and_slippage(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    result = engine.execute_authorization(auth["risk_decision_id"], now=now)
    assert result["status"] == "EXECUTED"
    assert result["executed_price"] == pytest.approx(102)
    assert result["values"]["order_notional_usd"] <= 10
    assert result["values"]["risk_amount_usd"] <= result["values"]["risk_budget_usd"]
    assert db.get_account_summary()["cash"] == pytest.approx(
        10_000 - result["quantity"] * 102 * 1.01)
    assert db.list_operations()[0]["commission"] > 0
    position = db.get_position("BTCUSDT")
    assert position["stop_loss"] < position["entry_price"] < position["take_profit"]


@pytest.mark.parametrize("trigger", ["stop_loss", "take_profit"])
def test_protective_stop_and_target_exit_through_risk_manager(setup, trigger):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    buy = authorize(db, risk, "BUY", now=now)
    executed = engine.execute_authorization(buy["risk_decision_id"], now=now)
    assert executed["status"] == "EXECUTED"
    position = db.get_position("BTCUSDT")
    breached = (position["stop_loss"] - 0.05 if trigger == "stop_loss"
                else position["take_profit"] + 0.05)
    later = now + timedelta(seconds=2)
    market(db, "BTCUSDT", breached, later)
    exits = engine.evaluate_protective_exits(now=later)
    assert len(exits) == 1
    assert exits[0]["risk_decision"] == "AUTHORIZED"
    assert exits[0]["exit_reason"] == trigger
    result = engine.execute_authorization(exits[0]["risk_decision_id"], now=later)
    assert result["status"] == "EXECUTED"
    assert db.get_position("BTCUSDT") is None
    operation = db.list_operations(limit=1)[0]
    assert json.loads(operation["metadata_json"])["exit_reason"] == trigger
    conn = db.connect()
    try:
        closed = conn.execute("SELECT last_exit_reason FROM positions WHERE symbol='BTCUSDT' AND status='CLOSED'").fetchone()
        assert closed["last_exit_reason"] == trigger
    finally:
        conn.close()


def test_stale_quote_does_not_trigger_protective_exit(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    buy = authorize(db, risk, "BUY", now=now)
    assert engine.execute_authorization(buy["risk_decision_id"], now=now)["status"] == "EXECUTED"
    position = db.get_position("BTCUSDT")
    stale = now + timedelta(seconds=20)
    market(db, "BTCUSDT", position["stop_loss"] - 1,
           now - timedelta(seconds=20))
    assert engine.evaluate_protective_exits(now=stale) == []
    assert db.get_position("BTCUSDT") is not None


def test_sell_partial_and_full_close(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    db.buy("BTCUSDT", 2, 100)
    partial = authorize(db, risk, "SELL", now=now, proposed_quantity=0.5)
    result = engine.execute_authorization(partial["risk_decision_id"], now=now)
    assert result["status"] == "EXECUTED"
    assert db.get_position("BTCUSDT")["quantity"] == pytest.approx(1.5)
    full = authorize(db, risk, "SELL", now=now)
    assert engine.execute_authorization(full["risk_decision_id"], now=now)["status"] == "EXECUTED"
    assert db.get_position("BTCUSDT") is None


def test_expired_authorization_is_consumed_as_rejected(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    result = engine.execute_authorization(auth["risk_decision_id"], now=now + timedelta(seconds=61))
    assert result["status"] == "REJECTED"
    assert result["reason"] == "autorizacion_vencida"


def test_duplicate_authorization_cannot_execute_twice(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now); ident = auth["risk_decision_id"]
    first = engine.execute_authorization(ident, now=now)
    second = engine.execute_authorization(ident, now=now)
    assert first["status"] == "EXECUTED" and second["duplicate"] is True
    assert len(db.list_operations()) == 1


def test_rejects_changed_price_when_reservation_is_insufficient(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    later = now + timedelta(seconds=1); market(db, "BTCUSDT", 10_000, later)
    result = engine.execute_authorization(auth["risk_decision_id"], now=later)
    assert result["status"] == "REJECTED"
    assert result["reason"] == "reserva_de_efectivo_insuficiente"


def test_never_spends_cash_that_is_no_longer_available(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    with db.transaction() as conn:
        conn.execute("UPDATE accounts SET cash=0 WHERE account_id='default'")
    result = engine.execute_authorization(auth["risk_decision_id"], now=now)
    assert result["status"] == "FAILED"
    assert db.get_account_summary()["cash"] == 0
    assert db.get_position("BTCUSDT") is None
    assert db.list_operations() == []


def test_stale_quote_is_rejected(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    result = engine.execute_authorization(auth["risk_decision_id"], now=now + timedelta(seconds=11))
    assert result["status"] == "REJECTED"
    assert result["reason"] == "cotizacion_atrasada_o_timestamp_invalido"


def test_rejects_disconnected_quote(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    later = now + timedelta(seconds=1); market(db, "BTCUSDT", 100, later, connected=False)
    assert engine.execute_authorization(auth["risk_decision_id"], now=later)["status"] == "REJECTED"


def test_low_activity_state_blocks_previously_authorized_paper_execution(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc)
    market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    stamp = now.isoformat().replace("+00:00", "Z")
    db.record_market_status("BTCUSDT", {
        "status": "low_activity", "connected": False,
        "data_quality_status": "LOW_ACTIVITY",
        "data_quality_reason": "intervalo_largo_con_actividad_confirmada",
        "last_update_utc": stamp,
    }, timestamp=stamp)
    result = engine.execute_authorization(auth["risk_decision_id"], now=now)
    assert result["status"] == "REJECTED"
    assert result["reason"] in {
        "activo_desconectado", "activo_desconectado_o_sin_cotizacion",
    }
    assert db.list_operations() == []


def test_rollback_restores_account_position_and_operation(setup, monkeypatch):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now)
    before = db.get_account_summary()
    original = db.buy_in_transaction
    def update_then_fail(conn, *args, **kwargs):
        original(conn, *args, **kwargs)
        raise RuntimeError("injected failure")
    monkeypatch.setattr(db, "buy_in_transaction", update_then_fail)
    result = engine.execute_authorization(auth["risk_decision_id"], now=now)
    assert result["status"] == "FAILED"
    assert db.get_account_summary() == before
    assert db.get_position("BTCUSDT") is None
    assert db.list_operations() == []
    assert db.get_paper_execution(auth["risk_decision_id"])["status"] == "FAILED"


def test_concurrent_consumption_is_idempotent(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now); ident = auth["risk_decision_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: engine.execute_authorization(ident, now=now), range(2)))
    assert sum(result["status"] == "EXECUTED" and not result["duplicate"] for result in results) == 1
    assert sum(bool(result["duplicate"]) for result in results) == 1
    assert len(db.list_operations()) == 1


def test_emergency_modes_block_buys_but_permit_sell_reduction(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    risk.set_emergency_mode("BLOCK_BUYS")
    buy = authorize(db, risk, "BUY", now=now)
    assert buy["decision"] == "REJECTED"
    risk.set_emergency_mode("NORMAL")
    db.buy("BTCUSDT", 1, 100)
    sell = authorize(db, risk, "SELL", now=now)
    risk.set_emergency_mode("BLOCK_BUYS")
    assert engine.execute_authorization(sell["risk_decision_id"], now=now)["status"] == "EXECUTED"
    risk.set_emergency_mode("HALT_ALL")
    buy2 = authorize(db, risk, "BUY", now=now)
    assert buy2["decision"] == "REJECTED"


def test_consumed_authorization_survives_engine_recreation(setup):
    db, risk, engine = setup
    now = datetime.now(timezone.utc); market(db, "BTCUSDT", 100, now)
    auth = authorize(db, risk, "BUY", now=now); ident = auth["risk_decision_id"]
    engine.execute_authorization(ident, now=now)
    restarted = PaperTradingEngine(db, risk_manager=risk)
    assert restarted.execute_authorization(ident, now=now)["duplicate"] is True

