"""Adaptador Alpaca Paper con host fijo y ledger de órdenes separado.

Las lecturas públicas de este adaptador son GET exclusivamente; la única
mutación de broker es una orden de límite IOC al host Paper fijado abajo.
"""
from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx


ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"
ALPACA_CRYPTO_DATA_BASE_URL = "https://data.alpaca.markets"
ALPACA_RISK_CAPITAL_USD = 50_000.0
MEXC_TO_ALPACA_SYMBOLS: dict[str, str] = {
    # Lista explícita cotejada contra MEXC Spot y el catálogo Crypto de Alpaca.
    # Solo se equipara el mismo ticker base. No se deriva quitando sufijos ni
    # se convierte USDT a USD; Alpaca se usa para precio y riesgo en USD.
    "BTCUSDT": "BTC/USD",
    "ETHUSDT": "ETH/USD",
    "SOLUSDT": "SOL/USD",
    "DOGEUSDT": "DOGE/USD",
    "AVAXUSDT": "AVAX/USD",
    "BCHUSDT": "BCH/USD",
    "ADAUSDT": "ADA/USD",
    "HYPEUSDT": "HYPE/USD",
    "LINKUSDT": "LINK/USD",
    "LTCUSDT": "LTC/USD",
    "PEPEUSDT": "PEPE/USD",
    "UNIUSDT": "UNI/USD",
    "XRPUSDT": "XRP/USD",
}
ALPACA_TO_MEXC_SYMBOLS = {value: key for key, value in MEXC_TO_ALPACA_SYMBOLS.items()}


class AlpacaAdapterError(RuntimeError):
    """Fallo de consulta con detalle seguro, sin incluir headers ni credenciales."""

    def __init__(self, category: str, *, status_code: int | None = None,
                 upstream_code: str | int | None = None,
                 upstream_message: str | None = None):
        self.category = category
        self.status_code = status_code
        self.upstream_code = upstream_code
        self.upstream_message = _safe_provider_message(upstream_message)
        super().__init__(category)

    @property
    def http_status(self) -> int:
        if self.category == "not_configured":
            return 503
        if self.category == "authentication_or_permission":
            return 502
        if self.category == "rate_limited":
            return 503
        return 502


_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)\b(api[-_ ]?key|secret|token|authorization|password)\b"
    r"(\s*[:=]\s*|\s+)[^\s,;]+"
)


def _safe_provider_message(value: Any) -> str | None:
    """Return only a short, redacted provider message suitable for API/UI."""
    if not isinstance(value, str):
        return None
    message = " ".join(value.split())
    if not message:
        return None
    message = _SENSITIVE_VALUE_RE.sub(r"\1\2[redactado]", message)
    return message[:240]


def _provider_error_fields(response: httpx.Response) -> tuple[str | int | None, str | None]:
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    code = payload.get("code")
    if isinstance(code, bool) or not isinstance(code, (str, int)):
        code = None
    if isinstance(code, str):
        code = _safe_provider_message(code[:80])
    return code, _safe_provider_message(payload.get("message"))


