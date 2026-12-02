"""Pruebas de solo lectura del adaptador Alpaca Paper; usan MockTransport."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from servicios.alpaca_paper_adapter import (
    ALPACA_PAPER_BASE_URL,
    MEXC_TO_ALPACA_SYMBOLS,
    AlpacaAdapterError,
    ALPACA_CRYPTO_DATA_BASE_URL,
    AlpacaPaperAdapter,
    AlpacaRiskContextProvider,
    client_order_id_for,
)


def _account(**overrides):
    return {
        "status": "ACTIVE", "crypto_status": "ACTIVE", "currency": "USD",
        "cash": "50000", "equity": "50000", "portfolio_value": "50000",
        "buying_power": "100000", "account_blocked": False, "trading_blocked": False,
        **overrides,
    }


def _asset(symbol, **overrides):
    return {"symbol": symbol, "status": "active", "class": "crypto",
            "tradable": True, "fractionable": True, **overrides}


def _transport(handler):
    requests = []
    def dispatch(request):
        requests.append(request)
        return handler(request)
    client = httpx.Client(base_url=ALPACA_PAPER_BASE_URL,
                          transport=httpx.MockTransport(dispatch))
    return client, requests


def _data_transport(handler=None):
    requests = []
    def dispatch(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "data.alpaca.markets"
        assert request.url.path == "/v1beta3/crypto/us/latest/quotes"
        if handler:
            return handler(request)
        symbols = request.url.params["symbols"].split(",")
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return httpx.Response(200, json={"quotes": {
            symbol: {"bp": "99.9", "bs": "100", "ap": "100", "as": "100", "t": stamp}
            for symbol in symbols
        }})
    return httpx.Client(base_url=ALPACA_CRYPTO_DATA_BASE_URL,
                        transport=httpx.MockTransport(dispatch)), requests


def test_account_and_crypto_asset_mapping_are_paper_only_and_exact():
    assert MEXC_TO_ALPACA_SYMBOLS == {
        "BTCUSDT": "BTC/USD", "ETHUSDT": "ETH/USD", "SOLUSDT": "SOL/USD",
        "DOGEUSDT": "DOGE/USD", "AVAXUSDT": "AVAX/USD", "BCHUSDT": "BCH/USD",
        "ADAUSDT": "ADA/USD", "HYPEUSDT": "HYPE/USD", "LINKUSDT": "LINK/USD",
        "LTCUSDT": "LTC/USD", "PEPEUSDT": "PEPE/USD", "UNIUSDT": "UNI/USD",
        "XRPUSDT": "XRP/USD",
    }
    assets = [_asset(symbol) for symbol in MEXC_TO_ALPACA_SYMBOLS.values()]
    def handle(request):
        assert request.method == "GET"
        assert request.url.host == "paper-api.alpaca.markets"
        if request.url.path == "/v2/account":
            return httpx.Response(200, json=_account())
        if request.url.path == "/v2/assets":
            assert request.url.params["status"] == "active"
            assert request.url.params["asset_class"] == "crypto"
            return httpx.Response(200, json=assets)
        raise AssertionError(f"GET inesperado {request.url.path}")
    client, requests = _transport(handle)
    adapter = AlpacaPaperAdapter(api_key="test-key", secret_key="test-secret", client=client)
    account = adapter.get_account()
    eligibility = adapter.get_eligible_assets()
    assert account["environment"] == "PAPER"
    assert account["crypto_status"] == "ACTIVE"
    assert account["cash"] == account["equity"] == 50_000
    assert account["buying_power"] == 100_000
    assert eligibility["count"] == eligibility["eligible_count"] == 13
    assert {row["mexc_symbol"]: row["alpaca_symbol"] for row in eligibility["assets"]} == MEXC_TO_ALPACA_SYMBOLS
    assert all(row["eligible"] for row in eligibility["assets"])
    assert all(request.method == "GET" for request in requests)
    assert all(request.url.host == "paper-api.alpaca.markets" for request in requests)
    assert "test-secret" not in json.dumps({"account": account, "assets": eligibility})
    client.close()


def test_assets_must_be_active_crypto_and_tradable():
    rows = [_asset("BTC/USD"), _asset("ETH/USD", tradable=False),
            _asset("SOL/USD", status="inactive"), _asset("DOGE/USD", **{"class": "us_equity"})]
    def handle(request):
        if request.url.path == "/v2/account":
            return httpx.Response(200, json=_account())
        return httpx.Response(200, json=rows)
    client, _ = _transport(handle)
    result = AlpacaPaperAdapter(api_key="k", secret_key="s", client=client).get_eligible_assets()
    assert result["eligible_count"] == 1
    assert result["assets"][0]["eligible"] is True
    assert all(not item["eligible"] for item in result["assets"][1:])
    client.close()


def test_risk_context_caps_cash_equity_and_ignores_buying_power():
    def handle(request):
        if request.url.path == "/v2/account":
            return httpx.Response(200, json=_account(cash="70000", equity="60000"))
        if request.url.path in {"/v2/positions", "/v2/account/activities/FILL",
                                "/v2/account/activities/CFEE", "/v2/account/activities/FEE"}:
            return httpx.Response(200, json=[])
        if request.url.path == "/v2/orders":
            return httpx.Response(200, json=[])
        if request.url.path == "/v2/assets":
            return httpx.Response(200, json=[_asset(symbol)
                for symbol in MEXC_TO_ALPACA_SYMBOLS.values()])
        raise AssertionError(request.url.path)
    client, requests = _transport(handle)
    data_client, data_requests = _data_transport()
    adapter = AlpacaPaperAdapter(api_key="k", secret_key="s", client=client,
                                 data_client=data_client)
    context = AlpacaRiskContextProvider(adapter).get_risk_context()
    assert context["usable_for_risk"] is True
    assert context["risk_capital_limit"] == 50_000
    assert context["risk_equity"] == 50_000
    assert context["risk_available_cash"] == 50_000
    assert context["buying_power_ignored"] is True
    assert context["account_cash"] == 70_000
    assert context["account_equity"] == 60_000
    assert context["quote_balances"] == {"USD": 70_000.0, "USDT": None}
    assert context["usdt_usd_rate"] is None
    assert context["market_quote_count"] == 13
    assert len(context["market_quotes"]) == 13
    assert all(request.method == "GET" for request in requests)
    assert all(request.method == "GET" for request in data_requests)
    assert all(request.url.host == "data.alpaca.markets" for request in data_requests)
    client.close()
    data_client.close()


def test_unmapped_positions_pending_orders_and_fills_fail_closed():
    def make_adapter(position, orders, fills):
        def handle(request):
            if request.url.path == "/v2/account": return httpx.Response(200, json=_account())
            if request.url.path == "/v2/positions": return httpx.Response(200, json=position)
            if request.url.path == "/v2/orders": return httpx.Response(200, json=orders)
            if request.url.path == "/v2/account/activities/FILL": return httpx.Response(200, json=fills)
            if request.url.path in {"/v2/account/activities/CFEE", "/v2/account/activities/FEE"}:
                return httpx.Response(200, json=[])
            raise AssertionError(request.url.path)
        client, _ = _transport(handle)
        return client, AlpacaPaperAdapter(api_key="k", secret_key="s", client=client)
    unknown_position = [{"symbol": "BNB/USD", "asset_class": "crypto", "qty": "1",
                         "market_value": "500", "unrealized_pl": "0"}]
    client, adapter = make_adapter(unknown_position, [], [])
    assert adapter.get_risk_context()["reason"] == "unmapped_alpaca_position"
    client.close()
    client, adapter = make_adapter([], [{"status": "partially_filled"}], [])
    assert adapter.get_risk_context()["reason"] == "pending_orders_require_reservation_reconciliation"
    client.close()
    client, adapter = make_adapter([], [], [{"id": "fill-1", "order_id": "order-1",
        "symbol": "BTC/USD", "side": "buy", "qty": "1", "price": "1",
        "transaction_time": "2026-11-24T00:00:00Z"}])
    context = adapter.get_risk_context()
    assert context["usable_for_risk"] is False
    assert context["reason"] == "fill_fees_not_reconciled"
    assert context["realized_pnl"] is None
    client.close()


def test_orders_and_fills_expose_partial_execution_state_and_pagination():
    first_page = [{"id": f"fill-{i}", "order_id": "order-1", "symbol": "BTC/USD",
                   "side": "buy", "qty": "0.01", "price": "60000",
                   "order_status": "partially_filled", "transaction_time": "2026-11-26T00:00:00Z"}
                  for i in range(100)]
    def handle(request):
        if request.url.path == "/v2/orders":
            assert request.url.params["status"] == "all"
            return httpx.Response(200, json=[{"id": "order-1", "client_order_id": "cid",
                "symbol": "BTC/USD", "side": "buy", "type": "limit",
                "status": "partially_filled", "qty": "1", "filled_qty": "0.25",
                "limit_price": "60000"}])
        if request.url.path == "/v2/account/activities/FILL":
            token = request.url.params.get("page_token")
            return httpx.Response(200, json=(first_page if not token else [
                {"id": "fill-100", "order_id": "order-1", "symbol": "BTC/USD",
                 "side": "buy", "qty": "0.01", "price": "60000",
                 "order_status": "partially_filled", "transaction_time": "2026-11-26T00:00:00Z"}
            ]))
        raise AssertionError(request.url.path)
    client, requests = _transport(handle)
    adapter = AlpacaPaperAdapter(api_key="k", secret_key="s", client=client)
    order = adapter.get_orders()[0]
    fills = adapter.get_fills(limit=101)
    assert order["status"] == "partially_filled"
    assert order["filled_quantity"] == 0.25
    assert len(fills) == 101
    assert fills[-1]["activity_id"] == "fill-100"
    assert all(request.method == "GET" for request in requests)
    client.close()


def test_errors_do_not_echo_response_body_or_credentials():
    client, _ = _transport(lambda _request: httpx.Response(401, json={"message": "private secret body"}))
    adapter = AlpacaPaperAdapter(api_key="never-print-key", secret_key="never-print-secret", client=client)
    with pytest.raises(AlpacaAdapterError) as error:
        adapter.get_account()
    assert error.value.category == "authentication_or_permission"
    assert error.value.status_code == 401
    assert "never-print" not in str(error.value)
    assert "private secret body" not in str(error.value)
    client.close()


def test_upstream_error_exposes_only_redacted_code_and_message():
    client, _ = _transport(lambda _request: httpx.Response(
        503, json={"code": "temporarily_unavailable",
                   "message": "Service unavailable; api_key=do-not-leak"}))
    adapter = AlpacaPaperAdapter(api_key="never-print-key", secret_key="never-print-secret", client=client)
    with pytest.raises(AlpacaAdapterError) as error:
        adapter.get_account()
    assert error.value.category == "upstream_error"
    assert error.value.status_code == 503
    assert error.value.upstream_code == "temporarily_unavailable"
    assert error.value.upstream_message == "Service unavailable; api_key=[redactado]"
    assert "do-not-leak" not in str(error.value.upstream_message)
    assert "never-print" not in str(error.value)
    client.close()


def test_realized_pnl_uses_reported_fills_and_fee_activities_fifo():
    fills = [
        {"activity_id": "buy-1", "order_id": "o-buy", "symbol": "BTC/USD",
         "side": "buy", "quantity": 1.0, "price": 100.0,
         "transaction_time": "2026-11-20T10:00:00Z"},
        {"activity_id": "sell-1", "order_id": "o-sell", "symbol": "BTC/USD",
         "side": "sell", "quantity": 0.99, "price": 120.0,
         "transaction_time": "2026-11-21T10:00:00Z"},
    ]
    fees = [
        {"activity_id": "fee-buy", "symbol": "BTC/USD", "activity_type": "CFEE",
         "amount": 1.0, "date": "2026-11-20"},
        {"activity_id": "fee-sell", "symbol": "BTC/USD", "activity_type": "CFEE",
         "amount": 1.0, "date": "2026-11-21"},
    ]
    complete, realized, reason = AlpacaPaperAdapter._realized_from_fills([], fills, fees)
    assert complete is True
    assert reason == "fills_and_fees_reconciled"
    assert realized == pytest.approx(17.8)


def test_client_order_id_is_deterministic_and_scoped_without_sending_orders():
    first = client_order_id_for(account_scope="alpaca-paper", signal_id=12,
                                symbol="BTCUSDT", side="BUY")
    assert first == client_order_id_for(account_scope="alpaca-paper", signal_id=12,
                                        symbol="BTCUSDT", side="BUY")
    assert first != client_order_id_for(account_scope="alpaca-paper", signal_id=13,
                                        symbol="BTCUSDT", side="BUY")
    assert first.startswith("qlbtc-") and len(first) <= 48


def test_order_mutations_are_explicit_paper_only_and_never_use_live_host():
    seen = []
    order_id = "00000000-0000-0000-0000-000000000001"
    def handle(request):
        seen.append(request)
        assert request.url.scheme == "https"
        assert request.url.host == "paper-api.alpaca.markets"
        if request.method == "POST":
            assert request.url.path == "/v2/orders"
            body = json.loads(request.content)
            assert body["type"] == "limit" and body["time_in_force"] == "ioc"
            assert body["client_order_id"].startswith("qlbtc-")
            return httpx.Response(200, json={
                "id": order_id, "client_order_id": body["client_order_id"],
                "symbol": body["symbol"], "side": body["side"], "type": "limit",
                "status": "accepted", "qty": body["qty"], "filled_qty": "0",
            })
        assert request.method == "DELETE"
        assert request.url.path == f"/v2/orders/{order_id}"
        return httpx.Response(204)
    client, _ = _transport(handle)
    adapter = AlpacaPaperAdapter(api_key="k", secret_key="s", client=client)
    order = adapter.submit_limit_ioc_order(
        symbol="BTC/USD", side="buy", quantity=0.01, limit_price=60_000,
        client_order_id="qlbtc-0123456789abcdef0123456789abcdef01234567",
    )
    assert order["status"] == "accepted"
    assert adapter.cancel_order(order_id) is True
    assert [request.method for request in seen] == ["POST", "DELETE"]
    assert all(request.url.host == "paper-api.alpaca.markets" for request in seen)
    client.close()
