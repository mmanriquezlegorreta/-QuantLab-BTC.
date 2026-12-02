"""Integración aislada Signal Engine -> Risk Manager -> Alpaca Paper fake.

Todas las velas/cotizaciones aquí son fixtures sintéticos de prueba. El fake
del broker no tiene cliente HTTP y no puede enviar solicitudes externas.
"""
from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from comun.base_datos import Database
from servicios.alpaca_execution_ledger import AlpacaExecutionLedger
from servicios.alpaca_paper_execution import AlpacaPaperExecutionEngine
from servicios.alpaca_paper_adapter import AlpacaAdapterError, MEXC_TO_ALPACA_SYMBOLS
from servicios.risk_manager import RiskManager
from servicios.signal_engine import SignalEngine


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _alpaca_auth_values(values=None, **extra):
    now = datetime.now(timezone.utc)
    return {
        "authorization_provider": "alpaca_paper",
        "account_scope": "alpaca-paper",
        "signal_generated_at_utc": _utc_text(now),
        "signal_expires_at_utc": _utc_text(now + timedelta(seconds=10)),
        **(values or {}),
        **extra,
    }


def _candles_for(side: str) -> list[float]:
    if side == "BUY":
        return [100.0, 99.99, 99.98, 99.97, 99.96, 99.95, 99.94, 99.93,
                99.92, 99.91, 99.90, 99.89, 99.88, 99.87, 99.86, 99.85,
                99.84, 99.83, 99.88, 99.93, 99.98, 100.03]
    return [100.0, 100.01, 100.02, 100.03, 100.04, 100.05, 100.06, 100.07,
            100.08, 100.09, 100.10, 100.11, 100.12, 100.13, 100.14, 100.15,
            100.16, 100.17, 100.12, 100.07, 100.02, 99.97]


def _seed_market(db: Database, side: str, *, symbol: str = "BTCUSDT") -> float:
    now = datetime.now(timezone.utc)
    current_minute = now.replace(second=0, microsecond=0)
    timestamps = [current_minute - timedelta(minutes=22 - index) for index in range(22)]
    closes = _candles_for(side)
    for stamp, close in zip(timestamps, closes):
        db.add_candle(symbol, "Min1", _utc_text(stamp), close, close, close, close,
                      1.0, closed=True, source="synthetic_test_fixture")
    quote_time = _utc_text(now)
    db.record_market_update(symbol, closes[-1], timestamp=quote_time,
                            received_at=quote_time,
                            details={"data_quality_status": "FRESH", "connected": True,
                                     "fixture": "synthetic_test_only"})
    return closes[-1]


