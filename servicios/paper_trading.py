"""Ejecución exclusivamente virtual de autorizaciones vigentes del Risk Manager."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from comun.base_datos import Database, ValidationError, utc_now, _timestamp
from servicios.risk_manager import effective_emergency_state

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PaperTradingConfig:
    commission_rate: float = 0.001
    slippage_rate: float = 0.001
    max_quote_age_seconds: float = 10.0
    poll_interval_seconds: float = 0.5
    batch_size: int = 100

    def __post_init__(self):
        for name in ("commission_rate", "slippage_rate"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value < 1:
                raise ValueError(f"{name} debe ser finito y estar entre 0 y 1")
        if self.max_quote_age_seconds <= 0 or self.poll_interval_seconds <= 0:
            raise ValueError("los tiempos deben ser positivos")
        if isinstance(self.batch_size, bool) or not isinstance(self.batch_size, int) or self.batch_size < 1:
            raise ValueError("batch_size debe ser entero positivo")


class PaperTradingEngine:
    """Consume cada autorización en una sola transacción SQLite (BEGIN IMMEDIATE)."""
    def __init__(self, database: Database, *, risk_manager=None,
                 config: PaperTradingConfig | None = None,
                 account_id: str = "default"):
        self.database = database
        self.risk_manager = risk_manager
        self.config = config or PaperTradingConfig()
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id debe ser texto no vacío")
        self.account_id = account_id.strip()
        self.state = "stopped"
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._paused = asyncio.Event()
        self._paused.set()
        self._lock = asyncio.Lock()

    def execute_authorization(self, risk_decision_id: int, *, now: datetime | None = None) -> dict[str, Any]:
        if isinstance(risk_decision_id, bool) or not isinstance(risk_decision_id, int) or risk_decision_id < 1:
            raise ValidationError("risk_decision_id debe ser entero positivo")
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValidationError("now debe incluir zona horaria")
        now_utc = current.astimezone(timezone.utc)
        now_text = _timestamp(now_utc.isoformat())
        with self.database.transaction() as conn:
            decision = conn.execute("SELECT * FROM risk_decisions WHERE id=?", (risk_decision_id,)).fetchone()
            if decision is None:
                raise ValidationError("autorización inexistente")
            if decision["account_id"] != self.account_id:
                raise ValidationError("autorización de otra cuenta Paper")
            prior = conn.execute("SELECT * FROM paper_executions WHERE risk_decision_id=?", (risk_decision_id,)).fetchone()
            if prior:
                item = dict(prior)
                item["duplicate"] = True
                item["values"] = json.loads(item.pop("values_json"))
                return item
            signal = conn.execute("SELECT * FROM signals WHERE id=?", (decision["signal_id"],)).fetchone()
            if decision["decision"] != "AUTHORIZED" or signal is None or decision["original_signal"] not in ("BUY", "SELL"):
                raise ValidationError("la autorización no permite ejecutar BUY/SELL")
            symbol, side = decision["symbol"], decision["original_signal"]
            try:
                auth_values = json.loads(decision["values_json"])
            except (TypeError, json.JSONDecodeError):
                auth_values = {}
            try:
                signal_details = json.loads(signal["details_json"]) if signal else {}
            except (TypeError, json.JSONDecodeError):
                signal_details = {}
            if not isinstance(signal_details, dict):
                signal_details = {}
            quote = conn.execute("SELECT * FROM market_latest WHERE symbol=?", (symbol,)).fetchone()
            status_row = conn.execute("SELECT value_json FROM system_state WHERE key=?", (f"market_data.symbol.{symbol}",)).fetchone()
            reject_reason = None
            assessed: dict[str, Any] = {"risk_decision_id": risk_decision_id}
            if not decision["expires_at"] or decision["expires_at"] <= now_text:
                reject_reason = "autorizacion_vencida"
            # No hay autorización implícita para iniciar compras: se desbloquea
            # persistentemente mediante el control de modos de emergencia.
            emergency_mode = effective_emergency_state(conn)["mode"]
            if reject_reason is None and (emergency_mode == "HALT_ALL" or (emergency_mode == "BLOCK_BUYS" and side == "BUY")):
                reject_reason = "interruptor_emergencia_" + emergency_mode.lower()
            price = float(quote["price"]) if quote else None
            quote_timestamp = None
            market_status = {}
            if status_row:
                try: market_status = json.loads(status_row["value_json"])
                except (TypeError, json.JSONDecodeError): market_status = {}
            if quote:
                try: quote_timestamp = datetime.fromisoformat(quote["timestamp"].replace("Z", "+00:00"))
                except (ValueError, TypeError): quote_timestamp = None
            age = (now_utc - quote_timestamp.astimezone(timezone.utc)).total_seconds() if quote_timestamp else None
            assessed.update({"quote_price": price, "quote_age_seconds": age, "symbol_connected": market_status.get("connected") is True})
            if reject_reason is None and (not quote or market_status.get("connected") is not True):
                reject_reason = "activo_desconectado_o_sin_cotizacion"
            if reject_reason is None and (quote_timestamp is None or age is None or age < -5 or age > self.config.max_quote_age_seconds):
                reject_reason = "cotizacion_atrasada_o_timestamp_invalido"
            authorized_quantity = auth_values.get("authorized_quantity")
            reserved_cash = float(decision["reserved_cash"])
            reserved_quantity = float(decision["reserved_quantity"])
            requested_qty = authorized_quantity if authorized_quantity is not None else reserved_quantity
            if side == "BUY" and (requested_qty is None or not math.isfinite(float(requested_qty)) or float(requested_qty) <= 0):
                notional = auth_values.get("authorized_notional")
                requested_qty = float(notional) / price if notional and price else 0
            requested_qty = float(requested_qty or 0)
            exec_price = (price * (1 + self.config.slippage_rate) if side == "BUY" else price * (1 - self.config.slippage_rate)) if price else None
            fee = (requested_qty * exec_price * self.config.commission_rate) if exec_price else 0.0
            assessed.update({"requested_quantity": requested_qty, "reserved_cash": reserved_cash,
                             "reserved_quantity": reserved_quantity, "emergency_mode": emergency_mode})
            if reject_reason is None and (not math.isfinite(requested_qty) or requested_qty <= 0):
                reject_reason = "cantidad_autorizada_invalida"
            if reject_reason is None and side == "BUY" and requested_qty * exec_price + fee > reserved_cash * (1 + 1e-12):
                reject_reason = "reserva_de_efectivo_insuficiente"
            if reject_reason is None and side == "SELL" and requested_qty > reserved_quantity * (1 + 1e-12):
                reject_reason = "reserva_de_cantidad_insuficiente"
            protection_record = None
            if side == "BUY":
                stop_loss = auth_values.get("stop_loss")
                take_profit = auth_values.get("take_profit")
                risk_budget = auth_values.get("risk_budget_usd")
                risk_per_unit = auth_values.get("risk_per_unit_usd")
                cap = auth_values.get("max_order_notional_usd")
                if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                           and math.isfinite(float(value)) and float(value) > 0
                           for value in (stop_loss, take_profit, risk_budget, risk_per_unit)):
                    reject_reason = reject_reason or "autorizacion_sin_proteccion_sl_tp"
                elif exec_price is None or not float(stop_loss) < exec_price < float(take_profit):
                    reject_reason = reject_reason or "precio_ejecucion_fuera_de_niveles_protegidos"
                else:
                    actual_risk = requested_qty * (exec_price - float(stop_loss))
                    order_notional = requested_qty * exec_price
                    assessed.update({"planned_stop_loss": float(stop_loss),
                                     "planned_take_profit": float(take_profit),
                                     "risk_budget_usd": float(risk_budget),
                                     "risk_amount_usd": actual_risk,
                                     "order_notional_usd": order_notional})
                    if (not math.isfinite(actual_risk) or actual_risk <= 0
                            or actual_risk > float(risk_budget) * (1 + 1e-12)):
                        reject_reason = reject_reason or "riesgo_ejecutado_supera_presupuesto"
                    elif (not isinstance(cap, (int, float)) or isinstance(cap, bool)
                          or not math.isfinite(float(cap)) or order_notional > float(cap) * (1 + 1e-12)):
                        reject_reason = reject_reason or "limite_notional_por_orden_excedido"
                    else:
                        protection_record = {"stop_loss": float(stop_loss),
                                             "take_profit": float(take_profit),
                                             "risk_amount_usd": actual_risk,
                                             "risk_budget_usd": float(risk_budget),
                                             "risk_per_unit_usd": float(risk_per_unit),
                                             "reward_risk_ratio": auth_values.get("reward_risk_ratio"),
                                             "volatility_20": auth_values.get("historical_volatility_20")}
            if reject_reason is None and side == "SELL":
                position = conn.execute("SELECT quantity FROM positions WHERE symbol=? AND status='OPEN' "
                                        "AND account_id=? ORDER BY id DESC LIMIT 1",
                                        (symbol, self.account_id)).fetchone()
                if position is None or requested_qty > float(position["quantity"]) * (1 + 1e-12):
                    reject_reason = "posicion_insuficiente"
            op_id = None
            status = "REJECTED"
            reason = reject_reason or "ejecutada"
            if reject_reason is None:
                conn.execute("SAVEPOINT paper_operation")
                try:
                    metadata = {"risk_decision_id": risk_decision_id,
                                "signal_id": int(decision["signal_id"]), "paper_only": True}
                    if side == "BUY":
                        metadata["protection"] = protection_record
                        op_id = self.database.buy_in_transaction(conn, symbol, requested_qty, price,
                            self.config.commission_rate, slippage_rate=self.config.slippage_rate,
                            timestamp=now_text, metadata=metadata, account_id=self.account_id)
                    else:
                        exit_reason = signal_details.get("protective_exit_reason") or signal_details.get("reason")
                        if isinstance(exit_reason, str):
                            metadata["exit_reason"] = exit_reason[:160]
                        op_id = self.database.sell_in_transaction(conn, symbol, requested_qty, price,
                            self.config.commission_rate, slippage_rate=self.config.slippage_rate,
                            timestamp=now_text, metadata=metadata, account_id=self.account_id)
                    conn.execute("RELEASE SAVEPOINT paper_operation")
                    status = "EXECUTED"
                except Exception as exc:
                    conn.execute("ROLLBACK TO SAVEPOINT paper_operation")
                    conn.execute("RELEASE SAVEPOINT paper_operation")
                    reason = f"fallo_transaccional: {type(exc).__name__}: {exc}"
                    status = "FAILED"
                    LOGGER.exception("Falló operación paper autorizada id=%s", risk_decision_id)
            cur = conn.execute(
                "INSERT INTO paper_executions(risk_decision_id,signal_id,operation_id,symbol,side,status,reason,reference_price,executed_price,quantity,commission,slippage_rate,commission_rate,values_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (risk_decision_id, int(decision["signal_id"]), op_id, symbol, side, status, reason,
                 price, exec_price if status == "EXECUTED" else None, requested_qty if status == "EXECUTED" else 0.0,
                 fee if status == "EXECUTED" else 0.0, self.config.slippage_rate, self.config.commission_rate,
                 json.dumps(assessed, allow_nan=False, sort_keys=True), now_text))
            row = conn.execute("SELECT * FROM paper_executions WHERE id=?", (cur.lastrowid,)).fetchone()
            item = dict(row); item["values"] = json.loads(item.pop("values_json")); item["duplicate"] = False
            return item

    async def start(self):
        async with self._lock:
            if self._task and not self._task.done():
                if self.state == "paused":
                    self._paused.set()
                    self.state = "running"
                return self.status_snapshot()
            self._stop.clear(); self._paused.set(); self.state = "starting"
            self._task = asyncio.create_task(self.run_forever(), name="quantlab-paper-engine")
            return self.status_snapshot()

    async def run_forever(self):
        self.state = "running"
        try:
            while not self._stop.is_set():
                await self._paused.wait()
                if self.risk_manager is not None:
                    try:
                        await asyncio.to_thread(self.evaluate_protective_exits)
                    except Exception:
                        LOGGER.exception("Error evaluando protecciones de posiciones Paper")
                for item in await asyncio.to_thread(self.database.list_pending_risk_authorizations,
                                                    limit=self.config.batch_size,
                                                    account_id=self.account_id):
                    if self._stop.is_set() or not self._paused.is_set(): break
                    try: await asyncio.to_thread(self.execute_authorization, int(item["id"]))
                    except Exception: LOGGER.exception("Error consumiendo autorización %s", item.get("id"))
                try: await asyncio.wait_for(self._stop.wait(), timeout=self.config.poll_interval_seconds)
                except asyncio.TimeoutError: pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc); self.state = "error"; LOGGER.exception("Paper engine falló")
        finally:
            if self.state != "error": self.state = "stopped"

    async def pause(self):
        self._paused.clear(); self.state = "paused"; return self.status_snapshot()

    async def stop(self):
        self._stop.set(); self._paused.set()
        task = self._task
        if task and not task.done(): await task
        self._task = None; self.state = "stopped"; return self.status_snapshot()

    def status_snapshot(self):
        running = self._task is not None and not self._task.done()
        return {"state": self.state, "running": running, "paused": self.state == "paused",
                "account_id": self.account_id,
                "last_error": self.last_error, "commission_rate": self.config.commission_rate,
                "slippage_rate": self.config.slippage_rate,
                "emergency_mode": self._emergency_status()}

    def evaluate_protective_exits(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Create SELL signals for breached local Paper SL/TP; all pass RiskManager."""
        if self.risk_manager is None:
            return []
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValidationError("now debe incluir zona horaria")
        current = current.astimezone(timezone.utc)
        current_text = current.isoformat().replace("+00:00", "Z")
        triggered = []
        for position in self.database.list_open_positions(account_id=self.account_id):
            stop = position.get("stop_loss")
            target = position.get("take_profit")
            if not all(isinstance(value, (int, float)) and math.isfinite(float(value))
                       and float(value) > 0 for value in (stop, target)):
                continue  # Legacy/unprotected positions are not given invented levels.
            conn = self.database.connect()
            try:
                quote = conn.execute("SELECT price,timestamp FROM market_latest WHERE symbol=?",
                                     (position["symbol"],)).fetchone()
                state_row = conn.execute("SELECT value_json FROM system_state WHERE key=?",
                                         (f"market_data.symbol.{position['symbol']}",)).fetchone()
                if not quote or not state_row:
                    continue
                try:
                    state = json.loads(state_row["value_json"])
                    quote_time = datetime.fromisoformat(quote["timestamp"].replace("Z", "+00:00"))
                    price = float(quote["price"])
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                age = (current - quote_time.astimezone(timezone.utc)).total_seconds()
                if (state.get("connected") is not True
                        or state.get("data_quality_status") != "FRESH"
                        or age < -5 or age > self.config.max_quote_age_seconds
                        or not math.isfinite(price) or price <= 0):
                    continue
                exit_reason = ("stop_loss" if price <= float(stop)
                               else "take_profit" if price >= float(target) else None)
                if exit_reason is None:
                    continue
                prior = conn.execute(
                    "SELECT s.timestamp, rd.decision, rd.expires_at, pe.status AS execution_status "
                    "FROM signals s LEFT JOIN risk_decisions rd ON rd.signal_id=s.id "
                    "LEFT JOIN paper_executions pe ON pe.risk_decision_id=rd.id "
                    "WHERE s.symbol=? AND s.model='paper_protective_exit' "
                    "AND json_extract(s.details_json,'$.position_id')=? "
                    "AND json_extract(s.details_json,'$.protective_exit_reason')=? "
                    "ORDER BY s.id DESC LIMIT 1",
                    (position["symbol"], int(position["id"]), exit_reason),
                ).fetchone()
            finally:
                conn.close()
            if prior:
                recent = self.risk_manager._parse_timestamp(prior["timestamp"])
                seconds = (current - recent).total_seconds() if recent else math.inf
                pending = (prior["decision"] == "AUTHORIZED"
                           and prior["execution_status"] is None
                           and prior["expires_at"] and prior["expires_at"] > current_text)
                if pending or seconds < 60:
                    continue
            details = {"strategy": "paper_protective_exit", "interval": "spot_quote",
                       "generated_at_utc": current_text, "price": price,
                       "reason": exit_reason, "protective_exit_reason": exit_reason,
                       "position_id": int(position["id"]), "stop_loss": float(stop),
                       "take_profit": float(target), "data_source": "fresh_market_latest"}
            signal_id = self.database.add_signal(position["symbol"], "SELL",
                                                 model="paper_protective_exit",
                                                 details=details, timestamp=current_text)
            decision = self.risk_manager.evaluate_signal(signal_id, now=current)
            triggered.append({"signal_id": signal_id, "symbol": position["symbol"],
                              "exit_reason": exit_reason, "risk_decision": decision["decision"],
                              "risk_decision_id": decision["risk_decision_id"],
                              "reason": decision["reason"]})
        return triggered

    def _emergency_status(self):
        if self.risk_manager is not None:
            return self.risk_manager.emergency_status()
        conn = self.database.connect()
        try:
            return effective_emergency_state(conn)
        finally:
            conn.close()
