"""Motor determinista de indicadores y señales sobre velas Min1 cerradas.

El módulo no ejecuta órdenes ni consulta LSTM/Ollama. El análisis SQLite se
ejecuta en threads para no competir bloqueando el loop del MarketDataEngine.
"""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from comun.base_datos import Database, utc_now
from servicios.risk_manager import RiskManager


LOGGER = logging.getLogger(__name__)
STRATEGY_MODEL = "technical_v1"


@dataclass(frozen=True)
class StrategyConfig:
    sma_period: int = 20
    ema_fast_period: int = 9
    ema_slow_period: int = 21
    rsi_period: int = 14
    volatility_period: int = 20
    momentum_period: int = 10
    buy_rsi_min: float = 50.0
    buy_rsi_max: float = 70.0
    sell_rsi_min: float = 30.0
    sell_rsi_max: float = 50.0
    max_volatility: float = 0.03
    min_buy_momentum: float = 0.0
    max_sell_momentum: float = 0.0

    def __post_init__(self):
        periods = (self.sma_period, self.ema_fast_period, self.ema_slow_period,
                   self.rsi_period, self.volatility_period, self.momentum_period)
        if any(isinstance(period, bool) or not isinstance(period, int) or period < 2
               for period in periods):
            raise ValueError("los periodos de indicadores deben ser enteros >= 2")
        if self.ema_fast_period >= self.ema_slow_period:
            raise ValueError("ema_fast_period debe ser menor que ema_slow_period")
        thresholds = (self.buy_rsi_min, self.buy_rsi_max, self.sell_rsi_min,
                      self.sell_rsi_max, self.max_volatility, self.min_buy_momentum,
                      self.max_sell_momentum)
        try:
            finite_thresholds = all(math.isfinite(value) for value in thresholds)
        except TypeError:
            finite_thresholds = False
        if not finite_thresholds:
            raise ValueError("los umbrales de estrategia deben ser finitos")
        if not (0 <= self.sell_rsi_min <= self.sell_rsi_max <= 100
                and 0 <= self.buy_rsi_min <= self.buy_rsi_max <= 100):
            raise ValueError("rangos RSI deben estar dentro de 0..100")
        if self.max_volatility < 0:
            raise ValueError("max_volatility debe ser no negativo")


@dataclass(frozen=True)
class SignalDecision:
    signal: str
    reason: str
    price: float
    indicators: dict[str, float | None]


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    current = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
    return current


def calculate_indicators(closes: list[float], config: StrategyConfig | None = None) -> dict[str, float | None]:
    """Calcula indicadores usando únicamente cierres hasta el índice actual."""
    config = config or StrategyConfig()
    values = []
    for close in closes:
        if isinstance(close, bool):
            raise ValueError("close debe ser numérico")
        number = float(close)
        if not math.isfinite(number) or number <= 0:
            raise ValueError("cierres deben ser positivos y finitos")
        values.append(number)

    sma = (sum(values[-config.sma_period:]) / config.sma_period
           if len(values) >= config.sma_period else None)
    ema_fast = _ema(values, config.ema_fast_period)
    ema_slow = _ema(values, config.ema_slow_period)

    rsi = None
    if len(values) >= config.rsi_period + 1:
        deltas = [right - left for left, right in zip(values, values[1:])]
        gains = [max(delta, 0.0) for delta in deltas]
        losses = [max(-delta, 0.0) for delta in deltas]
        avg_gain = sum(gains[:config.rsi_period]) / config.rsi_period
        avg_loss = sum(losses[:config.rsi_period]) / config.rsi_period
        for index in range(config.rsi_period, len(deltas)):
            avg_gain = ((avg_gain * (config.rsi_period - 1)) + gains[index]) / config.rsi_period
            avg_loss = ((avg_loss * (config.rsi_period - 1)) + losses[index]) / config.rsi_period
        if avg_gain == 0 and avg_loss == 0:
            rsi = 50.0
        elif avg_loss == 0:
            rsi = 100.0
        elif avg_gain == 0:
            rsi = 0.0
        else:
            rsi = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    volatility = None
    required_returns = config.volatility_period
    if len(values) >= required_returns + 1:
        tail = values[-(required_returns + 1):]
        returns = [right / left - 1.0 for left, right in zip(tail, tail[1:])]
        volatility = statistics.pstdev(returns)

    momentum = None
    if len(values) >= config.momentum_period + 1:
        momentum = values[-1] / values[-(config.momentum_period + 1)] - 1.0

    result = {
        "sma_20": sma,
        "ema_9": ema_fast,
        "ema_21": ema_slow,
        "rsi_14": rsi,
        "historical_volatility_20": volatility,
        "momentum_10": momentum,
    }
    if any(value is not None and not math.isfinite(value) for value in result.values()):
        raise ValueError("overflow en cálculo de indicadores")
    return result