class FakeAlpacaPaper:
    """In-memory Paper broker double; intentionally has no HTTP client."""
    def __init__(self, *, initial_cash=50_000.0, positions=None):
        self.cash = initial_cash
        self.equity = 50_000.0
        self.positions = list(positions or [])
        self.orders = {}
        self.fills = []
        self.submit_calls = []
        self.cancel_calls = []
        self.get_account_calls = 0
        self.risk_context_calls = 0
        self.quote_refresh_calls = []
        self.context_quote_age_seconds = 0.0
        self.refresh_quote_age_seconds = 0.0
        self.submit_exception_after_store = False
        self.submit_exception_without_store = False
        self.next_status = "filled"

    def get_account(self):
        self.get_account_calls += 1
        return {"environment": "PAPER", "status": "ACTIVE", "crypto_status": "ACTIVE",
                "currency": "USD", "cash": self.cash, "equity": self.equity}

    def get_eligible_assets(self):
        return {"eligible_count": len(MEXC_TO_ALPACA_SYMBOLS), "assets": [
            {"mexc_symbol": mexc, "alpaca_symbol": alpaca, "eligible": True,
             "min_trade_increment": 0.000001, "price_increment": 0.01,
             "min_order_size": 0.0001}
            for mexc, alpaca in MEXC_TO_ALPACA_SYMBOLS.items()
        ]}

    @staticmethod
    def _quotes(symbols=None, age_seconds=0.0):
        quote_time = _utc_text(datetime.now(timezone.utc) - timedelta(seconds=age_seconds))
        return {pair: {"symbol": pair, "bid_price": 99.97, "bid_size": 1000.0,
                       "ask_price": 100.0, "ask_size": 1000.0,
                       "timestamp": quote_time, "source": "synthetic_fixture_only"}
                for pair in (symbols or MEXC_TO_ALPACA_SYMBOLS.values())}

    def get_risk_context(self):
        self.risk_context_calls += 1
        quotes = self._quotes(age_seconds=self.context_quote_age_seconds)
        return {"usable_for_risk": True, "reason": "fills_and_fees_reconciled",
                "provider": "alpaca_paper", "currency": "USD",
                "account_cash": self.cash, "account_equity": self.equity,
                "quote_balances": {"USD": self.cash, "USDT": self.cash},
                "quote_balance_source": "synthetic_fixture_only",
                "market_quotes": quotes,
                "risk_capital_limit": 50_000.0, "risk_available_cash": min(self.cash, 50_000),
                "risk_equity": min(self.equity, 50_000), "buying_power_ignored": True,
                "buying_power": 100_000.0,
                "portfolio_exposure": sum(float(p["market_value"]) for p in self.positions),
                "open_position_count": len(self.positions), "realized_pnl": 0.0,
                "realized_pnl_complete": True,
                "unrealized_pnl": sum(float(p["unrealized_pnl"]) for p in self.positions),
                "positions": list(self.positions),
                "asset_eligibility": self.get_eligible_assets()["assets"]}

    def get_latest_crypto_quotes(self, symbols=None):
        return self._quotes(symbols, age_seconds=self.refresh_quote_age_seconds)

    def get_positions(self):
        return [{**item, "alpaca_symbol": MEXC_TO_ALPACA_SYMBOLS.get(item.get("mexc_symbol")),
                 "average_entry_price": item.get("average_entry_price", 100.0)}
                for item in self.positions]

    def refresh_crypto_quote(self, mexc_symbol):
        self.quote_refresh_calls.append(mexc_symbol)
        pair = MEXC_TO_ALPACA_SYMBOLS.get(mexc_symbol)
        return self.get_latest_crypto_quotes([pair]).get(pair) if pair else None

    def get_order_by_client_order_id(self, client_order_id):
        return self.orders.get(client_order_id)

    def submit_limit_ioc_order(self, *, symbol, side, quantity, limit_price, client_order_id):
        self.submit_calls.append({"symbol": symbol, "side": side, "quantity": quantity,
                                  "limit_price": limit_price, "client_order_id": client_order_id})
        if self.submit_exception_without_store:
            self.submit_exception_without_store = False
            raise AlpacaAdapterError("submission_timeout")
        mexc_symbol = next(key for key, value in MEXC_TO_ALPACA_SYMBOLS.items() if value == symbol)
        fill_price = min(limit_price, 100.03) if side == "buy" else max(limit_price, 99.97)
        order_id = f"00000000-0000-0000-0000-{len(self.submit_calls):012d}"
        filled_quantity = quantity if self.next_status == "filled" else quantity / 2
        notional = filled_quantity * fill_price
        order = {"order_id": order_id, "client_order_id": client_order_id,
                 "symbol": symbol, "side": side, "type": "limit", "status": self.next_status,
                 "quantity": quantity,
                 "filled_quantity": filled_quantity,
                 "filled_average_price": fill_price if filled_quantity > 0 else None}
        self.orders[client_order_id] = order
        if self.submit_exception_after_store:
            self.submit_exception_after_store = False
            raise AlpacaAdapterError("submission_timeout")
        fill = {"activity_id": f"fill-{len(self.submit_calls)}", "order_id": order_id,
                "client_order_id": client_order_id, "symbol": symbol, "side": side,
                "quantity": filled_quantity, "price": fill_price,
                "transaction_time": _utc_text(datetime.now(timezone.utc))}
        self.fills.append(fill)
        existing = next((p for p in self.positions if p["mexc_symbol"] == mexc_symbol), None)
        if side == "buy":
            self.cash -= notional
            if existing:
                existing["quantity"] += filled_quantity
                existing["market_value"] += notional
            else:
                self.positions.append({"mexc_symbol": mexc_symbol, "quantity": filled_quantity,
                                       "market_value": notional, "unrealized_pnl": 0.0})
        else:
            self.cash += notional
            if existing:
                existing["quantity"] -= filled_quantity
                existing["market_value"] = max(0.0, existing["market_value"] - notional)
                if existing["quantity"] <= 1e-9:
                    self.positions.remove(existing)
        return order

    def get_fills(self, *, limit=500):
        return list(self.fills)[-limit:]

    def get_fee_activities(self, *, activity_type, limit=500):
        return []

    def get_orders(self, *, limit=500):
        return list(self.orders.values())[-limit:]

    def get_order(self, order_id):
        return next(order for order in self.orders.values() if order["order_id"] == order_id)

    def cancel_order(self, order_id):
        self.cancel_calls.append(order_id)
        return True


