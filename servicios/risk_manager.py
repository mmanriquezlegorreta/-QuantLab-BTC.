"""Gestor determinista de riesgo para autorizar propuestas de paper trading.

El módulo registra autorizaciones/rechazos y reservas temporales, pero nunca
crea operaciones ni modifica efectivo o posiciones.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any

from comun.base_datos import Database, utc_now


LOGGER = logging.getLogger(__name__)
DEFAULT_EMERGENCY_MODE = "BLOCK_BUYS"
_EMERGENCY_MODES = {"NORMAL", "BLOCK_BUYS", "HALT_ALL"}
EXTERNAL_ALPACA_RISK_CAPITAL_USD = 50_000.0


def effective_emergency_state(conn) -> dict[str, Any]:
    """Read the single effective mode, including legacy state and fail-closed data.

    An absent configuration is intentionally conservative: block new buys while
    allowing the existing BLOCK_BUYS exit policy. A legacy emergency-stop value
    remains meaningful when no mode row exists.
    """
    row = conn.execute(
        "SELECT value_json, updated_at FROM system_state WHERE key='risk.emergency_mode'"
    ).fetchone()
    legacy = False
    if row is None:
        row = conn.execute(
            "SELECT value_json, updated_at FROM system_state WHERE key='risk.emergency_stop'"
        ).fetchone()
        legacy = row is not None
    if row is None:
        mode, reason, updated_at = DEFAULT_EMERGENCY_MODE, "", None
    else:
        try:
            value = json.loads(row["value_json"])
        except (json.JSONDecodeError, TypeError):
            value = None
        updated_at = row["updated_at"]
        if isinstance(value, dict) and value.get("mode") in _EMERGENCY_MODES:
            mode = value["mode"]
            reason = str(value.get("reason", ""))
        elif legacy and isinstance(value, dict):
            mode = "HALT_ALL" if value.get("enabled", False) else "NORMAL"
            reason = str(value.get("reason", ""))
        elif legacy and isinstance(value, bool):
            mode = "HALT_ALL" if value else "NORMAL"
            reason = ""
        else:
            mode, reason = "HALT_ALL", "estado_emergencia_invalido_fail_closed"
    return {"mode": mode, "enabled": mode != "NORMAL",
            "reason": reason, "updated_at": updated_at}


@dataclass(frozen=True)
class RiskConfig:
    max_trade_fraction_equity: float = 0.01
    max_asset_exposure_fraction: float = 0.10
    max_portfolio_exposure_fraction: float = 0.50
    max_open_positions: int = 8
    max_daily_loss_fraction: float = 0.02
    max_drawdown_fraction: float = 0.10
    max_cumulative_realized_loss_fraction: float = 0.05
    max_unrealized_loss_fraction: float = 0.05
    estimated_execution_cost_fraction: float = 0.01
    max_quote_age_seconds: float = 10.0
    reservation_ttl_seconds: float = 300.0
    allow_risk_reducing_exits_during_emergency: bool = False
    # Protection policy for long Spot positions. Volatility is the existing
    # technical_v1 standard deviation of the last 20 one-minute returns.
    max_risk_fraction_per_trade: float = 0.0025
    stop_volatility_multiplier: float = 2.0
    take_profit_r_multiple: float = 2.0
    max_order_notional_usd: float = 10.0

    def __post_init__(self):
        fractions = (
            self.max_trade_fraction_equity,
            self.max_asset_exposure_fraction,
            self.max_portfolio_exposure_fraction,
            self.max_daily_loss_fraction,
            self.max_drawdown_fraction,
            self.max_cumulative_realized_loss_fraction,
            self.max_unrealized_loss_fraction,
            self.estimated_execution_cost_fraction,
        )
        if any(not isinstance(value, (int, float)) or isinstance(value, bool)
               or not math.isfinite(value) or value < 0 or value > 1 for value in fractions):
            raise ValueError("los límites fraccionarios deben ser finitos y estar entre 0 y 1")
        if any(value <= 0 for value in (self.max_trade_fraction_equity,
                                        self.max_asset_exposure_fraction,
                                        self.max_portfolio_exposure_fraction,
                                        self.max_daily_loss_fraction,
                                        self.max_drawdown_fraction,
                                        self.max_quote_age_seconds,
                                        self.reservation_ttl_seconds)):
            raise ValueError("los límites principales y tiempos deben ser positivos")
        if (isinstance(self.max_open_positions, bool)
                or not isinstance(self.max_open_positions, int)
                or self.max_open_positions < 1):
            raise ValueError("max_open_positions debe ser entero positivo")
        if not isinstance(self.allow_risk_reducing_exits_during_emergency, bool):
            raise ValueError("allow_risk_reducing_exits_during_emergency debe ser booleano")
        if (not math.isfinite(self.max_risk_fraction_per_trade)
                or not 0 < self.max_risk_fraction_per_trade <= 1
                or not math.isfinite(self.stop_volatility_multiplier)
                or self.stop_volatility_multiplier <= 0
                or not math.isfinite(self.take_profit_r_multiple)
                or self.take_profit_r_multiple <= 0
                or not math.isfinite(self.max_order_notional_usd)
                or self.max_order_notional_usd <= 0):
            raise ValueError("parámetros de protección de posición inválidos")

    def protection_plan(self, entry_price: float, volatility: float,
                        equity: float) -> dict[str, float] | None:
        """Build a long-only plan from technical_v1 volatility, before auth."""
        if any(isinstance(value, bool) or not isinstance(value, (int, float))
               or not math.isfinite(float(value)) for value in (entry_price, volatility, equity)):
            return None
        entry = float(entry_price)
        sigma = float(volatility)
        capital = float(equity)
        if entry <= 0 or sigma <= 0 or capital <= 0:
            return None
        distance = entry * sigma * self.stop_volatility_multiplier
        stop = entry - distance
        target = entry + distance * self.take_profit_r_multiple
        risk_budget = capital * self.max_risk_fraction_per_trade
        if (not all(math.isfinite(value) and value > 0
                    for value in (distance, stop, target, risk_budget))
                or not stop < entry < target):
            return None
        return {"planned_entry_price": entry, "stop_loss": stop,
                "take_profit": target, "risk_per_unit_usd": entry - stop,
                "risk_budget_usd": risk_budget,
                "stop_distance_fraction": (entry - stop) / entry,
                "reward_risk_ratio": self.take_profit_r_multiple}


class RiskManager:
    """Autoriza de forma serializada propuestas asociadas a señales guardadas."""

    def __init__(self, database: Database, *, config: RiskConfig | None = None,
                 account_id: str = "default"):
        self.database = database
        self.config = config or RiskConfig()
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id debe ser texto no vacío")
        self.account_id = account_id.strip()

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        current = value or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now debe incluir zona horaria")
        return current.astimezone(timezone.utc)

    @staticmethod
    def _parse_timestamp(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            return parsed.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _finite(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    def set_emergency_stop(self, enabled: bool, *, reason: str = "") -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ValueError("enabled debe ser booleano")
        return self.set_emergency_mode("HALT_ALL" if enabled else "NORMAL", reason=reason)

    def set_emergency_mode(self, mode: str, *, reason: str = "") -> dict[str, Any]:
        if not isinstance(mode, str) or mode not in {"NORMAL", "BLOCK_BUYS", "HALT_ALL"}:
            raise ValueError("mode debe ser NORMAL, BLOCK_BUYS o HALT_ALL")
        if not isinstance(reason, str):
            raise ValueError("reason debe ser texto")
        value = {"mode": mode, "enabled": mode != "NORMAL", "reason": reason.strip(), "updated_at": utc_now()}
        self.database.set_system_state("risk.emergency_mode", value)
        self.database.set_system_state("risk.emergency_stop", value)
        LOGGER.warning("Interruptor de emergencia %s: %s", mode,
                       value["reason"] or "sin motivo indicado")
        return value

    def emergency_status(self) -> dict[str, Any]:
        conn = self.database.connect()
        try:
            return effective_emergency_state(conn)
        finally:
            conn.close()

    def status_snapshot(self) -> dict[str, Any]:
        return {"account_id": self.account_id, "config": asdict(self.config),
                "emergency_stop": self.emergency_status()}

    def external_account_context(self, data_source) -> dict[str, Any]:
        """Read an external broker snapshot with a hard 50k USD risk basis.

        This is a read-only handoff for broker-aware risk integrations. It does
        not initialize or mutate an SQLite financial account and deliberately
        ignores broker Buying Power. Existing ``evaluate_signal`` remains
        attached to its configured SQLite account until a separate broker
        authorization/execution ledger is introduced.
        """
        snapshot = data_source.get_risk_context()
        if not isinstance(snapshot, dict):
            raise ValueError("la fuente externa de riesgo devolvió un formato inválido")
        cash = self._finite(snapshot.get("account_cash"))
        equity = self._finite(snapshot.get("account_equity"))
        if cash is None or equity is None or cash < 0 or equity < 0:
            return {**snapshot, "usable_for_risk": False,
                    "reason": "external_account_values_invalid",
                    "risk_capital_limit": EXTERNAL_ALPACA_RISK_CAPITAL_USD,
                    "risk_available_cash": 0.0, "risk_equity": 0.0,
                    "buying_power_ignored": True}
        return {
            **snapshot,
            "risk_capital_limit": EXTERNAL_ALPACA_RISK_CAPITAL_USD,
            "risk_available_cash": min(cash, EXTERNAL_ALPACA_RISK_CAPITAL_USD),
            "risk_equity": min(equity, EXTERNAL_ALPACA_RISK_CAPITAL_USD),
            "buying_power_ignored": True,
            "risk_data_consumer": "RiskManager",
        }

    def evaluate_alpaca_signal(self, signal_id: int, *, data_source, ledger,
                               account_scope: str = "alpaca-paper",
                               proposed_notional: float | None = None,
                               proposed_quantity: float | None = None,
                               max_order_notional_usd: float | None = None,
                               now: datetime | None = None) -> dict[str, Any]:
        """Authorize BUY/SELL from Alpaca's account snapshot into its own ledger.

        This path reuses the current ``RiskConfig`` limits but never reads or
        writes local account balances, positions, operations, or Paper fills.
        The MEXC quote is only a reference and is protected by an Alpaca IOC
        limit bound derived from ``estimated_execution_cost_fraction``.
        """
        from servicios.alpaca_paper_adapter import (
            ALPACA_RISK_CAPITAL_USD, MEXC_TO_ALPACA_SYMBOLS, client_order_id_for,
        )

        if isinstance(signal_id, bool) or not isinstance(signal_id, int) or signal_id < 1:
            raise ValueError("signal_id debe ser entero positivo")
        requested_order_cap = self._finite(max_order_notional_usd)
        if max_order_notional_usd is not None and (requested_order_cap is None or requested_order_cap <= 0):
            raise ValueError("max_order_notional_usd debe ser finito y positivo")
        order_cap = min(self.config.max_order_notional_usd,
                        requested_order_cap if requested_order_cap is not None
                        else self.config.max_order_notional_usd)
        current = self._utc(now)
        current_text = current.isoformat().replace("+00:00", "Z")
        conn = self.database.connect()
        try:
            signal_row = conn.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
            if signal_row is None:
                raise ValueError(f"señal {signal_id} no existe")
            symbol, side = signal_row["symbol"], signal_row["signal"]
            quote = conn.execute("SELECT price,timestamp FROM market_latest WHERE symbol=?",
                                 (symbol,)).fetchone()
            state_row = conn.execute("SELECT value_json FROM system_state WHERE key=?",
                                     (f"market_data.symbol.{symbol}",)).fetchone()
            emergency = effective_emergency_state(conn)
        finally:
            conn.close()

        try:
            signal_details = json.loads(signal_row["details_json"])
        except (TypeError, json.JSONDecodeError):
            signal_details = {}
        if not isinstance(signal_details, dict):
            signal_details = {}
        generated_text = (signal_details.get("generated_at_utc")
                          or signal_details.get("evaluated_at_utc")
                          or signal_row["timestamp"])
        signal_generated_at = self._parse_timestamp(generated_text)
        signal_age = ((current - signal_generated_at).total_seconds()
                      if signal_generated_at else None)
        existing = ledger.get_by_signal_id(signal_id)
        if existing:
            if (existing.get("decision") == "AUTHORIZED"
                    and existing.get("status") == "AUTHORIZED"
                    and (signal_age is None or signal_age < -5
                         or signal_age > self.config.max_quote_age_seconds
                         or (existing.get("expires_at") or "") <= current_text)):
                ledger.update_order(
                    existing["id"], status="EXPIRED", updated_at=current_text,
                    event_type="signal_expired_before_consumption",
                    details={"signal_age_seconds": signal_age},
                )
                existing = ledger.get_by_signal_id(signal_id) or existing
            existing["duplicate"] = True
            return existing

        values: dict[str, Any] = {
            "evaluated_at_utc": current_text,
            "risk_capital_limit": ALPACA_RISK_CAPITAL_USD,
            "buying_power_ignored": True,
            "authorization_provider": "alpaca_paper",
            "account_scope": account_scope,
            "signal_generated_at_utc": (signal_generated_at.isoformat().replace("+00:00", "Z")
                                         if signal_generated_at else None),
            "signal_age_seconds": signal_age,
        }
        protective_exit_reason = signal_details.get("protective_exit_reason")
        if protective_exit_reason in {"stop_loss", "take_profit"}:
            values["protective_exit_reason"] = protective_exit_reason
        if (signal_generated_at is None or signal_age is None or signal_age < -5
                or signal_age > self.config.max_quote_age_seconds):
            return ledger.authorize(
                signal_id=signal_id, symbol=signal_row["symbol"],
                side=signal_row["signal"], decision="REJECTED",
                reason="senal_expirada_o_timestamp_invalido", values=values,
                created_at=current_text,
            )
        if account_scope != "alpaca-paper":
            return ledger.authorize(
                signal_id=signal_id, symbol=signal_row["symbol"],
                side=signal_row["signal"], decision="REJECTED",
                reason="alcance_de_cuenta_alpaca_invalido", values=values,
                created_at=current_text,
            )
        if side not in {"BUY", "SELL"}:
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side="HOLD",
                                    decision="REJECTED", reason="signal_no_accionable",
                                    values=values, created_at=current_text)
        if symbol not in MEXC_TO_ALPACA_SYMBOLS:
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="no_explicit_alpaca_pair_mapping",
                                    values=values, created_at=current_text)

        try:
            context = data_source.get_risk_context()
        except Exception as exc:
            values["context_error"] = type(exc).__name__
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_context_unavailable",
                                    values=values, created_at=current_text)
        if not isinstance(context, dict):
            context = {}
        # The full account/positions/fills reconciliation can take several
        # seconds. Refresh the single execution pair afterwards so a quote
        # embedded earlier in that snapshot cannot be reused for authorization.
        quote_refresher = getattr(data_source, "refresh_crypto_quote", None)
        if not callable(quote_refresher):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_quote_refresh_unavailable",
                                    values=values, created_at=current_text)
        try:
            fresh_quote = quote_refresher(symbol)
        except Exception as exc:
            values["quote_refresh_error"] = type(exc).__name__
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_quote_refresh_failed",
                                    values=values, created_at=current_text)
        mapping = MEXC_TO_ALPACA_SYMBOLS[symbol]
        context["market_quotes"] = ({mapping: fresh_quote}
                                     if isinstance(fresh_quote, dict) else {})
        values["alpaca_quote_refreshed_immediately_before_risk"] = True
        values.update({k: context.get(k) for k in (
            "provider", "account_cash", "account_equity", "risk_capital_limit",
            "portfolio_exposure", "open_position_count", "unrealized_pnl",
            "realized_pnl", "realized_pnl_complete", "usable_for_risk", "reason",
        )})
        exit_only_reconciliation_reasons = {
            "same_day_crypto_fees_may_not_be_posted", "fill_fees_not_reconciled",
            "fill_positions_do_not_reconcile", "sell_fill_exceeds_reconstructed_lots",
        }
        exit_only = (side == "SELL" and context.get("reason") in exit_only_reconciliation_reasons
                     and context.get("currency") == "USD")
        if ((not context.get("usable_for_risk") and not exit_only)
                or context.get("currency") != "USD"):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_context_not_reconciled",
                                    values=values, created_at=current_text)

        # MEXC controls signal/data freshness. Its USDT price is never compared
        # numerically with Alpaca's USD quote (no USD/USDT parity assumption).
        current = datetime.now(timezone.utc)
        current_text = current.isoformat().replace("+00:00", "Z")
        signal_age = (current - signal_generated_at).total_seconds()
        values["signal_age_seconds"] = signal_age
        if signal_age < -5 or signal_age > self.config.max_quote_age_seconds:
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="senal_expirada_o_timestamp_invalido",
                                    values=values, created_at=current_text)
        expires_at = min(
            current + timedelta(seconds=self.config.reservation_ttl_seconds),
            signal_generated_at + timedelta(seconds=self.config.max_quote_age_seconds),
        )
        expires_text = expires_at.isoformat().replace("+00:00", "Z")
        values["signal_expires_at_utc"] = expires_text
        conn = self.database.connect()
        try:
            quote = conn.execute("SELECT price,timestamp FROM market_latest WHERE symbol=?",
                                 (symbol,)).fetchone()
            state_row = conn.execute("SELECT value_json FROM system_state WHERE key=?",
                                     (f"market_data.symbol.{symbol}",)).fetchone()
        finally:
            conn.close()
        try:
            market_state = json.loads(state_row["value_json"]) if state_row else {}
        except (TypeError, json.JSONDecodeError):
            market_state = {}
        mexc_timestamp = self._parse_timestamp(quote["timestamp"] if quote else None)
        mexc_price = self._finite(quote["price"]) if quote else None
        mexc_age = (current - mexc_timestamp).total_seconds() if mexc_timestamp else None
        quality = market_state.get("data_quality_status")
        values.update({"evaluated_at_utc": current_text,
                       "mexc_reference_price_usdt": mexc_price,
                       "mexc_quote_timestamp": quote["timestamp"] if quote else None,
                       "mexc_quote_age_seconds": mexc_age,
                       "market_data_quality": quality,
                       "market_connected": market_state.get("connected") is True})
        if (quality != "FRESH" or market_state.get("connected") is not True
                or mexc_price is None or mexc_price <= 0 or mexc_age is None
                or mexc_age < -5 or mexc_age > self.config.max_quote_age_seconds):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="mexc_quote_not_fresh",
                                    values=values, created_at=current_text)

        eligible = {item.get("mexc_symbol"): item for item in
                    (context.get("asset_eligibility") or []) if isinstance(item, dict)}
        asset = eligible.get(symbol)
        if not asset or not asset.get("eligible"):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_asset_not_active_and_tradable",
                                    values=values, created_at=current_text)

        # Alpaca's own USD bid/ask is the execution reference and all notional
        # risk below is denominated in USD. Missing/stale quotes fail closed.
        mapping = MEXC_TO_ALPACA_SYMBOLS[symbol]
        market_quotes = context.get("market_quotes")
        alpaca_quote = market_quotes.get(mapping) if isinstance(market_quotes, dict) else None
        if not isinstance(alpaca_quote, dict):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_usd_quote_unavailable",
                                    values=values, created_at=current_text)
        bid = self._finite(alpaca_quote.get("bid_price"))
        ask = self._finite(alpaca_quote.get("ask_price"))
        bid_size = self._finite(alpaca_quote.get("bid_size"))
        ask_size = self._finite(alpaca_quote.get("ask_size"))
        alpaca_timestamp = self._parse_timestamp(alpaca_quote.get("timestamp"))
        alpaca_age = (current - alpaca_timestamp).total_seconds() if alpaca_timestamp else None
        if (bid is None or ask is None or bid <= 0 or ask < bid or alpaca_age is None
                or alpaca_age < -5 or alpaca_age > self.config.max_quote_age_seconds):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_usd_quote_stale_or_invalid",
                                    values={**values, "alpaca_quote_timestamp": alpaca_quote.get("timestamp"),
                                            "alpaca_quote_age_seconds": alpaca_age},
                                    created_at=current_text)
        quote_price = ask if side == "BUY" else bid
        quote_size = ask_size if side == "BUY" else bid_size
        if quote_size is None or quote_size <= 0:
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_usd_quote_size_unavailable",
                                    values=values, created_at=current_text)
        values.update({"mexc_reference_price_usdt": mexc_price,
                       "alpaca_symbol": mapping, "alpaca_quote_source": alpaca_quote.get("source"),
                       "alpaca_bid_usd": bid, "alpaca_ask_usd": ask,
                       "alpaca_quote_size": quote_size,
                       "alpaca_quote_timestamp": alpaca_quote.get("timestamp"),
                       "alpaca_quote_age_seconds": alpaca_age,
                       "alpaca_execution_reference_usd": quote_price,
                       "execution_quote_currency": "USD"})

        equity_raw = self._finite(context.get("account_equity"))
        cash_raw = self._finite(context.get("account_cash"))
        if equity_raw is None or equity_raw <= 0 or cash_raw is None or cash_raw < 0:
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_cash_or_equity_invalid",
                                    values=values, created_at=current_text)
        usd_balance = self._finite((context.get("quote_balances") or {}).get("USD"))
        if side == "BUY" and (usd_balance is None or usd_balance < 0):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_usd_cash_unavailable",
                                    values=values, created_at=current_text)
        if side == "BUY":
            values.update({"quote_currency": "USD", "quote_balance_usd": usd_balance,
                           "quote_balance_source": "alpaca_account_cash"})
        equity = min(equity_raw, ALPACA_RISK_CAPITAL_USD)
        cash = min(cash_raw, ALPACA_RISK_CAPITAL_USD)
        positions = context.get("positions", [])
        position_by_symbol = {item.get("mexc_symbol"): item for item in positions
                              if isinstance(item, dict)}
        exposures: dict[str, float] = {}
        unrealized_values = []
        for item in positions:
            exposure = self._finite(item.get("market_value"))
            unrealized = self._finite(item.get("unrealized_pnl"))
            if exposure is None or exposure < 0 or unrealized is None:
                return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                        decision="REJECTED", reason="alpaca_position_valuation_invalid",
                                        values=values, created_at=current_text)
            exposures[item["mexc_symbol"]] = exposure
            unrealized_values.append(unrealized)
        invested = sum(exposures.values())
        unrealized = sum(unrealized_values)
        if not all(math.isfinite(item) for item in (equity, cash, invested, unrealized)):
            return ledger.authorize(signal_id=signal_id, symbol=symbol, side=side,
                                    decision="REJECTED", reason="alpaca_valuation_non_finite",
                                    values=values, created_at=current_text)

        with ledger.transaction() as ledger_conn:
            prior = ledger_conn.execute("SELECT * FROM alpaca_risk_decisions WHERE signal_id=?",
                                        (signal_id,)).fetchone()
            if prior:
                item = ledger._row(prior, duplicate=True)
                return item
            reservations = ledger_conn.execute(
                "SELECT symbol,side,notional,quantity,status,expires_at,values_json "
                "FROM alpaca_risk_decisions "
                "WHERE decision='AUTHORIZED' AND ("
                "(status='AUTHORIZED' AND expires_at>?) OR "
                "status IN ('SUBMITTING','UNKNOWN','SUBMITTED','ACCEPTED','NEW','PARTIALLY_FILLED',"
                "'PENDING_NEW','CANCEL_PENDING'))", (current_text,)
            ).fetchall()
            reserved_cash = 0.0
            reserved_asset = 0.0
            invalid_reservation = False
            for row in reservations:
                if row["side"] != "BUY":
                    continue
                try:
                    reservation_values = json.loads(row["values_json"])
                    reserved_rate = 1.0 if reservation_values.get("quote_currency") == "USD" else None
                except (TypeError, json.JSONDecodeError):
                    reserved_rate = None
                if reserved_rate is None or reserved_rate <= 0:
                    invalid_reservation = True
                    break
                risk_notional = float(row["notional"]) * reserved_rate
                reserved_cash += risk_notional * (1 + self.config.estimated_execution_cost_fraction)
                if row["symbol"] == symbol:
                    reserved_asset += risk_notional
            reserved_quantity = sum(float(row["quantity"]) for row in reservations
                                    if row["symbol"] == symbol and row["side"] == "SELL")
            available_cash = cash - reserved_cash
            portfolio_exposure = invested + reserved_cash
            asset_exposure = exposures.get(symbol, 0.0) + reserved_asset
            open_symbols = set(exposures)
            pending_buy_symbols = {row["symbol"] for row in reservations if row["side"] == "BUY"}
            position_count = len(open_symbols | pending_buy_symbols)

            day_key = "day_start_equity:" + current.date().isoformat()
            high_key = "high_water_mark"
            day_row = ledger_conn.execute("SELECT value FROM alpaca_risk_state WHERE key=?",
                                          (day_key,)).fetchone()
            day_start_equity = float(day_row["value"]) if day_row else equity
            high_row = ledger_conn.execute("SELECT value FROM alpaca_risk_state WHERE key=?",
                                           (high_key,)).fetchone()
            high_water = max(float(high_row["value"]) if high_row else ALPACA_RISK_CAPITAL_USD,
                             equity)
            ledger_conn.execute(
                "INSERT INTO alpaca_risk_state(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (day_key, day_start_equity, current_text),
            )
            ledger_conn.execute(
                "INSERT INTO alpaca_risk_state(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (high_key, high_water, current_text),
            )
            realized = self._finite(context.get("realized_pnl"))
            if invalid_reservation:
                reason = "external_reservation_currency_unreconciled"
            elif ((realized is None or context.get("realized_pnl_complete") is not True)
                    and side == "BUY"):
                reason = "realized_pnl_reconciliation_required"
            elif emergency["mode"] == "HALT_ALL" and not (
                side == "SELL" and self.config.allow_risk_reducing_exits_during_emergency
            ):
                reason = "interruptor_emergencia_halt_all"
            elif emergency["mode"] == "BLOCK_BUYS" and side == "BUY":
                reason = "interruptor_emergencia_block_buys"
            else:
                reason = ""

            realized_for_calculation = realized if realized is not None else 0.0
            daily_loss = max(0.0, (day_start_equity - equity) / day_start_equity,
                             -(realized_for_calculation + unrealized) / ALPACA_RISK_CAPITAL_USD)
            drawdown = max(0.0, (high_water - equity) / high_water)
            realized_loss = max(0.0, -realized_for_calculation / ALPACA_RISK_CAPITAL_USD)
            unrealized_loss = max(0.0, -unrealized / ALPACA_RISK_CAPITAL_USD)
            values.update({"cash_capped": cash, "equity_capped": equity,
                           "buying_power_ignored": True, "reserved_cash": reserved_cash,
                           "available_cash": available_cash, "invested_market_value": invested,
                           "portfolio_exposure": portfolio_exposure,
                           "portfolio_exposure_limit": equity * self.config.max_portfolio_exposure_fraction,
                           "asset_exposure": asset_exposure,
                           "asset_exposure_limit": equity * self.config.max_asset_exposure_fraction,
                           "open_position_count": position_count,
                           "max_open_positions": self.config.max_open_positions,
                           "daily_loss_fraction": daily_loss,
                           "drawdown_fraction": drawdown,
                           "realized_loss_fraction": realized_loss,
                           "unrealized_loss_fraction": unrealized_loss,
                           "emergency_mode": emergency["mode"],
                           "mexc_price_reference_only": True})
            protection = None
            if not reason and side == "BUY":
                if daily_loss >= self.config.max_daily_loss_fraction:
                    reason = "limite_perdida_diaria_alcanzado"
                elif drawdown >= self.config.max_drawdown_fraction:
                    reason = "drawdown_maximo_alcanzado"
                elif realized_loss >= self.config.max_cumulative_realized_loss_fraction:
                    reason = "limite_perdida_realizada_alcanzado"
                elif unrealized_loss >= self.config.max_unrealized_loss_fraction:
                    reason = "limite_perdida_no_realizada_alcanzado"
                elif position_count >= self.config.max_open_positions and symbol not in open_symbols:
                    reason = "maximo_de_posiciones_abiertas_alcanzado"
                elif symbol in open_symbols:
                    reason = "posicion_alpaca_abierta_requiere_cierre_antes_de_nueva_entrada"
                indicator_values = signal_details.get("indicators")
                volatility = (indicator_values.get("historical_volatility_20")
                              if isinstance(indicator_values, dict) else None)
                # Size and levels use the worst entry allowed by the configured
                # limit-price guard, rather than assuming the current ask is the fill.
                planned_entry = quote_price * (1 + self.config.estimated_execution_cost_fraction)
                protection = self.config.protection_plan(planned_entry, volatility, equity)
                values["historical_volatility_20"] = volatility
                if protection is None:
                    reason = reason or "proteccion_sl_tp_no_disponible_o_invalida"
                    values.update({"historical_volatility_20": volatility})
                else:
                    values.update(protection)
                    values["risk_budget_fraction"] = self.config.max_risk_fraction_per_trade
                trade_limit = equity * self.config.max_trade_fraction_equity
                effective_trade_limit = (min(trade_limit, order_cap)
                                         if order_cap is not None else trade_limit)
                proposed = self._finite(proposed_notional)
                values.update({"max_trade_notional_usd": trade_limit,
                               "effective_trade_notional_limit_usd": effective_trade_limit,
                               "alpaca_order_notional_cap_usd": order_cap,
                               "proposed_notional_usd": proposed})
                if proposed_notional is not None and (proposed is None or proposed <= 0):
                    reason = reason or "notional_propuesto_invalido"
                risk_sized_notional = (protection["risk_budget_usd"] /
                                       protection["stop_distance_fraction"]
                                       if protection is not None else 0.0)
                safe_cap = min(effective_trade_limit,
                               order_cap / (1 + self.config.estimated_execution_cost_fraction),
                               available_cash / (1 + self.config.estimated_execution_cost_fraction),
                               equity * self.config.max_asset_exposure_fraction - asset_exposure,
                               equity * self.config.max_portfolio_exposure_fraction - portfolio_exposure)
                if proposed is not None:
                    safe_cap = min(safe_cap, proposed)
                proposed = min(risk_sized_notional, safe_cap) if protection is not None else 0.0
                values["proposed_notional_usd"] = proposed
                values["risk_sized_notional_usd"] = risk_sized_notional
                values["max_order_notional_usd"] = order_cap
                if not reason and (proposed <= 0 or proposed > trade_limit):
                    reason = "limite_por_operacion_excedido"
                if not reason and order_cap is not None and proposed > order_cap:
                    reason = "alpaca_order_notional_cap_exceeded"
                if not reason and proposed * (1 + self.config.estimated_execution_cost_fraction) > available_cash:
                    reason = "efectivo_disponible_insuficiente"
                if not reason and asset_exposure + proposed > equity * self.config.max_asset_exposure_fraction:
                    reason = "exposicion_maxima_por_activo_excedida"
                if not reason and portfolio_exposure + proposed > equity * self.config.max_portfolio_exposure_fraction:
                    reason = "exposicion_total_del_portafolio_excedida"
                usd_available = max(0.0, min(usd_balance or 0.0, cash,
                                              ALPACA_RISK_CAPITAL_USD) - reserved_cash)
                values["available_quote_usd"] = usd_available
                if not reason and proposed * (1 + self.config.estimated_execution_cost_fraction) > usd_available:
                    reason = "alpaca_usd_cash_insufficient"
                quantity = (proposed / protection["planned_entry_price"]
                            if proposed and protection else 0.0)
            elif not reason and side == "SELL":
                pos = position_by_symbol.get(symbol)
                qty_available = self._finite(pos.get("quantity")) if pos else 0.0
                qty = self._finite(proposed_quantity)
                if proposed_quantity is not None and (qty is None or qty <= 0):
                    reason = reason or "cantidad_propuesta_invalida"
                if qty is None:
                    qty = max(0.0, (qty_available or 0.0) - reserved_quantity)
                if qty is not None and order_cap is not None and quote_price > 0:
                    qty = min(qty, order_cap / quote_price)
                if not pos or not qty_available or qty <= 0:
                    reason = reason or "no_existe_posicion_alpaca"
                elif qty > qty_available - reserved_quantity:
                    reason = reason or "cantidad_supera_posicion_disponible"
                quantity = qty if qty else 0.0
                proposed = quantity * quote_price
            else:
                proposed = 0.0
                quantity = 0.0

            increment = self._finite(asset.get("min_trade_increment")) or 1e-9
            price_increment = self._finite(asset.get("price_increment")) or 1e-9
            try:
                qinc = Decimal(str(increment))
                q = (Decimal(str(quantity)) / qinc).to_integral_value(rounding=ROUND_DOWN) * qinc
                quantity = float(q)
                raw_limit = (Decimal(str(quote_price)) *
                             (Decimal("1") + Decimal(str(self.config.estimated_execution_cost_fraction))
                              if side == "BUY" else Decimal("1") - Decimal(str(self.config.estimated_execution_cost_fraction))))
                pinc = Decimal(str(price_increment))
                rounding = ROUND_DOWN if side == "BUY" else ROUND_UP
                limit_price = float((raw_limit / pinc).to_integral_value(rounding=rounding) * pinc)
                if order_cap is not None and limit_price > 0:
                    max_cap_quantity = ((Decimal(str(order_cap)) / Decimal(str(limit_price))
                                         / qinc).to_integral_value(rounding=ROUND_DOWN) * qinc)
                    quantity = min(quantity, float(max_cap_quantity))
                if side == "BUY" and protection is not None and limit_price is not None:
                    # The order may fill anywhere up to its limit. Bound loss at
                    # that worst permitted entry, including tick-size rounding.
                    risk_per_unit_at_limit = Decimal(str(limit_price)) - Decimal(
                        str(protection["stop_loss"])
                    )
                    if risk_per_unit_at_limit <= 0:
                        reason = reason or "proteccion_sl_tp_no_disponible_o_invalida"
                        quantity = 0.0
                    else:
                        risk_qty = ((Decimal(str(protection["risk_budget_usd"])) /
                                     risk_per_unit_at_limit / qinc)
                                    .to_integral_value(rounding=ROUND_DOWN) * qinc)
                        quantity = min(quantity, float(risk_qty))
            except Exception:
                reason = reason or "precision_alpaca_invalida"
                limit_price = None
            notional = quantity * quote_price
            order_limit_notional = quantity * limit_price if limit_price is not None else math.inf
            if not math.isfinite(notional) or not math.isfinite(quantity):
                reason = reason or "overflow_en_calculo_de_autorizacion"
                quantity = 0.0
                notional = 0.0
                order_limit_notional = 0.0
            if not reason and quantity > quote_size:
                reason = "alpaca_usd_quote_depth_insufficient"
            if not reason and (not math.isfinite(quantity) or quantity <= 0 or limit_price is None):
                reason = "cantidad_minima_o_precision_invalida"
            if (not reason and order_cap is not None
                    and (not math.isfinite(order_limit_notional)
                         or order_limit_notional > order_cap + max(1e-9, order_cap * 1e-12))):
                reason = "alpaca_order_notional_cap_exceeded"
            minimum = self._finite(asset.get("min_order_size"))
            if not reason and minimum is not None and quantity < minimum:
                reason = "orden_inferior_al_minimo_alpaca"
            values.update({"authorized_quantity": quantity, "reference_notional": notional,
                           "limit_price": limit_price,
                           "authorized_limit_notional_usd": order_limit_notional,
                           "limit_guard_fraction": self.config.estimated_execution_cost_fraction,
                           "order_type": "limit", "time_in_force": "ioc"})
            if side == "BUY" and protection is not None:
                values["risk_amount_usd"] = quantity * max(
                    0.0, float(limit_price) - protection["stop_loss"]
                ) if limit_price is not None else math.inf
                values["planned_quantity"] = quantity
                values["entry_order_limit_price_usd"] = limit_price
                if (not math.isfinite(values["risk_amount_usd"])
                        or values["risk_amount_usd"] > protection["risk_budget_usd"] * (1 + 1e-12)):
                    reason = reason or "riesgo_monetario_supera_presupuesto"
            decision = "REJECTED" if reason else "AUTHORIZED"
            client_id = (client_order_id_for(account_scope=account_scope, signal_id=signal_id,
                                             symbol=symbol, side=side) if not reason else None)
            if not reason and side == "BUY":
                values["reserved_cash_usd"] = notional * (
                    1 + self.config.estimated_execution_cost_fraction
                )
                values["reference_notional_usd"] = notional
            return ledger.authorize_in_transaction(
                ledger_conn, signal_id=signal_id, symbol=symbol, side=side,
                decision=decision, reason=reason or "limites_alpaca_aprobados",
                values=values, quantity=quantity if not reason else 0.0,
                notional=notional if not reason else 0.0,
                limit_price=limit_price if not reason else None,
                client_order_id=client_id, expires_at=expires_text if not reason else None,
                created_at=current_text,
            )

    def refresh_metrics(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Actualiza máximos persistentes sin inicializar ni mutar la cuenta."""
        current = self._utc(now)
        current_text = current.isoformat().replace("+00:00", "Z")
        with self.database.transaction() as conn:
            account = conn.execute(
                "SELECT initial_capital, cash FROM accounts WHERE account_id=?", (self.account_id,)
            ).fetchone()
            if account is None:
                return {"status": "account_uninitialized"}
            positions = conn.execute(
                "SELECT symbol, quantity, cost_basis FROM positions "
                "WHERE status='OPEN' AND quantity>0 AND account_id=?", (self.account_id,)
            ).fetchall()
            invested = 0.0
            unrealized = 0.0
            for position in positions:
                quote = conn.execute("SELECT price FROM market_latest WHERE symbol=?",
                                     (position["symbol"],)).fetchone()
                price = self._finite(quote["price"]) if quote else None
                if price is None or price <= 0:
                    price = float(position["cost_basis"]) / float(position["quantity"])
                market_value = float(position["quantity"]) * price
                invested += market_value
                unrealized += market_value - float(position["cost_basis"])
            equity = float(account["cash"]) + invested
            if any(not math.isfinite(value) for value in (invested, unrealized, equity)) or equity <= 0:
                return {"status": "valuation_invalid"}
            previous = conn.execute(
                "SELECT high_water_mark FROM risk_metrics WHERE account_id=?", (self.account_id,)
            ).fetchone()
            high_water = max(float(previous["high_water_mark"]) if previous
                             else float(account["initial_capital"]), equity)
            conn.execute(
                "INSERT INTO risk_metrics(account_id, high_water_mark, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET high_water_mark=excluded.high_water_mark, "
                "updated_at=excluded.updated_at", (self.account_id, high_water, current_text),
            )
            utc_date = current.date().isoformat()
            conn.execute(
                "INSERT INTO risk_daily_accounts(account_id, utc_date, start_equity, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(account_id, utc_date) DO UPDATE SET updated_at=excluded.updated_at",
                (self.account_id, utc_date, equity, current_text),
            )
            return {"status": "ok", "equity": equity,
                    "high_water_mark": high_water, "unrealized_pnl": unrealized,
                    "updated_at": current_text}

    @staticmethod
    def _serialize_values(values: dict[str, Any]) -> str:
        return json.dumps(values, ensure_ascii=False, allow_nan=False, sort_keys=True)

    def _persist_decision(self, conn, *, signal_id: int, symbol: str, signal: str,
                          decision: str, reason: str, values: dict[str, Any],
                          reserved_cash: float, reserved_quantity: float,
                          expires_at: str | None, created_at: str) -> dict[str, Any]:
        cursor = conn.execute(
            "INSERT INTO risk_decisions(signal_id, account_id, symbol, original_signal, decision, reason, "
            "values_json, reserved_cash, reserved_quantity, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (signal_id, self.account_id, symbol, signal, decision, reason, self._serialize_values(values),
             reserved_cash, reserved_quantity, expires_at, created_at),
        )
        return {
            "risk_decision_id": int(cursor.lastrowid),
            "signal_id": signal_id,
            "symbol": symbol,
            "original_signal": signal,
            "decision": decision,
            "reason": reason,
            "values": values,
            "reserved_cash": reserved_cash,
            "reserved_quantity": reserved_quantity,
            "expires_at": expires_at,
            "duplicate": False,
        }

    def evaluate_signal(self, signal_id: int, *, proposed_notional: float | None = None,
                        proposed_quantity: float | None = None,
                        now: datetime | None = None) -> dict[str, Any]:
        """Evalúa una señal persistida. Nunca ejecuta una operación.

        BUY reserves virtual cash for `reservation_ttl_seconds`; SELL reserves
        quantity so parallel authorizations cannot over-allocate a position.
        """
        if isinstance(signal_id, bool) or not isinstance(signal_id, int) or signal_id < 1:
            raise ValueError("signal_id debe ser entero positivo")
        current = self._utc(now)
        current_text = current.isoformat().replace("+00:00", "Z")
        now_epoch_text = current_text
        expires = (current + timedelta(seconds=self.config.reservation_ttl_seconds))
        expiry_text = expires.isoformat().replace("+00:00", "Z")
        with self.database.transaction() as conn:
            signal_row = conn.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
            if signal_row is None:
                raise ValueError(f"señal {signal_id} no existe")
            symbol = signal_row["symbol"]
            signal = signal_row["signal"]
            try:
                signal_details = json.loads(signal_row["details_json"])
            except (TypeError, json.JSONDecodeError):
                signal_details = {}
            if not isinstance(signal_details, dict):
                signal_details = {}
            prior = conn.execute(
                "SELECT * FROM risk_decisions WHERE signal_id=?", (signal_id,)
            ).fetchone()
            if prior is not None:
                return self._decision_from_row(prior, duplicate=True)

            values: dict[str, Any] = {
                "evaluated_at_utc": current_text,
                "signal_timestamp": signal_row["timestamp"],
                "quote_connected": False,
                "quote_age_seconds": None,
            }

            def reject(reason: str, assessed: dict[str, Any] | None = None):
                detail = dict(values)
                if assessed:
                    detail.update(assessed)
                return self._persist_decision(
                    conn, signal_id=signal_id, symbol=symbol, signal=signal,
                    decision="REJECTED", reason=reason, values=detail,
                    reserved_cash=0.0, reserved_quantity=0.0,
                    expires_at=None, created_at=current_text,
                )

            if signal not in {"BUY", "SELL"}:
                return reject("signal_no_accionable")

            quote = conn.execute(
                "SELECT price, timestamp FROM market_latest WHERE symbol=?", (symbol,)
            ).fetchone()
            state_row = conn.execute(
                "SELECT value_json FROM system_state WHERE key=?",
                (f"market_data.symbol.{symbol}",),
            ).fetchone()
            state: dict[str, Any] = {}
            if state_row:
                try:
                    loaded = json.loads(state_row["value_json"])
                    state = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    state = {}
            quote_timestamp = self._parse_timestamp(quote["timestamp"] if quote else None)
            quote_age = (current - quote_timestamp).total_seconds() if quote_timestamp else None
            connected = state.get("connected") is True and state.get("status") == "connected"
            values.update({
                "quote_connected": connected,
                "quote_status": state.get("status", "missing"),
                "quote_age_seconds": quote_age,
                "max_quote_age_seconds": self.config.max_quote_age_seconds,
                "market_price": float(quote["price"]) if quote else None,
            })
            if not connected:
                return reject("activo_desconectado")
            if quote_timestamp is None or quote_age is None:
                return reject("cotizacion_sin_timestamp_valido")
            if quote_age < -5 or quote_age > self.config.max_quote_age_seconds:
                return reject("cotizacion_atrasada")
            price = self._finite(quote["price"])
            if price is None or price <= 0:
                return reject("precio_invalido")

            account = conn.execute(
                "SELECT initial_capital, cash, realized_pnl FROM accounts WHERE account_id=?",
                (self.account_id,),
            ).fetchone()
            if account is None:
                return reject("cuenta_no_inicializada")
            initial_capital = float(account["initial_capital"])
            cash = float(account["cash"])
            positions = conn.execute(
                "SELECT symbol, quantity, cost_basis FROM positions "
                "WHERE status='OPEN' AND quantity>0 AND account_id=?", (self.account_id,)
            ).fetchall()
            symbols = [position["symbol"] for position in positions]
            marks: dict[str, float] = {}
            stale_positions: list[str] = []
            for position in positions:
                position_symbol = position["symbol"]
                position_quote = conn.execute(
                    "SELECT price, timestamp FROM market_latest WHERE symbol=?", (position_symbol,)
                ).fetchone()
                position_state_row = conn.execute(
                    "SELECT value_json FROM system_state WHERE key=?",
                    (f"market_data.symbol.{position_symbol}",),
                ).fetchone()
                position_state = {}
                if position_state_row:
                    try:
                        loaded = json.loads(position_state_row["value_json"])
                        position_state = loaded if isinstance(loaded, dict) else {}
                    except json.JSONDecodeError:
                        pass
                mark_time = self._parse_timestamp(position_quote["timestamp"] if position_quote else None)
                mark_age = (current - mark_time).total_seconds() if mark_time else None
                mark_connected = (position_state.get("connected") is True
                                  and position_state.get("status") == "connected")
                mark_price = self._finite(position_quote["price"]) if position_quote else None
                if (not mark_connected or mark_price is None or mark_age is None
                        or mark_age < -5 or mark_age > self.config.max_quote_age_seconds):
                    stale_positions.append(position_symbol)
                    marks[position_symbol] = float(position["cost_basis"]) / float(position["quantity"])
                else:
                    marks[position_symbol] = mark_price

            market_values = {
                position["symbol"]: float(position["quantity"]) * marks[position["symbol"]]
                for position in positions
            }
            invested = sum(market_values.values())
            equity = cash + invested
            unrealized_pnl = sum(
                market_values[position["symbol"]] - float(position["cost_basis"])
                for position in positions
            )
            if any(not math.isfinite(v) for v in (invested, equity, unrealized_pnl)) or equity <= 0:
                return reject("valoracion_no_finita_o_patimonio_no_positivo")

            utc_date = current.date().isoformat()
            daily = conn.execute(
                "SELECT start_equity FROM risk_daily_accounts WHERE account_id=? AND utc_date=?",
                (self.account_id, utc_date),
            ).fetchone()
            if daily is None:
                conn.execute(
                    "INSERT INTO risk_daily_accounts(account_id, utc_date, start_equity, updated_at) VALUES (?, ?, ?, ?)",
                    (self.account_id, utc_date, equity, current_text),
                )
                day_start_equity = equity
            else:
                day_start_equity = float(daily["start_equity"])
                conn.execute("UPDATE risk_daily_accounts SET updated_at=? WHERE account_id=? AND utc_date=?",
                             (current_text, self.account_id, utc_date))

            metrics = conn.execute(
                "SELECT high_water_mark FROM risk_metrics WHERE account_id=?", (self.account_id,)
            ).fetchone()
            previous_high = float(metrics["high_water_mark"]) if metrics else initial_capital
            high_water = max(previous_high, equity)
            conn.execute(
                "INSERT INTO risk_metrics(account_id, high_water_mark, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET high_water_mark=excluded.high_water_mark, "
                "updated_at=excluded.updated_at",
                (self.account_id, high_water, current_text),
            )

            day_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
            realized_today_row = conn.execute(
                "SELECT COALESCE(SUM(op.pnl), 0) AS pnl FROM operations op "
                "JOIN positions p ON p.id=op.position_id "
                "WHERE op.side='SELL' AND op.timestamp>=? AND op.pnl IS NOT NULL AND p.account_id=?",
                (day_start, self.account_id),
            ).fetchone()
            realized_today = float(realized_today_row["pnl"])
            daily_equity_change = equity - day_start_equity
            daily_trading_pnl = realized_today + unrealized_pnl
            # La segunda medida evita perder protección si el proceso vuelve a
            # arrancar a mitad del día con pérdidas abiertas ya existentes.
            daily_loss_fraction = max(
                0.0,
                -daily_equity_change / day_start_equity,
                -daily_trading_pnl / initial_capital,
            )
            drawdown_fraction = max(0.0, (high_water - equity) / high_water)
            realized_loss_fraction = max(0.0, -float(account["realized_pnl"]) / initial_capital)
            unrealized_loss_fraction = max(0.0, -unrealized_pnl / initial_capital)

            reservation_rows = conn.execute(
                "SELECT rd.symbol, rd.original_signal, rd.reserved_cash, rd.reserved_quantity FROM risk_decisions rd "
                "LEFT JOIN paper_executions pe ON pe.risk_decision_id=rd.id "
                "WHERE rd.decision='AUTHORIZED' AND rd.expires_at>? AND pe.id IS NULL AND rd.account_id=?",
                (now_epoch_text, self.account_id)
            ).fetchall()
            reserved_cash_total = sum(float(row["reserved_cash"]) for row in reservation_rows)
            reserved_cash_symbol = sum(float(row["reserved_cash"]) for row in reservation_rows
                                       if row["symbol"] == symbol)
            reserved_quantity_symbol = sum(float(row["reserved_quantity"]) for row in reservation_rows
                                           if row["symbol"] == symbol and row["original_signal"] == "SELL")
            reserved_symbols = {row["symbol"] for row in reservation_rows
                                if row["original_signal"] == "BUY" and float(row["reserved_cash"]) > 0}
            open_symbols = {position["symbol"] for position in positions}
            open_position_count = len(open_symbols | reserved_symbols)
            portfolio_exposure = invested + reserved_cash_total
            asset_exposure = market_values.get(symbol, 0.0) + reserved_cash_symbol
            available_cash = cash - reserved_cash_total
            emergency_state = effective_emergency_state(conn)
            emergency_mode = emergency_state["mode"]
            emergency = emergency_state["enabled"]
            emergency_reason = emergency_state["reason"]

            values.update({
                "initial_capital": initial_capital,
                "cash": cash,
                "reserved_cash": reserved_cash_total,
                "available_cash": available_cash,
                "invested_market_value": invested,
                "equity": equity,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl_total": float(account["realized_pnl"]),
                "realized_pnl_today": realized_today,
                "daily_pnl": daily_trading_pnl,
                "daily_equity_change": daily_equity_change,
                "daily_trading_pnl": daily_trading_pnl,
                "daily_loss_fraction": daily_loss_fraction,
                "daily_loss_limit_fraction": self.config.max_daily_loss_fraction,
                "high_water_mark": high_water,
                "drawdown_fraction": drawdown_fraction,
                "drawdown_limit_fraction": self.config.max_drawdown_fraction,
                "realized_loss_fraction": realized_loss_fraction,
                "realized_loss_limit_fraction": self.config.max_cumulative_realized_loss_fraction,
                "unrealized_loss_fraction": unrealized_loss_fraction,
                "unrealized_loss_limit_fraction": self.config.max_unrealized_loss_fraction,
                "portfolio_exposure": portfolio_exposure,
                "portfolio_exposure_limit": equity * self.config.max_portfolio_exposure_fraction,
                "asset_exposure": asset_exposure,
                "asset_exposure_limit": equity * self.config.max_asset_exposure_fraction,
                "open_position_count": open_position_count,
                "max_open_positions": self.config.max_open_positions,
                "unpriced_or_stale_positions": sorted(stale_positions),
                "emergency_stop": emergency,
                "emergency_mode": emergency_mode,
                "emergency_reason": emergency_reason,
            })

            if signal == "BUY":
                if emergency_mode in {"BLOCK_BUYS", "HALT_ALL"}:
                    return reject("interruptor_de_emergencia_activo")
                if stale_positions:
                    return reject("posiciones_existentes_sin_cotizacion_fresca")
                if daily_loss_fraction >= self.config.max_daily_loss_fraction:
                    return reject("limite_perdida_diaria_alcanzado")
                if drawdown_fraction >= self.config.max_drawdown_fraction:
                    return reject("drawdown_maximo_alcanzado")
                if realized_loss_fraction >= self.config.max_cumulative_realized_loss_fraction:
                    return reject("limite_perdida_realizada_alcanzado")
                if unrealized_loss_fraction >= self.config.max_unrealized_loss_fraction:
                    return reject("limite_perdida_no_realizada_alcanzado")
                if open_position_count >= self.config.max_open_positions and symbol not in open_symbols:
                    return reject("maximo_de_posiciones_abiertas_alcanzado")
                if symbol in open_symbols:
                    return reject("posicion_abierta_no_admite_apilar_otra_entrada")
                indicator_values = signal_details.get("indicators")
                volatility = (indicator_values.get("historical_volatility_20")
                              if isinstance(indicator_values, dict) else None)
                # Use the upper execution-cost envelope as entry. Paper execution
                # then cannot consume more than the authorized per-trade risk.
                planned_entry = price * (1 + self.config.estimated_execution_cost_fraction)
                protection = self.config.protection_plan(planned_entry, volatility, equity)
                if protection is None:
                    return reject("proteccion_sl_tp_no_disponible_o_invalida", {
                        "historical_volatility_20": volatility,
                        "stop_volatility_multiplier": self.config.stop_volatility_multiplier,
                        "take_profit_r_multiple": self.config.take_profit_r_multiple,
                    })
                proposed = self._finite(proposed_notional)
                if proposed_notional is not None and (proposed is None or proposed <= 0):
                    return reject("notional_propuesto_invalido")
                trade_limit = equity * self.config.max_trade_fraction_equity
                risk_sized_notional = protection["risk_budget_usd"] / protection["stop_distance_fraction"]
                asset_room = equity * self.config.max_asset_exposure_fraction - asset_exposure
                portfolio_room = equity * self.config.max_portfolio_exposure_fraction - portfolio_exposure
                effective_order_cap = (self.config.max_order_notional_usd /
                                        (1 + self.config.estimated_execution_cost_fraction))
                if proposed is not None:
                    if proposed > trade_limit:
                        return reject("limite_por_operacion_excedido")
                    if proposed > effective_order_cap:
                        return reject("limite_notional_por_orden_excedido")
                    if proposed * (1 + self.config.estimated_execution_cost_fraction) > available_cash:
                        return reject("efectivo_disponible_insuficiente")
                    if proposed > asset_room:
                        return reject("exposicion_maxima_por_activo_excedida")
                    if proposed > portfolio_room:
                        return reject("exposicion_total_del_portafolio_excedida")
                    if proposed > risk_sized_notional:
                        return reject("riesgo_monetario_supera_presupuesto")
                max_safe_notional = min(trade_limit, effective_order_cap,
                                        available_cash / (1 + self.config.estimated_execution_cost_fraction),
                                        asset_room, portfolio_room)
                if proposed is not None:
                    max_safe_notional = min(max_safe_notional, proposed)
                proposed = min(risk_sized_notional, max_safe_notional)
                values.update(protection)
                values.update({"risk_budget_fraction": self.config.max_risk_fraction_per_trade,
                               "risk_sized_notional": risk_sized_notional,
                               "risk_sized_quantity": risk_sized_notional / protection["planned_entry_price"],
                               "historical_volatility_20": volatility,
                               "proposed_notional": proposed,
                               "max_order_notional_usd": self.config.max_order_notional_usd})
                values["max_trade_notional"] = trade_limit
                if not math.isfinite(proposed) or proposed <= 0 or proposed > trade_limit:
                    return reject("limite_por_operacion_excedido")
                if proposed * (1 + self.config.estimated_execution_cost_fraction) > available_cash:
                    return reject("efectivo_disponible_insuficiente")
                if asset_exposure + proposed > equity * self.config.max_asset_exposure_fraction:
                    return reject("exposicion_maxima_por_activo_excedida")
                if portfolio_exposure + proposed > equity * self.config.max_portfolio_exposure_fraction:
                    return reject("exposicion_total_del_portafolio_excedida")
                quantity = proposed / protection["planned_entry_price"]
                reserved = proposed * (1 + self.config.estimated_execution_cost_fraction)
                if not math.isfinite(quantity) or not math.isfinite(reserved):
                    return reject("overflow_en_calculo_de_autorizacion")
                values["authorized_notional"] = proposed
                values["authorized_quantity"] = quantity
                values["risk_amount_usd"] = quantity * protection["risk_per_unit_usd"]
                if not math.isfinite(values["risk_amount_usd"]) or values["risk_amount_usd"] > protection["risk_budget_usd"] * (1 + 1e-12):
                    return reject("riesgo_monetario_supera_presupuesto")
                values["reservation_with_cost_buffer"] = reserved
                return self._persist_decision(
                    conn, signal_id=signal_id, symbol=symbol, signal=signal,
                    decision="AUTHORIZED", reason="limites_de_riesgo_cumplidos",
                    values=values, reserved_cash=reserved, reserved_quantity=0.0,
                    expires_at=expiry_text, created_at=current_text,
                )

            # SELL solo reduce o cierra una posición existente; nunca crea un corto.
            if emergency_mode == "HALT_ALL" and not self.config.allow_risk_reducing_exits_during_emergency:
                return reject("interruptor_de_emergencia_activo")
            position = next((item for item in positions if item["symbol"] == symbol), None)
            if position is None:
                return reject("no_existe_posicion_abierta")
            available_quantity = float(position["quantity"]) - reserved_quantity_symbol
            quantity = self._finite(proposed_quantity)
            if proposed_quantity is not None and (quantity is None or quantity <= 0):
                return reject("cantidad_propuesta_invalida")
            if quantity is None:
                quantity = available_quantity
            values["position_quantity"] = float(position["quantity"])
            values["reserved_sell_quantity"] = reserved_quantity_symbol
            values["available_position_quantity"] = available_quantity
            values["proposed_quantity"] = quantity
            if quantity <= 0 or quantity > available_quantity:
                return reject("cantidad_supera_posicion_disponible")
            sell_notional = quantity * price
            if not math.isfinite(sell_notional):
                return reject("overflow_en_calculo_de_autorizacion")
            values["authorized_notional"] = sell_notional
            values["authorized_quantity"] = quantity
            return self._persist_decision(
                conn, signal_id=signal_id, symbol=symbol, signal=signal,
                decision="AUTHORIZED", reason=("cierre_de_riesgo_autorizado_en_emergencia"
                                                 if emergency else "salida_de_posicion_validada"),
                values=values, reserved_cash=0.0, reserved_quantity=quantity,
                expires_at=expiry_text, created_at=current_text,
            )

    @staticmethod
    def _decision_from_row(row, *, duplicate: bool) -> dict[str, Any]:
        return {
            "risk_decision_id": int(row["id"]),
            "signal_id": int(row["signal_id"]),
            "symbol": row["symbol"],
            "original_signal": row["original_signal"],
            "decision": row["decision"],
            "reason": row["reason"],
            "values": json.loads(row["values_json"]),
            "reserved_cash": float(row["reserved_cash"]),
            "reserved_quantity": float(row["reserved_quantity"]),
            "expires_at": row["expires_at"],
            "duplicate": duplicate,
        }

    def list_decisions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValueError("limit debe ser entero entre 1 y 5000")
        conn = self.database.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM risk_decisions WHERE account_id=? ORDER BY id DESC LIMIT ?",
                (self.account_id, limit)
            ).fetchall()
            return [self._decision_from_row(row, duplicate=False) for row in rows]
        finally:
            conn.close()
