"""Market Data Engine para streams públicos MEXC Spot.

Usa K-lines Min1, que MEXC actualiza cada segundo, y decodifica los frames
Protobuf con los números de campo publicados por MEXC. Solo se consideran
conectados los símbolos que entregaron una actualización válida en esta sesión.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import statistics
import time
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from comun.base_datos import Database, utc_now


LOGGER = logging.getLogger(__name__)
MEXC_REST = "https://api.mexc.com"
MEXC_WS = "wss://wbs-api.mexc.com/ws"
WS_CHANNEL_PREFIX = "spot@public.kline.v3.api.pb"
WS_INTERVAL = "Min1"
MAX_WS_SUBSCRIPTIONS = 30
DATA_QUALITY_STATES = frozenset({"FRESH", "LOW_ACTIVITY", "STALE", "DISCONNECTED"})
STABLE_BASE_ASSETS = frozenset({
    "USDT", "USDC", "USDE", "USDS", "DAI", "FDUSD", "TUSD", "BUSD",
    "USDP", "USDD", "UST", "USTC", "FRAX", "PYUSD", "EURC", "EURT",
    "EURS", "XAUT", "PAXG", "USDJ", "SUSD", "GUSD", "LUSD", "CRVUSD",
})


class MarketDataError(RuntimeError):
    """Error de catálogo, feed o decodificación de datos de mercado."""


class SystemSuspendDetected(ConnectionError):
    """Se detectó un intervalo suspendido o un salto anómalo del reloj UTC."""


class MarketUniverseChanged(ConnectionError):
    """Solicita renovar el WebSocket tras validar un universo nuevo por REST."""


def _build_protobuf_classes():
    """Construye los dos mensajes necesarios usando el esquema oficial wire.

    Solo se declaran los campos usados. Los números y tipos coinciden con
    PushDataV3ApiWrapper.proto y PublicSpotKlineV3Api.proto de MEXC.
    """
    file_proto = descriptor_pb2.FileDescriptorProto()
    file_proto.name = "quantlab_mexc_spot_kline.proto"
    file_proto.package = "quantlab.mexc"
    file_proto.syntax = "proto3"

    kline = file_proto.message_type.add()
    kline.name = "PublicSpotKlineV3Api"
    for number, name, field_type in (
        (1, "interval", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (2, "windowStart", descriptor_pb2.FieldDescriptorProto.TYPE_INT64),
        (3, "openingPrice", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (4, "closingPrice", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (5, "highestPrice", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (6, "lowestPrice", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (7, "volume", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (8, "amount", descriptor_pb2.FieldDescriptorProto.TYPE_STRING),
        (9, "windowEnd", descriptor_pb2.FieldDescriptorProto.TYPE_INT64),
    ):
        _add_field(kline, number, name, field_type)

    wrapper = file_proto.message_type.add()
    wrapper.name = "PushDataV3ApiWrapper"
    _add_field(wrapper, 1, "channel", descriptor_pb2.FieldDescriptorProto.TYPE_STRING)
    _add_field(wrapper, 3, "symbol", descriptor_pb2.FieldDescriptorProto.TYPE_STRING)
    _add_field(wrapper, 5, "createTime", descriptor_pb2.FieldDescriptorProto.TYPE_INT64)
    _add_field(wrapper, 6, "sendTime", descriptor_pb2.FieldDescriptorProto.TYPE_INT64)
    nested = _add_field(
        wrapper, 308, "publicSpotKline",
        descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
    )
    nested.type_name = ".quantlab.mexc.PublicSpotKlineV3Api"

    pool = descriptor_pool.DescriptorPool()
    pool.Add(file_proto)
    wrapper_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("quantlab.mexc.PushDataV3ApiWrapper")
    )
    return wrapper_type


def _add_field(message, number: int, name: str, field_type: int):
    field = message.field.add()
    field.number = number
    field.name = name
    field.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    field.type = field_type
    return field


_WRAPPER_CLASS = _build_protobuf_classes()


@dataclass(frozen=True)
class KlineUpdate:
    symbol: str
    channel: str
    interval: str
    price: float
    opening_price: float
    high_price: float
    low_price: float
    volume: float
    exchange_time_utc: str
    exchange_time_ms: int
    window_start: int
    window_end: int


def _utc_from_milliseconds(value: int) -> str:
    if value <= 0:
        raise MarketDataError("timestamp de exchange debe ser positivo")
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def _epoch_seconds(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return int(parsed.timestamp())


def _percentile(values: list[float] | tuple[float, ...], quantile: float) -> float | None:
    if not values:
        return None
    if not 0 <= quantile <= 1:
        raise ValueError("quantile debe estar entre 0 y 1")
    ordered = sorted(values)
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return ordered[index]


def decode_kline_frame(frame: bytes) -> KlineUpdate:
    """Decodifica el wrapper Protobuf binario del stream K-line de MEXC."""
    wrapper = _WRAPPER_CLASS()
    try:
        wrapper.ParseFromString(frame)
    except Exception as exc:
        raise MarketDataError(f"frame Protobuf inválido: {exc}") from exc
    if not wrapper.HasField("publicSpotKline"):
        raise MarketDataError("frame Protobuf no contiene publicSpotKline")
    symbol = wrapper.symbol.upper()
    channel = wrapper.channel
    kline = wrapper.publicSpotKline
    try:
        price = float(kline.closingPrice)
        opening_price = float(kline.openingPrice)
        high_price = float(kline.highestPrice)
        low_price = float(kline.lowestPrice)
        volume = float(kline.volume)
    except (TypeError, ValueError) as exc:
        raise MarketDataError(f"OHLCV inválido para {symbol or 'símbolo desconocido'}") from exc
    if (not symbol or any(not math.isfinite(value) or value <= 0
                          for value in (price, opening_price, high_price, low_price))
            or not math.isfinite(volume) or volume < 0
            or high_price < max(opening_price, price, low_price)
            or low_price > min(opening_price, price, high_price)):
        raise MarketDataError("símbolo u OHLCV inválido en actualización MEXC")
    event_ms = wrapper.sendTime or wrapper.createTime
    if not event_ms:
        raise MarketDataError(f"timestamp de exchange ausente para {symbol}")
    if kline.interval != WS_INTERVAL:
        raise MarketDataError(f"intervalo inesperado {kline.interval!r} para {symbol}")
    if kline.windowStart <= 0 or kline.windowEnd != kline.windowStart + 60:
        raise MarketDataError(f"ventana OHLC inválida para {symbol}")
    if (kline.windowStart > event_ms // 1000 + 5
            or kline.windowEnd < event_ms // 1000 - 5):
        raise MarketDataError(f"ventana OHLC no coherente con timestamp de exchange para {symbol}")
    try:
        exchange_time = _utc_from_milliseconds(int(event_ms))
        _utc_from_milliseconds(int(kline.windowStart) * 1000)
    except (OverflowError, OSError, ValueError) as exc:
        raise MarketDataError(f"timestamp de exchange inválido para {symbol}") from exc
    return KlineUpdate(
        symbol=symbol,
        channel=channel,
        interval=kline.interval,
        price=price,
        opening_price=opening_price,
        high_price=high_price,
        low_price=low_price,
        volume=volume,
        exchange_time_utc=exchange_time,
        exchange_time_ms=int(event_ms),
        window_start=int(kline.windowStart),
        window_end=int(kline.windowEnd),
    )


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def build_market_selection_report(
    exchange_info: dict[str, Any],
    tickers: list[dict[str, Any]],
    *,
    quote_asset: str = "USDT",
    min_quote_volume: float = 1_000_000.0,
    minimum_count: int = 25,
    maximum_count: int = 30,
    excluded_symbols: tuple[str, ...] = (),
    priority_symbols: tuple[str, ...] | list[str] = (),
) -> tuple[list[str], list[dict[str, Any]]]:
    """Devuelve selección y razón de cada par evaluado desde MEXC.

    Cuando MEXC devuelve quoteVolume nulo, estima el turnover como
    volume * lastPrice. No acepta símbolos que falten en cualquiera de los
    dos endpoints ni inventa sustitutos para alcanzar el mínimo. El filtro
    excluye PAXG/XAUT y símbolos con sufijos comunes de tokens apalancados.
    """
    if minimum_count < 1 or maximum_count < minimum_count or maximum_count > MAX_WS_SUBSCRIPTIONS:
        raise ValueError("se requiere 1 <= minimum_count <= maximum_count <= 30")
    quote_asset = quote_asset.upper()
    volume_floor = float(min_quote_volume)
    if not math.isfinite(volume_floor) or volume_floor < 0:
        raise ValueError("min_quote_volume debe ser finito y no negativo")

    symbol_rows = exchange_info.get("symbols", [])
    ticker_map = {
        str(row.get("symbol", "")).upper(): row
        for row in tickers if isinstance(row, dict) and row.get("symbol")
    }
    manual_exclusions = {symbol.upper() for symbol in excluded_symbols}
    priorities = list(dict.fromkeys(str(symbol).strip().upper() for symbol in priority_symbols
                                    if str(symbol).strip()))
    if len(priorities) > maximum_count:
        raise MarketDataError(
            f"Hay {len(priorities)} posiciones abiertas para un máximo de "
            f"{maximum_count} suscripciones; no se aplicará un universo truncado."
        )
    rows_by_symbol = {
        str(row.get("symbol", "")).upper(): row
        for row in symbol_rows if isinstance(row, dict) and row.get("symbol")
    }
    candidates: list[tuple[str, float, dict[str, Any]]] = []
    decisions: list[dict[str, Any]] = []
    selected: list[str] = []

    def reject(symbol: str, base: str, quote: str, status: str, reason: str,
               *, volume: float | None = None, volume_source: str | None = None):
        decisions.append({
            "symbol": symbol or "UNKNOWN",
            "base_asset": base or "UNKNOWN",
            "quote_asset": quote or "UNKNOWN",
            "selected": False,
            "reason": reason,
            "quote_volume": volume,
            "volume_source": volume_source,
            "rank": None,
            "availability_status": status or "UNKNOWN",
        })

    # Las posiciones se validan contra exchangeInfo, pero no dependen del
    # ranking, ticker 24h ni umbral de volumen: conservar su cotización es
    # necesario para valorar exposición y permitir controles de riesgo.
    for symbol in priorities:
        row = rows_by_symbol.get(symbol)
        if row is None:
            raise MarketDataError(
                f"La posición abierta {symbol} no aparece en el catálogo Spot USDT de MEXC; "
                "se conserva el universo activo y se requiere revisión."
            )
        base = str(row.get("baseAsset", "")).upper()
        quote = str(row.get("quoteAsset", "")).upper()
        status = str(row.get("status", "")).upper()
        if (quote != quote_asset or status not in {"ENABLED", "1", "ONLINE"}
                or row.get("isSpotTradingAllowed") is not True
                or (row.get("tradeSideType") is not None
                    and str(row.get("tradeSideType")) != "1")):
            raise MarketDataError(
                f"La posición abierta {symbol} no está disponible para suscripción Spot USDT "
                "según exchangeInfo; se conserva el universo activo."
            )
        ticker = ticker_map.get(symbol)
        last_price = _number(ticker.get("lastPrice")) if ticker else None
        volume = _number(ticker.get("quoteVolume")) if ticker else None
        if volume is None and ticker:
            base_volume = _number(ticker.get("volume"))
            if last_price is not None and base_volume is not None:
                volume = last_price * base_volume
        selected.append(symbol)
        decisions.append({
            "symbol": symbol, "base_asset": base, "quote_asset": quote,
            "selected": True, "reason": "prioridad_posicion_abierta",
            "quote_volume": volume,
            "volume_source": "ticker_24h" if volume is not None else None,
            "rank": None, "availability_status": status,
        })

    catalog_seen: set[str] = set()
    for row in symbol_rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).upper()
        base = str(row.get("baseAsset", "")).upper()
        quote = str(row.get("quoteAsset", "")).upper()
        status = str(row.get("status", "")).upper()
        if not symbol:
            continue
        if symbol in catalog_seen:
            continue
        catalog_seen.add(symbol)
        if symbol in priorities:
            continue
        if quote != quote_asset:
            reject(symbol, base, quote, status, "quote_asset_no_seleccionado")
            continue
        if base in STABLE_BASE_ASSETS:
            reject(symbol, base, quote, status, "activo_base_stablecoin")
            continue
        if base in {"PAXG", "XAUT"} or "GOLD(PAXG)" in symbol or "GOLD(XAUT)" in symbol:
            reject(symbol, base, quote, status, "activo_tokenizado_de_oro")
            continue
        if symbol in manual_exclusions:
            reject(symbol, base, quote, status, "exclusion_manual_clasificacion_pendiente")
            continue
        if re.search(r"(?:3L|3S|5L|5S|BULL|BEAR)$", base):
            reject(symbol, base, quote, status, "token_apalancado_o_direccional")
            continue
        if status not in {"ENABLED", "1", "ONLINE"}:
            reject(symbol, base, quote, status, "mercado_no_habilitado")
            continue
        if row.get("isSpotTradingAllowed") is not True:
            reject(symbol, base, quote, status, "spot_no_permitido")
            continue
        side_type = row.get("tradeSideType")
        if side_type is not None and str(side_type) != "1":
            reject(symbol, base, quote, status, "lado_de_operacion_restringido")
            continue
        ticker = ticker_map.get(symbol)
        if ticker is None:
            reject(symbol, base, quote, status, "sin_ticker_24h")
            continue
        last_price = _number(ticker.get("lastPrice"))
        base_volume = _number(ticker.get("volume"))
        quote_volume = _number(ticker.get("quoteVolume"))
        volume_source = "quoteVolume_24h"
        if quote_volume is None and last_price is not None and base_volume is not None:
            quote_volume = last_price * base_volume
            volume_source = "estimado_volume_por_lastPrice"
        if quote_volume is None or not math.isfinite(quote_volume):
            reject(symbol, base, quote, status, "volumen_24h_invalido")
            continue
        if quote_volume < volume_floor:
            reject(symbol, base, quote, status, "liquidez_bajo_umbral",
                   volume=quote_volume, volume_source=volume_source)
            continue
        candidates.append((symbol, quote_volume, {
            "symbol": symbol,
            "base_asset": base,
            "quote_asset": quote,
            "selected": False,
            "reason": "candidato_liquido_pendiente_de_ranking",
            "quote_volume": quote_volume,
            "volume_source": volume_source,
            "rank": None,
            "availability_status": status,
        }))

    candidates.sort(key=lambda item: (-item[1], item[0]))
    available_slots = maximum_count - len(selected)
    for rank, (symbol, volume, decision) in enumerate(candidates, start=1):
        decision["rank"] = rank
        decision["selected"] = rank <= available_slots
        decision["reason"] = (
            f"seleccionado_rank_liquidez_{rank}"
            if decision["selected"]
            else f"fuera_top_{maximum_count}_liquidez"
        )
        decisions.append(decision)
        if decision["selected"]:
            selected.append(symbol)
    if len(selected) < minimum_count:
        raise MarketDataError(
            f"MEXC solo ofreció {len(selected)} pares Spot USDT válidos con volumen >= "
            f"{volume_floor:g}; se requieren al menos {minimum_count}."
        )
    return selected, decisions


def select_liquid_spot_pairs(
    exchange_info: dict[str, Any],
    tickers: list[dict[str, Any]],
    *,
    quote_asset: str = "USDT",
    min_quote_volume: float = 1_000_000.0,
    minimum_count: int = 25,
    maximum_count: int = 30,
    excluded_symbols: tuple[str, ...] = (),
    priority_symbols: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """API compatible que devuelve solo los pares seleccionados."""
    selected, _ = build_market_selection_report(
        exchange_info,
        tickers,
        quote_asset=quote_asset,
        min_quote_volume=min_quote_volume,
        minimum_count=minimum_count,
        maximum_count=maximum_count,
        excluded_symbols=excluded_symbols,
        priority_symbols=priority_symbols,
    )
    return selected


def fetch_json(url: str, *, timeout: float = 12.0) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "QuantLabBTC/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


@dataclass
class SymbolState:
    symbol: str
    status: str = "disconnected"
    connected: bool = False
    data_quality_status: str = "DISCONNECTED"
    data_quality_reason: str = "sin_sesion_websocket"
    transport_connected: bool = False
    subscription_status: str = "not_subscribed"
    subscription_ack_at_utc: str | None = None
    subscription_ack_id: int | None = None
    subscription_error: str | None = None
    session_id: str | None = None
    last_price: float | None = None
    last_update_utc: str | None = None
    received_at_utc: str | None = None
    last_update_age_seconds: float | None = None
    event_lag_seconds: float | None = None
    updates_per_second: float = 0.0
    update_count_window: int = 0
    last_interval_seconds: float | None = None
    average_interval_seconds: float | None = None
    median_interval_seconds: float | None = None
    p95_interval_seconds: float | None = None
    p99_interval_seconds: float | None = None
    max_interval_seconds: float | None = None
    market_activity_confirmed: bool = False
    last_volume_delta: float | None = None
    last_error: str | None = None
    persistence_error: str | None = None
    _last_exchange_time_ms: int | None = field(default=None, repr=False)
    _last_receive_monotonic: float | None = field(default=None, repr=False)
    _update_times: deque[float] = field(default_factory=lambda: deque(maxlen=600), repr=False)
    _interval_samples: deque[float] = field(default_factory=lambda: deque(maxlen=600), repr=False)
    _last_kline_window_start: int | None = field(default=None, repr=False)
    _last_kline_volume: float | None = field(default=None, repr=False)

    def as_dict(self, *, now_monotonic: float | None = None) -> dict[str, Any]:
        if now_monotonic is None:
            now_monotonic = time.monotonic()
        age = (max(0.0, now_monotonic - self._last_receive_monotonic)
               if self._last_receive_monotonic is not None else None)
        return {
            "symbol": self.symbol,
            "status": self.status,
            "connected": self.connected,
            "data_quality_status": self.data_quality_status,
            "data_quality_reason": self.data_quality_reason,
            "transport_connected": self.transport_connected,
            "subscription_status": self.subscription_status,
            "subscription_ack_at_utc": self.subscription_ack_at_utc,
            "subscription_ack_id": self.subscription_ack_id,
            "subscription_error": self.subscription_error,
            "session_id": self.session_id,
            "last_price": self.last_price,
            "last_update_utc": self.last_update_utc,
            "received_at_utc": self.received_at_utc,
            "last_update_age_seconds": age,
            "event_lag_seconds": self.event_lag_seconds,
            "updates_per_second": self.updates_per_second,
            "update_count_window": self.update_count_window,
            "frame_count_window": self.update_count_window,
            "last_interval_seconds": self.last_interval_seconds,
            "average_interval_seconds": self.average_interval_seconds,
            "median_interval_seconds": self.median_interval_seconds,
            "p95_interval_seconds": self.p95_interval_seconds,
            "p99_interval_seconds": self.p99_interval_seconds,
            "max_interval_seconds": self.max_interval_seconds,
            "market_activity_confirmed": self.market_activity_confirmed,
            "last_volume_delta": self.last_volume_delta,
            "last_error": self.last_error,
            "persistence_error": self.persistence_error,
        }


class MarketDataEngine:
    """Cliente continuo MEXC Spot, independiente de Streamlit."""

    def __init__(
        self,
        database: Database,
        *,
        account_id: str = "default",
        quote_asset: str = "USDT",
        min_quote_volume: float = 1_000_000.0,
        minimum_assets: int = 25,
        maximum_assets: int = 30,
        excluded_symbols: tuple[str, ...] = (),
        stale_after_seconds: float = 5.0,
        adaptive_min_intervals: int = 10,
        status_summary_interval_seconds: float = 60.0,
        max_event_age_seconds: float = 30.0,
        future_clock_skew_seconds: float = 5.0,
        heartbeat_interval_seconds: float = 20.0,
        heartbeat_timeout_seconds: float = 10.0,
        persistence_queue_size: int = 5000,
        suspend_clock_drift_seconds: float = 5.0,
        universe_refresh_interval_seconds: float = 900.0,
        universe_refresh_max_backoff_seconds: float = 300.0,
        rest_json: Callable[..., Any] = fetch_json,
        websocket_connector: Callable[..., Any] | None = None,
    ):
        if not (25 <= minimum_assets <= maximum_assets <= 30):
            raise ValueError("MarketDataEngine requiere entre 25 y 30 activos")
        if not math.isfinite(stale_after_seconds) or stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds debe ser finito y positivo")
        if (isinstance(adaptive_min_intervals, bool)
                or not isinstance(adaptive_min_intervals, int) or adaptive_min_intervals < 2):
            raise ValueError("adaptive_min_intervals debe ser entero >= 2")
        if (not math.isfinite(status_summary_interval_seconds)
                or status_summary_interval_seconds <= 0):
            raise ValueError("status_summary_interval_seconds debe ser finito y positivo")
        if not math.isfinite(max_event_age_seconds) or max_event_age_seconds <= 0:
            raise ValueError("max_event_age_seconds debe ser finito y positivo")
        if not math.isfinite(future_clock_skew_seconds) or future_clock_skew_seconds < 0:
            raise ValueError("future_clock_skew_seconds debe ser finito y no negativo")
        if heartbeat_interval_seconds <= 0 or heartbeat_timeout_seconds <= 0 or persistence_queue_size < 1:
            raise ValueError("heartbeat y tamaño de cola deben ser positivos")
        if not math.isfinite(suspend_clock_drift_seconds) or suspend_clock_drift_seconds <= 0:
            raise ValueError("suspend_clock_drift_seconds debe ser finito y positivo")
        if not math.isfinite(universe_refresh_interval_seconds) or universe_refresh_interval_seconds <= 0:
            raise ValueError("universe_refresh_interval_seconds debe ser finito y positivo")
        if (not math.isfinite(universe_refresh_max_backoff_seconds)
                or universe_refresh_max_backoff_seconds <= 0):
            raise ValueError("universe_refresh_max_backoff_seconds debe ser finito y positivo")
        self.database = database
        self.account_id = account_id
        self.quote_asset = quote_asset.upper()
        self.min_quote_volume = float(min_quote_volume)
        self.minimum_assets = minimum_assets
        self.maximum_assets = maximum_assets
        self.excluded_symbols = tuple(symbol.upper() for symbol in excluded_symbols)
        self.stale_after_seconds = float(stale_after_seconds)
        self.adaptive_min_intervals = adaptive_min_intervals
        self.status_summary_interval_seconds = float(status_summary_interval_seconds)
        self.max_event_age_seconds = float(max_event_age_seconds)
        self.future_clock_skew_seconds = float(future_clock_skew_seconds)
        self.heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self.heartbeat_timeout_seconds = float(heartbeat_timeout_seconds)
        self.persistence_queue_size = persistence_queue_size
        self.suspend_clock_drift_seconds = float(suspend_clock_drift_seconds)
        self.universe_refresh_interval_seconds = float(universe_refresh_interval_seconds)
        self.universe_refresh_max_backoff_seconds = float(universe_refresh_max_backoff_seconds)
        self.rest_json = rest_json
        self.websocket_connector = websocket_connector
        self.symbols: list[str] = []
        self.states: dict[str, SymbolState] = {}
        self.connection_status = "stopped"
        self.last_connection_error: str | None = None
        self.session_id: str | None = None
        self.connection_count = 0
        self.reconnect_count = 0
        self.last_connected_at_utc: str | None = None
        self.last_disconnected_at_utc: str | None = None
        self.last_disconnect_reason: str | None = None
        self._socket_connected = False
        self._ever_connected = False
        self._last_summary_monotonic = 0.0
        self._active_ws = None
        self._channel_to_symbol: dict[str, str] = {}
        self._pong_event = asyncio.Event()
        self._persistence_queue: asyncio.Queue | None = None
        self._writer_task: asyncio.Task | None = None
        self._session_valid_updates = 0
        self._open_candles: dict[str, dict[str, Any]] = {}
        # La mutación del estado abierto y la escritura de un cierre se
        # serializan con la retrocarga. Así REST nunca compite por una vela
        # que el WebSocket aún mantiene en memoria o está cerrando.
        self._candle_lock = asyncio.Lock()
        self._pending_closed_candles: set[tuple[str, str]] = set()
        self._last_clock_sample: tuple[float, float] | None = None
        self._last_clock_discontinuity: dict[str, float | str] | None = None
        self._pending_symbols: list[str] | None = None
        self._open_position_symbols: list[str] = []
        self.last_universe_refresh_error: str | None = None
        self._universe_refresh_event = asyncio.Event()
        self._universe_refresh_task: asyncio.Task | None = None
        self._reconnect_handler: Callable[[list[str]], Any] | None = None

    def discover_symbols_from_payloads(
        self, exchange_info: dict[str, Any], tickers: list[dict[str, Any]], *,
        open_position_symbols: list[str] | None = None,
    ) -> list[str]:
        if open_position_symbols is None:
            open_position_symbols = [
                str(position["symbol"]).upper()
                for position in self.database.list_open_positions(account_id=self.account_id)
            ]
        open_position_symbols = list(dict.fromkeys(
            str(symbol).strip().upper() for symbol in open_position_symbols if str(symbol).strip()
        ))
        try:
            selected, decisions = build_market_selection_report(
                exchange_info, tickers,
                quote_asset=self.quote_asset,
                min_quote_volume=self.min_quote_volume,
                minimum_count=1,
                maximum_count=self.maximum_assets,
                excluded_symbols=self.excluded_symbols,
                priority_symbols=open_position_symbols,
            )
        except MarketDataError as exc:
            self.last_universe_refresh_error = str(exc)
            self.last_connection_error = str(exc)
            raise
        if len(selected) > self.maximum_assets:
            raise MarketDataError(
                f"El universo produciría {len(selected)} suscripciones; "
                f"el máximo configurado es {self.maximum_assets}."
            )
        self.database.record_market_selection(decisions)
        if len(selected) < self.minimum_assets:
            raise MarketDataError(
                f"MEXC solo ofreció {len(selected)} pares Spot USDT válidos; "
                f"se requieren al menos {self.minimum_assets}."
            )
        self._open_position_symbols = open_position_symbols
        self.last_universe_refresh_error = None
        return selected

    async def _fetch_selected_symbols(self) -> list[str]:
        exchange_info, tickers = await asyncio.gather(
            asyncio.to_thread(self.rest_json, f"{MEXC_REST}/api/v3/exchangeInfo"),
            asyncio.to_thread(self.rest_json, f"{MEXC_REST}/api/v3/ticker/24hr"),
        )
        if not isinstance(exchange_info, dict) or not isinstance(exchange_info.get("symbols"), list):
            raise MarketDataError("respuesta exchangeInfo de MEXC inválida")
        if not isinstance(tickers, list):
            raise MarketDataError("respuesta ticker/24hr de MEXC inválida")
        open_positions = await asyncio.to_thread(self.database.list_open_positions,
                                                 account_id=self.account_id)
        symbols_with_positions = [str(position["symbol"]).upper() for position in open_positions]
        return self.discover_symbols_from_payloads(
            exchange_info, tickers, open_position_symbols=symbols_with_positions,
        )

    async def discover_symbols(self) -> list[str]:
        """Descubre y aplica el universo dinámico mediante REST público MEXC."""
        selected = await self._fetch_selected_symbols()
        self._install_symbols(selected)
        return selected

    def set_reconnect_handler(self, handler: Callable[[list[str]], Any] | None) -> None:
        """Registra un hook no bloqueante para reconciliación tras reconectar."""
        self._reconnect_handler = handler

    def _sample_clock_discontinuity(
        self, *, wall_time: float | None = None, monotonic_time: float | None = None,
    ) -> dict[str, float | str] | None:
        """Compara relojes: mach_absolute_time de macOS no avanza durante sleep."""
        wall = time.time() if wall_time is None else float(wall_time)
        monotonic = time.monotonic() if monotonic_time is None else float(monotonic_time)
        previous = self._last_clock_sample
        self._last_clock_sample = (wall, monotonic)
        if previous is None:
            return None
        wall_elapsed = wall - previous[0]
        monotonic_elapsed = monotonic - previous[1]
        drift = wall_elapsed - monotonic_elapsed
        if abs(drift) <= self.suspend_clock_drift_seconds:
            return None
        return {
            "wall_elapsed_seconds": wall_elapsed,
            "monotonic_elapsed_seconds": monotonic_elapsed,
            "clock_drift_seconds": drift,
            "kind": "suspend_or_wake" if drift > 0 else "wall_clock_adjustment",
        }

    async def _check_for_suspend(
        self, *, wall_time: float | None = None, monotonic_time: float | None = None,
    ) -> bool:
        details = self._sample_clock_discontinuity(
            wall_time=wall_time, monotonic_time=monotonic_time,
        )
        if details is None:
            return False
        self._last_clock_discontinuity = details
        reason = "suspension_o_salto_de_reloj_detectado"
        self.last_connection_error = reason
        await self._record_event("system_clock_discontinuity", details=details)
        await self._mark_all_disconnected(reason)
        return True

    async def _refresh_universe(self, stop_event: asyncio.Event) -> None:
        """Actualiza el catálogo en paralelo; los fallos no bloquean WS retries."""
        delay = self.universe_refresh_interval_seconds
        failures = 0
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                return
            except TimeoutError:
                pass
            try:
                await self._refresh_universe_once()
                failures = 0
                delay = self.universe_refresh_interval_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                self.last_universe_refresh_error = f"{type(exc).__name__}: {exc}"
                delay = min(self.universe_refresh_max_backoff_seconds,
                            max(1.0, min(self.universe_refresh_interval_seconds,
                                         2.0 ** min(failures, 8))))
                LOGGER.warning("No se pudo refrescar el universo MEXC; se conserva el último válido: %s", exc)
                await self._record_event("market_universe_refresh_failed", details={
                    "attempt": failures, "retry_in_seconds": delay,
                    "error": f"{type(exc).__name__}: {exc}",
                })

    async def _refresh_universe_once(self) -> list[str]:
        """Valida catálogo nuevo sin mutar el universo usado por el WS activo."""
        try:
            selected = await self._fetch_selected_symbols()
        except Exception as exc:
            self.last_universe_refresh_error = f"{type(exc).__name__}: {exc}"
            await self._record_event("market_universe_refresh_failed", details={
                "error": self.last_universe_refresh_error,
                "retained_symbols": list(self.symbols),
                "priority_symbols": list(self._open_position_symbols),
            })
            raise
        if selected != self.symbols:
            self._pending_symbols = selected
            self._universe_refresh_event.set()
            await self._record_event("market_universe_refresh_pending", details={
                "old_count": len(self.symbols), "new_count": len(selected),
                "priority_symbols": list(self._open_position_symbols),
                "added_symbols": sorted(set(selected) - set(self.symbols)),
                "removed_symbols": sorted(set(self.symbols) - set(selected)),
            })
        return selected

    async def _stop_universe_refresh(self) -> None:
        task = self._universe_refresh_task
        self._universe_refresh_task = None
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def _install_symbols(self, symbols: list[str]) -> None:
        previous = self.database.get_market_statuses()
        latest = self.database.get_latest_market_prices(symbols)
        open_candles = self.database.get_open_candles(symbols, WS_INTERVAL)
        self.symbols = list(symbols)
        self._channel_to_symbol = {
            self.channel_for(symbol): symbol for symbol in self.symbols
        }
        self.states = {}
        self._open_candles = {}
        for symbol in self.symbols:
            saved = previous.get(symbol, {})
            quote = latest.get(symbol)
            self.states[symbol] = SymbolState(
                symbol=symbol,
                status="disconnected",
                connected=False,
                last_price=float(quote["price"]) if quote else saved.get("last_price"),
                last_update_utc=quote.get("timestamp") if quote else saved.get("last_update_utc"),
                received_at_utc=quote.get("received_at") if quote else saved.get("received_at_utc"),
                updates_per_second=0.0,
                update_count_window=0,
                last_error=None,
            )
            candle = open_candles.get(symbol)
            if candle:
                self._open_candles[symbol] = candle

    @staticmethod
    def channel_for(symbol: str) -> str:
        return f"{WS_CHANNEL_PREFIX}@{symbol.upper()}@{WS_INTERVAL}"

    def subscription_payload(self) -> dict[str, Any]:
        if len(self.symbols) > MAX_WS_SUBSCRIPTIONS:
            raise MarketDataError("se excedió el límite de 30 suscripciones por conexión")
        if len(set(self.symbols)) != len(self.symbols):
            raise MarketDataError("el universo contiene suscripciones duplicadas")
        return {"method": "SUBSCRIPTION", "params": [self.channel_for(s) for s in self.symbols]}

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "connection_status": self.connection_status,
            "last_connection_error": self.last_connection_error,
            "session_id": self.session_id,
            "connection_count": self.connection_count,
            "reconnect_count": self.reconnect_count,
            "last_connected_at_utc": self.last_connected_at_utc,
            "last_disconnected_at_utc": self.last_disconnected_at_utc,
            "last_disconnect_reason": self.last_disconnect_reason,
            "last_clock_discontinuity": self._last_clock_discontinuity,
            "universe_refresh_pending": self._pending_symbols is not None,
            "universe_refresh_error": self.last_universe_refresh_error,
            "priority_position_symbols": list(self._open_position_symbols),
            "transport_connected": self._socket_connected,
            "symbols_subscribed": list(self.symbols),
            "symbols": {symbol: state.as_dict() for symbol, state in self.states.items()},
        }

    async def _record_event(self, event_type: str, *, symbol: str | None = None,
                            details: dict[str, Any] | None = None) -> None:
        try:
            await asyncio.to_thread(
                self.database.record_market_data_event, event_type,
                symbol=symbol, session_id=self.session_id, details=details or {},
            )
        except Exception:
            # Métricas y auditoría no deben interrumpir la recepción del feed.
            LOGGER.exception("No se pudo persistir evento Market Data %s", event_type)

    async def _set_quality(self, state: SymbolState, quality: str, reason: str,
                           *, legacy_status: str | None = None,
                           error: str | None = None) -> None:
        if quality not in DATA_QUALITY_STATES:
            raise ValueError(f"clasificación Market Data desconocida: {quality}")
        changed = state.data_quality_status != quality or state.data_quality_reason != reason
        state.data_quality_status = quality
        state.data_quality_reason = reason
        state.connected = quality == "FRESH"
        state.status = legacy_status or {
            "FRESH": "connected", "LOW_ACTIVITY": "low_activity",
            "STALE": "stale", "DISCONNECTED": "disconnected",
        }[quality]
        if error is not None:
            state.last_error = error
        if changed:
            await self._persist_status(state)
            await self._record_event("symbol_quality_transition", symbol=state.symbol,
                                     details={"quality": quality, "reason": reason,
                                              "age_seconds": state.last_update_age_seconds})

    async def _persist_status(self, state: SymbolState) -> None:
        try:
            await asyncio.to_thread(
                self.database.record_market_status,
                state.symbol,
                state.as_dict(),
            )
        except Exception:
            LOGGER.exception("No se pudo persistir estado de %s", state.symbol)

    async def _set_symbol_state(self, symbol: str, status: str, error: str | None = None) -> None:
        state = self.states.get(symbol)
        if state is None:
            return
        quality = "DISCONNECTED" if status in {"error", "disconnected", "stopped"} else "STALE"
        state.subscription_status = "rejected" if status == "error" else state.subscription_status
        state.subscription_error = error if status == "error" else state.subscription_error
        await self._set_quality(state, quality, error or status,
                                legacy_status=status, error=error)

    async def process_frame(self, frame: bytes | str) -> KlineUpdate | None:
        """Procesa ack JSON o un frame real binario decodificado por Protobuf."""
        if isinstance(frame, str):
            try:
                message = json.loads(frame)
            except json.JSONDecodeError:
                return None
            if not isinstance(message, dict):
                return None
            if str(message.get("msg", "")).upper() == "PONG":
                self._pong_event.set()
                return None
            if str(message.get("method", "")).upper() == "PING":
                if self._active_ws is not None:
                    await self._active_ws.send(json.dumps({"method": "PONG"}))
                return None
            if "code" in message and "msg" in message:
                text = str(message.get("msg", ""))
                code = message.get("code")
                matched = [symbol for channel, symbol in self._channel_to_symbol.items()
                           if channel == text or channel in text]
                if code in (0, "0"):
                    for symbol in matched:
                        state = self.states[symbol]
                        state.subscription_status = "acknowledged"
                        state.subscription_ack_id = message.get("id") if isinstance(message.get("id"), int) else None
                        state.subscription_ack_at_utc = utc_now()
                        state.subscription_error = None
                        await self._record_event("subscription_acknowledged", symbol=symbol,
                                                 details={"ack_id": state.subscription_ack_id,
                                                          "channel": text})
                else:
                    error = text or f"error de suscripción MEXC ({code})"
                    self.last_connection_error = error
                    for symbol in matched:
                        state = self.states[symbol]
                        state.subscription_status = "rejected"
                        state.subscription_error = error
                        await self._set_quality(state, "DISCONNECTED", "suscripcion_rechazada",
                                                legacy_status="error", error=error)
                        await self._record_event("subscription_rejected", symbol=symbol,
                                                 details={"code": code, "message": error})
                    if not matched:
                        await self._record_event("subscription_error", details={"code": code,
                                                                                "message": error})
            return None

        try:
            update = decode_kline_frame(frame)
        except MarketDataError as exc:
            LOGGER.warning("Frame MEXC inválido: %s", exc)
            return None
        state = self.states.get(update.symbol)
        expected_channel = self.channel_for(update.symbol)
        if state is None or update.channel != expected_channel:
            LOGGER.warning("Mensaje de canal no suscrito ignorado: %s", update.channel)
            return None

        now_utc = datetime.now(timezone.utc).timestamp()
        event_age = now_utc - update.exchange_time_ms / 1000
        if event_age > self.max_event_age_seconds:
            reason = f"evento_atrasado_{event_age:.1f}s"
            state.event_lag_seconds = event_age
            await self._set_quality(state, "STALE", reason, legacy_status="stale",
                                    error=reason)
            return None
        if event_age < -self.future_clock_skew_seconds:
            state.last_error = f"timestamp futuro ({-event_age:.1f}s)"
            return None
        if state._last_exchange_time_ms is not None and update.exchange_time_ms < state._last_exchange_time_ms:
            state.last_error = "evento fuera de orden"
            return None
        async with self._candle_lock:
            current_candle = self._open_candles.get(update.symbol)
            if current_candle and update.window_start < _epoch_seconds(current_candle["timestamp"]):
                state.last_error = "vela fuera de orden"
                return None
        now_mono = time.monotonic()
        received_at = utc_now()
        previous_receive = state._last_receive_monotonic
        if previous_receive is not None:
            interval = max(0.0, now_mono - previous_receive)
            if interval > 0:
                state._interval_samples.append(interval)
                samples = tuple(state._interval_samples)
                state.last_interval_seconds = interval
                state.average_interval_seconds = statistics.fmean(samples)
                state.median_interval_seconds = statistics.median(samples)
                state.p95_interval_seconds = _percentile(samples, 0.95)
                state.p99_interval_seconds = _percentile(samples, 0.99)
                state.max_interval_seconds = max(samples)
        if state._last_kline_window_start == update.window_start and state._last_kline_volume is not None:
            state.last_volume_delta = max(0.0, update.volume - state._last_kline_volume)
            if state.last_volume_delta > 0:
                state.market_activity_confirmed = True
        elif update.volume > 0:
            state.last_volume_delta = update.volume
            state.market_activity_confirmed = True
        state._last_kline_window_start = update.window_start
        state._last_kline_volume = update.volume
        state._update_times.append(now_mono)
        while state._update_times and now_mono - state._update_times[0] > 60:
            state._update_times.popleft()
        if len(state._update_times) > 1:
            duration = state._update_times[-1] - state._update_times[0]
            state.updates_per_second = (len(state._update_times) - 1) / duration if duration > 0 else 0.0
        else:
            state.updates_per_second = 0.0
        state.update_count_window = len(state._update_times)
        state.last_price = update.price
        state.last_update_utc = update.exchange_time_utc
        state.received_at_utc = received_at
        state.event_lag_seconds = event_age
        state._last_receive_monotonic = now_mono
        state.transport_connected = self._socket_connected or state.transport_connected
        if state.subscription_status == "not_subscribed":
            # El stream de datos confirma recepción aunque el protocolo no haya
            # enviado un ACK identificable para el canal.
            state.subscription_status = "confirmed_by_data"
        state.last_error = None
        state._last_exchange_time_ms = update.exchange_time_ms
        self.connection_status = "connected"
        self._session_valid_updates += 1
        await self._set_quality(state, "FRESH", "actualizacion_reciente")
        details = state.as_dict()
        details.update({
            "feed": "MEXC Spot WebSocket K-line",
            "interval": update.interval,
            "window_start": update.window_start,
            "window_end": update.window_end,
            "exchange_time_utc": update.exchange_time_utc,
        })
        async with self._candle_lock:
            current_candle = self._open_candles.get(update.symbol)
            if current_candle and update.window_start < _epoch_seconds(current_candle["timestamp"]):
                state.last_error = "vela fuera de orden"
                return None
            candle_updates = []
            if current_candle and update.window_start > _epoch_seconds(current_candle["timestamp"]):
                closed_update = (
                    update.symbol, WS_INTERVAL, current_candle["timestamp"],
                    current_candle["open"], current_candle["high"], current_candle["low"],
                    current_candle["close"], current_candle["volume"], True,
                )
                candle_updates.append(closed_update)
                self._pending_closed_candles.add((update.symbol, current_candle["timestamp"]))
            candle_timestamp = _utc_from_milliseconds(update.window_start * 1000)
            current_candle = {
                "symbol": update.symbol, "interval": WS_INTERVAL,
                "timestamp": candle_timestamp, "open": update.opening_price,
                "high": update.high_price, "low": update.low_price,
                "close": update.price, "volume": update.volume, "closed": 0,
            }
            self._open_candles[update.symbol] = current_candle
            candle_updates.append((
                update.symbol, WS_INTERVAL, candle_timestamp, update.opening_price,
                update.high_price, update.low_price, update.price, update.volume, False,
            ))
            item = (update.symbol, update.price, update.exchange_time_utc, received_at, details,
                    candle_updates)
            if self._persistence_queue is not None:
                try:
                    self._persistence_queue.put_nowait(item)
                except asyncio.QueueFull:
                    for candle in candle_updates:
                        if candle[8]:
                            self._pending_closed_candles.discard((candle[0], candle[2]))
                    state.persistence_error = "cola SQLite llena; actualización descartada"
                    LOGGER.error("Cola SQLite llena para %s", update.symbol)
                return update

        await self._persist_market_item(item)
        return update

    async def _persist_market_item(self, item) -> None:
        symbol, price, timestamp, received_at, details, candle_updates = item
        state = self.states.get(symbol)
        try:
            await asyncio.to_thread(
                self.database.record_market_update, symbol, price,
                timestamp=timestamp, received_at=received_at, details=details,
                persist_status=False,
            )
            for candle in candle_updates:
                async with self._candle_lock:
                    try:
                        await asyncio.to_thread(
                            self.database.add_candle, *candle[:8], closed=candle[8],
                            source="MEXC_SPOT_WS",
                        )
                    except Exception as e:
                        # Ignorar silenciosamente si intenta modificar una vela ya cerrada
                        if "no se puede modificar una vela cerrada" in str(e):
                            pass
                        else:
                            raise e
                    finally:
                        if candle[8]:
                            self._pending_closed_candles.discard((candle[0], candle[2]))
            if state:
                state.persistence_error = None
        except Exception as exc:
            if state:
                state.persistence_error = f"SQLite: {exc}"
                state.last_error = state.persistence_error
            LOGGER.exception("Error SQLite al persistir %s", symbol)

    async def persist_historical_candles(self, symbol: str,
                                         candles: list[dict[str, Any]]) -> tuple[int, int, int]:
        """Inserta un lote REST evitando velas administradas por el WebSocket.

        Devuelve (insertadas, duplicadas, protegidas). REST nunca promueve ni
        actualiza una fila existente, incluso si esa fila sigue abierta.
        """
        normalized_symbol = symbol.upper()
        async with self._candle_lock:
            protected = {
                (normalized_symbol, self._open_candles[normalized_symbol]["timestamp"]),
            } if normalized_symbol in self._open_candles else set()
            protected.update(key for key in self._pending_closed_candles
                             if key[0] == normalized_symbol)
            candidates = []
            protected_count = 0
            for candle in candles:
                key = (normalized_symbol, candle["timestamp"])
                if key in protected:
                    protected_count += 1
                else:
                    candidates.append(candle)
            if not candidates:
                return 0, 0, protected_count
            inserted, duplicates = await asyncio.to_thread(
                self.database.add_historical_candles, normalized_symbol, candidates,
                interval=WS_INTERVAL,
            )
            return inserted, duplicates, protected_count

    async def _writer_loop(self) -> None:
        assert self._persistence_queue is not None
        while True:
            item = await self._persistence_queue.get()
            try:
                await self._persist_market_item(item)
            finally:
                self._persistence_queue.task_done()

    async def _start_writer(self) -> None:
        self._persistence_queue = asyncio.Queue(maxsize=self.persistence_queue_size)
        self._writer_task = asyncio.create_task(self._writer_loop())

    async def _stop_writer(self) -> None:
        if self._persistence_queue is not None:
            await self._persistence_queue.join()
        if self._writer_task is not None:
            self._writer_task.cancel()
            await asyncio.gather(self._writer_task, return_exceptions=True)
        self._writer_task = None
        self._persistence_queue = None

    async def mark_stale_symbols(self, *, now_monotonic: float | None = None) -> None:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        for state in self.states.values():
            if state.subscription_status == "rejected":
                continue
            last = state._last_receive_monotonic
            age = None if last is None else max(0.0, now - last)
            state.last_update_age_seconds = age
            if not self._socket_connected:
                quality, reason, legacy = "DISCONNECTED", "websocket_desconectado", "disconnected"
            elif last is None:
                quality, reason, legacy = "STALE", "esperando_primera_actualizacion", "waiting_for_first_data"
            elif age is not None and age <= self.stale_after_seconds:
                quality, reason, legacy = "FRESH", "actualizacion_reciente", "connected"
            else:
                baseline = tuple(state._interval_samples)
                low_activity_limit = (max(self.stale_after_seconds, state.p95_interval_seconds * 1.5)
                                      if len(baseline) >= self.adaptive_min_intervals
                                      and state.p95_interval_seconds is not None else None)
                if (low_activity_limit is not None and age is not None
                        and age <= low_activity_limit and state.market_activity_confirmed):
                    quality, reason, legacy = "LOW_ACTIVITY", "intervalo_largo_con_actividad_confirmada", "low_activity"
                else:
                    quality, reason, legacy = "STALE", "sin_actualizacion_dentro_del_limite", "stale"
            await self._set_quality(state, quality, reason, legacy_status=legacy)
        if now - self._last_summary_monotonic >= self.status_summary_interval_seconds:
            self._last_summary_monotonic = now
            counts = {quality: 0 for quality in DATA_QUALITY_STATES}
            for state in self.states.values():
                counts[state.data_quality_status] = counts.get(state.data_quality_status, 0) + 1
            await self._record_event("market_data_summary", details={
                "connection_status": self.connection_status,
                "transport_connected": self._socket_connected,
                "symbol_count": len(self.states), "quality_counts": counts,
                "valid_updates_session": self._session_valid_updates,
            })

    async def _mark_all_disconnected(self, error: str) -> None:
        self._socket_connected = False
        self.last_disconnected_at_utc = utc_now()
        self.last_disconnect_reason = error
        for state in self.states.values():
            state.transport_connected = False
            # mach_absolute_time no cuenta suspensión; los contadores previos
            # no son válidos tras desconexión/reconexión.
            state._last_receive_monotonic = None
            state._update_times.clear()
            state._interval_samples.clear()
            state._last_kline_window_start = None
            state._last_kline_volume = None
            state.updates_per_second = 0.0
            state.update_count_window = 0
            state.last_interval_seconds = None
            state.average_interval_seconds = None
            state.median_interval_seconds = None
            state.p95_interval_seconds = None
            state.p99_interval_seconds = None
            state.max_interval_seconds = None
            state.market_activity_confirmed = False
            state.last_update_age_seconds = None
            await self._set_quality(state, "DISCONNECTED", "websocket_desconectado",
                                    legacy_status="disconnected", error=error)
        await self._record_event("websocket_disconnected", details={"reason": error})

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval_seconds)
            self._pong_event.clear()
            await ws.send(json.dumps({"method": "PING"}))
            try:
                await asyncio.wait_for(self._pong_event.wait(), self.heartbeat_timeout_seconds)
            except TimeoutError as exc:
                raise ConnectionError("timeout esperando PONG de MEXC") from exc

    async def _stale_monitor(self, ws) -> None:
        while True:
            await asyncio.sleep(min(1.0, self.stale_after_seconds / 2))
            if await self._check_for_suspend():
                raise SystemSuspendDetected("suspensión o discontinuidad del reloj; sesión invalidada")
            await self.mark_stale_symbols()

    async def _read_loop(self, ws) -> None:
        async for frame in ws:
            await self.process_frame(frame)
        raise ConnectionError("WebSocket MEXC terminó sin cierre solicitado")

    async def _connector(self):
        if self.websocket_connector is not None:
            return self.websocket_connector(MEXC_WS, ping_interval=None,
                                            open_timeout=15, close_timeout=5)
        try:
            from websockets.asyncio.client import connect
        except ImportError as exc:
            raise MarketDataError(
                "Falta websockets; instale las dependencias declaradas en requirements.txt"
            ) from exc
        return connect(MEXC_WS, ping_interval=None, open_timeout=15, close_timeout=5)

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Descubre el universo una vez; las reconexiones usan su caché validada."""
        self.database.initialize()
        stop_event = stop_event or asyncio.Event()
        attempt = 0
        self.connection_status = "starting"
        while not stop_event.is_set():
            try:
                if self._pending_symbols is not None:
                    self._install_symbols(self._pending_symbols)
                    self._pending_symbols = None
                    self._universe_refresh_event.clear()
                    await self._record_event("market_universe_refreshed", details={
                        "symbols_count": len(self.symbols),
                        "symbols": list(self.symbols),
                    })
                if not self.symbols:
                    await self.discover_symbols()
                if self._universe_refresh_task is None:
                    self._universe_refresh_task = asyncio.create_task(
                        self._refresh_universe(stop_event), name="quantlab-market-universe-refresh",
                    )
                if len(self.symbols) > MAX_WS_SUBSCRIPTIONS:
                    raise MarketDataError("se excedió el límite de 30 suscripciones por conexión")
                async with await self._connector() as ws:
                    self._active_ws = ws
                    was_reconnect = self._ever_connected
                    self.connection_count += 1
                    if was_reconnect:
                        self.reconnect_count += 1
                    self._ever_connected = True
                    self.session_id = str(uuid.uuid4())
                    self._socket_connected = True
                    self.last_connected_at_utc = utc_now()
                    self._last_clock_sample = (time.time(), time.monotonic())
                    self._session_valid_updates = 0
                    self.connection_status = "subscribed"
                    self.last_connection_error = None
                    await self._record_event("websocket_connected", details={
                        "reconnect": was_reconnect, "connection_number": self.connection_count,
                        "symbols_count": len(self.symbols),
                    })
                    for state in self.states.values():
                        state.session_id = self.session_id
                        state.transport_connected = True
                        state.subscription_status = "pending"
                        state.last_error = None
                        state.subscription_error = None
                        await self._set_quality(state, "STALE", "esperando_ack_y_datos",
                                                legacy_status="subscribed")
                    await ws.send(json.dumps(self.subscription_payload()))
                    await self._record_event("subscriptions_sent", details={
                        "symbols": list(self.symbols), "count": len(self.symbols),
                    })
                    if was_reconnect and self._reconnect_handler is not None:
                        try:
                            self._reconnect_handler(list(self.symbols))
                        except Exception:
                            LOGGER.exception("No se pudo solicitar reconciliación histórica tras reconectar")
                    self._pong_event.clear()
                    await self._start_writer()
                    attempt = 0
                    reader = asyncio.create_task(self._read_loop(ws))
                    heartbeat = asyncio.create_task(self._heartbeat(ws))
                    stale_monitor = asyncio.create_task(self._stale_monitor(ws))
                    stopper = asyncio.create_task(stop_event.wait())
                    universe_change = asyncio.create_task(self._universe_refresh_event.wait())
                    tasks = {reader, heartbeat, stale_monitor, stopper, universe_change}
                    try:
                        done, _ = await asyncio.wait(
                            tasks, return_when=asyncio.FIRST_COMPLETED,
                        )
                        if stopper in done and stop_event.is_set():
                            await ws.close()
                        elif universe_change in done and self._pending_symbols is not None:
                            await ws.close()
                            raise MarketUniverseChanged("universo Spot validado; se renueva la suscripción")
                        else:
                            for task in done:
                                exc = task.exception() if not task.cancelled() else None
                                if exc:
                                    raise exc
                            raise ConnectionError("tarea de conexión terminó inesperadamente")
                    finally:
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        await self._stop_writer()
                    self.connection_status = "stopped"
                    self._active_ws = None
                    self._socket_connected = False
                    break
            except asyncio.CancelledError:
                await self._stop_writer()
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                self.connection_status = "reconnecting"
                self.last_connection_error = message
                LOGGER.exception("Market Data Engine; se intentará reconectar")
                if not isinstance(exc, SystemSuspendDetected):
                    await self._mark_all_disconnected(message)
                self._active_ws = None
                attempt += 1
                delay = min(60.0, 2 ** min(attempt - 1, 6))
                delay *= random.uniform(0.8, 1.2)
                await self._record_event("reconnect_scheduled", details={
                    "attempt": attempt, "delay_seconds": delay, "reason": message,
                })
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
        if stop_event.is_set():
            await self._stop_universe_refresh()
            await self._stop_writer()
            self.connection_status = "stopped"
            self._active_ws = None
            self._socket_connected = False
            self.last_disconnected_at_utc = utc_now()
            self.last_disconnect_reason = "stop_solicitado"
            for state in self.states.values():
                state.transport_connected = False
                await self._set_quality(state, "DISCONNECTED", "stop_solicitado",
                                        legacy_status="stopped")
            await self._record_event("websocket_stopped", details={"reason": "stop_solicitado"})
        else:
            await self._stop_universe_refresh()