def _build(tmp_path, *, side, positions=None, execution_enabled=True,
           max_order_notional_usd=None):
    db = Database(tmp_path / "quantlab-test.sqlite")
    db.initialize()
    db.initialize_account(50_000, account_id="paper_50000")
    risk = RiskManager(db, account_id="paper_50000")
    risk.set_emergency_mode("NORMAL", reason="fixture de prueba aislada")
    engine = SignalEngine(db, risk_manager=risk)
    last_price = _seed_market(db, side)
    ledger = AlpacaExecutionLedger(tmp_path / "alpaca-sidecar.sqlite")
    broker = FakeAlpacaPaper(positions=positions)
    runner = AlpacaPaperExecutionEngine(
        adapter=broker, ledger=ledger, database=db, risk_manager=risk,
        signal_engine=engine, risk_data_source=broker,
        execution_enabled=execution_enabled, poll_interval_seconds=0.02,
        max_order_notional_usd=max_order_notional_usd,
        reconcile_interval_seconds=1,
    )
    engine.set_alpaca_risk_evaluator(runner.evaluate_signal)
    summary_before = db.get_account_summary(account_id="paper_50000")
    market = {"BTCUSDT": {"connected": True, "status": "connected",
                           "data_quality_status": "FRESH",
                           "last_update_utc": _utc_text(datetime.now(timezone.utc))}}
    return db, risk, engine, runner, ledger, broker, market, last_price, summary_before


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_signal_risk_and_alpaca_paper_poller_executes_one_fixture_order(tmp_path, side):
    positions = ([{"mexc_symbol": "BTCUSDT", "quantity": 2.0, "market_value": 200.0,
                   "unrealized_pnl": 0.0}] if side == "SELL" else None)
    db, risk, signals, runner, ledger, broker, market, price, summary_before = _build(
        tmp_path, side=side, positions=positions, max_order_notional_usd=10.0)
    signal_ids = []

    async def scenario():
        await runner.start()
        result = await signals.analyze_once(["BTCUSDT"], market)
        assert result["BTCUSDT"]["signal"] == side
        signal_id = result["BTCUSDT"]["signal_id"]
        signal_ids.append(signal_id)
        assert result["BTCUSDT"]["alpaca_risk_decision"]["decision"] == "AUTHORIZED"
        assert result["BTCUSDT"]["risk_decision"] is None
        assert risk.list_decisions(limit=20) == []
        risk_values = result["BTCUSDT"]["alpaca_risk_decision"]["values"]
        assert risk_values["risk_capital_limit"] == 50_000.0
        assert risk_values["buying_power_ignored"] is True
        assert risk_values["authorization_provider"] == "alpaca_paper"
        assert risk_values["account_scope"] == "alpaca-paper"
        if side == "BUY":
            assert risk_values["max_trade_notional_usd"] == pytest.approx(500.0)
            assert risk_values["alpaca_order_notional_cap_usd"] == pytest.approx(10.0)
            assert risk_values["stop_loss"] < risk_values["planned_entry_price"] < risk_values["take_profit"]
            assert risk_values["risk_amount_usd"] <= risk_values["risk_budget_usd"]
            assert risk_values["authorized_limit_notional_usd"] <= 10.0 + 1e-9
            assert risk_values["quote_currency"] == "USD"
            assert risk_values["quote_balance_usd"] == 50_000
            assert risk_values["alpaca_execution_reference_usd"] == 100.0
            assert risk_values["limit_price"] == pytest.approx(101.0)
        for _ in range(100):
            row = ledger.get_by_signal_id(signal_id)
            if row and row["status"] == "FILLED":
                break
            await asyncio.sleep(0.02)
        await runner.stop(cancel_open=False)
        assert ledger.get_by_signal_id(signal_id)["status"] == "FILLED"

    asyncio.run(scenario())
    signal_id = signal_ids[0]
    order = ledger.list_orders()[0]
    assert len(broker.submit_calls) == 1
    assert order["broker_order_id"] == next(iter(broker.orders.values()))["order_id"]
    assert order["filled_quantity"] == pytest.approx(order["quantity"])
    assert order["filled_average_price"] is not None
    independent_notional = order["filled_quantity"] * order["filled_average_price"]
    assert independent_notional > 0
    submitted = broker.submit_calls[0]
    assert submitted["quantity"] * submitted["limit_price"] <= 10.0 + 1e-9
    assert len(ledger.snapshot()) >= 4  # separate sidecar counters are present
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _n: runner.process_authorization(order["id"]), range(2)))
    assert results == [None, None]
    after = db.get_account_summary(account_id="paper_50000")
    assert after == summary_before  # Alpaca activity never mutates local paper_50000.
    assert ledger.get_by_signal_id(signal_id)["values"]["authorization_provider"] == "alpaca_paper"
    assert runner.state == "stopped"


