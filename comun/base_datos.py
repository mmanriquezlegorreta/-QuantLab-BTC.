"""Persistencia SQLite para precios, señales y paper trading.

La ruta por defecto es ``data/quantlab.db``. ``QUANTLAB_DB_PATH`` permite
seleccionar otra ubicación. Las operaciones financieras usan transacciones
``BEGIN IMMEDIATE`` para serializar escritores y mantener posición y operación
en un único commit.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = ROOT / "data" / "quantlab.db"
DB_PATH_ENV = "QUANTLAB_DB_PATH"


class DatabaseError(Exception):
    """Error base de la capa de persistencia."""


class ValidationError(DatabaseError, ValueError):
    """Un dato de entrada no cumple las reglas del dominio."""


class InsufficientPositionError(DatabaseError):
    """La venta excede la cantidad disponible en la posición."""


class InsufficientCashError(DatabaseError):
    """La compra excede el efectivo disponible."""


class AccountNotInitializedError(DatabaseError):
    """La cuenta debe inicializarse antes de operar."""


def resolve_db_path(path: str | os.PathLike[str] | None = None) -> Path:
    """Resuelve ruta explícita, variable de entorno o ruta predeterminada."""
    selected = path if path is not None else os.environ.get(DB_PATH_ENV)
    result = Path(selected).expanduser() if selected else DEFAULT_DB_PATH
    return result.resolve()


def utc_now() -> str:
    """Timestamp ISO-8601 UTC con sufijo Z."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _timestamp(value: str | None) -> str:
    if value is None:
        return utc_now()
    if not isinstance(value, str):
        raise ValidationError("timestamp debe ser ISO-8601 con zona horaria")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("timestamp debe ser ISO-8601 con zona horaria") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError("timestamp debe incluir zona horaria")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _interval_seconds(interval: str) -> int | None:
    """Convierte solo formatos temporales explícitos usados por las velas."""
    for prefix, unit in (("Min", 60), ("Hour", 3600), ("Day", 86400)):
        if interval.startswith(prefix):
            amount = interval[len(prefix):]
            if amount.isdigit() and int(amount) > 0:
                return int(amount) * unit
    return None


def _finite_number(value: Any, name: str, *, minimum: float | None = None,
                   allow_zero: bool = True, maximum: float | None = None) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{name} debe ser numérico, no booleano")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(f"{name} debe ser numérico") from exc
    if not math.isfinite(number):
        raise ValidationError(f"{name} debe ser finito")
    if minimum is not None and (number < minimum or (not allow_zero and number == minimum)):
        op = ">=" if allow_zero else ">"
        raise ValidationError(f"{name} debe ser {op} {minimum}")
    if maximum is not None and number > maximum:
        raise ValidationError(f"{name} debe ser <= {maximum}")
    return number


def _json_object(value: dict[str, Any] | None, name: str) -> str:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValidationError(f"{name} debe ser un objeto JSON")
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} no es serializable como JSON válido") from exc