def evaluate_signal(closes: list[float], config: StrategyConfig | None = None) -> SignalDecision:
    """Evalúa cruces EMA con filtros SMA, RSI, volatilidad y momentum."""
    config = config or StrategyConfig()
    current = calculate_indicators(closes, config)
    price = float(closes[-1]) if closes else 0.0
    fields = (current["sma_20"], current["ema_9"], current["ema_21"],
              current["rsi_14"], current["historical_volatility_20"], current["momentum_10"])
    minimum = max(config.sma_period, config.ema_slow_period,
                  config.rsi_period + 1, config.volatility_period + 1,
                  config.momentum_period + 1) + 1  # barra anterior necesaria para detectar cruce
    if len(closes) < minimum or any(value is None for value in fields):
        return SignalDecision("HOLD", f"historial_insuficiente: se requieren {minimum} cierres",
                              price, current)

    previous = calculate_indicators(closes[:-1], config)
    crossed_up = previous["ema_9"] <= previous["ema_21"] and current["ema_9"] > current["ema_21"]
    crossed_down = previous["ema_9"] >= previous["ema_21"] and current["ema_9"] < current["ema_21"]
    volatility = current["historical_volatility_20"]
    rsi = current["rsi_14"]
    momentum = current["momentum_10"]

    if volatility > config.max_volatility:
        return SignalDecision("HOLD", "filtro_volatilidad_supera_maximo", price, current)
    if (crossed_up and price > current["sma_20"]
            and config.buy_rsi_min <= rsi <= config.buy_rsi_max
            and momentum > config.min_buy_momentum):
        return SignalDecision("BUY", "cruce_ema_alcista_confirmado_por_sma_rsi_momentum", price, current)
    if (crossed_down and price < current["sma_20"]
            and config.sell_rsi_min <= rsi <= config.sell_rsi_max
            and momentum < config.max_sell_momentum):
        return SignalDecision("SELL", "cruce_ema_bajista_confirmado_por_sma_rsi_momentum", price, current)
    return SignalDecision("HOLD", "sin_cruce_y_confirmacion_suficiente", price, current)


