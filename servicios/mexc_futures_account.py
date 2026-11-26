"""Cliente de solo lectura para saldo MEXC Futures LIVE.

Este módulo llama únicamente a GET /api/v1/private/account/asset/USDT.
No incluye métodos de órdenes, transferencias, apalancamiento ni cancelación.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from typing import Any, Callable

from comun.configuracion import load_project_env


BASE_URL = "https://api.mexc.com"
BALANCE_PATH = "/api/v1/private/account/asset/USDT"


class MexcFuturesError(Exception):
    """Fallo de consulta descrito sin incluir headers, firmas o credenciales."""

    def __init__(self, category: str, message: str, *, status_code: int | None = None,
                 exchange_code: int | None = None, exchange_message: str | None = None):
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.exchange_code = exchange_code
        self.exchange_message = exchange_message


def _numeric_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _error_category(code: int | None, http_status: int | None = None) -> tuple[str, str]:
    categories = {
        401: ("authentication_failed", "MEXC rechazó la autenticación"),
        402: ("api_key_expired", "MEXC indica que la API Key expiró"),
        406: ("ip_not_whitelisted", "MEXC rechazó la IP de origen"),
        513: ("timestamp_out_of_range", "MEXC rechazó el timestamp de la solicitud"),
        701: ("account_read_permission_required", "La API Key requiere permiso de lectura de cuenta"),
        703: ("trade_read_permission_required", "MEXC requiere permiso de lectura de trading"),
    }
    if code in categories:
        return categories[code]
    if http_status == 401:
        return "authentication_failed", "MEXC rechazó la autenticación"
    if http_status == 403:
        return "permission_or_access_denied", "MEXC denegó el acceso"
    if http_status == 429:
        return "rate_limited", "MEXC limitó temporalmente la consulta"
    return "exchange_error", "MEXC no confirmó la consulta de saldo"


def _exchange_error_fields(raw: bytes, *, access_key: str, secret_key: str) -> tuple[int | None, str | None]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        code = _numeric_code(payload.get("code"))
        original = payload.get("message") or payload.get("msg") or payload.get("detail")
        if original is None:
            original = raw.decode("utf-8", errors="replace")
    else:
        code = None
        original = raw.decode("utf-8", errors="replace")
    message = str(original).strip()[:500] or None
    if message:
        for sensitive in (access_key, secret_key):
            if sensitive:
                message = message.replace(sensitive, "[REDACTED]")
        message = re.sub(
            r"(?i)(api.?key|secret.?key|signature)\s*[:=]\s*[^,;\s]+",
            r"\1=[REDACTED]", message,
        )
    return code, message


def _finite_amount(value: Any, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise MexcFuturesError("invalid_response", f"MEXC respondió un campo inválido: {field}")
    try:
        amount = float(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError, OverflowError) as exc:
        raise MexcFuturesError("invalid_response", f"MEXC respondió un campo inválido: {field}") from exc
    if not math.isfinite(amount):
        raise MexcFuturesError("invalid_response", f"MEXC respondió un campo no finito: {field}")
    return amount


class MexcFuturesAccountClient:
    def __init__(self, *, access_key: str | None = None, secret_key: str | None = None,
                 timeout_seconds: float | None = None,
                 opener: Callable[..., Any] | None = None,
                 clock_ms: Callable[[], int] | None = None):
        load_project_env()
        self._access_key = access_key if access_key is not None else os.getenv("MEXC_ACCESS_KEY", "")
        self._secret_key = secret_key if secret_key is not None else os.getenv("MEXC_SECRET_KEY", "")
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else float(
            os.getenv("MEXC_REQUEST_TIMEOUT_SECONDS", "8")
        )
        if not math.isfinite(self.timeout_seconds) or not 0.1 <= self.timeout_seconds <= 30:
            raise ValueError("MEXC_REQUEST_TIMEOUT_SECONDS debe estar entre 0.1 y 30")
        self._opener = opener or urlopen
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    @property
    def configured(self) -> bool:
        return bool(self._access_key.strip() and self._secret_key.strip())

    def _headers(self) -> dict[str, str]:
        if not self.configured:
            raise MexcFuturesError("not_configured", "Credenciales MEXC no configuradas")
        timestamp_ms = self._clock_ms()
        if isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, int) or timestamp_ms <= 0:
            raise MexcFuturesError("invalid_timestamp", "El reloj debe devolver epoch en milisegundos")
        timestamp = str(timestamp_ms)
        # El endpoint no tiene query parameters: requestParam es cadena vacía.
        message = f"{self._access_key}{timestamp}"
        signature = hmac.new(self._secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()
        return {
            "ApiKey": self._access_key,
            "Request-Time": timestamp,
            "Signature": signature,
            "Content-Type": "application/json",
        }

    def get_usdt_asset(self) -> dict[str, Any]:
        request = Request(BASE_URL + BALANCE_PATH, headers=self._headers(), method="GET")
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
        except HTTPError as exc:
            code, original = _exchange_error_fields(
                exc.read(), access_key=self._access_key, secret_key=self._secret_key,
            )
            category, message = _error_category(code, exc.code)
            raise MexcFuturesError(category, message, status_code=exc.code,
                                   exchange_code=code, exchange_message=original) from None
        except (TimeoutError, URLError, OSError) as exc:
            category = "timeout" if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError) else "connection_error"
            message = "Tiempo de espera agotado consultando MEXC" if category == "timeout" else "No se pudo conectar con MEXC"
            raise MexcFuturesError(category, message) from None

        if status < 200 or status >= 300:
            raise MexcFuturesError("http_error", f"MEXC devolvió HTTP {status}", status_code=status)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MexcFuturesError("invalid_response", "MEXC devolvió una respuesta no válida") from None
        if not isinstance(payload, dict):
            raise MexcFuturesError("invalid_response", "MEXC devolvió una respuesta no válida")
        if payload.get("success") is not True or _numeric_code(payload.get("code")) != 0:
            code, original = _exchange_error_fields(
                raw, access_key=self._access_key, secret_key=self._secret_key,
            )
            category, message = _error_category(code, status)
            raise MexcFuturesError(category, message, status_code=status,
                                   exchange_code=code, exchange_message=original)
        asset = payload.get("data")
        if not isinstance(asset, dict) or asset.get("currency") != "USDT":
            raise MexcFuturesError("invalid_response", "MEXC no devolvió el activo USDT esperado")
        fields = {
            "available_balance": "availableBalance",
            "cash_balance": "cashBalance",
            "equity": "equity",
            "unrealized_pnl": "unrealized",
            "position_margin": "positionMargin",
            "frozen_balance": "frozenBalance",
            "bonus": "bonus",
        }
        result = {key: _finite_amount(asset.get(source), source) for key, source in fields.items()}
        return {
            "environment": "MEXC FUTURES LIVE",
            "currency": "USDT",
            **result,
            "last_updated_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "status": "connected",
        }
