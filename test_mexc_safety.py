import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent


def test_importing_mexc_helper_makes_no_network_connections():
    probe = r'''
import runpy
import socket

def blocked(*_args, **_kwargs):
    raise AssertionError("network access during import")

socket.create_connection = blocked
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
runpy.run_path("test_mexc.py", run_name="quantlab_import_probe")
'''
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, capture_output=True,
        text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_importing_runtime_modules_makes_no_network_connections():
    probe = r'''
import importlib
import socket

def blocked(*_args, **_kwargs):
    raise AssertionError("network access during module import")

socket.create_connection = blocked
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
for name in (
    "api.main", "servicios.market_data", "servicios.historical_data",
    "servicios.run_market_data", "servicios.paper_trading",
    "servicios.signal_engine", "servicios.risk_manager", "run_bot",
    "test_mexc",
):
    importlib.import_module(name)
'''
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, capture_output=True,
        text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_manual_client_is_public_swap_only_and_has_no_credentials():
    pytest.importorskip("ccxt")
    import test_mexc

    client = test_mexc.create_public_client()
    assert client.options["defaultType"] == "swap"
    assert not client.apiKey
    assert not client.secret
    assert not client.options.get("sandbox", False)
    assert "testnet" not in str(client.urls["api"]).lower()
