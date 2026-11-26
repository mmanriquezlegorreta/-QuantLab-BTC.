"""Pruebas aisladas del cliente y endpoint de saldo Futures MEXC."""
import hashlib
import hmac
import json
from io import BytesIO
from urllib.error import HTTPError

import pytest
from servicios.mexc_futures_account import (
    BALANCE_PATH,
    BASE_URL,
    MexcFuturesAccountClient,
    MexcFuturesError,
)


def _payload():
    return {"success": True, "code": 0, "data": {
        "currency": "USDT", "availableBalance": "120.5", "cashBalance": "125",
        "equity": "130.25", "unrealized": "5.25", "positionMargin": "4",
        "frozenBalance": "0.5", "bonus": "0",
    }}


class FakeResponse:
    status = 200
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def read(self): return self.body


def test_client_signs_documented_get_and_normalizes_live_balance():
    captured = {}
    def opener(request, timeout):
        captured.update(url=request.full_url, method=request.get_method(),
                        headers=dict(request.header_items()), timeout=timeout)
        return FakeResponse(json.dumps(_payload()).encode())

    client = MexcFuturesAccountClient(access_key="test-access", secret_key="test-secret",
        timeout_seconds=3, opener=opener, clock_ms=lambda: 1730000000123)
    result = client.get_usdt_asset()
    expected = hmac.new(b"test-secret", b"test-access1730000000123", hashlib.sha256).hexdigest()
    assert captured["url"] == BASE_URL + BALANCE_PATH
    assert captured["method"] == "GET"
    assert captured["timeout"] == 3
    assert captured["headers"]["Apikey"] == "test-access"
    assert captured["headers"]["Request-time"] == "1730000000123"
    assert len(captured["headers"]["Request-time"]) == 13
    assert captured["headers"]["Signature"] == expected
    assert result["environment"] == "MEXC FUTURES LIVE"
    assert result["available_balance"] == 120.5
    assert result["cash_balance"] == 125
    assert result["equity"] == 130.25
    assert result["unrealized_pnl"] == 5.25


def test_client_refuses_missing_credentials_without_network_call():
    called = False
    def opener(*_args, **_kwargs):
        nonlocal called
        called = True
    with pytest.raises(MexcFuturesError) as error:
        MexcFuturesAccountClient(access_key="", secret_key="", opener=opener).get_usdt_asset()
    assert error.value.category == "not_configured"
    assert called is False


@pytest.mark.parametrize("code,category", [(401, "authentication_failed"),
                                              (403, "permission_or_access_denied"),
                                              (429, "rate_limited")])
def test_client_classifies_http_errors_without_returning_body(code, category):
    def opener(request, timeout):
        raise HTTPError(request.full_url, code, "private detail", {}, BytesIO(b"sensitive body"))
    client = MexcFuturesAccountClient(access_key="a", secret_key="b", opener=opener)
    with pytest.raises(MexcFuturesError) as error:
        client.get_usdt_asset()
    assert error.value.category == category
    assert "sensitive body" not in str(error.value)
    assert "private detail" not in str(error.value)


def test_client_preserves_exchange_error_code_and_original_message_safely():
    body = json.dumps({"success": False, "code": "701",
                       "message": "Account read permission is required"}).encode()
    client = MexcFuturesAccountClient(access_key="test-access", secret_key="test-secret",
        opener=lambda *_args, **_kwargs: FakeResponse(body))
    with pytest.raises(MexcFuturesError) as error:
        client.get_usdt_asset()
    assert error.value.category == "account_read_permission_required"
    assert error.value.exchange_code == 701
    assert error.value.exchange_message == "Account read permission is required"


def test_client_redacts_credential_echo_from_original_exchange_message():
    body = json.dumps({"success": False, "code": 401,
                       "message": "ApiKey=test-access rejected"}).encode()
    client = MexcFuturesAccountClient(access_key="test-access", secret_key="test-secret",
        opener=lambda *_args, **_kwargs: FakeResponse(body))
    with pytest.raises(MexcFuturesError) as error:
        client.get_usdt_asset()
    assert error.value.exchange_message == "ApiKey=[REDACTED] rejected"


def test_client_rejects_nonfinite_or_invalid_balance_data():
    bad = _payload()
    bad["data"]["equity"] = "NaN"
    client = MexcFuturesAccountClient(access_key="a", secret_key="b",
        opener=lambda *_args, **_kwargs: FakeResponse(json.dumps(bad).encode()))
    with pytest.raises(MexcFuturesError) as error:
        client.get_usdt_asset()
    assert error.value.category == "invalid_response"



def test_private_balance_route_is_not_exposed_by_quantlab_api():
    from api.main import create_app

    app = create_app()
    assert "/mexc/futures/balance" not in app.openapi()["paths"]