class Database:
    """API SQLite para datos de mercado y simulación de operaciones."""

    def __init__(self, path: str | os.PathLike[str] | None = None,
                 *, timeout: float = 10.0):
        self.path = resolve_db_path(path)
        self.timeout = _finite_number(timeout, "timeout", minimum=0, allow_zero=False)

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path), timeout=self.timeout, isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
        return conn

    def initialize(self) -> None:
        """Crea tablas e índices idempotentemente."""
        conn = self.connect()
        try:
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            self._migrate_account_scoping(conn)
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _migrate_account_scoping(conn: sqlite3.Connection) -> None:
        """Add account ownership without rewriting or deleting legacy ledgers."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            position_columns = {row["name"] for row in conn.execute("PRAGMA table_info(positions)")}
            if "account_id" not in position_columns:
                conn.execute("ALTER TABLE positions ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default'")
            for name, declaration in (("entry_price", "REAL"), ("stop_loss", "REAL"),
                                      ("take_profit", "REAL"), ("risk_amount", "REAL"),
                                      ("protection_json", "TEXT"), ("last_exit_reason", "TEXT")):
                if name not in position_columns:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {name} {declaration}")
            decision_columns = {row["name"] for row in conn.execute("PRAGMA table_info(risk_decisions)")}
            if "account_id" not in decision_columns:
                conn.execute("ALTER TABLE risk_decisions ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default'")
            conn.execute("DROP INDEX IF EXISTS idx_positions_one_open")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_one_open "
                         "ON positions(account_id, symbol) WHERE status='OPEN'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_risk_decisions_account "
                         "ON risk_decisions(account_id, id DESC)")
            conn.execute("CREATE TABLE IF NOT EXISTS risk_daily_accounts ("
                         "account_id TEXT NOT NULL, utc_date TEXT NOT NULL, "
                         "start_equity REAL NOT NULL CHECK(start_equity > 0), updated_at TEXT NOT NULL, "
                         "PRIMARY KEY(account_id, utc_date))")
            # Preserve the old global table and its contents; treat its prior
            # entries as belonging to the legacy default account.
            conn.execute("INSERT OR IGNORE INTO risk_daily_accounts(account_id, utc_date, start_equity, updated_at) "
                         "SELECT 'default', utc_date, start_equity, updated_at FROM risk_daily")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """Transacción explícita con rollback ante cualquier excepción."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            else:
                try:
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
        finally:
            conn.close()

    def add_price(self, symbol: str, price: float, *, source: str = "unknown",
                  timestamp: str | None = None) -> int:
        symbol = _symbol(symbol)
        price = _finite_number(price, "price", minimum=0, allow_zero=False)
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO prices(symbol, price, source, timestamp) VALUES (?, ?, ?, ?)",
                (symbol, price, str(source), _timestamp(timestamp)),
            )
            return int(cur.lastrowid)

    def record_market_update(self, symbol: str, price: float, *,
                             timestamp: str, received_at: str,
                             details: dict[str, Any],
                             persist_status: bool = True) -> bool:
        """Guarda último precio/estado; ignora eventos anteriores al último.

        Devuelve False si el timestamp del exchange llega fuera de orden. La
        comparación ocurre bajo BEGIN IMMEDIATE para evitar carreras entre
        lectores concurrentes del feed.
        """
        symbol = _symbol(symbol)
        price = _finite_number(price, "price", minimum=0, allow_zero=False)
        timestamp = _timestamp(timestamp)
        received_at = _timestamp(received_at)
        state = dict(details)
        state.update({
            "symbol": symbol,
            "status": "connected",
            "connected": True,
            "last_price": price,
            "last_update_utc": timestamp,
            "received_at_utc": received_at,
        })
        encoded = _json_object(state, "market status")
        now = received_at
        with self.transaction() as conn:
            previous = conn.execute(
                "SELECT timestamp FROM market_latest WHERE symbol=?", (symbol,)
            ).fetchone()
            incoming_dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if previous:
                previous_dt = datetime.fromisoformat(previous["timestamp"].replace("Z", "+00:00"))
                if incoming_dt <= previous_dt:
                    return False
            conn.execute(
                "INSERT INTO market_latest(symbol, price, timestamp, received_at, source) "
                "VALUES (?, ?, ?, ?, 'MEXC_SPOT_WS') "
                "ON CONFLICT(symbol) DO UPDATE SET price=excluded.price, timestamp=excluded.timestamp, "
                "received_at=excluded.received_at, source=excluded.source",
                (symbol, price, timestamp, received_at),
            )
            if persist_status:
                conn.execute(
                    "INSERT INTO system_state(key, value_json, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                    (f"market_data.symbol.{symbol}", encoded, now),
                )
            return True

    def record_market_data_event(self, event_type: str, *, symbol: str | None = None,
                                 session_id: str | None = None,
                                 details: dict[str, Any] | None = None,
                                 timestamp: str | None = None) -> int:
        """Persiste transiciones y eventos de salud, nunca cada frame de mercado."""
        event_type = _required_text(event_type, "event_type")
        normalized_symbol = _symbol(symbol) if symbol is not None else None
        session_id = _required_text(session_id, "session_id") if session_id else None
        encoded = _json_object(details, "market data event")
        occurred_at = _timestamp(timestamp)
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO market_data_events(event_type, symbol, session_id, "
                "occurred_at, details_json) VALUES (?, ?, ?, ?, ?)",
                (event_type, normalized_symbol, session_id, occurred_at, encoded),
            )
            return int(cur.lastrowid)

    def list_market_data_events(self, *, limit: int = 100,
                                symbol: str | None = None) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10_000:
            raise ValidationError("limit debe ser un entero entre 1 y 10000")
        query = "SELECT * FROM market_data_events"
        params: tuple[Any, ...] = ()
        if symbol is not None:
            query += " WHERE symbol=?"
            params = (_symbol(symbol),)
        query += " ORDER BY id DESC LIMIT ?"
        conn = self.connect()
        try:
            rows = conn.execute(query, (*params, limit)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["details"] = json.loads(item.pop("details_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def record_market_selection(self, decisions: list[dict[str, Any]], *,
                                timestamp: str | None = None) -> None:
        """Persiste la razón de aceptación/rechazo del catálogo MEXC."""
        checked_at = _timestamp(timestamp)
        normalized = []
        for decision in decisions:
            symbol = _symbol(decision.get("symbol"))
            base = _required_text(decision.get("base_asset", "UNKNOWN"), "base_asset").upper()
            quote = _required_text(decision.get("quote_asset", "UNKNOWN"), "quote_asset").upper()
            reason = _required_text(decision.get("reason"), "reason")
            volume = decision.get("quote_volume")
            volume = None if volume is None else _finite_number(volume, "quote_volume", minimum=0)
            rank = decision.get("rank")
            if rank is not None:
                rank = int(_finite_number(rank, "rank", minimum=1))
            normalized.append((
                symbol, base, quote, int(bool(decision.get("selected"))), reason,
                volume, decision.get("volume_source"), rank,
                str(decision.get("availability_status", "UNKNOWN")), checked_at,
            ))
        with self.transaction() as conn:
            conn.executemany(
                "INSERT INTO market_universe(symbol, base_asset, quote_asset, selected, reason, quote_volume, "
                "volume_source, liquidity_rank, availability_status, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET base_asset=excluded.base_asset, "
                "quote_asset=excluded.quote_asset, selected=excluded.selected, reason=excluded.reason, "
                "quote_volume=excluded.quote_volume, volume_source=excluded.volume_source, "
                "liquidity_rank=excluded.liquidity_rank, availability_status=excluded.availability_status, "
                "checked_at=excluded.checked_at",
                normalized,
            )

    def get_market_selection(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM market_universe ORDER BY selected DESC, liquidity_rank, symbol"
            ).fetchall()]
        finally:
            conn.close()

    def record_market_status(self, symbol: str, details: dict[str, Any], *,
                             timestamp: str | None = None) -> None:
        """Persiste estado por símbolo sin requerir que haya cotización nueva."""
        symbol = _symbol(symbol)
        state = dict(details)
        state["symbol"] = symbol
        encoded = _json_object(state, "market status")
        now = _timestamp(timestamp)
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO system_state(key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (f"market_data.symbol.{symbol}", encoded, now),
            )

    def get_market_statuses(self) -> dict[str, dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT key, value_json FROM system_state WHERE key LIKE 'market_data.symbol.%'"
            ).fetchall()
            result = {}
            for row in rows:
                try:
                    result[row["key"].removeprefix("market_data.symbol.")] = json.loads(row["value_json"])
                except json.JSONDecodeError:
                    continue
            return result
        finally:
            conn.close()

    def get_latest_market_prices(self, symbols: list[str] | None = None) -> dict[str, dict[str, Any]]:
        conn = self.connect()
        try:
            if symbols is None:
                rows = conn.execute("SELECT * FROM market_latest ORDER BY symbol").fetchall()
            else:
                normalized = [_symbol(symbol) for symbol in symbols]
                if not normalized:
                    return {}
                placeholders = ",".join("?" for _ in normalized)
                rows = conn.execute(
                    f"SELECT * FROM market_latest WHERE symbol IN ({placeholders})",
                    normalized,
                ).fetchall()
            return {row["symbol"]: dict(row) for row in rows}
        finally:
            conn.close()

    def add_candle(self, symbol: str, interval: str, timestamp: str,
                   open_: float, high: float, low: float, close: float,
                   volume: float, *, closed: bool = True,
                   source: str = "unknown") -> int:
        """Inserta vela. Una vela cerrada existente no puede modificarse."""
        symbol = _symbol(symbol)
        interval = _required_text(interval, "interval")
        timestamp = _timestamp(timestamp)
        open_ = _finite_number(open_, "open", minimum=0, allow_zero=False)
        high = _finite_number(high, "high", minimum=0, allow_zero=False)
        low = _finite_number(low, "low", minimum=0, allow_zero=False)
        close = _finite_number(close, "close", minimum=0, allow_zero=False)
        volume = _finite_number(volume, "volume", minimum=0)
        if not isinstance(closed, bool):
            raise ValidationError("closed debe ser booleano")
        if high < max(open_, close, low) or low > min(open_, close, high):
            raise ValidationError("incoherencia OHLC: high/low no contienen open/close")
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT closed FROM candles WHERE symbol=? AND interval=? AND timestamp=?",
                (symbol, interval, timestamp),
            ).fetchone()
            if existing:
                if existing["closed"]:
                    raise ValidationError("no se puede modificar una vela cerrada")
                conn.execute(
                    "UPDATE candles SET open=?, high=?, low=?, close=?, volume=?, closed=?, source=? "
                    "WHERE symbol=? AND interval=? AND timestamp=?",
                    (open_, high, low, close, volume, int(bool(closed)), str(source),
                     symbol, interval, timestamp),
                )
                row = conn.execute("SELECT id FROM candles WHERE symbol=? AND interval=? AND timestamp=?",
                                   (symbol, interval, timestamp)).fetchone()
                return int(row["id"])
            cur = conn.execute(
                "INSERT INTO candles(symbol, interval, timestamp, open, high, low, close, volume, closed, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (symbol, interval, timestamp, open_, high, low, close, volume,
                 int(bool(closed)), str(source)),
            )
            return int(cur.lastrowid)

    def get_candles(self, symbol: str, interval: str = "Min1", *,
                    closed_only: bool = True, limit: int = 500) -> list[dict[str, Any]]:
        """Lee velas en orden temporal; por defecto solo barras cerradas."""
        symbol = _symbol(symbol)
        interval = _required_text(interval, "interval")
        if not isinstance(closed_only, bool):
            raise ValidationError("closed_only debe ser booleano")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValidationError("limit debe ser un entero entre 1 y 5000")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM candles WHERE symbol=? AND interval=? "
                + ("AND closed=1 " if closed_only else "")
                + "ORDER BY timestamp DESC LIMIT ?) ORDER BY timestamp ASC",
                (symbol, interval, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_open_candles(self, symbols: list[str] | None = None,
                         interval: str = "Min1") -> dict[str, dict[str, Any]]:
        """Recupera velas aún abiertas para continuar su acumulación tras reinicio."""
        interval = _required_text(interval, "interval")
        normalized = [_symbol(symbol) for symbol in symbols] if symbols is not None else None
        conn = self.connect()
        try:
            query = "SELECT * FROM candles WHERE interval=? AND closed=0"
            params: tuple[Any, ...] = (interval,)
            if normalized is not None:
                if not normalized:
                    return {}
                query += f" AND symbol IN ({','.join('?' for _ in normalized)})"
                params += tuple(normalized)
            rows = conn.execute(query + " ORDER BY timestamp", params).fetchall()
            # Si quedaron varias barras abiertas por un corte abrupto, la más
            # reciente es la única que puede seguir recibiendo actualizaciones.
            result: dict[str, dict[str, Any]] = {}
            for row in rows:
                result[row["symbol"]] = dict(row)
            return result
        finally:
            conn.close()

    def add_historical_candles(self, symbol: str, candles: list[dict[str, Any]], *,
                              interval: str = "Min1") -> tuple[int, int]:
        """Inserta velas históricas cerradas sin sobrescribir ningún dato existente.

        Devuelve (insertadas, conflictos). Las filas abiertas también se
        preservan: solo MarketDataEngine puede actualizarlas o cerrarlas.
        """
        symbol = _symbol(symbol)
        interval = _required_text(interval, "interval")
        if not isinstance(candles, list):
            raise ValidationError("candles debe ser una lista")
        normalized: list[tuple[Any, ...]] = []
        seen: set[str] = set()
        for candle in candles:
            if not isinstance(candle, dict):
                raise ValidationError("cada vela histórica debe ser un objeto")
            timestamp = _timestamp(candle.get("timestamp"))
            open_ = _finite_number(candle.get("open"), "open", minimum=0, allow_zero=False)
            high = _finite_number(candle.get("high"), "high", minimum=0, allow_zero=False)
            low = _finite_number(candle.get("low"), "low", minimum=0, allow_zero=False)
            close = _finite_number(candle.get("close"), "close", minimum=0, allow_zero=False)
            volume = _finite_number(candle.get("volume"), "volume", minimum=0)
            if high < max(open_, close, low) or low > min(open_, close, high):
                raise ValidationError("incoherencia OHLC en vela histórica")
            if timestamp in seen:
                raise ValidationError("timestamps duplicados en lote histórico")
            seen.add(timestamp)
            normalized.append((symbol, interval, timestamp, open_, high, low, close,
                               volume, 1, "MEXC_SPOT_REST"))

        inserted = conflicts = 0
        with self.transaction() as conn:
            for row in normalized:
                cur = conn.execute(
                    "INSERT INTO candles(symbol, interval, timestamp, open, high, low, close, "
                    "volume, closed, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(symbol, interval, timestamp) DO NOTHING",
                    row,
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    conflicts += 1
        return inserted, conflicts

    def record_historical_backfill_result(self, result: dict[str, Any]) -> int:
        """Persiste el resultado de una ejecución histórica para un activo."""
        if not isinstance(result, dict):
            raise ValidationError("result debe ser un objeto")
        run_id = _required_text(result.get("run_id"), "run_id")
        symbol = _symbol(result.get("symbol"))
        interval = _required_text(result.get("interval", "Min1"), "interval")
        started_at = _timestamp(result.get("started_at"))
        finished_at = _timestamp(result.get("finished_at"))
        gaps_json = _json_object({"periods": result.get("gaps", [])}, "gaps")
        counts = {}
        for name in ("requested", "fetched", "inserted", "duplicates", "incomplete",
                     "invalid", "protected_open", "gap_count"):
            value = result.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValidationError(f"{name} debe ser un entero no negativo")
            counts[name] = value
        error = result.get("error")
        if error is not None and not isinstance(error, str):
            raise ValidationError("error debe ser texto o null")
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO historical_backfill_runs(run_id, symbol, interval, started_at, "
                "finished_at, requested, fetched, inserted, duplicates, incomplete, invalid, "
                "protected_open, gap_count, gaps_json, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, symbol, interval, started_at, finished_at, counts["requested"],
                 counts["fetched"], counts["inserted"], counts["duplicates"],
                 counts["incomplete"], counts["invalid"], counts["protected_open"],
                 counts["gap_count"], gaps_json, error),
            )
            return int(cur.lastrowid)

    def list_historical_backfill_runs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValidationError("limit debe estar entre 1 y 1000")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM historical_backfill_runs ORDER BY id DESC LIMIT ?", (limit,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["gaps"] = json.loads(item.pop("gaps_json"))
                except (KeyError, json.JSONDecodeError):
                    item["gaps"] = {"periods": []}
                result.append(item)
            return result
        finally:
            conn.close()

    def add_signal(self, symbol: str, signal: str, *, prediction: float | None = None,
                   model: str | None = None, details: dict[str, Any] | None = None,
                   timestamp: str | None = None) -> int:
        symbol = _symbol(symbol)
        signal = _required_text(signal, "signal").upper()
        if signal not in {"BUY", "SELL", "HOLD"}:
            raise ValidationError("signal debe ser BUY, SELL o HOLD")
        prediction = None if prediction is None else _finite_number(prediction, "prediction")
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO signals(symbol, signal, prediction, model, details_json, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (symbol, signal, prediction, model, _json_object(details, "details"), _timestamp(timestamp)),
            )
            return int(cur.lastrowid)

    def add_signal_once(self, symbol: str, signal: str, *, model: str,
                        candle_timestamp: str, details: dict[str, Any]) -> int | None:
        """Inserta una señal una vez por símbolo, estrategia y vela cerrada.

        `signals.timestamp` representa el cierre de la vela evaluada. El lock
        BEGIN IMMEDIATE serializa incluso dos procesos que analicen la misma barra.
        """
        symbol = _symbol(symbol)
        signal = _required_text(signal, "signal").upper()
        if signal not in {"BUY", "SELL", "HOLD"}:
            raise ValidationError("signal debe ser BUY, SELL o HOLD")
        model = _required_text(model, "model")
        candle_timestamp = _timestamp(candle_timestamp)
        encoded = _json_object(details, "details")
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM signals WHERE symbol=? AND model=? AND timestamp=? LIMIT 1",
                (symbol, model, candle_timestamp),
            ).fetchone()
            if existing:
                return None
            cur = conn.execute(
                "INSERT INTO signals(symbol, signal, prediction, model, details_json, timestamp) "
                "VALUES (?, ?, NULL, ?, ?, ?)",
                (symbol, signal, model, encoded, candle_timestamp),
            )
            return int(cur.lastrowid)

    def set_system_state(self, key: str, value: Any, *, timestamp: str | None = None) -> None:
        key = _required_text(key, "key")
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValidationError("value no es serializable como JSON válido") from exc
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO system_state(key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, encoded, _timestamp(timestamp)),
            )

    def initialize_account(self, initial_capital: float, *, account_id: str = "default",
                           timestamp: str | None = None) -> None:
        """Crea una cuenta una sola vez; no sobrescribe un saldo existente."""
        capital = _finite_number(initial_capital, "initial_capital", minimum=0,
                                 allow_zero=False)
        account_id = _required_text(account_id, "account_id")
        now = _timestamp(timestamp)
        with self.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO accounts(account_id, initial_capital, cash, realized_pnl, created_at, updated_at) "
                    "VALUES (?, ?, ?, 0, ?, ?)",
                    (account_id, capital, capital, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValidationError("la cuenta persistente ya existe") from exc

    def ensure_account(self, initial_capital: float, *, account_id: str,
                       timestamp: str | None = None) -> dict[str, Any]:
        """Create a named account once, and fail closed if its basis differs."""
        capital = _finite_number(initial_capital, "initial_capital", minimum=0, allow_zero=False)
        account_id = _required_text(account_id, "account_id")
        now = _timestamp(timestamp)
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO accounts(account_id, initial_capital, cash, realized_pnl, created_at, updated_at) "
                "VALUES (?, ?, ?, 0, ?, ?)", (account_id, capital, capital, now, now),
            )
            row = conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
            if row is None or float(row["initial_capital"]) != capital:
                raise ValidationError("la cuenta seleccionada ya existe con otro capital inicial; no se modificó")
            return dict(row)

    def get_account_summary(self, *, prices: dict[str, float] | None = None,
                            account_id: str = "default") -> dict[str, float]:
        """Resume cuenta y posiciones; precios faltantes valoran al costo base."""
        normalized_prices = {
            _symbol(symbol): _finite_number(price, f"prices[{symbol}]", minimum=0,
                                             allow_zero=False)
            for symbol, price in (prices or {}).items()
        }
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            account = conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
            if account is None:
                raise AccountNotInitializedError("la cuenta persistente no está inicializada")
            positions = conn.execute(
                "SELECT symbol, quantity, cost_basis FROM positions WHERE status='OPEN' AND account_id=?",
                (account_id,),
            ).fetchall()
            invested = sum(float(p["cost_basis"]) for p in positions)
            market_value = sum(
                float(p["quantity"]) * normalized_prices.get(p["symbol"],
                                                               float(p["cost_basis"]) / float(p["quantity"]))
                for p in positions
            )
            cash = float(account["cash"])
            unrealized = market_value - invested
            summary = {
                "initial_capital": float(account["initial_capital"]),
                "cash": cash,
                "invested": invested,
                "market_value": market_value,
                "total_value": cash + market_value,
                "realized_pnl": float(account["realized_pnl"]),
                "unrealized_pnl": unrealized,
            }
            for name, value in summary.items():
                _finite_number(value, name)
            return summary
        finally:
            conn.close()

    def get_position(self, symbol: str, *, account_id: str = "default") -> dict[str, Any] | None:
        symbol = _symbol(symbol)
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM positions WHERE symbol=? AND status='OPEN' AND account_id=? ORDER BY id DESC LIMIT 1",
                (symbol, account_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_operations(self, symbol: str | None = None, *,
                        limit: int | None = None, account_id: str = "default") -> list[dict[str, Any]]:
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)
                                  or not 1 <= limit <= 5000):
            raise ValidationError("limit debe ser un entero entre 1 y 5000")
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            if limit is not None and symbol is None:
                rows = conn.execute("SELECT op.* FROM operations op JOIN positions p ON p.id=op.position_id "
                                    "WHERE p.account_id=? ORDER BY op.id DESC LIMIT ?",
                                    (account_id, limit)).fetchall()
            elif limit is not None:
                rows = conn.execute(
                    "SELECT op.* FROM operations op JOIN positions p ON p.id=op.position_id "
                    "WHERE op.symbol=? AND p.account_id=? ORDER BY op.id DESC LIMIT ?",
                    (_symbol(symbol), account_id, limit),
                ).fetchall()
            elif symbol is None:
                rows = conn.execute("SELECT op.* FROM operations op JOIN positions p ON p.id=op.position_id "
                                    "WHERE p.account_id=? ORDER BY op.id", (account_id,)).fetchall()
            else:
                rows = conn.execute("SELECT op.* FROM operations op JOIN positions p ON p.id=op.position_id "
                                    "WHERE op.symbol=? AND p.account_id=? ORDER BY op.id",
                                    (_symbol(symbol), account_id)).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list_open_positions(self, *, account_id: str = "default") -> list[dict[str, Any]]:
        """Devuelve las posiciones abiertas en orden de símbolo."""
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status='OPEN' AND quantity > 0 AND account_id=? ORDER BY symbol",
                (account_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list_signals_page(self, *, limit: int = 25, offset: int = 0,
                          symbol: str | None = None, signal: str | None = None,
                          date_from: str | None = None, date_to: str | None = None,
                          strategy: str | None = None, price: str | None = None,
                          status: str | None = None,
                          reason: str | None = None, search: str | None = None,
                          sort_by: str = "timestamp", sort_dir: str = "desc",
                          account_id: str = "default") -> tuple[list[dict[str, Any]], int]:
        """Devuelve una página acotada de señales con filtros aplicados en SQLite."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit not in {10, 25, 50, 100}:
            raise ValidationError("limit debe ser 10, 25, 50 o 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValidationError("offset debe ser un entero no negativo")
        if sort_by not in {"id", "symbol", "signal", "strategy", "price", "reason", "status", "timestamp"}:
            raise ValidationError("sort_by no es válido")
        if sort_dir.lower() not in {"asc", "desc"}:
            raise ValidationError("sort_dir debe ser asc o desc")
        if status and status.upper() not in {"AUTHORIZED", "REJECTED", "PENDING"}:
            raise ValidationError("status debe ser AUTHORIZED, REJECTED o PENDING")

        clauses: list[str] = []
        params: list[Any] = [account_id]

        def add_like(expression: str, value: str | None) -> None:
            if value and value.strip():
                clauses.append(f"{expression} LIKE ? COLLATE NOCASE")
                params.append(f"%{value.strip()[:100]}%")

        add_like("s.symbol", symbol)
        if signal and signal.upper() in {"BUY", "SELL", "HOLD"}:
            clauses.append("s.signal=?")
            params.append(signal.upper())
        if signal and signal.upper() not in {"BUY", "SELL", "HOLD"}:
            raise ValidationError("signal debe ser BUY, SELL o HOLD")
        for value, operator in ((date_from, ">="), (date_to, "<=")):
            if value:
                try:
                    datetime.strptime(value, "%Y-%m-%d")
                except ValueError as exc:
                    raise ValidationError("fecha debe usar formato YYYY-MM-DD") from exc
                clauses.append(f"substr(s.timestamp,1,10) {operator} ?")
                params.append(value)
        add_like("s.model", strategy)
        add_like("CAST(json_extract(s.details_json, '$.price') AS TEXT)", price)
        add_like("json_extract(s.details_json, '$.reason')", reason)
        add_like("s.symbol || ' ' || s.signal || ' ' || COALESCE(s.model,'') || ' ' || s.details_json", search)
        if status:
            normalized_status = status.upper()
            if normalized_status == "PENDING":
                clauses.append("rd.decision IS NULL")
            else:
                clauses.append("rd.decision=?")
                params.append(normalized_status)

        where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
        order_columns = {
            "id": "s.id", "symbol": "s.symbol", "signal": "s.signal",
            "strategy": "s.model", "price": "json_extract(s.details_json, '$.price')",
            "reason": "json_extract(s.details_json, '$.reason')",
            "status": "rd.decision", "timestamp": "s.timestamp",
        }
        conn = self.connect()
        try:
            join_sql = " LEFT JOIN risk_decisions rd ON rd.signal_id=s.id AND rd.account_id=?"
            total = int(conn.execute(
                "SELECT COUNT(*) FROM signals s" + join_sql + where_sql, params
            ).fetchone()[0])
            rows = conn.execute(
                "SELECT s.*, rd.decision AS risk_decision, rd.reason AS risk_reason "
                "FROM signals s" + join_sql + where_sql
                + f" ORDER BY {order_columns[sort_by]} {sort_dir.upper()}, s.id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["details"] = json.loads(item.pop("details_json"))
                except (json.JSONDecodeError, TypeError):
                    item["details"] = {}
                item["risk_decision"] = ({"decision": item["risk_decision"],
                                          "reason": item["risk_reason"]}
                                         if item["risk_decision"] else None)
                item.pop("risk_reason", None)
                result.append(item)
            return result, total
        finally:
            conn.close()

    def list_latest_signal_indicators(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        """Lee los indicadores ya persistidos en la última señal por símbolo."""
        conn = self.connect()
        try:
            params: tuple[Any, ...] = ()
            symbol_clause = ""
            if symbol:
                symbol_clause = " AND s.symbol=?"
                params = (_symbol(symbol),)
            rows = conn.execute(
                "SELECT s.* FROM signals s JOIN "
                "(SELECT symbol, MAX(id) AS latest_id FROM signals GROUP BY symbol) latest "
                "ON latest.latest_id=s.id WHERE 1=1" + symbol_clause + " ORDER BY s.symbol",
                params,
            ).fetchall()
            result = []
            for row in rows:
                try:
                    details = json.loads(row["details_json"])
                except (json.JSONDecodeError, TypeError):
                    details = {}
                indicators = details.get("indicators") if isinstance(details, dict) else None
                result.append({
                    "signal_id": int(row["id"]), "symbol": row["symbol"],
                    "interval": details.get("interval", "Min1"),
                    "price": details.get("price"), "indicators": indicators if isinstance(indicators, dict) else {},
                    "candle_timestamp": details.get("candle_timestamp"),
                    "signal_timestamp": row["timestamp"], "strategy": row["model"],
                    "signal": row["signal"], "reason": details.get("reason"),
                })
            return result
        finally:
            conn.close()

    def get_indicator_history(self, symbol: str, *, interval: str | None = None,
                              limit: int = 500) -> dict[str, Any]:
        """Devuelve cierres guardados y los indicadores que Signal Engine persistió por vela.

        No calcula ni reconstruye indicadores. Las líneas se unen por el instante de
        cierre de la vela; si no existe una señal persistida para una vela, los
        valores de indicador quedan nulos.
        """
        symbol = _symbol(symbol)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValidationError("limit debe ser un entero entre 1 y 1000")
        conn = self.connect()
        try:
            interval_rows = conn.execute(
                "SELECT interval, MAX(timestamp) AS latest FROM candles "
                "WHERE symbol=? AND closed=1 GROUP BY interval ORDER BY latest DESC",
                (symbol,),
            ).fetchall()
            intervals = [str(row["interval"]) for row in interval_rows]
            selected_interval = interval or (intervals[0] if intervals else None)
            if selected_interval is None:
                return {"symbol": symbol, "interval": None, "available_intervals": [], "candles": []}
            selected_interval = _required_text(selected_interval, "interval")
            if selected_interval not in intervals:
                raise ValidationError("interval no disponible para el símbolo")

            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM candles WHERE symbol=? AND interval=? AND closed=1 "
                "ORDER BY timestamp DESC LIMIT ?) ORDER BY timestamp ASC",
                (symbol, selected_interval, limit),
            ).fetchall()
            candle_rows = [dict(row) for row in rows]
            if not candle_rows:
                return {"symbol": symbol, "interval": selected_interval,
                        "available_intervals": intervals, "candles": []}

            seconds = _interval_seconds(selected_interval)
            persisted_indicators: dict[str, dict[str, Any]] = {}
            if seconds is not None:
                first = _parse_timestamp(candle_rows[0]["timestamp"])
                last = _parse_timestamp(candle_rows[-1]["timestamp"])
                first_close = (first.timestamp() + seconds) if first else 0
                last_close = (last.timestamp() + seconds) if last else float("inf")
                signal_rows = conn.execute(
                    "SELECT timestamp, details_json FROM signals WHERE symbol=? AND model='technical_v1' "
                    "ORDER BY id DESC LIMIT ?", (symbol, limit + 100),
                ).fetchall()
                for signal_row in signal_rows:
                    try:
                        details = json.loads(signal_row["details_json"])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(details, dict) or details.get("interval") != selected_interval:
                        continue
                    stamp = _parse_timestamp(details.get("candle_timestamp") or signal_row["timestamp"])
                    values = details.get("indicators")
                    if stamp and first_close <= stamp.timestamp() <= last_close and isinstance(values, dict):
                        persisted_indicators[stamp.isoformat().replace("+00:00", "Z")] = values

            result = []
            for row in candle_rows:
                started = _parse_timestamp(row["timestamp"])
                close_timestamp = ((started.timestamp() + seconds) if started and seconds else None)
                close_key = (datetime.fromtimestamp(close_timestamp, timezone.utc)
                             .isoformat().replace("+00:00", "Z")) if close_timestamp is not None else None
                result.append({
                    "timestamp": row["timestamp"], "open": row["open"], "high": row["high"],
                    "low": row["low"], "close": row["close"], "volume": row["volume"],
                    "source": row["source"], "closed": bool(row["closed"]),
                    "candle_close_timestamp": close_key,
                    "indicators": persisted_indicators.get(close_key, {}) if close_key else {},
                })
            return {"symbol": symbol, "interval": selected_interval,
                    "available_intervals": intervals, "candles": result,
                    "source": "persisted_closed_candles_and_signal_engine_output"}
        finally:
            conn.close()

    def list_signals(self, *, limit: int = 500) -> list[dict[str, Any]]:
        """Devuelve señales recientes; decodifica details_json para la API."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValidationError("limit debe ser un entero entre 1 y 5000")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["details"] = json.loads(item.pop("details_json"))
                except (json.JSONDecodeError, TypeError):
                    item["details"] = {}
                result.append(item)
            return result
        finally:
            conn.close()

    def get_signal_for_candle(self, symbol: str, model: str,
                              timestamp: str) -> dict[str, Any] | None:
        symbol = _symbol(symbol)
        model = _required_text(model, "model")
        timestamp = _timestamp(timestamp)
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM signals WHERE symbol=? AND model=? AND timestamp=? LIMIT 1",
                (symbol, model, timestamp),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json"))
            except (json.JSONDecodeError, TypeError):
                item["details"] = {}
            return item
        finally:
            conn.close()

    def list_pending_risk_authorizations(self, *, limit: int = 100,
                                         account_id: str = "default") -> list[dict[str, Any]]:
        """Autorizaciones vigentes que aún no consumió el Paper Engine."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValidationError("limit debe ser un entero entre 1 y 5000")
        now = utc_now()
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT rd.* FROM risk_decisions rd LEFT JOIN paper_executions pe "
                "ON pe.risk_decision_id=rd.id WHERE rd.decision='AUTHORIZED' "
                "AND rd.expires_at>? AND pe.id IS NULL AND rd.account_id=? ORDER BY rd.id LIMIT ?",
                (now, account_id, limit),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["values"] = json.loads(item.pop("values_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def get_paper_execution(self, risk_decision_id: int) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM paper_executions WHERE risk_decision_id=?",
                (risk_decision_id,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["values"] = json.loads(item.pop("values_json"))
            return item
        finally:
            conn.close()

    def list_paper_executions(self, *, symbol: str | None = None,
                              limit: int = 100, account_id: str = "default") -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValidationError("limit debe ser un entero entre 1 y 5000")
        account_id = _required_text(account_id, "account_id")
        conn = self.connect()
        try:
            if symbol is None:
                rows = conn.execute(
                    "SELECT pe.* FROM paper_executions pe JOIN risk_decisions rd ON rd.id=pe.risk_decision_id "
                    "WHERE rd.account_id=? ORDER BY pe.id DESC LIMIT ?", (account_id, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT pe.* FROM paper_executions pe JOIN risk_decisions rd ON rd.id=pe.risk_decision_id "
                    "WHERE pe.symbol=? AND rd.account_id=? ORDER BY pe.id DESC LIMIT ?",
                    (_symbol(symbol), account_id, limit),
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["values"] = json.loads(item.pop("values_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def record_ai_analysis(self, *, task: str, status: str, model: str,
                           input_data: dict[str, Any], result: dict[str, Any],
                           error: str | None = None, created_at: str | None = None) -> int:
        """Auditoría estructurada de consultas consultivas de IA."""
        task = _required_text(task, "task")
        status = _required_text(status, "status")
        model = _required_text(model, "model")
        input_json = _json_object(input_data, "input_data")
        result_json = _json_object(result, "result")
        with self.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO ai_analyses(task,status,model,input_json,result_json,error,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (task, status, model, input_json, result_json, error, _timestamp(created_at)),
            )
            return int(cursor.lastrowid)

    def list_ai_analyses(self, *, limit: int = 100, task: str | None = None) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValidationError("limit debe ser entero entre 1 y 5000")
        conn = self.connect()
        try:
            if task is None:
                rows = conn.execute("SELECT * FROM ai_analyses ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ai_analyses WHERE task=? ORDER BY id DESC LIMIT ?",
                                    (_required_text(task, "task"), limit)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["input"] = json.loads(item.pop("input_json"))
                item["result"] = json.loads(item.pop("result_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    def buy(self, symbol: str, quantity: float, price: float,
            commission_rate: float = 0.0, *, slippage_rate: float = 0.0,
            timestamp: str | None = None,
            metadata: dict[str, Any] | None = None,
            account_id: str = "default") -> int:
        """Primitiva de persistencia interna; no es una ruta de ejecución.

        La aplicación debe ejecutar BUY pasando por RiskManager y
        PaperTradingEngine. No llamar este método desde UI, API o motores de
        señales; los call sites de producción se cubren con una prueba estática.
        """
        with self.transaction() as conn:
            return self.buy_in_transaction(
                conn, symbol, quantity, price, commission_rate,
                slippage_rate=slippage_rate, timestamp=timestamp, metadata=metadata,
                account_id=account_id,
            )

    def buy_in_transaction(self, conn: sqlite3.Connection, symbol: str,
                           quantity: float, price: float,
                           commission_rate: float = 0.0, *,
                           slippage_rate: float = 0.0,
                           timestamp: str | None = None,
                           metadata: dict[str, Any] | None = None,
                           account_id: str = "default") -> int:
        """Persiste una compra dentro de la transacción autorizada del Paper Engine."""
        symbol = _symbol(symbol)
        quantity = _finite_number(quantity, "quantity", minimum=0, allow_zero=False)
        price = _finite_number(price, "price", minimum=0, allow_zero=False)
        commission_rate = _rate(commission_rate, "commission_rate")
        slippage_rate = _rate(slippage_rate, "slippage_rate")
        account_id = _required_text(account_id, "account_id")
        executed_price = price * (1 + slippage_rate)
        gross = quantity * executed_price
        commission = gross * commission_rate
        total_cost = gross + commission
        _finite_number(total_cost, "total_cost", minimum=0, allow_zero=False)
        now = _timestamp(timestamp)
        account = conn.execute("SELECT cash FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        if account is None:
            raise AccountNotInitializedError("la cuenta persistente no está inicializada")
        cash = float(account["cash"])
        tolerance = _relative_tolerance(cash, total_cost)
        if total_cost > cash + tolerance:
            raise InsufficientCashError(
                f"compra requiere {total_cost}, efectivo disponible {cash}"
            )
        if total_cost > cash:
            executed_price = (cash / quantity) / (1 + commission_rate)
            gross = quantity * executed_price
            commission = gross * commission_rate
            total_cost = gross + commission
        row = conn.execute(
            "SELECT * FROM positions WHERE symbol=? AND status='OPEN' AND account_id=? ORDER BY id DESC LIMIT 1",
            (symbol, account_id),
        ).fetchone()
        protection = {}
        if metadata and isinstance(metadata.get("protection"), dict):
            protection = metadata["protection"]
        entry_price = executed_price
        stop_loss = protection.get("stop_loss")
        take_profit = protection.get("take_profit")
        risk_amount = protection.get("risk_amount_usd")
        protection_json = _json_object(protection, "protection") if protection else None
        if protection:
            entry_price = _finite_number(entry_price, "entry_price", minimum=0, allow_zero=False)
            stop_loss = _finite_number(stop_loss, "stop_loss", minimum=0, allow_zero=False)
            take_profit = _finite_number(take_profit, "take_profit", minimum=0, allow_zero=False)
            risk_amount = _finite_number(risk_amount, "risk_amount_usd", minimum=0, allow_zero=False)
            if not stop_loss < entry_price < take_profit:
                raise ValidationError("protección de posición inválida para el precio ejecutado")
        if row:
            # The risk layer currently authorizes one protected entry per symbol;
            # never merge a new risk plan into an existing position silently.
            if protection:
                raise ValidationError("no se puede fusionar un nuevo plan SL/TP con una posición existente")
        old_qty = float(row["quantity"]) if row else 0.0
        old_cost = float(row["cost_basis"]) if row else 0.0
        new_qty = old_qty + quantity
        new_cost = old_cost + total_cost
        _finite_number(new_qty, "position quantity", minimum=0, allow_zero=False)
        _finite_number(new_cost, "position cost basis", minimum=0, allow_zero=False)
        if row:
            conn.execute("UPDATE positions SET quantity=?, cost_basis=?, updated_at=? WHERE id=? AND account_id=?",
                         (new_qty, new_cost, now, int(row["id"]), account_id))
            position_id = int(row["id"])
        else:
            cur = conn.execute(
                "INSERT INTO positions(symbol, quantity, cost_basis, status, opened_at, updated_at, account_id, entry_price, stop_loss, take_profit, risk_amount, protection_json) "
                "VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?)",
                (symbol, new_qty, new_cost, now, now, account_id,
                 entry_price if protection else None, stop_loss, take_profit, risk_amount, protection_json),
            )
            position_id = int(cur.lastrowid)
        conn.execute("UPDATE accounts SET cash=?, updated_at=? WHERE account_id=?",
                     (max(0.0, cash - total_cost), now, account_id))
        cur = conn.execute(
            "INSERT INTO operations(position_id, symbol, side, quantity, price, executed_price, commission_rate, "
            "slippage_rate, commission, gross_value, cost_basis_closed, pnl, timestamp, metadata_json) "
            "VALUES (?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)",
            (position_id, symbol, quantity, price, executed_price, commission_rate,
             slippage_rate, commission, gross, now, _json_object(metadata, "metadata")),
        )
        return int(cur.lastrowid)

    def sell(self, symbol: str, quantity: float, price: float,
             commission_rate: float = 0.0, *, slippage_rate: float = 0.0,
             timestamp: str | None = None,
             metadata: dict[str, Any] | None = None,
             account_id: str = "default") -> int:
        """Primitiva de persistencia interna; no es una ruta de ejecución.

        La aplicación debe ejecutar SELL pasando por RiskManager y
        PaperTradingEngine. No llamar este método desde UI, API o motores de
        señales; los call sites de producción se cubren con una prueba estática.
        """
        with self.transaction() as conn:
            return self.sell_in_transaction(
                conn, symbol, quantity, price, commission_rate,
                slippage_rate=slippage_rate, timestamp=timestamp, metadata=metadata,
                account_id=account_id,
            )

    def sell_in_transaction(self, conn: sqlite3.Connection, symbol: str,
                            quantity: float, price: float,
                            commission_rate: float = 0.0, *,
                            slippage_rate: float = 0.0,
                            timestamp: str | None = None,
                            metadata: dict[str, Any] | None = None,
                            account_id: str = "default") -> int:
        """Persiste una venta dentro de la transacción autorizada del Paper Engine."""
        symbol = _symbol(symbol)
        quantity = _finite_number(quantity, "quantity", minimum=0, allow_zero=False)
        price = _finite_number(price, "price", minimum=0, allow_zero=False)
        commission_rate = _rate(commission_rate, "commission_rate")
        slippage_rate = _rate(slippage_rate, "slippage_rate")
        account_id = _required_text(account_id, "account_id")
        executed_price = price * (1 - slippage_rate)
        _finite_number(executed_price, "executed_price", minimum=0, allow_zero=False)
        now = _timestamp(timestamp)
        account = conn.execute("SELECT cash, realized_pnl FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        if account is None:
            raise AccountNotInitializedError("la cuenta persistente no está inicializada")
        row = conn.execute(
            "SELECT * FROM positions WHERE symbol=? AND status='OPEN' AND account_id=? ORDER BY id DESC LIMIT 1",
            (symbol, account_id),
        ).fetchone()
        if row is None:
            raise InsufficientPositionError(
                f"venta de {quantity} excede posición disponible 0 para {symbol}"
            )
        old_qty = float(row["quantity"])
        old_cost = float(row["cost_basis"])
        tolerance = _relative_tolerance(quantity, old_qty)
        if quantity > old_qty + tolerance:
            raise InsufficientPositionError(
                f"venta de {quantity} excede posición disponible {old_qty} para {symbol}"
            )
        is_close = abs(quantity - old_qty) <= tolerance
        actual_qty = old_qty if is_close else quantity
        gross = actual_qty * executed_price
        commission = gross * commission_rate
        proceeds = gross - commission
        _finite_number(gross, "gross", minimum=0, allow_zero=False)
        _finite_number(commission, "commission", minimum=0)
        _finite_number(proceeds, "proceeds", minimum=0, allow_zero=False)
        cost_closed = old_cost if is_close else old_cost * (actual_qty / old_qty)
        pnl = proceeds - cost_closed
        _finite_number(pnl, "pnl")
        remaining_qty = 0.0 if is_close else old_qty - actual_qty
        remaining_cost = 0.0 if is_close else old_cost - cost_closed
        position_id = int(row["id"])
        if is_close:
            conn.execute("UPDATE positions SET quantity=0, cost_basis=0, status='CLOSED', last_exit_reason=?, updated_at=? WHERE id=?",
                         ((metadata or {}).get("exit_reason") if isinstance(metadata, dict) else None,
                          now, position_id))
        else:
            conn.execute("UPDATE positions SET quantity=?, cost_basis=?, risk_amount=CASE WHEN risk_amount IS NULL THEN NULL ELSE risk_amount * ? END, last_exit_reason=?, updated_at=? WHERE id=?",
                         (remaining_qty, remaining_cost, remaining_qty / old_qty,
                          (metadata or {}).get("exit_reason") if isinstance(metadata, dict) else None,
                          now, position_id))
        new_cash = float(account["cash"]) + proceeds
        new_realized = float(account["realized_pnl"]) + pnl
        _finite_number(new_cash, "cash", minimum=0)
        _finite_number(new_realized, "realized_pnl")
        conn.execute("UPDATE accounts SET cash=?, realized_pnl=?, updated_at=? WHERE account_id=?",
                     (new_cash, new_realized, now, account_id))
        cur = conn.execute(
            "INSERT INTO operations(position_id, symbol, side, quantity, price, executed_price, commission_rate, "
            "slippage_rate, commission, gross_value, cost_basis_closed, pnl, timestamp, metadata_json) "
            "VALUES (?, ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (position_id, symbol, actual_qty, price, executed_price, commission_rate,
             slippage_rate, commission, gross, cost_closed, pnl, now,
             _json_object(metadata, "metadata")),
        )
        return int(cur.lastrowid)


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} debe ser texto no vacío")
    return value.strip()


def _symbol(value: Any) -> str:
    return _required_text(value, "symbol").upper()


def _rate(value: Any, name: str) -> float:
    rate = _finite_number(value, name, minimum=0)
    if rate >= 1:
        raise ValidationError(f"{name} debe ser < 1")
    return rate


def _relative_tolerance(left: float, right: float) -> float:
    """Margen pequeño basado en epsilon IEEE-754 y la escala comparada."""
    return 8 * sys.float_info.epsilon * max(abs(left), abs(right))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, price REAL NOT NULL CHECK(price > 0),
    source TEXT NOT NULL, timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prices_symbol_time ON prices(symbol, timestamp);
CREATE TABLE IF NOT EXISTS candles (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, interval TEXT NOT NULL, timestamp TEXT NOT NULL,
    open REAL NOT NULL CHECK(open > 0), high REAL NOT NULL CHECK(high > 0),
    low REAL NOT NULL CHECK(low > 0), close REAL NOT NULL CHECK(close > 0),
    volume REAL NOT NULL CHECK(volume >= 0), closed INTEGER NOT NULL CHECK(closed IN (0,1)),
    source TEXT NOT NULL, UNIQUE(symbol, interval, timestamp)
);
CREATE TABLE IF NOT EXISTS historical_backfill_runs (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, symbol TEXT NOT NULL,
    interval TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
    requested INTEGER NOT NULL CHECK(requested >= 0),
    fetched INTEGER NOT NULL CHECK(fetched >= 0),
    inserted INTEGER NOT NULL CHECK(inserted >= 0),
    duplicates INTEGER NOT NULL CHECK(duplicates >= 0),
    incomplete INTEGER NOT NULL CHECK(incomplete >= 0),
    invalid INTEGER NOT NULL CHECK(invalid >= 0),
    protected_open INTEGER NOT NULL CHECK(protected_open >= 0),
    gap_count INTEGER NOT NULL CHECK(gap_count >= 0),
    gaps_json TEXT NOT NULL CHECK(json_valid(gaps_json)), error TEXT
);
CREATE INDEX IF NOT EXISTS idx_historical_backfill_runs_symbol_id
    ON historical_backfill_runs(symbol, id DESC);
CREATE TRIGGER IF NOT EXISTS trg_closed_candle_update
BEFORE UPDATE ON candles WHEN OLD.closed = 1
BEGIN SELECT RAISE(ABORT, 'closed candle is immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_closed_candle_delete
BEFORE DELETE ON candles WHEN OLD.closed = 1
BEGIN SELECT RAISE(ABORT, 'closed candle is immutable'); END;
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, signal TEXT NOT NULL CHECK(signal IN ('BUY','SELL','HOLD')),
    prediction REAL, model TEXT, details_json TEXT NOT NULL CHECK(json_valid(details_json)), timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_symbol_time ON signals(symbol, timestamp);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
    quantity REAL NOT NULL CHECK(quantity >= 0), cost_basis REAL NOT NULL CHECK(cost_basis >= 0),
    status TEXT NOT NULL CHECK(status IN ('OPEN','CLOSED')),
    opened_at TEXT NOT NULL, updated_at TEXT NOT NULL, account_id TEXT NOT NULL DEFAULT 'default',
    entry_price REAL, stop_loss REAL, take_profit REAL, risk_amount REAL,
    protection_json TEXT, last_exit_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_one_open ON positions(symbol) WHERE status='OPEN';
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY, position_id INTEGER NOT NULL REFERENCES positions(id), symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')), quantity REAL NOT NULL CHECK(quantity > 0),
    price REAL NOT NULL CHECK(price > 0), executed_price REAL NOT NULL CHECK(executed_price > 0),
    commission_rate REAL NOT NULL CHECK(commission_rate BETWEEN 0 AND 1),
    slippage_rate REAL NOT NULL CHECK(slippage_rate BETWEEN 0 AND 1),
    commission REAL NOT NULL CHECK(commission >= 0), gross_value REAL NOT NULL CHECK(gross_value > 0),
    cost_basis_closed REAL NOT NULL CHECK(cost_basis_closed >= 0), pnl REAL,
    timestamp TEXT NOT NULL, metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json))
);
CREATE INDEX IF NOT EXISTS idx_operations_symbol_time ON operations(symbol, timestamp);
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY, value_json TEXT NOT NULL CHECK(json_valid(value_json)), updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS market_data_events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    symbol TEXT,
    session_id TEXT,
    occurred_at TEXT NOT NULL,
    details_json TEXT NOT NULL CHECK(json_valid(details_json))
);
CREATE INDEX IF NOT EXISTS idx_market_data_events_time
    ON market_data_events(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_market_data_events_symbol_time
    ON market_data_events(symbol, occurred_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS market_latest (
    symbol TEXT PRIMARY KEY, price REAL NOT NULL CHECK(price > 0),
    timestamp TEXT NOT NULL, received_at TEXT NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS market_universe (
    symbol TEXT PRIMARY KEY, base_asset TEXT NOT NULL, quote_asset TEXT NOT NULL,
    selected INTEGER NOT NULL CHECK(selected IN (0,1)), reason TEXT NOT NULL,
    quote_volume REAL, volume_source TEXT, liquidity_rank INTEGER,
    availability_status TEXT NOT NULL, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY, initial_capital REAL NOT NULL CHECK(initial_capital > 0),
    cash REAL NOT NULL CHECK(cash >= 0), realized_pnl REAL NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS risk_decisions (
    id INTEGER PRIMARY KEY,
    signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id),
    account_id TEXT NOT NULL DEFAULT 'default',
    symbol TEXT NOT NULL,
    original_signal TEXT NOT NULL CHECK(original_signal IN ('BUY','SELL','HOLD')),
    decision TEXT NOT NULL CHECK(decision IN ('AUTHORIZED','REJECTED')),
    reason TEXT NOT NULL,
    values_json TEXT NOT NULL CHECK(json_valid(values_json)),
    reserved_cash REAL NOT NULL DEFAULT 0 CHECK(reserved_cash >= 0),
    reserved_quantity REAL NOT NULL DEFAULT 0 CHECK(reserved_quantity >= 0),
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_risk_decisions_reservations
ON risk_decisions(decision, expires_at, symbol);
CREATE TABLE IF NOT EXISTS risk_metrics (
    account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
    high_water_mark REAL NOT NULL CHECK(high_water_mark > 0),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS risk_daily (
    utc_date TEXT PRIMARY KEY,
    start_equity REAL NOT NULL CHECK(start_equity > 0),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_executions (
    id INTEGER PRIMARY KEY,
    risk_decision_id INTEGER NOT NULL UNIQUE REFERENCES risk_decisions(id),
    signal_id INTEGER NOT NULL REFERENCES signals(id),
    operation_id INTEGER REFERENCES operations(id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    status TEXT NOT NULL CHECK(status IN ('EXECUTED','REJECTED','FAILED')),
    reason TEXT NOT NULL,
    reference_price REAL,
    executed_price REAL,
    quantity REAL NOT NULL CHECK(quantity >= 0),
    commission REAL NOT NULL CHECK(commission >= 0),
    slippage_rate REAL NOT NULL CHECK(slippage_rate >= 0 AND slippage_rate < 1),
    commission_rate REAL NOT NULL CHECK(commission_rate >= 0 AND commission_rate < 1),
    values_json TEXT NOT NULL CHECK(json_valid(values_json)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_executions_created ON paper_executions(created_at);
CREATE TABLE IF NOT EXISTS ai_analyses (
    id INTEGER PRIMARY KEY,
    task TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT NOT NULL,
    input_json TEXT NOT NULL CHECK(json_valid(input_json)),
    result_json TEXT NOT NULL CHECK(json_valid(result_json)),
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_analyses_task_created ON ai_analyses(task, created_at);
"""