def test_sell_signal_without_alpaca_position_is_rejected_in_separate_ledger(tmp_path):
    _db, _risk, signals, _runner, ledger, broker, market, _price, _summary = _build(
        tmp_path, side="SELL", positions=None)
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    assert result["signal"] == "SELL"
    assert result["alpaca_risk_decision"]["decision"] == "REJECTED"
    assert result["alpaca_risk_decision"]["reason"] == "no_existe_posicion_alpaca"
    assert ledger.get_by_signal_id(result["signal_id"])["decision"] == "REJECTED"
    assert broker.submit_calls == []


def test_hold_and_expired_signals_are_rejected_by_alpaca_risk_without_orders(tmp_path):
    db, risk, _signals, runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    stamp = _utc_text(now)
    hold_id = db.add_signal("BTCUSDT", "HOLD", model="technical_v1",
                            details={"generated_at_utc": stamp, "fixture": "synthetic"},
                            timestamp=stamp)
    hold = risk.evaluate_alpaca_signal(hold_id, data_source=broker, ledger=ledger)
    assert hold["decision"] == "REJECTED"
    assert hold["reason"] == "signal_no_accionable"
    assert broker.risk_context_calls == 0

    old_stamp = _utc_text(now - timedelta(seconds=30))
    expired_id = db.add_signal("BTCUSDT", "BUY", model="technical_v1",
                               details={"generated_at_utc": old_stamp,
                                        "fixture": "synthetic"}, timestamp=stamp)
    expired = risk.evaluate_alpaca_signal(expired_id, data_source=broker, ledger=ledger)
    assert expired["decision"] == "REJECTED"
    assert expired["reason"] == "senal_expirada_o_timestamp_invalido"
    assert broker.risk_context_calls == 0
    assert runner.ledger.snapshot()["fills"] == 0
    assert broker.submit_calls == []


def test_alpaca_buy_rejects_signal_without_volatility_protection(tmp_path):
    db, risk, _signals, runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    stamp = _utc_text(now)
    signal_id = db.add_signal("BTCUSDT", "BUY", model="technical_v1",
                              details={"generated_at_utc": stamp,
                                       "fixture": "synthetic_without_volatility"},
                              timestamp=stamp)
    result = runner.evaluate_signal(signal_id, now=now)
    assert result["decision"] == "REJECTED"
    assert result["reason"] == "proteccion_sl_tp_no_disponible_o_invalida"
    assert broker.submit_calls == []
    assert ledger.get_by_signal_id(signal_id)["decision"] == "REJECTED"


@pytest.mark.parametrize("trigger", ["stop_loss", "take_profit"])
def test_alpaca_client_side_protection_authorizes_exit_without_native_bracket(
        tmp_path, monkeypatch, trigger):
    db, risk, signals, runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY")
    import asyncio
    analyzed = asyncio.run(signals.analyze_once(["BTCUSDT"], _market))
    entry_signal_id = analyzed["BTCUSDT"]["signal_id"]
    authorization = ledger.get_by_signal_id(entry_signal_id)
    assert authorization and authorization["decision"] == "AUTHORIZED"
    entry = runner.process_authorization(authorization["id"])
    assert entry["status"] == "FILLED"
    values = ledger.get_by_signal_id(entry_signal_id)["values"]
    level = values["stop_loss"] if trigger == "stop_loss" else values["take_profit"]
    now = datetime.now(timezone.utc)
    quote_bid = level - 0.01 if trigger == "stop_loss" else level + 0.01
    quote_time = _utc_text(now)
    pair = MEXC_TO_ALPACA_SYMBOLS["BTCUSDT"]
    monkeypatch.setattr(broker, "get_latest_crypto_quotes", lambda symbols=None: {
        pair: {"symbol": pair, "bid_price": quote_bid, "bid_size": 1000,
               "ask_price": quote_bid + 0.01, "ask_size": 1000,
               "timestamp": quote_time, "source": "synthetic_fixture_only"}
    })

    results = runner.evaluate_protective_exits(now=now)

    assert len(results) == 1
    assert results[0]["decision"] == "AUTHORIZED"
    assert results[0]["exit_reason"] == trigger
    exit_decision = ledger.get_by_signal_id(results[0]["signal_id"])
    assert exit_decision["decision"] == "AUTHORIZED"
    assert exit_decision["values"]["protective_exit_reason"] == trigger
    assert len(broker.submit_calls) == 1  # monitor authorizes; it does not submit an exit itself


