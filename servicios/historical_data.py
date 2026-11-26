"""Retroceso de velas históricas MEXC Spot Min1.

La fuente REST solo puede insertar barras finalizadas y ausentes. Nunca
actualiza filas existentes; las velas abiertas siguen bajo autoridad del
MarketDataEngine/WebSocket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

from comun.base_datos import Database, utc_now


LOGGER = logging.getLogger(__name__)
MEXC_REST = "https://api.mexc.com"
INTERVAL = "Min1"
REST_INTERVAL = "1m"
INTERVAL_MS = 60_000
MAX_KLINES_PER_REQUEST = 1_000


class HistoricalDataError(RuntimeError):
    """Error de consulta o validación de velas históricas."""


class RateLimitError(HistoricalDataError):
    """MEXC devolvió 429/418 y agotamos los reintentos del activo."""


def _utc_ms(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_http_json(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "QuantLabBTC/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _retry_after_seconds(error: urllib.error.HTTPError) -> float:
    raw = error.headers.get("Retry-After") if error.headers else None
    if raw:
        try:
            seconds = float(raw)
            if math.isfinite(seconds) and seconds >= 0:
                return seconds
        except ValueError:
            try:
                date = parsedate_to_datetime(raw)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                return max(0.0, date.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                pass
    # Fallback conservador si un proxy omitió el header. No se reintenta
    # inmediatamente ni se crea tráfico adicional durante el bloqueo.
    return 60.0 if error.code == 429 else 120.0


def find_gap_periods(open_times_ms: list[int]) -> list[dict[str, Any]]:
    """Agrupa huecos internos entre velas Min1 observadas; no crea velas."""
    ordered = sorted(set(open_times_ms))
    missing: list[int] = []
    for left, right in zip(ordered, ordered[1:]):
        if right <= left:
            continue
        steps = (right - left) // INTERVAL_MS
        if right - left != steps * INTERVAL_MS:
            # Un timestamp desalineado lo detectará la validación de filas.
            continue
        missing.extend(left + offset * INTERVAL_MS for offset in range(1, steps))
    if not missing:
        return []
    periods: list[dict[str, Any]] = []
    first = previous = missing[0]
    count = 1
    for value in missing[1:]:
        if value == previous + INTERVAL_MS:
            previous = value
            count += 1
            continue
        periods.append({"from_utc": _utc_ms(first), "to_utc": _utc_ms(previous), "missing": count})
        first = previous = value
        count = 1
    periods.append({"from_utc": _utc_ms(first), "to_utc": _utc_ms(previous), "missing": count})
    return periods


class HistoricalDataBackfiller:
    """Recupera cierres Min1 independientemente para los símbolos elegidos."""

    def __init__(self, database: Database, market_engine, *,
                 request_json: Callable[[str, float], Any] = _parse_http_json,
                 target_candles: int = 500, max_concurrency: int = 1,
                 minimum_request_interval_seconds: float = 0.25,
                 timeout_seconds: float = 12.0, max_retries: int = 2,
                 retry_backoff_seconds: float = 0.5, insert_chunk_size: int = 100,
                 sleep: Callable[[float], Any] = asyncio.sleep,
                 monotonic: Callable[[], float] = time.monotonic):
        if (isinstance(target_candles, bool) or not isinstance(target_candles, int)
                or not 22 <= target_candles <= 5_000):
            raise ValueError("target_candles debe ser un entero entre 22 y 5000")
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not 1 <= max_concurrency <= 3:
            raise ValueError("max_concurrency debe estar entre 1 y 3")
        if (not math.isfinite(minimum_request_interval_seconds)
                or minimum_request_interval_seconds < 0.1):
            raise ValueError("minimum_request_interval_seconds debe ser >= 0.1s")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds debe ser finito y positivo")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries debe ser un entero no negativo")
        if isinstance(insert_chunk_size, bool) or not isinstance(insert_chunk_size, int) or insert_chunk_size < 1:
            raise ValueError("insert_chunk_size debe ser un entero positivo")
        self.database = database
        self.market_engine = market_engine
        self.request_json = request_json
        self.target_candles = target_candles
        self.max_concurrency = max_concurrency
        self.minimum_request_interval_seconds = minimum_request_interval_seconds
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.insert_chunk_size = insert_chunk_size
        self.sleep = sleep
        self.monotonic = monotonic
        self._request_semaphore = asyncio.Semaphore(max_concurrency)
        self._request_gate = asyncio.Lock()
        self._blocked_until = 0.0
        self._next_request_at = 0.0
        self._run_lock = asyncio.Lock()
        self.last_run: dict[str, Any] | None = None

    async def _request(self, url: str) -> Any:
        async with self._request_semaphore:
            for attempt in range(self.max_retries + 1):
                rate_delay = None
                connection_error = None
                async with self._request_gate:
                    now = self.monotonic()
                    wait_for = max(self._blocked_until - now, self._next_request_at - now, 0.0)
                    if wait_for:
                        await self.sleep(wait_for)
                    now = self.monotonic()
                    # A waiter cannot pass a Retry-After deadline after another
                    # concurrent request extended the global IP block.
                    if now < self._blocked_until:
                        await self.sleep(self._blocked_until - now)
                    self._next_request_at = self.monotonic() + self.minimum_request_interval_seconds
                    # El lock cubre también el response: al recibir 418/429
                    # no puede salir otra solicitud antes de instalar el
                    # Retry-After global para esta IP.
                    try:
                        return await asyncio.to_thread(self.request_json, url, self.timeout_seconds)
                    except urllib.error.HTTPError as exc:
                        if exc.code not in (418, 429):
                            raise HistoricalDataError(f"MEXC HTTP {exc.code}") from exc
                        rate_delay = _retry_after_seconds(exc)
                        self._blocked_until = max(self._blocked_until, self.monotonic() + rate_delay)
                        rate_error_code = exc.code
                        rate_error = exc
                    except (urllib.error.URLError, TimeoutError, OSError) as exc:
                        connection_error = exc
                if rate_delay is not None:
                    if attempt >= self.max_retries:
                        raise RateLimitError(
                            f"MEXC HTTP {rate_error_code}; IP bloqueada por Retry-After ({rate_delay:g}s)"
                        ) from rate_error
                    LOGGER.warning("MEXC HTTP %s; todas las solicitudes esperan %.3fs",
                                   rate_error_code, rate_delay)
                    continue
                if connection_error is not None:
                    if attempt >= self.max_retries:
                        raise HistoricalDataError(f"error de conexión MEXC: {connection_error}") from connection_error
                    await self.sleep(self.retry_backoff_seconds * (2 ** attempt))
        raise HistoricalDataError("reintentos MEXC agotados")

    async def _get_server_time(self) -> tuple[int, float]:
        payload = await self._request(f"{MEXC_REST}/api/v3/time")
        if not isinstance(payload, dict):
            raise HistoricalDataError("respuesta /api/v3/time inválida")
        value = payload.get("serverTime")
        if isinstance(value, bool):
            raise HistoricalDataError("serverTime inválido")
        try:
            server_ms = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HistoricalDataError("serverTime inválido") from exc
        if server_ms <= 0:
            raise HistoricalDataError("serverTime debe ser positivo")
        return server_ms, self.monotonic()

    @staticmethod
    def _decode_row(row: Any) -> dict[str, Any]:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            raise ValueError("estructura K-line incompleta")
        open_ms_raw, open_raw, high_raw, low_raw, close_raw, volume_raw, close_ms_raw = row[:7]
        if (isinstance(open_ms_raw, bool) or isinstance(close_ms_raw, bool)
                or any(isinstance(value, bool) for value in
                       (open_raw, high_raw, low_raw, close_raw, volume_raw))):
            raise ValueError("timestamp booleano")
        try:
            if isinstance(open_ms_raw, float) and not open_ms_raw.is_integer():
                raise ValueError("open time no entero")
            if isinstance(close_ms_raw, float) and not close_ms_raw.is_integer():
                raise ValueError("close time no entero")
            open_ms = int(open_ms_raw)
            close_ms = int(close_ms_raw)
            o, h, low, close, volume = map(float, (open_raw, high_raw, low_raw, close_raw, volume_raw))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("K-line contiene valores no numéricos") from exc
        if open_ms <= 0 or open_ms % INTERVAL_MS:
            raise ValueError("open time no alineado a Min1")
        if not (open_ms < close_ms <= open_ms + INTERVAL_MS):
            raise ValueError("close time incoherente con Min1")
        if (not all(math.isfinite(value) for value in (o, h, low, close, volume))
                or min(o, h, low, close) <= 0 or volume < 0
                or h < max(o, close, low) or low > min(o, close, h)):
            raise ValueError("OHLCV inválido")
        return {
            "timestamp": _utc_ms(open_ms), "open_ms": open_ms, "close_ms": close_ms,
            "open": o, "high": h, "low": low, "close": close, "volume": volume,
        }

    async def _fetch_rows(self, symbol: str, start_ms: int, server_ms: int) -> tuple[list[Any], int, int]:
        cursor = start_ms
        rows: list[Any] = []
        raw_duplicates = invalid = 0
        requested_with_open_bar = self.target_candles + 1
        while cursor < server_ms:
            remaining = requested_with_open_bar - len(rows)
            if remaining <= 0:
                break
            limit = min(MAX_KLINES_PER_REQUEST, remaining)
            params = urllib.parse.urlencode({
                "symbol": symbol,
                "interval": REST_INTERVAL,
                "startTime": cursor,
                "endTime": server_ms,
                "limit": limit,
            })
            payload = await self._request(f"{MEXC_REST}/api/v3/klines?{params}")
            if not isinstance(payload, list):
                raise HistoricalDataError(f"respuesta K-lines inválida para {symbol}")
            if not payload:
                break
            if len(payload) > limit:
                invalid += len(payload) - limit
                payload = payload[:limit]
            page_open_times = []
            for row in payload:
                try:
                    decoded = self._decode_row(row)
                except ValueError:
                    invalid += 1
                    continue
                page_open_times.append(decoded["open_ms"])
                rows.append(row)
            if not page_open_times:
                break
            next_cursor = max(page_open_times) + INTERVAL_MS
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if len(payload) < limit:
                break
        unique_rows: dict[int, dict[str, Any]] = {}
        for row in rows:
            try:
                decoded = self._decode_row(row)
            except ValueError:
                continue
            if decoded["open_ms"] in unique_rows:
                raw_duplicates += 1
                continue
            unique_rows[decoded["open_ms"]] = decoded
        return [unique_rows[key] for key in sorted(unique_rows)], raw_duplicates, invalid

    async def _backfill_symbol(self, symbol: str, run_id: str, server_ms: int,
                               server_sample_monotonic: float, run_started: str) -> dict[str, Any]:
        result: dict[str, Any] = {
            "run_id": run_id, "symbol": symbol, "interval": INTERVAL,
            "started_at": run_started, "finished_at": utc_now(), "requested": self.target_candles,
            "fetched": 0, "inserted": 0, "duplicates": 0, "incomplete": 0,
            "invalid": 0, "protected_open": 0, "gap_count": 0, "gaps": [], "error": None,
        }
        try:
            effective_server_ms = server_ms + int(max(0.0, self.monotonic() - server_sample_monotonic) * 1000)
            current_minute_ms = (effective_server_ms // INTERVAL_MS) * INTERVAL_MS
            requested_start_ms = max(INTERVAL_MS, current_minute_ms - self.target_candles * INTERVAL_MS)
            raw_rows, repeated_rows, malformed_rows = await self._fetch_rows(
                symbol, requested_start_ms, effective_server_ms,
            )
            result["invalid"] = malformed_rows
            result["duplicates"] = repeated_rows
            completed: list[dict[str, Any]] = []
            for row in raw_rows:
                effective_now = server_ms + int(max(0.0, self.monotonic() - server_sample_monotonic) * 1000)
                if row["open_ms"] + INTERVAL_MS > effective_now or row["close_ms"] > effective_now:
                    result["incomplete"] += 1
                    continue
                if row["open_ms"] < requested_start_ms or row["open_ms"] >= current_minute_ms:
                    result["invalid"] += 1
                    continue
                completed.append({key: row[key] for key in
                                  ("timestamp", "open", "high", "low", "close", "volume")})
            result["fetched"] = len(completed)

            for offset in range(0, len(completed), self.insert_chunk_size):
                inserted, duplicates, protected = await self.market_engine.persist_historical_candles(
                    symbol, completed[offset:offset + self.insert_chunk_size],
                )
                result["inserted"] += inserted
                result["duplicates"] += duplicates
                result["protected_open"] += protected

            stored = await asyncio.to_thread(
                self.database.get_candles, symbol, INTERVAL,
                closed_only=True, limit=min(5000, self.target_candles + 1),
            )
            stored_times = []
            for candle in stored:
                try:
                    value = datetime.fromisoformat(candle["timestamp"].replace("Z", "+00:00"))
                    open_ms = int(value.timestamp() * 1000)
                except (TypeError, ValueError, OverflowError):
                    continue
                if requested_start_ms <= open_ms < current_minute_ms:
                    stored_times.append(open_ms)
            result["gaps"] = find_gap_periods(stored_times)
            result["gap_count"] = sum(period["missing"] for period in result["gaps"])
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("Retrocarga fallida para %s; se continúa con los demás activos", symbol)
        result["finished_at"] = utc_now()
        try:
            await asyncio.to_thread(self.database.record_historical_backfill_result, result)
        except Exception:
            LOGGER.exception("No se pudo persistir el resultado de retrocarga para %s", symbol)
        return result

    async def backfill_once(self, symbols: list[str]) -> dict[str, Any]:
        normalized = list(dict.fromkeys(str(symbol).upper() for symbol in symbols))
        if not normalized:
            return {"run_id": None, "symbols": [], "results": {}}
        async with self._run_lock:
            run_id = str(uuid.uuid4())
            run_started = utc_now()
            try:
                server_ms, sample_mono = await self._get_server_time()
            except Exception as exc:
                server_ms, sample_mono = 0, self.monotonic()
                failure = f"{type(exc).__name__}: {exc}"
                results = {}
                for symbol in normalized:
                    result = {
                        "run_id": run_id, "symbol": symbol, "interval": INTERVAL,
                        "started_at": run_started, "finished_at": utc_now(), "requested": self.target_candles,
                        "fetched": 0, "inserted": 0, "duplicates": 0, "incomplete": 0,
                        "invalid": 0, "protected_open": 0, "gap_count": 0, "gaps": [], "error": failure,
                    }
                    try:
                        await asyncio.to_thread(self.database.record_historical_backfill_result, result)
                    except Exception:
                        LOGGER.exception("No se pudo persistir error de retrocarga para %s", symbol)
                    results[symbol] = result
                self.last_run = {"run_id": run_id, "symbols": normalized, "results": results}
                return self.last_run

            results = {}
            # Concurrencia baja; la compuerta REST limita además la frecuencia
            # global por IP y aplica Retry-After para todas las tareas.
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def one(symbol: str):
                async with semaphore:
                    results[symbol] = await self._backfill_symbol(
                        symbol, run_id, server_ms, sample_mono, run_started,
                    )

            await asyncio.gather(*(one(symbol) for symbol in normalized))
            self.last_run = {"run_id": run_id, "symbols": normalized, "results": results}
            return self.last_run

    async def run_after_discovery(self, stop_event: asyncio.Event) -> None:
        """Espera al universo dinámico y ejecuta una retrocarga por arranque."""
        while not stop_event.is_set() and not getattr(self.market_engine, "symbols", None):
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.1)
            except TimeoutError:
                continue
        if stop_event.is_set():
            return
        symbols = list(self.market_engine.symbols)
        LOGGER.info("Iniciando retrocarga MEXC Min1 para %d pares seleccionados", len(symbols))
        await self.backfill_once(symbols)

