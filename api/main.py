"""Backend FastAPI para datos, análisis, riesgo y ejecución exclusivamente paper.

El control de pausa del motor de mercado detiene decisiones futuras, mientras
PaperTradingEngine mantiene su propio ciclo de vida y nunca envía órdenes reales.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from comun.base_datos import (
    AccountNotInitializedError,
    Database,
    DatabaseError,
    ValidationError,
)
from comun.configuracion import auth_configured, load_project_env
from servicios.market_data import MarketDataEngine
from servicios.signal_engine import SignalEngine
from servicios.historical_data import HistoricalDataBackfiller
from servicios.risk_manager import RiskManager
from servicios.paper_trading import PaperTradingEngine, PaperTradingConfig
from servicios.ollama_agent import OllamaAgent
from servicios.runtime_lock import MarketDataAlreadyRunning, MarketDataProcessLock
from servicios.alpaca_paper_adapter import (
    AlpacaAdapterError,
    AlpacaPaperAdapter,
    AlpacaRiskContextProvider,
)
from servicios.alpaca_execution_ledger import AlpacaExecutionLedger
from servicios.alpaca_paper_execution import (
    ALPACA_TEST_ORDER_NOTIONAL_CAP_USD,
    AlpacaPaperExecutionEngine,
)


LOGGER = logging.getLogger("quantlab.api")
_basic_auth = HTTPBasic(auto_error=False)
load_project_env()
_SESSION_COOKIE = "quantlab_session"
_SESSION_TTL_SECONDS = 8 * 60 * 60
_SESSION_LOCK = threading.Lock()
_SESSIONS: dict[str, tuple[str, float]] = {}
_DEFAULT_TRUSTED_BROWSER_ORIGINS = {
    "http://127.0.0.1:5173", "http://localhost:5173", "http://[::1]:5173",
    "http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
}


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _env_bool(name: str, *, default: bool) -> bool:
    """Lee un booleano de entorno sin aceptar valores ambiguos."""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} debe ser true o false")


class EngineRuntime:
    """Singleton de proceso que evita duplicar MarketDataEngine."""

    def __init__(self, database: Database, engine: MarketDataEngine | None = None,
                 *, signal_engine: SignalEngine | None = None,
                 risk_manager: RiskManager | None = None,
                 paper_engine: PaperTradingEngine | None = None,
                 historical_backfiller: HistoricalDataBackfiller | None = None,
                 max_quote_age_seconds: float = 10.0,
                 process_lock: MarketDataProcessLock | None = None,
                 account_id: str = "default"):
        self.database = database
        self.account_id = account_id
        self.engine = engine or MarketDataEngine(database, account_id=account_id)
        self.risk_manager = (risk_manager or getattr(signal_engine, "risk_manager", None)
                             or RiskManager(database, account_id=account_id))
        self.signal_engine = signal_engine or SignalEngine(
            database, risk_manager=self.risk_manager,
        )
        if signal_engine is not None:
            self.signal_engine.risk_manager = self.risk_manager
        self.paper_engine = paper_engine or PaperTradingEngine(
            database, risk_manager=self.risk_manager, account_id=account_id,
        )
        self.historical_backfiller = historical_backfiller
        self.process_lock = process_lock or MarketDataProcessLock()
        self.max_quote_age_seconds = max_quote_age_seconds
        self.state = "stopped"
        self.paused = False
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._analysis_enabled = asyncio.Event()
        self._analysis_enabled.set()
        self._lock = asyncio.Lock()
        self._reconciliation_task: asyncio.Task | None = None
        self._reconciliation_requested_symbols: list[str] | None = None
        if self.historical_backfiller is not None:
            register_handler = getattr(self.engine, "set_reconnect_handler", None)
            if callable(register_handler):
                register_handler(self._request_reconciliation_after_reconnect)

    def _request_reconciliation_after_reconnect(self, symbols: list[str]) -> None:
        """Encola reconciliación sin bloquear la recepción WebSocket."""
        self._reconciliation_requested_symbols = list(symbols)
        if self._reconciliation_task is None or self._reconciliation_task.done():
            try:
                self._reconciliation_task = asyncio.create_task(
                    self._drain_reconnect_reconciliations(),
                    name="quantlab-reconnect-historical-reconciliation",
                )
            except RuntimeError:
                LOGGER.exception("No hay event loop para programar reconciliación histórica")

    async def _drain_reconnect_reconciliations(self) -> None:
        while self._reconciliation_requested_symbols is not None:
            symbols = self._reconciliation_requested_symbols
            self._reconciliation_requested_symbols = None
            try:
                result = await self.historical_backfiller.backfill_once(symbols)
                totals = {key: 0 for key in ("inserted", "duplicates", "protected_open", "gap_count")}
                for row in result.get("results", {}).values():
                    for key in totals:
                        totals[key] += int(row.get(key, 0) or 0)
                LOGGER.info(
                    "Reconciliación Min1 posterior a reconexión: %d símbolos; "
                    "insertadas=%d duplicadas=%d protegidas=%d huecos=%d",
                    len(symbols), totals["inserted"], totals["duplicates"],
                    totals["protected_open"], totals["gap_count"],
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Falló la reconciliación Min1 posterior a reconexión")

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self._task is not None and not self._task.done():
                if self.paused:
                    self.paused = False
                    self._analysis_enabled.set()
                    self.state = "running"
                    LOGGER.info("Motor reanudado; MarketDataEngine continúa conectado")
                return self.snapshot()
            try:
                self.process_lock.acquire()
            except MarketDataAlreadyRunning as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            self._stop_event = asyncio.Event()
            self._analysis_enabled.set()
            self.paused = False
            self.state = "starting"
            self._task = asyncio.create_task(self._run(), name="quantlab-market-data")
            LOGGER.info("Inicio solicitado para MarketDataEngine")
            return self.snapshot()

    async def _run(self) -> None:
        signal_task = None
        backfill_task = None
        try:
            assert self._stop_event is not None
            signal_task = asyncio.create_task(
                self.signal_engine.run_forever(self.engine, self._stop_event,
                                               self._analysis_enabled),
                name="quantlab-signal-engine",
            )
            if self.historical_backfiller is not None:
                backfill_task = asyncio.create_task(
                    self.historical_backfiller.run_after_discovery(self._stop_event),
                    name="quantlab-historical-backfill",
                )
            await self.engine.run_forever(self._stop_event)
            if not self._stop_event.is_set():
                self.state = "error"
                LOGGER.error("MarketDataEngine terminó sin solicitud de parada")
            else:
                self.state = "stopped"
        except asyncio.CancelledError:
            self.state = "stopped"
            raise
        except Exception:
            self.state = "error"
            LOGGER.exception("Fallo no recuperable en MarketDataEngine")
        finally:
            if self._stop_event is not None:
                self._stop_event.set()
            if backfill_task is not None and not backfill_task.done():
                backfill_task.cancel()
            if self._reconciliation_task is not None and not self._reconciliation_task.done():
                self._reconciliation_task.cancel()
            if signal_task is not None:
                await asyncio.gather(signal_task, return_exceptions=True)
            if backfill_task is not None:
                await asyncio.gather(backfill_task, return_exceptions=True)
            if self._reconciliation_task is not None:
                await asyncio.gather(self._reconciliation_task, return_exceptions=True)
                self._reconciliation_task = None
            self.process_lock.release()

    async def pause(self) -> dict[str, Any]:
        async with self._lock:
            if self._task is None or self._task.done():
                raise HTTPException(status_code=409, detail="el motor no está iniciado")
            self.paused = True
            self._analysis_enabled.clear()
            self.signal_engine.state = "paused"
            self.state = "paused"
            LOGGER.info("Decisiones pausadas; recepción de mercado continúa")
            return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            task = self._task
            stop_event = self._stop_event
            if task is None or task.done():
                self.state = "stopped"
                self.paused = False
                return self.snapshot()
            if stop_event is not None:
                stop_event.set()
            self._analysis_enabled.set()
            LOGGER.info("Parada controlada solicitada")
        try:
            await task
        except asyncio.CancelledError:
            pass
        async with self._lock:
            self.state = "stopped"
            self.paused = False
            self._task = None
            self._stop_event = None
            return self.snapshot()

    def current_state(self) -> str:
        if self.state == "starting" and self.engine.connection_status in {
            "subscribed", "connected", "stale", "reconnecting",
        }:
            self.state = "running"
        if self._task is not None and self._task.done() and self.state not in {"stopped", "error"}:
            self.state = "error"
        return self.state

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.current_state(),
            "paused": self.paused,
            "account_id": self.account_id,
            "market_connection": self.engine.connection_status,
            "signal_engine": self.signal_engine.status_snapshot(),
            "last_error": self.engine.last_connection_error,
        }

    def quote_freshness(self, symbol: str, quote: dict[str, Any] | None,
                        market_state: dict[str, Any] | None = None) -> tuple[bool, str]:
        if not quote:
            return False, "missing"
        state = market_state or {}
        if state.get("connected") is not True:
            return False, str(state.get("status", "disconnected"))
        timestamp = _parse_utc(quote.get("timestamp"))
        if timestamp is None:
            return False, "invalid_timestamp"
        age = (datetime.now(timezone.utc) - timestamp).total_seconds()
        if age < -5:
            return False, "future_timestamp"
        if age > self.max_quote_age_seconds:
            return False, "stale"
        return True, "connected"


def _verify_basic_credentials(credentials: HTTPBasicCredentials | None) -> str:
    username = os.getenv("QUANTLAB_API_USERNAME", "")
    password = os.getenv("QUANTLAB_API_PASSWORD", "")
    if not auth_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="autenticación de control no configurada",
        )
    if credentials is None or not (
        hmac.compare_digest(credentials.username.encode(), username.encode())
        and hmac.compare_digest(credentials.password.encode(), password.encode())
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="credenciales inválidas",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="credenciales inválidas o sesión expirada",
        headers={"WWW-Authenticate": "Basic"},
    )


def _session_username(token: str | None) -> str:
    if not token:
        raise _unauthorized()
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _SESSION_LOCK:
        for key, (_, expires_at) in list(_SESSIONS.items()):
            if expires_at <= now:
                _SESSIONS.pop(key, None)
        session = _SESSIONS.get(token_hash)
    if session is None:
        raise _unauthorized()
    return session[0]


def _control_auth(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(_basic_auth),
    session_token: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
) -> str:
    if credentials is not None:
        return _verify_basic_credentials(credentials)
    if not auth_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="autenticación de control no configurada",
        )
    username = _session_username(session_token)
    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        configured_origins = os.getenv("QUANTLAB_TRUSTED_BROWSER_ORIGINS", "")
        trusted_origins = ({item.strip().rstrip("/") for item in configured_origins.split(",") if item.strip()}
                           if configured_origins.strip() else _DEFAULT_TRUSTED_BROWSER_ORIGINS)
        origin = request.headers.get("origin", "").rstrip("/")
        if not origin or origin not in trusted_origins:
            raise HTTPException(status_code=403, detail="origen de sesión no permitido")
    return username


class EmergencyStopRequest(BaseModel):
    enabled: bool
    reason: str = ""


class EmergencyModeRequest(BaseModel):
    mode: str
    reason: str = ""


class OllamaQuestionRequest(BaseModel):
    question: str


def create_app(database: Database | None = None,
               market_engine: MarketDataEngine | None = None,
               signal_engine: SignalEngine | None = None,
               risk_manager: RiskManager | None = None,
               paper_engine: PaperTradingEngine | None = None,
               ollama_agent: OllamaAgent | None = None,
               historical_backfiller: HistoricalDataBackfiller | None = None,
               alpaca_adapter: AlpacaPaperAdapter | None = None,
               alpaca_execution_ledger: AlpacaExecutionLedger | None = None,
               alpaca_execution_enabled: bool | None = None,
               alpaca_risk_authorization_enabled: bool | None = None,
               *, max_quote_age_seconds: float | None = None,
               account_id: str = "default",
               account_initial_capital: float | None = None,
               auto_start_engine: bool = False) -> FastAPI:
    """Fábrica para inyectar DB/engine aislados en pruebas."""
    selected_db = database or Database()
    max_age = (float(os.getenv("QUANTLAB_MAX_QUOTE_AGE_SECONDS", "10"))
               if max_quote_age_seconds is None else float(max_quote_age_seconds))
    if not math.isfinite(max_age) or max_age <= 0:
        raise ValueError("max_quote_age_seconds debe ser finito y positivo")
    selected_engine = market_engine or MarketDataEngine(selected_db, account_id=account_id)
    backfill_enabled = _env_bool("QUANTLAB_HISTORICAL_BACKFILL_ENABLED", default=True)
    selected_backfiller = historical_backfiller if backfill_enabled else None
    if backfill_enabled and selected_backfiller is None and market_engine is None:
        selected_backfiller = HistoricalDataBackfiller(
            selected_db, selected_engine,
            target_candles=int(os.getenv("QUANTLAB_HISTORICAL_CANDLES", "500")),
            max_concurrency=int(os.getenv("QUANTLAB_HISTORICAL_CONCURRENCY", "1")),
            minimum_request_interval_seconds=float(
                os.getenv("QUANTLAB_HISTORICAL_MIN_REQUEST_INTERVAL", "0.25")
            ),
        )
    runtime = EngineRuntime(selected_db, selected_engine, signal_engine=signal_engine,
                            risk_manager=risk_manager,
                            paper_engine=paper_engine,
                            historical_backfiller=selected_backfiller,
                            max_quote_age_seconds=max_age, account_id=account_id)
    selected_ollama = ollama_agent or OllamaAgent(selected_db, account_id=account_id)
    selected_alpaca = alpaca_adapter or AlpacaPaperAdapter(
        timeout_seconds=float(os.getenv("ALPACA_REQUEST_TIMEOUT_SECONDS", "8"))
    )
    selected_alpaca_risk_source = AlpacaRiskContextProvider(selected_alpaca)
    project_root = Path(__file__).resolve().parents[1]
    alpaca_ledger_path = Path(os.getenv(
        "QUANTLAB_ALPACA_LEDGER_PATH", str(project_root / "data" / "alpaca_paper_ledger.sqlite")
    )).expanduser()
    if not alpaca_ledger_path.is_absolute():
        alpaca_ledger_path = project_root / alpaca_ledger_path
    selected_alpaca_ledger = alpaca_execution_ledger or AlpacaExecutionLedger(
        alpaca_ledger_path
    )
    if selected_alpaca_ledger.path == selected_db.path.resolve():
        raise ValueError("el ledger Alpaca debe usar una SQLite distinta de la cuenta local")
    execution_enabled = (_env_bool("QUANTLAB_ALPACA_EXECUTION_ENABLED", default=False)
                         if alpaca_execution_enabled is None else bool(alpaca_execution_enabled))
    risk_authorization_enabled = (
        _env_bool("QUANTLAB_ALPACA_RISK_AUTHORIZATION_ENABLED", default=False)
        if alpaca_risk_authorization_enabled is None
        else bool(alpaca_risk_authorization_enabled)
    )
    selected_alpaca_execution = AlpacaPaperExecutionEngine(
        adapter=selected_alpaca, ledger=selected_alpaca_ledger, database=selected_db,
        risk_manager=runtime.risk_manager, signal_engine=runtime.signal_engine,
        risk_data_source=selected_alpaca_risk_source, local_paper_engine=runtime.paper_engine,
        execution_enabled=execution_enabled,
        max_order_notional_usd=ALPACA_TEST_ORDER_NOTIONAL_CAP_USD,
        poll_interval_seconds=float(os.getenv("ALPACA_EXECUTION_POLL_SECONDS", "0.5")),
        reconcile_interval_seconds=float(os.getenv("ALPACA_RECONCILE_SECONDS", "10")),
    )
    # Risk authorization is an explicit independent opt-in. When enabled,
    # actionable signals write only to Alpaca's sidecar, even if order
    # execution remains disabled.
    if risk_authorization_enabled:
        runtime.signal_engine.set_alpaca_risk_evaluator(
            selected_alpaca_execution.evaluate_signal
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        load_project_env()
        await asyncio.to_thread(selected_db.initialize)
        if account_initial_capital is not None:
            await asyncio.to_thread(selected_db.ensure_account, account_initial_capital,
                                     account_id=account_id)
        await selected_ollama.start_periodic_summaries()
        if auto_start_engine:
            await runtime.start()
        yield
        await selected_ollama.stop_periodic_summaries()
        await selected_alpaca_execution.stop(cancel_open=False)
        await asyncio.to_thread(selected_alpaca.close)
        await runtime.paper_engine.stop()
        await runtime.stop()

    app = FastAPI(
        title="QuantLab BTC API",
        description=(
            "Backend independiente para datos, señales, gestión de riesgo y paper trading virtual."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.database = selected_db
    app.state.runtime = runtime
    app.state.risk_manager = runtime.risk_manager
    app.state.paper_engine = runtime.paper_engine
    app.state.ollama_agent = selected_ollama
    app.state.alpaca_paper_adapter = selected_alpaca
    app.state.alpaca_risk_data_source = selected_alpaca_risk_source
    app.state.alpaca_execution_ledger = selected_alpaca_ledger
    app.state.alpaca_paper_execution = selected_alpaca_execution

    @app.post("/auth/session", tags=["authentication"])
    async def create_browser_session(
        request: Request,
        response: Response,
        credentials: HTTPBasicCredentials | None = Depends(_basic_auth),
    ):
        """Cambia Basic Auth por una cookie temporal HttpOnly para el navegador."""
        username = _verify_basic_credentials(credentials)
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with _SESSION_LOCK:
            _SESSIONS[token_hash] = (username, time.monotonic() + _SESSION_TTL_SECONDS)
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=token,
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/",
        )
        return {"authenticated": True, "username": username,
                "expires_in_seconds": _SESSION_TTL_SECONDS}

    @app.get("/auth/session", tags=["authentication"])
    async def current_browser_session(
        session_token: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ):
        if not auth_configured():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="autenticación de control no configurada",
            )
        return {"authenticated": True, "username": _session_username(session_token)}

    @app.delete("/auth/session", tags=["authentication"])
    async def delete_browser_session(
        request: Request,
        response: Response,
        _username: str = Depends(_control_auth),
        session_token: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ):
        if session_token:
            token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
            with _SESSION_LOCK:
                _SESSIONS.pop(token_hash, None)
        response.delete_cookie(
            key=_SESSION_COOKIE, path="/", httponly=True,
            secure=request.url.scheme == "https", samesite="strict",
        )
        return {"authenticated": False}

    @app.get("/health", tags=["system"])
    async def health():
        try:
            def check_db():
                conn = selected_db.connect()
                try:
                    return conn.execute("SELECT 1").fetchone()[0] == 1
                finally:
                    conn.close()
            database_ok = await asyncio.to_thread(check_db)
        except Exception:
            database_ok = False
            LOGGER.exception("Health check de SQLite falló")
        state = runtime.snapshot()
        return {
            "status": "ok" if database_ok and state["state"] != "error" else "degraded",
            "database": "ok" if database_ok else "error",
            "control_auth": "configured" if auth_configured() else "unconfigured",
            "engine": state,
            "paper_account_id": runtime.account_id,
        }

    @app.get("/market/assets", tags=["market"])
    async def market_assets():
        snapshot = runtime.engine.status_snapshot()
        symbols = snapshot["symbols_subscribed"]
        if not symbols:
            decisions = await asyncio.to_thread(selected_db.get_market_selection)
            symbols = [row["symbol"] for row in decisions if row["selected"]]
        latest = await asyncio.to_thread(selected_db.get_latest_market_prices, symbols)
        result = []
        for symbol in symbols:
            state = snapshot["symbols"].get(symbol, {})
            quote = latest.get(symbol)
            fresh, quote_status = runtime.quote_freshness(symbol, quote, state)
            result.append({
                "symbol": symbol,
                "price": quote["price"] if quote else state.get("last_price"),
                "timestamp": quote["timestamp"] if quote else state.get("last_update_utc"),
                "received_at": quote["received_at"] if quote else state.get("received_at_utc"),
                "updates_per_second": state.get("updates_per_second", 0.0),
                "data_quality_status": state.get("data_quality_status", "DISCONNECTED"),
                "data_quality_reason": state.get("data_quality_reason"),
                "transport_connected": bool(state.get("transport_connected", False)),
                "subscription_status": state.get("subscription_status", "not_subscribed"),
                "subscription_ack_at_utc": state.get("subscription_ack_at_utc"),
                "subscription_ack_id": state.get("subscription_ack_id"),
                "subscription_error": state.get("subscription_error"),
                "session_id": state.get("session_id"),
                "last_update_age_seconds": state.get("last_update_age_seconds"),
                "last_interval_seconds": state.get("last_interval_seconds"),
                "average_interval_seconds": state.get("average_interval_seconds"),
                "median_interval_seconds": state.get("median_interval_seconds"),
                "p95_interval_seconds": state.get("p95_interval_seconds"),
                "p99_interval_seconds": state.get("p99_interval_seconds"),
                "max_interval_seconds": state.get("max_interval_seconds"),
                "frame_count_window": state.get("frame_count_window", 0),
                "market_activity_confirmed": bool(state.get("market_activity_confirmed", False)),
                "status": state.get("status", "disconnected"),
                "connected": bool(state.get("connected", False)),
                "quote_fresh": fresh,
                "quote_status": quote_status,
                "last_error": state.get("last_error"),
            })
        return {"count": len(result), "assets": result}

    @app.get("/market/status", tags=["market"])
    async def market_status():
        return runtime.engine.status_snapshot() | {"engine": runtime.snapshot()}

    @app.post("/engine/start", tags=["control"], dependencies=[Depends(_control_auth)])
    async def start_engine():
        return await runtime.start()

    @app.post("/engine/pause", tags=["control"], dependencies=[Depends(_control_auth)])
    async def pause_engine():
        return await runtime.pause()

    @app.post("/engine/stop", tags=["control"], dependencies=[Depends(_control_auth)])
    async def stop_engine():
        return await runtime.stop()

    @app.get("/account", tags=["paper"])
    async def account():
        snapshot = runtime.engine.status_snapshot()
        positions = await asyncio.to_thread(selected_db.list_open_positions,
                                            account_id=runtime.account_id)
        latest = await asyncio.to_thread(selected_db.get_latest_market_prices)
        prices: dict[str, float] = {}
        stale_symbols = []
        for position in positions:
            symbol = position["symbol"]
            fresh, _reason = runtime.quote_freshness(symbol, latest.get(symbol),
                                                      snapshot["symbols"].get(symbol))
            if fresh:
                prices[symbol] = latest[symbol]["price"]
            else:
                stale_symbols.append(symbol)
        try:
            summary = await asyncio.to_thread(selected_db.get_account_summary,
                                              prices=prices, account_id=runtime.account_id)
        except AccountNotInitializedError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {**summary, "account_id": runtime.account_id,
                "stale_or_unpriced_positions": sorted(stale_symbols)}

    @app.get("/positions", tags=["paper"])
    async def positions():
        rows = await asyncio.to_thread(selected_db.list_open_positions,
                                        account_id=runtime.account_id)
        snapshot = runtime.engine.status_snapshot()
        latest = await asyncio.to_thread(selected_db.get_latest_market_prices, [r["symbol"] for r in rows])
        result = []
        for row in rows:
            fresh, reason = runtime.quote_freshness(row["symbol"], latest.get(row["symbol"]),
                                                     snapshot["symbols"].get(row["symbol"]))
            result.append({**row,
                           "mark_price": latest[row["symbol"]]["price"] if fresh else None,
                           "mark_status": reason})
        return {"count": len(result), "positions": result}

    @app.get("/operations", tags=["paper"])
    async def operations(symbol: str | None = None,
                         limit: int = Query(default=100, ge=1, le=1000)):
        rows = await asyncio.to_thread(selected_db.list_operations, symbol, limit=limit,
                                        account_id=runtime.account_id)
        return {"count": len(rows), "operations": rows}

    async def alpaca_read(method: str, *args, **kwargs):
        try:
            return await asyncio.to_thread(getattr(selected_alpaca, method), *args, **kwargs)
        except AlpacaAdapterError as exc:
            LOGGER.warning(
                "Alpaca Paper consulta fallida category=%s upstream_status=%s upstream_code=%s",
                exc.category, exc.status_code, exc.upstream_code,
            )
            raise HTTPException(
                status_code=exc.http_status,
                detail={"provider": "alpaca_paper", "error": exc.category,
                        "upstream_status": exc.status_code,
                        "upstream_code": exc.upstream_code,
                        "message": exc.upstream_message},
            ) from None

    @app.get("/alpaca/account", tags=["alpaca"], dependencies=[Depends(_control_auth)])
    async def alpaca_account():
        return await alpaca_read("get_account")

    @app.get("/alpaca/assets", tags=["alpaca"], dependencies=[Depends(_control_auth)])
    async def alpaca_assets():
        return await alpaca_read("get_eligible_assets")

    @app.get("/alpaca/positions", tags=["alpaca"], dependencies=[Depends(_control_auth)])
    async def alpaca_positions():
        rows = await alpaca_read("get_positions")
        return {"count": len(rows), "items": rows, "ledger_source": "alpaca_paper_api"}

    @app.get("/alpaca/orders", tags=["alpaca"], dependencies=[Depends(_control_auth)])
    async def alpaca_orders(limit: int = Query(default=20, ge=1, le=500)):
        rows = await alpaca_read("get_orders", limit=limit)
        return {"count": len(rows), "items": rows, "ledger_source": "alpaca_paper_api"}

    @app.get("/alpaca/fills", tags=["alpaca"], dependencies=[Depends(_control_auth)])
    async def alpaca_fills(limit: int = Query(default=100, ge=1, le=500)):
        rows = await alpaca_read("get_fills", limit=limit)
        return {"count": len(rows), "items": rows, "ledger_source": "alpaca_paper_api"}

    @app.get("/alpaca/risk-context", tags=["alpaca", "risk"],
             dependencies=[Depends(_control_auth)])
    async def alpaca_risk_context():
        try:
            return await asyncio.to_thread(runtime.risk_manager.external_account_context,
                                           selected_alpaca_risk_source)
        except AlpacaAdapterError as exc:
            raise HTTPException(
                status_code=exc.http_status,
                detail={"provider": "alpaca_paper", "error": exc.category,
                        "upstream_status": exc.status_code},
            ) from None

    @app.get("/alpaca/portfolio", tags=["alpaca", "portfolio"],
             dependencies=[Depends(_control_auth)])
    async def alpaca_portfolio():
        return await alpaca_read("get_portfolio")

    @app.get("/alpaca/execution/status", tags=["alpaca", "execution"],
             dependencies=[Depends(_control_auth)])
    async def alpaca_execution_status():
        return {**selected_alpaca_execution.status_snapshot(),
                "risk_authorization_enabled": risk_authorization_enabled}

    @app.get("/alpaca/execution/orders", tags=["alpaca", "execution"],
             dependencies=[Depends(_control_auth)])
    async def alpaca_execution_orders(limit: int = Query(default=100, ge=1, le=500)):
        return {"ledger_source": "alpaca_paper_separate_sqlite",
                "orders": await asyncio.to_thread(selected_alpaca_ledger.list_orders, limit=limit)}

    @app.get("/alpaca/risk-decisions", tags=["alpaca", "risk"],
             dependencies=[Depends(_control_auth)])
    async def alpaca_risk_decisions(limit: int = Query(default=100, ge=1, le=1000)):
        rows = await asyncio.to_thread(selected_alpaca_ledger.list_orders, limit=limit)
        return {"ledger_source": "alpaca_paper_separate_sqlite",
                "count": len(rows), "decisions": rows}

    @app.post("/alpaca/execution/start", tags=["alpaca", "execution", "control"],
              dependencies=[Depends(_control_auth)])
    async def start_alpaca_execution(
        max_authorizations_per_run: int | None = Query(default=None, ge=1, le=1000),
    ):
        try:
            return await selected_alpaca_execution.start(
                max_authorizations_per_run=max_authorizations_per_run
            )
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except AlpacaAdapterError as exc:
            raise HTTPException(status_code=exc.http_status,
                                 detail={"provider": "alpaca_paper", "error": exc.category,
                                         "upstream_status": exc.status_code}) from None

    @app.post("/alpaca/execution/pause", tags=["alpaca", "execution", "control"],
              dependencies=[Depends(_control_auth)])
    async def pause_alpaca_execution():
        return await selected_alpaca_execution.pause()

    @app.post("/alpaca/execution/stop", tags=["alpaca", "execution", "control"],
              dependencies=[Depends(_control_auth)])
    async def stop_alpaca_execution():
        return await selected_alpaca_execution.stop(cancel_open=True)

    @app.post("/alpaca/execution/halt", tags=["alpaca", "execution", "control"],
              dependencies=[Depends(_control_auth)])
    async def halt_alpaca_execution():
        return await selected_alpaca_execution.halt()

    @app.get("/signals/indicators", tags=["signals", "indicators"])
    async def signal_indicators(symbol: str | None = None):
        try:
            rows = await asyncio.to_thread(selected_db.list_latest_signal_indicators, symbol=symbol)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"count": len(rows), "indicators": rows, "source": "persisted_signal_engine_output"}

    @app.get("/signals/indicators/history", tags=["signals", "indicators"])
    async def signal_indicator_history(
        symbol: str = Query(min_length=1, max_length=100),
        interval: str | None = Query(default=None, max_length=20),
        limit: int = Query(default=500, ge=1, le=1000),
    ):
        """Serie de velas cerradas y valores de indicador persistidos; solo lectura."""
        try:
            return await asyncio.to_thread(
                selected_db.get_indicator_history, symbol, interval=interval, limit=limit
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/signals", tags=["signals"])
    async def signals(
        limit: int = Query(default=25, ge=10, le=100), offset: int = Query(default=0, ge=0),
        symbol: str | None = Query(default=None, max_length=100),
        signal: str | None = Query(default=None, max_length=10),
        date_from: str | None = Query(default=None, max_length=10),
        date_to: str | None = Query(default=None, max_length=10),
        strategy: str | None = Query(default=None, max_length=100),
        price: str | None = Query(default=None, max_length=40),
        status: str | None = Query(default=None, max_length=20),
        reason: str | None = Query(default=None, max_length=200),
        search: str | None = Query(default=None, max_length=200),
        sort_by: str = Query(default="timestamp", max_length=20),
        sort_dir: str = Query(default="desc", max_length=4),
    ):
        try:
            rows, total = await asyncio.to_thread(
                selected_db.list_signals_page, limit=limit, offset=offset, symbol=symbol,
                signal=signal, date_from=date_from, date_to=date_to, strategy=strategy,
                price=price, status=status, reason=reason, search=search, sort_by=sort_by,
                sort_dir=sort_dir, account_id=runtime.account_id,
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"count": len(rows), "total": total, "limit": limit, "offset": offset,
                "has_more": offset + len(rows) < total, "signals": rows}

    @app.get("/risk/status", tags=["risk"])
    async def risk_status():
        return await asyncio.to_thread(runtime.risk_manager.status_snapshot)

    @app.get("/risk/decisions", tags=["risk"])
    async def risk_decisions(limit: int = Query(default=100, ge=1, le=1000)):
        rows = await asyncio.to_thread(runtime.risk_manager.list_decisions, limit=limit)
        return {"count": len(rows), "decisions": rows}

    @app.post("/risk/emergency-stop", tags=["risk", "control"],
              dependencies=[Depends(_control_auth)])
    async def set_emergency_stop(request: EmergencyStopRequest):
        return await asyncio.to_thread(
            runtime.risk_manager.set_emergency_stop,
            request.enabled, reason=request.reason,
        )

    @app.post("/risk/emergency-mode", tags=["risk", "control"], dependencies=[Depends(_control_auth)])
    async def set_emergency_mode(request: EmergencyModeRequest):
        try:
            return await asyncio.to_thread(runtime.risk_manager.set_emergency_mode,
                                           request.mode, reason=request.reason)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/paper/status", tags=["paper"], dependencies=[Depends(_control_auth)])
    async def paper_status():
        return runtime.paper_engine.status_snapshot()

    @app.get("/paper/executions", tags=["paper"], dependencies=[Depends(_control_auth)])
    async def paper_executions(symbol: str | None = None, limit: int = Query(default=100, ge=1, le=1000)):
        rows = await asyncio.to_thread(selected_db.list_paper_executions, symbol=symbol,
                                        limit=limit, account_id=runtime.account_id)
        return {"count": len(rows), "executions": rows}

    @app.get("/paper/positions", tags=["paper"], dependencies=[Depends(_control_auth)])
    async def paper_positions():
        return {"positions": await asyncio.to_thread(selected_db.list_open_positions,
                                                        account_id=runtime.account_id)}

    @app.get("/paper/operations", tags=["paper"], dependencies=[Depends(_control_auth)])
    async def paper_operations(symbol: str | None = None, limit: int = Query(default=100, ge=1, le=1000)):
        rows = await asyncio.to_thread(selected_db.list_operations, symbol, limit=limit,
                                        account_id=runtime.account_id)
        return {"count": len(rows), "operations": rows}

    @app.post("/paper/start", tags=["paper", "control"], dependencies=[Depends(_control_auth)])
    async def start_paper():
        return await runtime.paper_engine.start()

    @app.post("/paper/pause", tags=["paper", "control"], dependencies=[Depends(_control_auth)])
    async def pause_paper():
        if not runtime.paper_engine.status_snapshot()["running"]:
            raise HTTPException(status_code=409, detail="Paper Engine no está iniciado")
        return await runtime.paper_engine.pause()

    @app.post("/paper/stop", tags=["paper", "control"], dependencies=[Depends(_control_auth)])
    async def stop_paper():
        return await runtime.paper_engine.stop()

    @app.get("/ai/status", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_status():
        return await selected_ollama.status()

    @app.post("/ai/analyze/market", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_analyze_market():
        return await selected_ollama.analyze_market()

    @app.post("/ai/analyze/portfolio", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_analyze_portfolio():
        return await selected_ollama.analyze_portfolio()

    @app.post("/ai/analyze/signal/{signal_id}", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_analyze_signal(signal_id: int):
        try:
            return await selected_ollama.analyze_signal(signal_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/ai/analyze/decisions", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_analyze_decisions(limit: int = Query(default=50, ge=1, le=500)):
        return await selected_ollama.analyze_decisions(limit)

    @app.post("/ai/ask", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_ask(request: OllamaQuestionRequest):
        try:
            return await selected_ollama.analyze_question(request.question)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/ai/analyses", tags=["ai"], dependencies=[Depends(_control_auth)])
    async def ai_analyses(limit: int = Query(default=100, ge=1, le=1000), task: str | None = None):
        return {"analyses": await asyncio.to_thread(selected_db.list_ai_analyses,
                                                     limit=limit, task=task)}

    return app


app = create_app(
    account_id=os.getenv("QUANTLAB_PAPER_ACCOUNT_ID", "paper_50000"),
    account_initial_capital=50_000.0,
    auto_start_engine=_env_bool("QUANTLAB_ENGINE_AUTOSTART", default=True),
)


def main() -> None:
    import uvicorn

    uvicorn.run(
        "api.main:app",
        host=os.getenv("QUANTLAB_API_HOST", "127.0.0.1"),
        port=int(os.getenv("QUANTLAB_API_PORT", "8000")),
        reload=False,
    )


if __name__ == "__main__":
    main()
