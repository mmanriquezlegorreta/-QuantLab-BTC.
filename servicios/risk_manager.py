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
from typing import Any

from comun.base_datos import Database, utc_now


LOGGER = logging.getLogger(__name__)
DEFAULT_EMERGENCY_MODE = "BLOCK_BUYS"
_EMERGENCY_MODES = {"NORMAL", "BLOCK_BUYS", "HALT_ALL"}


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
                proposed = self._finite(proposed_notional)
                if proposed_notional is not None and (proposed is None or proposed <= 0):
                    return reject("notional_propuesto_invalido")
                trade_limit = equity * self.config.max_trade_fraction_equity
                if proposed is None:
                    proposed = min(trade_limit, available_cash)
                values["proposed_notional"] = proposed
                values["max_trade_notional"] = trade_limit
                if proposed <= 0 or proposed > trade_limit:
                    return reject("limite_por_operacion_excedido")
                if proposed * (1 + self.config.estimated_execution_cost_fraction) > available_cash:
                    return reject("efectivo_disponible_insuficiente")
                if asset_exposure + proposed > equity * self.config.max_asset_exposure_fraction:
                    return reject("exposicion_maxima_por_activo_excedida")
                if portfolio_exposure + proposed > equity * self.config.max_portfolio_exposure_fraction:
                    return reject("exposicion_total_del_portafolio_excedida")
                quantity = proposed / price
                reserved = proposed * (1 + self.config.estimated_execution_cost_fraction)
                if not math.isfinite(quantity) or not math.isfinite(reserved):
                    return reject("overflow_en_calculo_de_autorizacion")
                values["authorized_notional"] = proposed
                values["authorized_quantity"] = quantity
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