class SignalEngine:
    """Analiza el último Min1 cerrado de cada activo conectado y fresco."""

    def __init__(self, database: Database, *, config: StrategyConfig | None = None,
                 analysis_interval_seconds: float = 1.0,
                 max_quote_age_seconds: float = 10.0,
                 max_candle_age_seconds: float = 120.0,
                 history_limit: int = 500,
                 concurrency: int = 8,
                 risk_metrics_interval_seconds: float = 10.0,
                 risk_manager: RiskManager | None = None):
        for name, value in (("analysis_interval_seconds", analysis_interval_seconds),
                             ("max_quote_age_seconds", max_quote_age_seconds),
                             ("max_candle_age_seconds", max_candle_age_seconds),
                             ("risk_metrics_interval_seconds", risk_metrics_interval_seconds)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} debe ser finito y positivo")
        self.database = database
        self.risk_manager = risk_manager or RiskManager(database)
        self._alpaca_risk_evaluator: Callable[..., dict[str, Any]] | None = None
        self.config = config or StrategyConfig()
        self.analysis_interval_seconds = analysis_interval_seconds
        self.max_quote_age_seconds = max_quote_age_seconds
        self.max_candle_age_seconds = max_candle_age_seconds
        self.history_limit = history_limit
        self.concurrency = concurrency
        self.risk_metrics_interval_seconds = risk_metrics_interval_seconds
        if not 1 <= history_limit <= 5000 or concurrency < 1:
            raise ValueError("history_limit debe estar en 1..5000 y concurrency >= 1")
        self._last_metrics_refresh_monotonic = 0.0
        self.state = "stopped"
        self.last_cycle_utc: str | None = None
        self.last_errors: dict[str, str] = {}
        self.last_results: dict[str, dict[str, Any]] = {}

    def set_alpaca_risk_evaluator(self, evaluator: Callable[..., dict[str, Any]] | None) -> None:
        """Attach Alpaca authorization without replacing local Paper risk.

        This callback writes decisions to Alpaca's separate ledger. It does not
        start the Alpaca executor and is safe to keep configured while execution
        is disabled.
        """
        if evaluator is not None and not callable(evaluator):
            raise ValueError("evaluator debe ser callable o None")
        self._alpaca_risk_evaluator = evaluator

    def set_risk_evaluator(self, evaluator: Callable[..., dict[str, Any]] | None) -> None:
        """Backward-compatible alias for the explicitly separate Alpaca path."""
        self.set_alpaca_risk_evaluator(evaluator)

    def _analyze_symbol(self, symbol: str, market_state: dict[str, Any],
                        now: datetime) -> dict[str, Any] | None:
        quality = market_state.get("data_quality_status")
        # Compatibilidad con estados antiguos: solo se aceptan como FRESH si
        # conservan la marca connected que ya requería Signal Engine.
        if quality is not None and quality != "FRESH":
            return None
        if quality is None and not (
            market_state.get("connected") is True
            and market_state.get("status") == "connected"
        ):
            return None
        if market_state.get("connected") is not True:
            return None
        market_timestamp = market_state.get("last_update_utc")
        if not market_timestamp:
            return None
        try:
            market_time = datetime.fromisoformat(market_timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None
        market_age = (now - market_time).total_seconds()
        if market_age < -5 or market_age > self.max_quote_age_seconds:
            return None

        candles = self.database.get_candles(symbol, "Min1", closed_only=True,
                                            limit=self.history_limit)
        if not candles:
            return None
        last = candles[-1]
        candle_time = datetime.fromisoformat(last["timestamp"].replace("Z", "+00:00")).astimezone(timezone.utc)
        candle_close_time = candle_time.timestamp() + 60
        candle_age = now.timestamp() - candle_close_time
        if candle_age < -5 or candle_age > self.max_candle_age_seconds:
            return None

        closes = [float(row["close"]) for row in candles]
        decision = evaluate_signal(closes, self.config)
        required = max(self.config.sma_period, self.config.ema_slow_period,
                       self.config.rsi_period + 1, self.config.volatility_period + 1,
                       self.config.momentum_period + 1) + 1
        if len(candles) >= required:
            recent = candles[-required:]
            timestamps = [datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                          for row in recent]
            if any(right - left != 60 for left, right in zip(timestamps, timestamps[1:])):
                decision = SignalDecision("HOLD", "historial_minuto_con_huecos", decision.price,
                                          decision.indicators)

        candle_end = datetime.fromtimestamp(candle_close_time, timezone.utc).isoformat().replace("+00:00", "Z")
        generated_at = now.isoformat().replace("+00:00", "Z")
        details = {
            "strategy": STRATEGY_MODEL,
            "interval": "Min1",
            "candle_timestamp": candle_end,
            "generated_at_utc": generated_at,
            "price": decision.price,
            "indicators": decision.indicators,
            "reason": decision.reason,
            "rules": asdict(self.config),
        }
        signal_id = self.database.add_signal_once(
            symbol, decision.signal, model=STRATEGY_MODEL,
            candle_timestamp=candle_end, details=details,
        )
        duplicate_signal = signal_id is None
        if signal_id is None:
            saved_signal = self.database.get_signal_for_candle(symbol, STRATEGY_MODEL, candle_end)
            signal_id = saved_signal["id"] if saved_signal else None
        risk_result = None
        alpaca_risk_result = None
        if signal_id is not None and decision.signal in {"BUY", "SELL"}:
            evaluator = self._alpaca_risk_evaluator
            if evaluator is not None:
                # With the Alpaca authorization path enabled, actionable
                # decisions belong exclusively to its external ledger. Do not
                # create a parallel local Paper authorization for this signal.
                try:
                    alpaca_risk_result = evaluator(signal_id, now=now)
                except Exception as exc:
                    LOGGER.exception("Falló la evaluación de riesgo Alpaca para %s", symbol)
                    alpaca_risk_result = {
                        "decision": "ERROR", "reason": "alpaca_risk_evaluation_failed",
                        "error_type": type(exc).__name__,
                    }
            else:
                # The existing local Paper flow remains the default when the
                # separate Alpaca authorization feature is disabled.
                try:
                    risk_result = self.risk_manager.evaluate_signal(signal_id, now=now)
                except Exception as exc:
                    LOGGER.exception("Falló la evaluación de riesgo local para %s", symbol)
                    risk_result = {"decision": "ERROR", "reason": "local_risk_evaluation_failed",
                                   "error_type": type(exc).__name__}
        return {
            "symbol": symbol,
            "signal": decision.signal,
            "reason": decision.reason,
            "price": decision.price,
            "indicators": decision.indicators,
            "candle_timestamp": candle_end,
            "signal_id": signal_id,
            "duplicate": duplicate_signal,
            "risk_decision": risk_result,
            "alpaca_risk_decision": alpaca_risk_result,
        }

    async def analyze_once(self, symbols: list[str],
                           market_states: dict[str, dict[str, Any]], *,
                           now: datetime | None = None) -> dict[str, dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now debe incluir zona horaria")
        current = current.astimezone(timezone.utc)
        semaphore = asyncio.Semaphore(self.concurrency)
        self.last_errors = {}

        async def analyze(symbol: str):
            async with semaphore:
                try:
                    result = await asyncio.to_thread(
                        self._analyze_symbol, symbol, market_states.get(symbol, {}), current,
                    )
                    if result is not None:
                        self.last_results[symbol] = result
                except Exception as exc:
                    self.last_errors[symbol] = f"{type(exc).__name__}: {exc}"
                    LOGGER.exception("Error analizando %s", symbol)

        await asyncio.gather(*(analyze(symbol) for symbol in symbols))
        self.last_cycle_utc = current.isoformat().replace("+00:00", "Z")
        return {symbol: self.last_results[symbol] for symbol in symbols if symbol in self.last_results}

    async def run_forever(self, market_data_engine, stop_event: asyncio.Event,
                          enabled_event: asyncio.Event | None = None) -> None:
        """Ciclo continuo cooperativo; `enabled_event` permite pausar análisis."""
        if enabled_event is None:
            enabled_event = asyncio.Event()
            enabled_event.set()
        self.state = "running"
        try:
            while not stop_event.is_set():
                if not enabled_event.is_set():
                    self.state = "paused"
                await enabled_event.wait()
                if stop_event.is_set():
                    break
                self.state = "running"
                if (time.monotonic() - self._last_metrics_refresh_monotonic
                        >= self.risk_metrics_interval_seconds):
                    try:
                        await asyncio.to_thread(self.risk_manager.refresh_metrics)
                    except Exception as exc:
                        self.last_errors["__risk_metrics__"] = f"{type(exc).__name__}: {exc}"
                        LOGGER.exception("Error actualizando métricas de riesgo")
                    self._last_metrics_refresh_monotonic = time.monotonic()
                snapshot = market_data_engine.status_snapshot()
                symbols = snapshot.get("symbols_subscribed", [])
                try:
                    selections = await asyncio.to_thread(self.database.get_market_selection)
                    selected = [row["symbol"] for row in selections if row["selected"]]
                    if selected:
                        symbols = selected
                    await self.analyze_once(symbols, snapshot.get("symbols", {}))
                except Exception as exc:
                    self.last_errors["__engine__"] = f"{type(exc).__name__}: {exc}"
                    LOGGER.exception("Error en ciclo de análisis")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.analysis_interval_seconds)
                except TimeoutError:
                    pass
        finally:
            self.state = "stopped"

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "strategy": STRATEGY_MODEL,
            "last_cycle_utc": self.last_cycle_utc,
            "last_errors": dict(self.last_errors),
            "last_results": dict(self.last_results),
        }