def test_mexc_symbol_without_explicit_alpaca_pair_is_rejected_in_alpaca_ledger(tmp_path):
    db, risk, _signals, _runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    stamp = _utc_text(now)
    signal_id = db.add_signal(
        "BULLAUSDT", "BUY", model="technical_v1",
        details={"generated_at_utc": stamp, "fixture": "synthetic_test_only"},
        timestamp=stamp,
    )

    decision = risk.evaluate_alpaca_signal(signal_id, data_source=broker, ledger=ledger)

    assert decision["decision"] == "REJECTED"
    assert decision["reason"] == "no_explicit_alpaca_pair_mapping"
    assert ledger.get_by_signal_id(signal_id)["decision"] == "REJECTED"
    assert broker.risk_context_calls == 0
    assert broker.submit_calls == []


def test_executor_rejects_authorization_without_alpaca_provenance(tmp_path):
    _db, _risk, _signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    authorization = ledger.authorize(
        signal_id=999, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="untrusted legacy fixture",
        values={"mexc_reference_price_usdt": price,
                "alpaca_execution_reference_usd": 100.0,
                "limit_guard_fraction": 0.01},
        quantity=0.1, notional=10.0, limit_price=101.0,
        client_order_id="qlbtc-untrusted-000000000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    result = runner.process_authorization(authorization["id"])
    assert result["status"] == "REJECTED"
    assert result["reason"] == "authorization_not_from_alpaca_risk_flow"
    assert broker.submit_calls == []


def test_local_sqlite_authorization_is_not_consumable_by_alpaca_executor(tmp_path):
    db, _risk, signals, runner, ledger, broker, market, _price, summary_before = _build(
        tmp_path, side="BUY")
    signals.set_alpaca_risk_evaluator(None)
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    local_decision = result["risk_decision"]
    assert local_decision["decision"] == "AUTHORIZED"
    assert result["alpaca_risk_decision"] is None
    assert not ledger.path.exists()

    # The executor queries only the separate Alpaca sidecar; a local decision
    # identifier cannot be claimed or submitted through it.
    assert runner.process_authorization(local_decision["risk_decision_id"]) is None
    assert broker.submit_calls == []
    assert db.get_account_summary(account_id="paper_50000") == summary_before


def test_alpaca_authorization_does_not_write_local_risk_decision(tmp_path, monkeypatch):
    _db, risk, signals, _runner, ledger, broker, market, _price, _summary = _build(
        tmp_path, side="BUY")

    def local_must_not_run(*_args, **_kwargs):
        pytest.fail("la ruta Alpaca no debe crear una decisión en el ledger local")

    monkeypatch.setattr(risk, "evaluate_signal", local_must_not_run)
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    assert result["risk_decision"] is None
    assert result["alpaca_risk_decision"]["decision"] == "AUTHORIZED"
    assert ledger.get_by_signal_id(result["signal_id"])["values"]["account_scope"] == "alpaca-paper"
    assert risk.list_decisions(limit=20) == []
    assert broker.submit_calls == []


def test_alpaca_engine_default_off_and_fastapi_never_autostarts(tmp_path):
    db = Database(tmp_path / "local.sqlite")
    db.initialize()
    risk = RiskManager(db)
    signal_engine = SignalEngine(db, risk_manager=risk)
    broker = FakeAlpacaPaper()
    runner = AlpacaPaperExecutionEngine(
        adapter=broker, ledger=AlpacaExecutionLedger(tmp_path / "external.sqlite"),
        database=db, risk_manager=risk, signal_engine=signal_engine,
        risk_data_source=broker,
    )
    assert runner.status_snapshot()["state"] == "stopped"
    assert runner.status_snapshot()["automatic_start_on_restart"] is False
    assert signal_engine._alpaca_risk_evaluator is None
    with pytest.raises(PermissionError, match="feature_flag_disabled"):
        asyncio.run(runner.start())
    assert broker.get_account_calls == 0


def test_alpaca_start_refuses_to_run_beside_local_paper_engine(tmp_path):
    class LocalPaper:
        def status_snapshot(self): return {"state": "running", "running": True}
    db = Database(tmp_path / "local-paper-running.sqlite")
    db.initialize()
    risk = RiskManager(db)
    signal_engine = SignalEngine(db, risk_manager=risk)
    broker = FakeAlpacaPaper()
    runner = AlpacaPaperExecutionEngine(
        adapter=broker, ledger=AlpacaExecutionLedger(tmp_path / "outside-paper.sqlite"),
        database=db, risk_manager=risk, signal_engine=signal_engine,
        risk_data_source=broker, local_paper_engine=LocalPaper(), execution_enabled=True,
    )
    with pytest.raises(PermissionError, match="local_paper_engine_must_be_stopped"):
        asyncio.run(runner.start())
    assert broker.get_account_calls == 0


def test_expired_authorization_is_never_submitted_and_is_marked_expired(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({
            "mexc_reference_price_usdt": price,
            "alpaca_execution_reference_usd": 100.0,
            "limit_guard_fraction": 0.01,
        }),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-expired-000000000000000000000000000000000000",
        expires_at=_utc_text(now - timedelta(seconds=1)), created_at=_utc_text(now - timedelta(minutes=1)),
    )
    assert runner.process_authorization(decision["id"]) is None
    assert runner._pending_authorizations() == []
    assert ledger.get_by_signal_id(1)["status"] == "EXPIRED"
    assert broker.submit_calls == []


def test_stale_or_moved_mexc_quote_blocks_authorized_submit(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price - 10,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-moved-000000000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "REJECTED"
    assert result["reason"] == "mexc_reference_moved_before_submit"
    assert broker.submit_calls == []


def test_stale_alpaca_usd_quote_blocks_risk_authorization(tmp_path):
    db, risk, signals, runner, _ledger, broker, market, _price, _summary = _build(
        tmp_path, side="BUY")
    broker.context_quote_age_seconds = 27.65
    broker.refresh_quote_age_seconds = 27.65
    signals.set_alpaca_risk_evaluator(runner.evaluate_signal)
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    assert result["signal"] == "BUY"
    assert result["alpaca_risk_decision"]["decision"] == "REJECTED"
    assert result["alpaca_risk_decision"]["reason"] == "alpaca_usd_quote_stale_or_invalid"
    assert broker.quote_refresh_calls == ["BTCUSDT"]
    assert broker.submit_calls == []


def test_risk_refreshes_candidate_quote_after_slow_snapshot_before_authorizing(tmp_path):
    _db, _risk, signals, runner, ledger, broker, market, _price, _summary = _build(
        tmp_path, side="BUY", max_order_notional_usd=10.0)
    broker.context_quote_age_seconds = 27.65
    broker.refresh_quote_age_seconds = 0.2
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    authorization = result["alpaca_risk_decision"]
    assert result["signal"] == "BUY"
    assert authorization["decision"] == "AUTHORIZED"
    assert broker.quote_refresh_calls == ["BTCUSDT"]
    assert authorization["values"]["alpaca_quote_refreshed_immediately_before_risk"] is True
    assert authorization["values"]["alpaca_quote_age_seconds"] <= 10.0
    assert authorization["notional"] <= 10.0
    assert authorization["quantity"] * authorization["limit_price"] <= 10.0 + 1e-9
    assert ledger.get_by_signal_id(result["signal_id"])["decision"] == "AUTHORIZED"
    assert broker.submit_calls == []


def test_executor_hard_rejects_legacy_authorization_over_order_cap(tmp_path):
    _db, _risk, _signals, runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY", max_order_notional_usd=10.0)
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=999, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture de sobrelímite", values=_alpaca_auth_values({
            "mexc_reference_price_usdt": 100.0,
            "alpaca_execution_reference_usd": 100.0,
            "limit_guard_fraction": 0.01,
        }), quantity=0.11, notional=11.0, limit_price=101.0,
        client_order_id="qlbtc-cap-000000000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "REJECTED"
    assert result["reason"] == "alpaca_order_notional_cap_exceeded"
    assert broker.submit_calls == []