def _number(value: Any, *, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


class AlpacaPaperAdapter:
    """Consulta account, activos crypto, posiciones, órdenes y fills desde Paper."""

    def __init__(self, *, api_key: str | None = None, secret_key: str | None = None,
                 timeout_seconds: float = 8.0, client: httpx.Client | None = None,
                 data_client: httpx.Client | None = None):
        if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds debe ser positivo y finito")
        self._api_key = api_key
        self._secret_key = secret_key
        self.timeout_seconds = timeout_seconds
        self._client = client
        self._data_client = data_client
        self._owns_client = client is None
        self._owns_data_client = data_client is None

    @property
    def configured(self) -> bool:
        key = self._api_key if self._api_key is not None else os.getenv("APCA_API_KEY_ID")
        secret = self._secret_key if self._secret_key is not None else os.getenv("APCA_API_SECRET_KEY")
        return bool(key and secret)

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None
        if self._owns_data_client and self._data_client is not None:
            self._data_client.close()
            self._data_client = None

    def _http_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        key = self._api_key if self._api_key is not None else os.getenv("APCA_API_KEY_ID")
        secret = self._secret_key if self._secret_key is not None else os.getenv("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise AlpacaAdapterError("not_configured")
        # Host fijo: no se permite configurar LIVE mediante variables de entorno.
        self._client = httpx.Client(
            base_url=ALPACA_PAPER_BASE_URL,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                     "Accept": "application/json"},
            timeout=httpx.Timeout(self.timeout_seconds),
            follow_redirects=False,
        )
        return self._client

    def _crypto_data_client(self) -> httpx.Client:
        if self._data_client is not None:
            return self._data_client
        key = self._api_key if self._api_key is not None else os.getenv("APCA_API_KEY_ID")
        secret = self._secret_key if self._secret_key is not None else os.getenv("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise AlpacaAdapterError("not_configured")
        # Market data only; this fixed host has no order routes in this client.
        self._data_client = httpx.Client(
            base_url=ALPACA_CRYPTO_DATA_BASE_URL,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                     "Accept": "application/json"},
            timeout=httpx.Timeout(self.timeout_seconds), follow_redirects=False,
        )
        return self._data_client

    def get_latest_crypto_quotes(self, symbols: list[str] | None = None) -> dict[str, dict[str, Any]]:
        """Read Alpaca US crypto bid/ask quotes for mapped USD pairs only."""
        selected = symbols or list(MEXC_TO_ALPACA_SYMBOLS.values())
        allowed = set(MEXC_TO_ALPACA_SYMBOLS.values())
        if not selected or any(symbol not in allowed for symbol in selected):
            raise ValueError("solo se admiten pares USD con mapeo explícito")
        try:
            response = self._crypto_data_client().get(
                ALPACA_CRYPTO_DATA_BASE_URL + "/v1beta3/crypto/us/latest/quotes",
                params={"symbols": ",".join(dict.fromkeys(selected))},
            )
        except httpx.TimeoutException as exc:
            raise AlpacaAdapterError("market_data_timeout") from exc
        except httpx.HTTPError as exc:
            raise AlpacaAdapterError("market_data_connection_error") from exc
        if response.status_code in (401, 403):
            raise AlpacaAdapterError("market_data_authentication_or_permission",
                                     status_code=response.status_code)
        if response.status_code == 429:
            raise AlpacaAdapterError("market_data_rate_limited", status_code=429)
        if not 200 <= response.status_code < 300:
            raise AlpacaAdapterError("market_data_upstream_error", status_code=response.status_code)
        try:
            raw = response.json()
        except ValueError as exc:
            raise AlpacaAdapterError("market_data_invalid_response",
                                     status_code=response.status_code) from exc
        rows = raw.get("quotes") if isinstance(raw, dict) else None
        if not isinstance(rows, dict):
            raise AlpacaAdapterError("market_data_invalid_response")
        result = {}
        for symbol in selected:
            item = rows.get(symbol)
            if not isinstance(item, dict):
                continue
            result[symbol] = {
                "symbol": symbol, "bid_price": _number(item.get("bp")),
                "bid_size": _number(item.get("bs")), "ask_price": _number(item.get("ap")),
                "ask_size": _number(item.get("as")), "timestamp": item.get("t"),
                "source": "alpaca_crypto_market_data_us",
            }
        return result

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        allowed = {
            "/v2/account", "/v2/assets", "/v2/positions", "/v2/orders",
            "/v2/orders:by_client_order_id", "/v2/account/activities/FILL",
            "/v2/account/activities/CFEE", "/v2/account/activities/FEE",
        }
        if path not in allowed:
            raise ValueError("endpoint Alpaca no permitido por el adaptador de solo lectura")
        try:
            response = self._http_client().get(ALPACA_PAPER_BASE_URL + path, params=params)
        except AlpacaAdapterError:
            raise
        except httpx.TimeoutException as exc:
            raise AlpacaAdapterError("timeout") from exc
        except httpx.HTTPError as exc:
            raise AlpacaAdapterError("connection_error") from exc
        if response.status_code in (401, 403):
            raise AlpacaAdapterError("authentication_or_permission", status_code=response.status_code)
        if response.status_code == 429:
            code, message = _provider_error_fields(response)
            raise AlpacaAdapterError("rate_limited", status_code=429,
                                     upstream_code=code, upstream_message=message)
        if not 200 <= response.status_code < 300:
            code, message = _provider_error_fields(response)
            raise AlpacaAdapterError("upstream_error", status_code=response.status_code,
                                     upstream_code=code, upstream_message=message)
        try:
            return response.json()
        except ValueError as exc:
            raise AlpacaAdapterError("invalid_response", status_code=response.status_code) from exc

    def get_account(self) -> dict[str, Any]:
        raw = self._get("/v2/account")
        if not isinstance(raw, dict):
            raise AlpacaAdapterError("invalid_response")
        return {
            "provider": "alpaca_paper",
            "environment": "PAPER",
            "status": raw.get("status"),
            "crypto_status": raw.get("crypto_status"),
            "currency": raw.get("currency"),
            "cash": _number(raw.get("cash")),
            "equity": _number(raw.get("equity")),
            "portfolio_value": _number(raw.get("portfolio_value")),
            "buying_power": _number(raw.get("buying_power")),
            "account_blocked": raw.get("account_blocked"),
            "trading_blocked": raw.get("trading_blocked"),
            "as_of_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    def get_assets(self) -> list[dict[str, Any]]:
        raw = self._get("/v2/assets", params={"status": "active", "asset_class": "crypto"})
        if not isinstance(raw, list):
            raise AlpacaAdapterError("invalid_response")
        return [{
            "symbol": str(item.get("symbol", "")).upper(),
            "status": item.get("status"),
            "asset_class": item.get("class") or item.get("asset_class"),
            "tradable": item.get("tradable") is True,
            "fractionable": item.get("fractionable") is True,
            "min_order_size": _number(item.get("min_order_size")),
            "min_trade_increment": _number(item.get("min_trade_increment")),
            "price_increment": _number(item.get("price_increment")),
        } for item in raw if isinstance(item, dict)]

    def get_eligible_assets(self) -> dict[str, Any]:
        account = self.get_account()
        assets = {item["symbol"]: item for item in self.get_assets()}
        rows = []
        crypto_enabled = account.get("status") == "ACTIVE" and account.get("crypto_status") == "ACTIVE"
        for mexc_symbol, alpaca_symbol in MEXC_TO_ALPACA_SYMBOLS.items():
            asset = assets.get(alpaca_symbol)
            eligible = bool(
                crypto_enabled and asset
                and asset.get("status") == "active"
                and asset.get("asset_class") == "crypto"
                and asset.get("tradable") is True
            )
            rows.append({
                "mexc_symbol": mexc_symbol,
                "alpaca_symbol": alpaca_symbol,
                "quote_currency": alpaca_symbol.rsplit("/", 1)[-1],
                "eligible": eligible,
                "reason": "active_tradable_exact_pair" if eligible else (
                    "crypto_not_active" if not crypto_enabled else "asset_unavailable_or_not_tradable"
                ),
                "fractionable": asset.get("fractionable") if asset else None,
                "min_order_size": asset.get("min_order_size") if asset else None,
                "min_trade_increment": asset.get("min_trade_increment") if asset else None,
                "price_increment": asset.get("price_increment") if asset else None,
            })
        return {"count": len(rows), "eligible_count": sum(item["eligible"] for item in rows),
                "crypto_status": account.get("crypto_status"), "assets": rows}

    def get_positions(self) -> list[dict[str, Any]]:
        raw = self._get("/v2/positions")
        if not isinstance(raw, list):
            raise AlpacaAdapterError("invalid_response")
        result = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            alpaca_symbol = str(item.get("symbol", "")).upper()
            result.append({
                "alpaca_symbol": alpaca_symbol,
                "mexc_symbol": ALPACA_TO_MEXC_SYMBOLS.get(alpaca_symbol),
                "asset_class": item.get("asset_class"),
                "side": item.get("side"),
                "quantity": _number(item.get("qty")),
                "quantity_available": _number(item.get("qty_available")),
                "average_entry_price": _number(item.get("avg_entry_price")),
                "cost_basis": _number(item.get("cost_basis")),
                "current_price": _number(item.get("current_price")),
                "market_value": _number(item.get("market_value")),
                "unrealized_pnl": _number(item.get("unrealized_pl")),
                "unrealized_pnl_fraction": _number(item.get("unrealized_plpc")),
            })
        return result

    def get_orders(self, *, limit: int = 20) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit debe estar entre 1 y 500")
        raw = self._get("/v2/orders", params={"status": "all", "limit": limit,
                                                "direction": "desc", "nested": "true"})
        if not isinstance(raw, list):
            raise AlpacaAdapterError("invalid_response")
        return [{
            "order_id": item.get("id"),
            "client_order_id": item.get("client_order_id"),
            "symbol": str(item.get("symbol", "")).upper(),
            "side": item.get("side"),
            "type": item.get("type"),
            "status": item.get("status"),
            "quantity": _number(item.get("qty")),
            "filled_quantity": _number(item.get("filled_qty")),
            "filled_average_price": _number(item.get("filled_avg_price")),
            "limit_price": _number(item.get("limit_price")),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        } for item in raw if isinstance(item, dict)]

    @staticmethod
    def _normalize_order(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "order_id": item.get("id"), "client_order_id": item.get("client_order_id"),
            "symbol": str(item.get("symbol", "")).upper(), "side": item.get("side"),
            "type": item.get("type") or item.get("order_type"), "status": item.get("status"),
            "quantity": _number(item.get("qty")), "filled_quantity": _number(item.get("filled_qty")),
            "filled_average_price": _number(item.get("filled_avg_price")),
            "limit_price": _number(item.get("limit_price")), "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    def get_order_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        if not isinstance(client_order_id, str) or not client_order_id.strip() or len(client_order_id) > 128:
            raise ValueError("client_order_id inválido")
        try:
            raw = self._get("/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except AlpacaAdapterError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(raw, dict):
            raise AlpacaAdapterError("invalid_response")
        return self._normalize_order(raw)

    def get_order(self, order_id: str) -> dict[str, Any]:
        if not isinstance(order_id, str) or not re.fullmatch(r"[A-Fa-f0-9-]{16,64}", order_id):
            raise ValueError("order_id inválido")
        # La ruta dinámica se mantiene restringida a UUID de orden.
        try:
            response = self._http_client().get(ALPACA_PAPER_BASE_URL + "/v2/orders/" + order_id)
        except httpx.TimeoutException as exc:
            raise AlpacaAdapterError("timeout") from exc
        except httpx.HTTPError as exc:
            raise AlpacaAdapterError("connection_error") from exc
        if response.status_code in (401, 403):
            raise AlpacaAdapterError("authentication_or_permission", status_code=response.status_code)
        if response.status_code == 404:
            raise AlpacaAdapterError("order_not_found", status_code=404)
        if not 200 <= response.status_code < 300:
            raise AlpacaAdapterError("upstream_error", status_code=response.status_code)
        raw = response.json()
        if not isinstance(raw, dict):
            raise AlpacaAdapterError("invalid_response")
        return self._normalize_order(raw)

    def submit_limit_ioc_order(self, *, symbol: str, side: str, quantity: float,
                               limit_price: float, client_order_id: str) -> dict[str, Any]:
        """Submit one bounded crypto order to the fixed Paper host only."""
        symbol, side = symbol.strip().upper(), side.strip().lower()
        if symbol not in ALPACA_TO_MEXC_SYMBOLS or side not in {"buy", "sell"}:
            raise ValueError("símbolo o lado no permitido")
        if (isinstance(quantity, bool) or not math.isfinite(quantity) or quantity <= 0
                or isinstance(limit_price, bool) or not math.isfinite(limit_price) or limit_price <= 0):
            raise ValueError("cantidad o precio límite inválido")
        if not isinstance(client_order_id, str) or not client_order_id.startswith("qlbtc-") or len(client_order_id) > 48:
            raise ValueError("client_order_id inválido")
        payload = {"symbol": symbol, "qty": format(quantity, ".9f").rstrip("0").rstrip("."),
                   "side": side, "type": "limit", "time_in_force": "ioc",
                   "limit_price": format(limit_price, ".9f").rstrip("0").rstrip("."),
                   "client_order_id": client_order_id}
        try:
            response = self._http_client().post(ALPACA_PAPER_BASE_URL + "/v2/orders", json=payload)
        except httpx.TimeoutException as exc:
            raise AlpacaAdapterError("submission_timeout") from exc
        except httpx.HTTPError as exc:
            raise AlpacaAdapterError("submission_connection_error") from exc
        if response.status_code in (401, 403):
            raise AlpacaAdapterError("authentication_or_permission", status_code=response.status_code)
        if not 200 <= response.status_code < 300:
            raise AlpacaAdapterError("order_rejected", status_code=response.status_code)
        try:
            raw = response.json()
        except ValueError as exc:
            raise AlpacaAdapterError("invalid_response", status_code=response.status_code) from exc
        if not isinstance(raw, dict) or raw.get("client_order_id") != client_order_id or not raw.get("id"):
            raise AlpacaAdapterError("submission_response_unverifiable", status_code=response.status_code)
        return self._normalize_order(raw)

    def cancel_order(self, order_id: str) -> bool:
        """Cancel only a broker order ID supplied from QuantLab's own ledger."""
        if not isinstance(order_id, str) or not re.fullmatch(r"[A-Fa-f0-9-]{16,64}", order_id):
            raise ValueError("order_id inválido")
        try:
            response = self._http_client().delete(ALPACA_PAPER_BASE_URL + "/v2/orders/" + order_id)
        except httpx.TimeoutException as exc:
            raise AlpacaAdapterError("cancel_timeout") from exc
        except httpx.HTTPError as exc:
            raise AlpacaAdapterError("connection_error") from exc
        if response.status_code in (401, 403):
            raise AlpacaAdapterError("authentication_or_permission", status_code=response.status_code)
        if response.status_code == 404:
            return False
        if response.status_code not in (200, 204):
            raise AlpacaAdapterError("upstream_error", status_code=response.status_code)
        return True

    def get_fills(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit debe estar entre 1 y 500")
        result: list[dict[str, Any]] = []
        page_token: str | None = None
        while len(result) < limit:
            page_size = min(100, limit - len(result))
            params: dict[str, Any] = {"direction": "desc", "page_size": page_size}
            if page_token:
                params["page_token"] = page_token
            raw = self._get("/v2/account/activities/FILL", params=params)
            if not isinstance(raw, list):
                raise AlpacaAdapterError("invalid_response")
            if not raw:
                break
            for item in raw:
                if not isinstance(item, dict):
                    continue
                result.append({
                    "activity_id": item.get("id"),
                    "order_id": item.get("order_id"),
                    "symbol": str(item.get("symbol", "")).upper(),
                    "side": item.get("side"),
                    "quantity": _number(item.get("qty")),
                    "price": _number(item.get("price")),
                    "cumulative_quantity": _number(item.get("cum_qty")),
                    "leaves_quantity": _number(item.get("leaves_qty")),
                    "order_status": item.get("order_status"),
                    "transaction_time": item.get("transaction_time"),
                })
            next_token = raw[-1].get("id") if isinstance(raw[-1], dict) else None
            if len(raw) < page_size or not next_token or next_token == page_token:
                break
            page_token = str(next_token)
        return result[:limit]

    def get_fee_activities(self, *, activity_type: str, limit: int = 500) -> list[dict[str, Any]]:
        if activity_type not in {"CFEE", "FEE"}:
            raise ValueError("solo se admiten actividades CFEE/FEE")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit debe estar entre 1 y 500")
        result: list[dict[str, Any]] = []
        page_token: str | None = None
        while len(result) < limit:
            page_size = min(100, limit - len(result))
            params: dict[str, Any] = {"direction": "desc", "page_size": page_size}
            if page_token:
                params["page_token"] = page_token
            raw = self._get(f"/v2/account/activities/{activity_type}", params=params)
            if not isinstance(raw, list):
                raise AlpacaAdapterError("invalid_response")
            for item in raw:
                if isinstance(item, dict):
                    result.append({"activity_id": item.get("id"),
                                   "activity_type": item.get("activity_type", activity_type),
                                   "symbol": str(item.get("symbol", "")).upper(),
                                   "amount": _number(item.get("net_amount")),
                                   "quantity": _number(item.get("qty")),
                                   "price": _number(item.get("price")),
                                   "date": item.get("date"), "status": item.get("status")})
            next_token = raw[-1].get("id") if raw and isinstance(raw[-1], dict) else None
            if len(raw) < page_size or not next_token or next_token == page_token:
                break
            page_token = str(next_token)
        return result[:limit]

    def get_risk_context(self) -> dict[str, Any]:
        account = self.get_account()
        positions = self.get_positions()
        orders = self.get_orders(limit=500)
        fills = self.get_fills(limit=500)
        fees = self.get_fee_activities(activity_type="CFEE", limit=500)
        fees += self.get_fee_activities(activity_type="FEE", limit=500)
        snapshot = self._risk_context_from(account, positions, fills, orders, fees)
        self._attach_usd_quotes(snapshot)
        snapshot["fees_observed"] = len(fees)
        snapshot["fees"] = fees
        return snapshot

    def _attach_usd_quotes(self, snapshot: dict[str, Any]) -> None:
        try:
            quotes = self.get_latest_crypto_quotes()
        except AlpacaAdapterError as exc:
            quotes = {}
            snapshot["market_quotes_error"] = exc.category
        else:
            snapshot["market_quotes_error"] = None
        snapshot["market_quotes"] = quotes
        snapshot["market_quote_count"] = len(quotes)

    @staticmethod
    def _realized_from_fills(positions: list[dict[str, Any]], fills: list[dict[str, Any]],
                             fees: list[dict[str, Any]]) -> tuple[bool, float | None, str]:
        """FIFO realized PnL, requiring fee activities and broker-position tie-out.

        Alpaca crypto fees may be posted after the trade date. Until the fee
        activity is visible, risk fails closed; no estimated fee is presented
        as a broker-reported fee.
        """
        normalized = {key.replace("/", ""): value for key, value in ALPACA_TO_MEXC_SYMBOLS.items()}
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for fill in fills:
            pair = normalized.get(str(fill.get("symbol", "")).upper().replace("/", ""))
            try:
                date = str(fill.get("transaction_time", ""))[:10]
                quantity, price = float(fill["quantity"]), float(fill["price"])
            except (TypeError, ValueError, KeyError):
                return False, None, "invalid_fill_activity"
            if (pair is None or fill.get("side") not in {"buy", "sell"}
                    or not date or not math.isfinite(quantity) or quantity <= 0
                    or not math.isfinite(price) or price <= 0):
                return False, None, "unsupported_or_invalid_fill_activity"
            grouped.setdefault((pair, date), []).append({**fill, "quantity": quantity, "price": price})

        fees_by_day: dict[tuple[str, str], float] = {}
        for fee in fees:
            pair = normalized.get(str(fee.get("symbol", "")).upper().replace("/", ""))
            date = str(fee.get("date", ""))[:10]
            if pair is None or not date:
                return False, None, "unsupported_fee_activity"
            amount = _number(fee.get("amount"), default=0.0) or 0.0
            if amount == 0:
                fee_qty = _number(fee.get("quantity"))
                fee_price = _number(fee.get("price"))
                if fee_qty is None or fee_price is None or fee_price <= 0:
                    return False, None, "fee_amount_not_reconcilable"
                amount = abs(fee_qty * fee_price)
            fees_by_day[(pair, date)] = fees_by_day.get((pair, date), 0.0) + abs(amount)

        now_date = datetime.now(timezone.utc).date().isoformat()
        allocations: dict[tuple[str, str], float] = {}
        for key, items in grouped.items():
            if key[1] == now_date:
                return False, None, "same_day_crypto_fees_may_not_be_posted"
            fee_total = fees_by_day.get(key)
            if fee_total is None:
                return False, None, "fill_fees_not_reconciled"
            allocations[key] = fee_total

        lots: dict[str, list[list[float]]] = {}
        realized = 0.0
        for (symbol, date), items in sorted(grouped.items(), key=lambda pair: pair[0][1]):
            notional_total = sum(item["quantity"] * item["price"] for item in items)
            fee_total = allocations[(symbol, date)]
            if notional_total <= 0 or not math.isfinite(fee_total):
                return False, None, "fee_or_fill_total_invalid"
            for fill in sorted(items, key=lambda item: item.get("transaction_time", "")):
                qty, price = fill["quantity"], fill["price"]
                fee = fee_total * qty * price / notional_total
                book = lots.setdefault(symbol, [])
                if fill["side"] == "buy":
                    # Crypto buy fees may be charged in the received base asset.
                    net_qty = qty - (fee / price)
                    if net_qty <= 0:
                        return False, None, "fee_exceeds_received_quantity"
                    book.append([net_qty, qty * price])
                else:
                    remaining = qty
                    cost = 0.0
                    while remaining > 1e-12 and book:
                        lot_qty, lot_cost = book[0]
                        used = min(remaining, lot_qty)
                        cost += lot_cost * used / lot_qty
                        remaining -= used
                        lot_qty -= used
                        lot_cost -= lot_cost * used / (lot_qty + used)
                        if lot_qty <= 1e-12:
                            book.pop(0)
                        else:
                            book[0] = [lot_qty, lot_cost]
                    if remaining > max(1e-9, qty * 1e-9):
                        return False, None, "sell_fill_exceeds_reconstructed_lots"
                    realized += qty * price - fee - cost

        broker_qty = {item.get("mexc_symbol"): _number(item.get("quantity")) for item in positions}
        for symbol in set(lots) | set(broker_qty):
            reconstructed = sum(lot[0] for lot in lots.get(symbol, []))
            actual = broker_qty.get(symbol) or 0.0
            if abs(reconstructed - actual) > max(1e-8, abs(actual) * 1e-7):
                return False, None, "fill_positions_do_not_reconcile"
        return True, realized, "fills_and_fees_reconciled"

    @staticmethod
    def _risk_context_from(account: dict[str, Any], positions: list[dict[str, Any]],
                           fills: list[dict[str, Any]],
                           orders: list[dict[str, Any]],
                           fees: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        fees = fees or []
        cash = account.get("cash")
        equity = account.get("equity")
        if account.get("status") != "ACTIVE" or account.get("crypto_status") != "ACTIVE":
            usable = False
            reason = "account_or_crypto_not_active"
        elif account.get("currency") != "USD":
            usable = False
            reason = "account_currency_not_usd"
        elif cash is None or equity is None or cash < 0 or equity <= 0:
            usable = False
            reason = "account_values_invalid"
        elif any(item.get("mexc_symbol") is None for item in positions):
            usable = False
            reason = "unmapped_alpaca_position"
        elif any(item.get("quantity") is None or item.get("market_value") is None
                 or item.get("unrealized_pnl") is None for item in positions):
            usable = False
            reason = "position_valuation_incomplete"
        elif len(orders) >= 500 or any(
            item.get("status") not in {"filled", "canceled", "expired", "rejected", "replaced"}
            for item in orders
        ):
            # Open market orders have no fixed notional reservation; fail closed
            # rather than treating Buying Power as available capital.
            usable = False
            reason = "pending_orders_require_reservation_reconciliation"
        elif len(fills) >= 500 or len(fees) >= 1000:
            usable = False
        else:
            usable = True
            reason = "no_fills_or_open_positions"
        realized_complete, realized_pnl, realized_reason = AlpacaPaperAdapter._realized_from_fills(
            positions, fills, fees
        )
        if usable and not realized_complete:
            usable = False
            reason = realized_reason
        risk_equity = min(float(equity or 0), ALPACA_RISK_CAPITAL_USD)
        risk_cash = min(float(cash or 0), ALPACA_RISK_CAPITAL_USD)
        exposure = sum(float(item["market_value"] or 0) for item in positions)
        unrealized = sum(float(item["unrealized_pnl"] or 0) for item in positions)
        return {
            "provider": "alpaca_paper",
            "usable_for_risk": usable,
            "reason": reason,
            "currency": account.get("currency"),
            "account_cash": cash,
            "account_equity": equity,
            # USD-quoted pairs use the USD cash reported by GET /v2/account.
            # USDT balance and USD/USDT conversion remain unknown; no implicit
            # parity or conversion path is assumed.
            "quote_balances": {"USD": cash, "USDT": None},
            "quote_balance_source": "usd_cash_from_account_snapshot",
            "usdt_usd_rate": None,
            "risk_capital_limit": ALPACA_RISK_CAPITAL_USD,
            "risk_equity": risk_equity,
            "cash": cash,
            "risk_available_cash": risk_cash,
            "buying_power_ignored": True,
            "buying_power": account.get("buying_power"),
            "open_position_count": len(positions),
            "portfolio_exposure": exposure,
            "unrealized_pnl": unrealized,
            "realized_pnl": realized_pnl,
            "realized_pnl_complete": realized_complete,
            "positions": positions,
            "fills_observed": len(fills),
            "as_of_utc": account.get("as_of_utc"),
        }

    def get_portfolio(self) -> dict[str, Any]:
        account = self.get_account()
        raw_assets = {item["symbol"]: item for item in self.get_assets()}
        positions = self.get_positions()
        orders = self.get_orders(limit=500)
        fills = self.get_fills(limit=500)
        fees = self.get_fee_activities(activity_type="CFEE", limit=500)
        fees += self.get_fee_activities(activity_type="FEE", limit=500)
        crypto_enabled = account.get("status") == "ACTIVE" and account.get("crypto_status") == "ACTIVE"
        mapped_assets = []
        for mexc_symbol, alpaca_symbol in MEXC_TO_ALPACA_SYMBOLS.items():
            asset = raw_assets.get(alpaca_symbol)
            eligible = bool(crypto_enabled and asset and asset.get("status") == "active"
                            and asset.get("asset_class") == "crypto" and asset.get("tradable") is True)
            mapped_assets.append({
                "mexc_symbol": mexc_symbol, "alpaca_symbol": alpaca_symbol,
                "quote_currency": alpaca_symbol.rsplit("/", 1)[-1],
                "eligible": eligible,
                "reason": "active_tradable_exact_pair" if eligible else (
                    "crypto_not_active" if not crypto_enabled else "asset_unavailable_or_not_tradable"),
                "fractionable": asset.get("fractionable") if asset else None,
                "min_order_size": asset.get("min_order_size") if asset else None,
                "min_trade_increment": asset.get("min_trade_increment") if asset else None,
                "price_increment": asset.get("price_increment") if asset else None,
            })
        assets = {"count": len(mapped_assets),
                  "eligible_count": sum(item["eligible"] for item in mapped_assets),
                  "crypto_status": account.get("crypto_status"), "assets": mapped_assets}
        risk_context = self._risk_context_from(account, positions, fills, orders, fees)
        self._attach_usd_quotes(risk_context)
        return {
            "account": account,
            "assets": assets,
            "positions": {"count": len(positions), "items": positions},
            "orders": {"count": len(orders), "items": orders[:20],
                       "truncated": len(orders) > 20},
            "fills": {"count": len(fills), "items": fills[:100],
                      "truncated": len(fills) > 100},
            "fees": {"count": len(fees), "items": fees[:100], "truncated": len(fees) > 100},
            "risk_context": risk_context,
            "ledger_source": "alpaca_paper_api",
            "local_paper_ledger_separate": True,
        }


class AlpacaRiskContextProvider:
    """Read-only account/position source normalized for RiskManager consumers."""

    def __init__(self, adapter: AlpacaPaperAdapter):
        self.adapter = adapter

    def get_risk_context(self) -> dict[str, Any]:
        context = self.adapter.get_risk_context()
        context["asset_eligibility"] = self.adapter.get_eligible_assets().get("assets", [])
        return context

    def refresh_crypto_quote(self, mexc_symbol: str) -> dict[str, Any] | None:
        """Fetch a new quote for one mapped pair immediately before risk evaluation."""
        pair = MEXC_TO_ALPACA_SYMBOLS.get(str(mexc_symbol).upper())
        if pair is None:
            return None
        return self.adapter.get_latest_crypto_quotes([pair]).get(pair)


def client_order_id_for(*, account_scope: str, signal_id: int,
                        symbol: str, side: str) -> str:
    """Stable ID builder for a future authorized order flow; sends no request."""
    import hashlib

    if not account_scope or isinstance(signal_id, bool) or signal_id < 1:
        raise ValueError("scope y signal_id válido son obligatorios")
    if side not in {"BUY", "SELL"} or not symbol:
        raise ValueError("side y symbol inválidos")
    material = f"{account_scope}|{signal_id}|{symbol.upper()}|{side}".encode("utf-8")
    return "qlbtc-" + hashlib.sha256(material).hexdigest()[:40]
