"""Opt-in Signal -> Risk -> Alpaca Paper order flow.

Construction and FastAPI startup never start this engine. Order intent/fill
metadata live in a separate SQLite ledger, not QuantLab's local Paper ledger.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
from datetime import datetime, timezone
from typing import Any

from servicios.alpaca_execution_ledger import AlpacaExecutionLedger
from servicios.alpaca_paper_adapter import (
    ALPACA_TO_MEXC_SYMBOLS, AlpacaAdapterError, AlpacaPaperAdapter,
)

LOGGER = logging.getLogger(__name__)
_TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "REJECTED", "FAILED"}
ALPACA_TEST_ORDER_NOTIONAL_CAP_USD = 10.0


def _now() -> tuple[datetime, str]:
    current = datetime.now(timezone.utc)
    return current, current.isoformat().replace("+00:00", "Z")


class AlpacaPaperExecutionEngine:
    """Explicitly controlled execution loop. It never starts on app startup."""

    def __init__(self, *, adapter: AlpacaPaperAdapter, ledger: AlpacaExecutionLedger,
                 database, risk_manager, signal_engine,
                 risk_data_source, local_paper_engine=None, execution_enabled: bool = False,
                 max_order_notional_usd: float | None = None,
                 max_authorizations_per_run: int | None = None,
                 poll_interval_seconds: float = 0.5,
                 reconcile_interval_seconds: float = 10.0,
                 protective_check_interval_seconds: float = 5.0):
        if (not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0
                or not math.isfinite(reconcile_interval_seconds)
                or reconcile_interval_seconds < 1
                or not math.isfinite(protective_check_interval_seconds)
                or protective_check_interval_seconds < 1):
            raise ValueError("intervalos Alpaca inválidos")
        if (max_order_notional_usd is not None
                and (isinstance(max_order_notional_usd, bool)
                     or not math.isfinite(float(max_order_notional_usd))
                     or float(max_order_notional_usd) <= 0)):
            raise ValueError("max_order_notional_usd debe ser finito y positivo")
        self.adapter = adapter
        self.ledger = ledger
        self.database = database
        self.risk_manager = risk_manager
        self.signal_engine = signal_engine
        self.risk_data_source = risk_data_source
        self.local_paper_engine = local_paper_engine
        self.execution_enabled = bool(execution_enabled)
        self.max_order_notional_usd = min(
            float(max_order_notional_usd) if max_order_notional_usd is not None
            else ALPACA_TEST_ORDER_NOTIONAL_CAP_USD,
            ALPACA_TEST_ORDER_NOTIONAL_CAP_USD,
        )
        self.max_authorizations_per_run = self._validate_authorization_limit(
            max_authorizations_per_run
        )
        self.authorizations_processed_this_run = 0
        self.poll_interval_seconds = poll_interval_seconds
        self.reconcile_interval_seconds = reconcile_interval_seconds
        self.protective_check_interval_seconds = protective_check_interval_seconds
        self.state = "stopped"
        self.last_error: str | None = None
        self.last_reconcile_at: str | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._active = asyncio.Event()
        self._active.set()
        self._lock = asyncio.Lock()
        self._submission_lock = threading.Lock()
        self._last_reconcile_monotonic = 0.0
        self._last_protective_check_monotonic = 0.0

    def evaluate_signal(self, signal_id: int, *, now=None) -> dict[str, Any]:
        """Callback used by SignalEngine only while this engine is started."""
        return self.risk_manager.evaluate_alpaca_signal(
            signal_id, data_source=self.risk_data_source, ledger=self.ledger,
            account_scope="alpaca-paper",
            max_order_notional_usd=self.max_order_notional_usd, now=now,
        )

    @staticmethod
    def _validate_authorization_limit(limit: int | None) -> int | None:
        if limit is None:
            return None
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("max_authorizations_per_run debe ser entero positivo")
        return limit

    async def start(self, *, max_authorizations_per_run: int | None = None) -> dict[str, Any]:
        authorization_limit = self._validate_authorization_limit(max_authorizations_per_run)
        async with self._lock:
            if not self.execution_enabled:
                raise PermissionError("alpaca_execution_feature_flag_disabled")
            if self.local_paper_engine is not None:
                local_status = self.local_paper_engine.status_snapshot()
                if local_status.get("running") or local_status.get("state") in {"starting", "running"}:
                    raise PermissionError("local_paper_engine_must_be_stopped")
            if self._task and not self._task.done():
                if self.state == "paused":
                    if (authorization_limit is not None
                            and authorization_limit != self.max_authorizations_per_run):
                        raise PermissionError("cannot_change_authorization_limit_while_paused")
                    self._active.set()
                    self.state = "running"
                return self.status_snapshot()
            account = await asyncio.to_thread(self.adapter.get_account)
            if (account.get("environment") != "PAPER" or account.get("status") != "ACTIVE"
                    or account.get("crypto_status") != "ACTIVE" or account.get("currency") != "USD"):
                raise PermissionError("alpaca_paper_account_not_active")
            eligible = await asyncio.to_thread(self.adapter.get_eligible_assets)
            if not eligible.get("eligible_count"):
                raise PermissionError("no_exact_tradable_alpaca_symbols")
            await asyncio.to_thread(self.ledger.initialize)
            self.max_authorizations_per_run = authorization_limit
            self.authorizations_processed_this_run = 0
            self._stop.clear()
            self._active.set()
            self.state = "starting"
            self._task = asyncio.create_task(self.run_forever(), name="quantlab-alpaca-paper-executor")
            return self.status_snapshot()

    async def pause(self) -> dict[str, Any]:
        self._active.clear()
        # Wait for any already-started broker request before confirming pause.
        await asyncio.to_thread(self._submission_lock.acquire)
        self._submission_lock.release()
        self.state = "paused"
        return self.status_snapshot()

    async def stop(self, *, cancel_open: bool = True) -> dict[str, Any]:
        self._stop.set()
        self._active.set()
        task = self._task
        if task and not task.done():
            await task
        self._task = None
        if cancel_open:
            await self._cancel_tracked_open_orders()
        self.state = "stopped"
        return self.status_snapshot()

    async def halt(self) -> dict[str, Any]:
        """Emergency stop: cease new submits and cancel only our tracked orders."""
        self.state = "halting"
        await self.stop(cancel_open=True)
        return self.status_snapshot()

    async def run_forever(self) -> None:
        self.state = "running"
        try:
            while not self._stop.is_set():
                await self._active.wait()
                if self._stop.is_set():
                    break
                try:
                    for decision in await asyncio.to_thread(self._pending_authorizations):
                        if self._stop.is_set() or not self._active.is_set():
                            break
                        processed = await asyncio.to_thread(
                            self.process_authorization, decision["id"]
                        )
                        if processed is not None:
                            self.authorizations_processed_this_run += 1
                            # An IOC order may be returned as PENDING_NEW and
                            # become terminal before the next periodic
                            # reconciliation. Reconcile its broker state now,
                            # especially for bounded one-authorization runs.
                            if (processed.get("broker_order_id")
                                    and processed.get("status") not in _TERMINAL):
                                await asyncio.to_thread(self.reconcile_once)
                        if (self.max_authorizations_per_run is not None
                                and self.authorizations_processed_this_run
                                >= self.max_authorizations_per_run):
                            self._stop.set()
                            break
                    import time
                    if (not self._stop.is_set()
                            and time.monotonic() - self._last_protective_check_monotonic
                            >= self.protective_check_interval_seconds):
                        await asyncio.to_thread(self.evaluate_protective_exits)
                        self._last_protective_check_monotonic = time.monotonic()
                    if time.monotonic() - self._last_reconcile_monotonic >= self.reconcile_interval_seconds:
                        await asyncio.to_thread(self.reconcile_once)
                        self._last_reconcile_monotonic = time.monotonic()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = type(exc).__name__
                    LOGGER.exception("Ciclo Alpaca Paper falló")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            if self.state != "error":
                self.state = "stopped"

    def _pending_authorizations(self) -> list[dict[str, Any]]:
        _current, now_text = _now()
        self.ledger.expire_authorizations(now=now_text)
        return self.ledger.list_pending(now=now_text)

    def _fresh_reference_quote(self, symbol: str) -> tuple[float, str] | None:
        _current, now_text = _now()
        conn = self.database.connect()
        try:
            quote = conn.execute("SELECT price,timestamp FROM market_latest WHERE symbol=?",
                                 (symbol,)).fetchone()
            state_row = conn.execute("SELECT value_json FROM system_state WHERE key=?",
                                     (f"market_data.symbol.{symbol}",)).fetchone()
        finally:
            conn.close()
        if not quote or not state_row:
            return None
        try:
            state = json.loads(state_row["value_json"])
            timestamp = datetime.fromisoformat(quote["timestamp"].replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds()
            price = float(quote["price"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if (state.get("data_quality_status") != "FRESH" or state.get("connected") is not True
                or not math.isfinite(price) or price <= 0 or age < -5
                or age > self.risk_manager.config.max_quote_age_seconds):
            return None
        return price, timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    def process_authorization(self, decision_id: int) -> dict[str, Any] | None:
        with self._submission_lock:
            if not self._active.is_set() or self._stop.is_set():
                return None
            return self._process_authorization(decision_id)

    def _process_authorization(self, decision_id: int) -> dict[str, Any] | None:
        _current, now_text = _now()
        auth = self.ledger.claim(decision_id, now=now_text)
        if auth is None:
            return None
        side, symbol = auth["side"], auth["symbol"]
        client_id = auth.get("client_order_id")
        values = auth.get("values") or {}
        if (values.get("authorization_provider") != "alpaca_paper"
                or values.get("account_scope") != "alpaca-paper"):
            return self._set_decision(auth, "REJECTED",
                                      "authorization_not_from_alpaca_risk_flow")
        if self.max_order_notional_usd is not None:
            try:
                quantity_cap_check = float(auth.get("quantity"))
                price_cap_check = float(auth.get("limit_price"))
                limit_notional_cap_check = quantity_cap_check * price_cap_check
            except (TypeError, ValueError, OverflowError):
                limit_notional_cap_check = math.inf
            if (not math.isfinite(limit_notional_cap_check)
                    or limit_notional_cap_check > self.max_order_notional_usd
                    + max(1e-9, self.max_order_notional_usd * 1e-12)):
                return self._set_decision(
                    auth, "REJECTED", "alpaca_order_notional_cap_exceeded",
                    {"order_limit_notional_usd": limit_notional_cap_check,
                     "max_order_notional_usd": self.max_order_notional_usd},
                )
        generated_at = values.get("signal_generated_at_utc")
        try:
            generated = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
            current_time = datetime.now(timezone.utc)
            if generated.tzinfo is None or generated.utcoffset() is None:
                raise ValueError("signal timestamp must be timezone-aware")
            signal_age = (current_time - generated.astimezone(timezone.utc)).total_seconds()
            signal_expires_text = values.get("signal_expires_at_utc")
            signal_expires = datetime.fromisoformat(
                str(signal_expires_text).replace("Z", "+00:00")
            )
            if signal_expires.tzinfo is None or signal_expires.utcoffset() is None:
                raise ValueError("signal expiry must be timezone-aware")
            signal_expired = current_time >= signal_expires.astimezone(timezone.utc)
        except (TypeError, ValueError):
            signal_age = math.inf
            signal_expired = True
        if (signal_expired or not math.isfinite(signal_age) or signal_age < -5
                or signal_age > self.risk_manager.config.max_quote_age_seconds):
            return self._set_decision(auth, "EXPIRED", "signal_expired_before_submit",
                                      {"signal_age_seconds": signal_age})
        if not client_id or side not in {"BUY", "SELL"}:
            return self._set_decision(auth, "REJECTED", "invalid_authorization")
        quote = self._fresh_reference_quote(symbol)
        if quote is None:
            return self._set_decision(auth, "REJECTED", "mexc_quote_stale_before_submit")
        reference, quote_timestamp = quote
        approved_reference = values.get("mexc_reference_price_usdt")
        limit_price = auth.get("limit_price")
        guard = values.get("limit_guard_fraction")
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0
                   for v in (approved_reference, limit_price)) or not isinstance(guard, (int, float)):
            return self._set_decision(auth, "REJECTED", "authorization_price_invalid")
        drift = abs(reference / float(approved_reference) - 1.0)
        if drift > float(guard):
            return self._set_decision(auth, "REJECTED", "mexc_reference_moved_before_submit",
                                      {"reference_price_now": reference, "quote_timestamp": quote_timestamp,
                                       "price_drift_fraction": drift})
        emergency = self.risk_manager.emergency_status()
        if emergency["mode"] == "HALT_ALL" or (
            emergency["mode"] == "BLOCK_BUYS" and side == "BUY"
        ):
            return self._set_decision(auth, "REJECTED", "emergency_mode_changed_before_submit",
                                      {"emergency_mode": emergency["mode"]})
        eligibility = self.adapter.get_eligible_assets()
        asset = next((row for row in eligibility.get("assets", [])
                      if row.get("mexc_symbol") == symbol), None)
        if not asset or not asset.get("eligible"):
            return self._set_decision(auth, "REJECTED", "asset_no_longer_tradable")
        current = self.adapter.get_risk_context()
        if not current.get("usable_for_risk"):
            return self._set_decision(auth, "REJECTED", "alpaca_context_changed_before_submit",
                                      {"context_reason": current.get("reason")})
        quantity = float(auth["quantity"])
        mapped_symbol = ALPACA_TO_MEXC_SYMBOLS
        alpaca_symbol = next((pair for pair, mexc in mapped_symbol.items() if mexc == symbol), None)
        quotes = current.get("market_quotes")
        alpaca_quote = quotes.get(alpaca_symbol) if isinstance(quotes, dict) and alpaca_symbol else None
        if not isinstance(alpaca_quote, dict):
            return self._set_decision(auth, "REJECTED", "alpaca_usd_quote_unavailable_before_submit")
        current_bid = alpaca_quote.get("bid_price")
        current_ask = alpaca_quote.get("ask_price")
        try:
            quote_time = datetime.fromisoformat(str(alpaca_quote.get("timestamp")).replace("Z", "+00:00"))
            quote_age = (datetime.now(timezone.utc) - quote_time.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            quote_age = math.inf
        if (not isinstance(current_bid, (int, float)) or isinstance(current_bid, bool)
                or not isinstance(current_ask, (int, float)) or isinstance(current_ask, bool)
                or not math.isfinite(float(current_bid)) or not math.isfinite(float(current_ask))
                or float(current_bid) <= 0 or float(current_ask) < float(current_bid)
                or quote_age < -5 or quote_age > self.risk_manager.config.max_quote_age_seconds):
            return self._set_decision(auth, "REJECTED", "alpaca_usd_quote_stale_or_invalid_before_submit")
        execution_reference = float(current_ask if side == "BUY" else current_bid)
        approved_execution_reference = values.get("alpaca_execution_reference_usd")
        if (not isinstance(approved_execution_reference, (int, float))
                or isinstance(approved_execution_reference, bool)
                or not math.isfinite(float(approved_execution_reference))
                or float(approved_execution_reference) <= 0):
            return self._set_decision(auth, "REJECTED", "authorization_alpaca_quote_invalid")
        execution_drift = abs(execution_reference / float(approved_execution_reference) - 1.0)
        if execution_drift > float(guard):
            return self._set_decision(auth, "REJECTED", "alpaca_quote_moved_before_submit",
                                      {"alpaca_reference_usd": execution_reference,
                                       "alpaca_quote_age_seconds": quote_age,
                                       "price_drift_fraction": execution_drift})
        if (self.max_order_notional_usd is not None
                and quantity * max(float(limit_price), execution_reference)
                > self.max_order_notional_usd
                + max(1e-9, self.max_order_notional_usd * 1e-12)):
            return self._set_decision(
                auth, "REJECTED", "alpaca_order_notional_cap_exceeded",
                {"order_quantity": quantity, "limit_price": float(limit_price),
                 "execution_reference_usd": execution_reference,
                 "max_order_notional_usd": self.max_order_notional_usd},
            )
        if side == "BUY":
            cash = current.get("account_cash")
            quote_cost_usd = quantity * float(limit_price)
            if (cash is None or not math.isfinite(float(cash))
                    or quote_cost_usd > min(float(cash), 50_000.0)):
                return self._set_decision(auth, "REJECTED", "alpaca_cash_insufficient_before_submit")
        else:
            position = next((p for p in current.get("positions", [])
                             if p.get("mexc_symbol") == symbol), None)
            if not position or float(position.get("quantity") or 0) + 1e-12 < quantity:
                return self._set_decision(auth, "REJECTED", "alpaca_position_insufficient_before_submit")

        # A prior submit may have reached Alpaca while QuantLab timed out or
        # crashed. Query the stable id first; never blindly send it again.
        existing = self.adapter.get_order_by_client_order_id(client_id)
        if existing:
            return self._record_broker_order(auth, existing, "recovered_by_client_order_id")
        _current, before_submit = _now()
        if auth.get("expires_at") and auth["expires_at"] <= before_submit:
            return self._set_decision(auth, "EXPIRED", "authorization_expired_before_submit")
        # Revalidate the MEXC freshness and the USD execution quote as close
        # as possible to POST. Prices in USDT and USD are never compared.
        final_quote = self._fresh_reference_quote(symbol)
        if final_quote is None:
            return self._set_decision(auth, "REJECTED", "mexc_quote_stale_before_submit")
        final_reference, final_timestamp = final_quote
        final_drift = abs(final_reference / float(approved_reference) - 1.0)
        if final_drift > float(guard):
            return self._set_decision(auth, "REJECTED", "mexc_reference_moved_before_submit",
                                      {"reference_price_now": final_reference,
                                       "quote_timestamp": final_timestamp,
                                       "price_drift_fraction": final_drift})
        final_quotes = self.adapter.get_latest_crypto_quotes([alpaca_symbol])
        final_alpaca_quote = final_quotes.get(alpaca_symbol)
        if not isinstance(final_alpaca_quote, dict):
            return self._set_decision(auth, "REJECTED", "alpaca_usd_quote_unavailable_before_submit")
        try:
            final_quote_time = datetime.fromisoformat(
                str(final_alpaca_quote.get("timestamp")).replace("Z", "+00:00")
            )
            final_quote_age = (datetime.now(timezone.utc) - final_quote_time.astimezone(timezone.utc)).total_seconds()
            final_execution_reference = float(final_alpaca_quote[
                "ask_price" if side == "BUY" else "bid_price"
            ])
        except (KeyError, TypeError, ValueError, OverflowError):
            return self._set_decision(auth, "REJECTED", "alpaca_usd_quote_invalid_before_submit")
        if (not math.isfinite(final_execution_reference) or final_execution_reference <= 0
                or final_quote_age < -5
                or final_quote_age > self.risk_manager.config.max_quote_age_seconds):
            return self._set_decision(auth, "REJECTED", "alpaca_usd_quote_stale_or_invalid_before_submit")
        final_execution_drift = abs(
            final_execution_reference / float(approved_execution_reference) - 1.0
        )
        if final_execution_drift > float(guard):
            return self._set_decision(auth, "REJECTED", "alpaca_quote_moved_before_submit",
                                      {"alpaca_reference_usd": final_execution_reference,
                                       "alpaca_quote_age_seconds": final_quote_age,
                                       "price_drift_fraction": final_execution_drift})
        if (self.max_order_notional_usd is not None
                and quantity * max(float(limit_price), final_execution_reference)
                > self.max_order_notional_usd
                + max(1e-9, self.max_order_notional_usd * 1e-12)):
            return self._set_decision(
                auth, "REJECTED", "alpaca_order_notional_cap_exceeded",
                {"order_quantity": quantity, "limit_price": float(limit_price),
                 "execution_reference_usd": final_execution_reference,
                 "max_order_notional_usd": self.max_order_notional_usd},
            )
        emergency = self.risk_manager.emergency_status()
        if emergency["mode"] == "HALT_ALL" or (
            emergency["mode"] == "BLOCK_BUYS" and side == "BUY"
        ):
            return self._set_decision(auth, "REJECTED", "emergency_mode_changed_before_submit",
                                      {"emergency_mode": emergency["mode"]})
        try:
            broker_order = self.adapter.submit_limit_ioc_order(
                symbol=asset["alpaca_symbol"], side=side.lower(), quantity=quantity,
                limit_price=float(limit_price), client_order_id=client_id,
            )
        except AlpacaAdapterError as exc:
            if exc.category == "order_rejected":
                return self._set_decision(auth, "REJECTED", "alpaca_order_rejected",
                                          {"upstream_status": exc.status_code})
            # Submission timeouts/errors are ambiguous. Resolve by client ID,
            # and keep UNKNOWN permanently if the broker cannot confirm it.
            try:
                recovered = self.adapter.get_order_by_client_order_id(client_id)
            except AlpacaAdapterError:
                recovered = None
            if recovered:
                return self._record_broker_order(auth, recovered, "recovered_after_submit_error")
            return self._set_decision(auth, "UNKNOWN", "submission_outcome_unknown",
                                      {"error_category": exc.category})
        except Exception as exc:
            return self._set_decision(auth, "UNKNOWN", "submission_outcome_unknown",
                                      {"error_category": type(exc).__name__})
        return self._record_broker_order(auth, broker_order, "submitted")

    def _record_broker_order(self, auth: dict[str, Any], order: dict[str, Any], event: str) -> dict[str, Any]:
        _current, now_text = _now()
        status = str(order.get("status", "accepted")).upper()
        if status not in {"FILLED", "PARTIALLY_FILLED", "CANCELED", "EXPIRED", "REJECTED", "NEW", "ACCEPTED", "PENDING_NEW"}:
            status = "ACCEPTED"
        self.ledger.update_order(auth["id"], status=status, updated_at=now_text,
                                 broker_order_id=order.get("order_id"),
                                 broker_status=order.get("status"),
                                 filled_quantity=order.get("filled_quantity") or 0.0,
                                 filled_average_price=order.get("filled_average_price"),
                                 event_type=event,
                                 details={"broker_order_id": order.get("order_id"),
                                          "broker_status": order.get("status")})
        return {**auth, "status": status, "broker_order_id": order.get("order_id"),
                "broker_status": order.get("status")}

    def _set_decision(self, auth: dict[str, Any], status: str, reason: str,
                      values: dict[str, Any] | None = None) -> dict[str, Any]:
        _current, now_text = _now()
        self.ledger.update_order(auth["id"], status=status, updated_at=now_text,
                                 event_type=reason, details=values or {})
        return {**auth, "status": status, "reason": reason}

    def reconcile_once(self) -> dict[str, int]:
        fills = self.adapter.get_fills(limit=500)
        fees = self.adapter.get_fee_activities(activity_type="CFEE", limit=500)
        fees += self.adapter.get_fee_activities(activity_type="FEE", limit=500)
        _current, now_text = _now()
        activity = self.ledger.record_activity(fills=fills, fees=fees, occurred_at=now_text)
        updated = 0
        # Resolve SUBMITTING/UNKNOWN records by the stable client_order_id; no
        # re-submit occurs on recovery, including after process restart.
        for order in self.ledger.list_orders(limit=500):
            if order["status"] in {"SUBMITTING", "UNKNOWN"} and order.get("client_order_id"):
                try:
                    broker_order = self.adapter.get_order_by_client_order_id(order["client_order_id"])
                except AlpacaAdapterError:
                    continue
                if broker_order:
                    self._record_broker_order(order, broker_order, "reconciled_after_restart")
                    updated += 1
                elif order["status"] == "SUBMITTING":
                    self.ledger.update_order(order["id"], status="UNKNOWN", updated_at=now_text,
                                             event_type="submit_not_confirmed_after_restart")
            elif order.get("broker_order_id") and order["status"] not in _TERMINAL:
                try:
                    broker_order = self.adapter.get_order(order["broker_order_id"])
                except AlpacaAdapterError:
                    continue
                self._record_broker_order(order, broker_order, "broker_order_reconciled")
                updated += 1
        self.last_reconcile_at = now_text
        return {**activity, "orders_updated": updated}

    def evaluate_protective_exits(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Monitor Alpaca positions client-side; create RiskManager SELL auths.

        Alpaca Crypto does not provide a native bracket/OCO class. This is a
        best-effort Paper-only trigger: it submits no order itself and routes a
        triggered SELL through the separate Alpaca RiskManager ledger.
        """
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now debe incluir zona horaria")
        current = current.astimezone(timezone.utc)
        current_text = current.isoformat().replace("+00:00", "Z")
        positions = self.adapter.get_positions()
        protected_symbols = {}
        all_orders = self.ledger.list_orders(limit=500)
        for order in all_orders:
            values = order.get("values") or {}
            if (order.get("side") == "BUY" and float(order.get("filled_quantity") or 0) > 0
                    and isinstance(values.get("stop_loss"), (int, float))
                    and isinstance(values.get("take_profit"), (int, float))):
                protected_symbols.setdefault(order["symbol"], order)
        quotes_by_pair = {}
        for position in positions:
            mexc_symbol = position.get("mexc_symbol")
            if not mexc_symbol:
                continue
            pair = position.get("alpaca_symbol")
            if pair and pair not in quotes_by_pair:
                quotes_by_pair[pair] = None
        if quotes_by_pair:
            quotes_by_pair = self.adapter.get_latest_crypto_quotes(list(quotes_by_pair))

        triggered = []
        active_statuses = {"AUTHORIZED", "SUBMITTING", "UNKNOWN", "SUBMITTED", "ACCEPTED",
                           "NEW", "PARTIALLY_FILLED", "PENDING_NEW", "CANCEL_PENDING"}
        for position in positions:
            symbol = position.get("mexc_symbol")
            if not symbol or not position.get("quantity") or float(position["quantity"]) <= 0:
                continue
            entry_order = protected_symbols.get(symbol)
            if not entry_order:
                continue  # Existing/untracked broker positions are never assigned invented levels.
            values = entry_order["values"]
            stop = float(values["stop_loss"])
            target = float(values["take_profit"])
            quote = quotes_by_pair.get(position.get("alpaca_symbol"))
            if not isinstance(quote, dict):
                continue
            bid = quote.get("bid_price")
            try:
                quote_time = datetime.fromisoformat(str(quote.get("timestamp")).replace("Z", "+00:00"))
                age = (current - quote_time.astimezone(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                continue
            if (not isinstance(bid, (int, float)) or isinstance(bid, bool)
                    or not math.isfinite(float(bid)) or bid <= 0 or age < -5
                    or age > self.risk_manager.config.max_quote_age_seconds):
                continue
            exit_reason = "stop_loss" if bid <= stop else "take_profit" if bid >= target else None
            if exit_reason is None or self._fresh_reference_quote(symbol) is None:
                continue
            prior_exits = [row for row in all_orders
                           if row.get("symbol") == symbol and row.get("side") == "SELL"
                           and (row.get("values") or {}).get("protective_exit_reason") == exit_reason]
            if any(row.get("status") in active_statuses for row in prior_exits):
                continue
            if prior_exits and prior_exits[0].get("status") in {"REJECTED", "EXPIRED", "FAILED"}:
                try:
                    last_update = datetime.fromisoformat(prior_exits[0]["updated_at"].replace("Z", "+00:00"))
                    if (current - last_update.astimezone(timezone.utc)).total_seconds() < 60:
                        continue
                except (TypeError, ValueError, KeyError):
                    pass
            details = {
                "strategy": "alpaca_paper_client_side_protection",
                "generated_at_utc": current_text,
                "price": float(bid),
                "reason": exit_reason,
                "protective_exit_reason": exit_reason,
                "stop_loss": stop,
                "take_profit": target,
                "entry_signal_id": entry_order.get("signal_id"),
                "indicators": {"historical_volatility_20": values.get("historical_volatility_20")},
                "data_source": "alpaca_fresh_bid_plus_mexc_freshness_gate",
            }
            signal_id = self.database.add_signal(symbol, "SELL",
                                                 model="alpaca_paper_protective_exit",
                                                 details=details, timestamp=current_text)
            decision = self.evaluate_signal(signal_id, now=current)
            triggered.append({"signal_id": signal_id, "symbol": symbol,
                              "exit_reason": exit_reason, "decision": decision.get("decision"),
                              "reason": decision.get("reason"),
                              "risk_decision_id": decision.get("id")})
        return triggered

    async def _cancel_tracked_open_orders(self) -> None:
        for order in await asyncio.to_thread(self.ledger.open_orders):
            try:
                cancelled = await asyncio.to_thread(self.adapter.cancel_order, order["broker_order_id"])
                if cancelled:
                    _current, now_text = _now()
                    await asyncio.to_thread(self.ledger.update_order, order["id"],
                                            status="CANCEL_PENDING", updated_at=now_text,
                                            event_type="operator_emergency_cancel_requested")
            except AlpacaAdapterError as exc:
                LOGGER.error("No se pudo solicitar cancelación paper id=%s category=%s",
                             order.get("id"), exc.category)

    def status_snapshot(self) -> dict[str, Any]:
        ledger = self.ledger.snapshot()
        return {"provider": "alpaca_paper", "enabled_by_configuration": self.execution_enabled,
                "state": self.state, "running": self._task is not None and not self._task.done(),
                "max_order_notional_usd": self.max_order_notional_usd,
                "protective_exit_mode": "client_side_risk_authorized_best_effort",
                "protective_check_interval_seconds": self.protective_check_interval_seconds,
                "max_authorizations_per_run": self.max_authorizations_per_run,
                "authorizations_processed_this_run": self.authorizations_processed_this_run,
                "automatic_start_on_restart": False, "last_error": self.last_error,
                "last_reconcile_at": self.last_reconcile_at, **ledger}