def test_alpaca_usd_quote_movement_after_authorization_blocks_submit(tmp_path):
    _db, _risk, _signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture sintético", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
            "alpaca_execution_reference_usd": 100.0, "limit_guard_fraction": 0.01,
            "quote_currency": "USD"}), quantity=0.099, notional=9.9,
        limit_price=101.0,
        client_order_id="qlbtc-usd-moved-000000000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    original = broker.get_latest_crypto_quotes
    def moved(symbols=None):
        quotes = original(symbols)
        for quote in quotes.values():
            quote["ask_price"] = 105.0
        return quotes
    broker.get_latest_crypto_quotes = moved
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "REJECTED"
    assert result["reason"] == "alpaca_quote_moved_before_submit"
    assert broker.submit_calls == []


def test_two_concurrent_pollers_claim_and_submit_authorization_once(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-concurrent-00000000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _n: runner.process_authorization(decision["id"]), range(2)))
    assert len(broker.submit_calls) == 1
    assert ledger.get_by_signal_id(1)["status"] == "FILLED"
    before = ledger.snapshot()["fills"]
    runner.reconcile_once()
    after_first = ledger.snapshot()["fills"]
    runner.reconcile_once()
    assert before == 0
    assert after_first == 1
    assert ledger.snapshot()["fills"] == after_first


