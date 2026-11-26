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
                    metadata = {"risk_decision_id": risk_decision_id, "signal_id": int(decision["signal_id"]), "paper_only": True}
                    if side == "BUY":
                        op_id = self.database.buy_in_transaction(conn, symbol, requested_qty, price,
                            self.config.commission_rate, slippage_rate=self.config.slippage_rate,
                            timestamp=now_text, metadata=metadata, account_id=self.account_id)
                    else:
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

    def _emergency_status(self):
        if self.risk_manager is not None:
            return self.risk_manager.emergency_status()
        conn = self.database.connect()
        try:
            return effective_emergency_state(conn)
        finally:
            conn.close()