def test_single_authorization_run_stops_after_first_decision(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, _price, _summary = _build(
        tmp_path, side="BUY", max_order_notional_usd=10.0)
    processed = []
    runner._pending_authorizations = lambda: [{"id": 11}, {"id": 12}]
    def consume(decision_id):
        processed.append(decision_id)
        return {"id": decision_id, "status": "REJECTED", "reason": "fixture"}
    runner.process_authorization = consume

    async def scenario():
        started = await runner.start(max_authorizations_per_run=1)
        assert started["max_authorizations_per_run"] == 1
        assert started["authorizations_processed_this_run"] == 0
        assert runner._task is not None
        runner._last_reconcile_monotonic = time.monotonic()
        await runner._task
        status = runner.status_snapshot()
        assert status["state"] == "stopped"
        assert status["running"] is False
        assert status["authorizations_processed_this_run"] == 1

    asyncio.run(scenario())
    assert processed == [11]
    assert broker.submit_calls == []


def test_single_authorization_run_reconciles_ioc_terminal_state_before_stopping(tmp_path):
    db, _risk, signals, runner, ledger, broker, market, _price, summary_before = _build(
        tmp_path, side="BUY", max_order_notional_usd=10.0)
    broker_order_id = "00000000-0000-0000-0000-000000000123"
    signal_id_holder = []

    def submit_pending(*, symbol, side, quantity, limit_price, client_order_id):
        broker.submit_calls.append({"symbol": symbol, "side": side, "quantity": quantity,
                                    "limit_price": limit_price, "client_order_id": client_order_id})
        broker.orders[client_order_id] = {
            "order_id": broker_order_id, "client_order_id": client_order_id,
            "symbol": symbol, "side": side, "type": "limit", "status": "pending_new",
            "quantity": quantity, "filled_quantity": 0.0, "filled_average_price": None,
        }
        return dict(broker.orders[client_order_id])

    def get_final_order(order_id):
        assert order_id == broker_order_id
        for item in broker.orders.values():
            item["status"] = "canceled"
            item["filled_quantity"] = 0.0
            item["filled_average_price"] = None
            return dict(item)
        raise AssertionError("orden simulada no localizada")

    broker.submit_limit_ioc_order = submit_pending
    broker.get_order = get_final_order

    async def scenario():
        generated = await signals.analyze_once(["BTCUSDT"], market)
        signal = generated["BTCUSDT"]
        assert signal["signal"] == "BUY"
        assert signal["alpaca_risk_decision"]["decision"] == "AUTHORIZED"
        signal_id_holder.append(signal["signal_id"])
        await runner.start(max_authorizations_per_run=1)
        assert runner._task is not None
        await runner._task

    asyncio.run(scenario())

    row = ledger.get_by_signal_id(signal_id_holder[0])
    assert len(broker.submit_calls) == 1
    assert row["status"] == "CANCELED"
    assert row["broker_status"] == "canceled"
    assert row["broker_order_id"] == broker_order_id
    assert row["filled_quantity"] == 0.0
    assert row["filled_average_price"] is None
    assert ledger.snapshot()["fills"] == 0
    assert broker.positions == []
    assert db.get_account_summary(account_id="paper_50000") == summary_before
    assert runner.status_snapshot()["state"] == "stopped"
    assert runner.status_snapshot()["running"] is False
    import sqlite3
    with sqlite3.connect(ledger.path) as conn:
        reconciled_events_before = conn.execute(
            "SELECT COUNT(*) FROM alpaca_execution_events WHERE signal_id=? "
            "AND event_type='broker_order_reconciled'", (row["id"],)
        ).fetchone()[0]
    assert reconciled_events_before == 1
    runner.reconcile_once()
    assert ledger.snapshot()["orders"] == 1
    assert ledger.get_by_signal_id(row["signal_id"])["status"] == "CANCELED"
    with sqlite3.connect(ledger.path) as conn:
        reconciled_events_after = conn.execute(
            "SELECT COUNT(*) FROM alpaca_execution_events WHERE signal_id=? "
            "AND event_type='broker_order_reconciled'", (row["id"],)
        ).fetchone()[0]
    assert reconciled_events_after == reconciled_events_before
    assert len(broker.submit_calls) == 1


def test_ambiguous_timeout_recovers_by_client_id_without_second_submit(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-timeout-recover-00000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    broker.submit_exception_after_store = True
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "FILLED"
    assert len(broker.submit_calls) == 1
    assert ledger.get_by_signal_id(1)["broker_order_id"] is not None


def test_unresolved_submit_timeout_stays_unknown_after_recovery_and_is_not_retried(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-timeout-unknown-0000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    broker.submit_exception_without_store = True
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "UNKNOWN"
    assert len(broker.submit_calls) == 1
    runner.reconcile_once()  # simulated process restart recovery: GET by client ID only
    assert ledger.get_by_signal_id(1)["status"] == "UNKNOWN"
    assert runner.process_authorization(decision["id"]) is None
    assert len(broker.submit_calls) == 1


def test_partial_fill_is_tracked_and_fill_activity_is_idempotent(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    broker.next_status = "partially_filled"
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-partial-00000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "PARTIALLY_FILLED"
    assert ledger.open_orders()[0]["id"] == decision["id"]
    runner.reconcile_once()
    assert ledger.snapshot()["fills"] == 1
    runner.reconcile_once()
    assert ledger.snapshot()["fills"] == 1


def test_emergency_rechecked_immediately_before_order_submit(tmp_path):
    db, risk, signals, runner, ledger, broker, _market, price, _summary = _build(
        tmp_path, side="BUY")
    now = datetime.now(timezone.utc)
    decision = ledger.authorize(
        signal_id=1, symbol="BTCUSDT", side="BUY", decision="AUTHORIZED",
        reason="fixture", values=_alpaca_auth_values({"mexc_reference_price_usdt": price,
                                   "alpaca_execution_reference_usd": 100.0,
                                   "limit_guard_fraction": 0.01}),
        quantity=0.099, notional=9.9, limit_price=101.0,
        client_order_id="qlbtc-emergency-00000000000000000000000000000000",
        expires_at=_utc_text(now + timedelta(minutes=1)), created_at=_utc_text(now),
    )
    risk.set_emergency_mode("BLOCK_BUYS", reason="fixture de emergencia")
    result = runner.process_authorization(decision["id"])
    assert result["status"] == "REJECTED"
    assert result["reason"] == "emergency_mode_changed_before_submit"
    assert broker.submit_calls == []


def test_buy_is_rejected_without_verified_usd_cash(tmp_path):
    db, risk, signals, runner, ledger, broker, market, _price, _summary = _build(
        tmp_path, side="BUY")
    base_context = broker.get_risk_context
    def context_without_quote_funding():
        context = base_context()
        context["quote_balances"] = {"USD": None, "USDT": None}
        context["quote_balance_source"] = "missing_fixture_balance"
        return context
    broker.get_risk_context = context_without_quote_funding
    signals.set_alpaca_risk_evaluator(runner.evaluate_signal)
    result = asyncio.run(signals.analyze_once(["BTCUSDT"], market))["BTCUSDT"]
    assert result["signal"] == "BUY"
    assert result["alpaca_risk_decision"]["decision"] == "REJECTED"
    assert result["alpaca_risk_decision"]["reason"] == "alpaca_usd_cash_unavailable"
    assert broker.submit_calls == []
