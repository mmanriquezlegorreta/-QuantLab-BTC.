"""Regression checks for legacy execution paths that bypass Risk Manager."""
import ast
from pathlib import Path

import pytest

from modulos.motor_simulacion import CuentaSimulada, RiskAuthorizationRequired


ROOT = Path(__file__).resolve().parent


@pytest.mark.parametrize(
    "method,args",
    [
        ("ejecutar_compra", (100.0, "2026-01-01T00:00:00Z")),
        ("ejecutar_venta", (100.0, "2026-01-01T00:00:00Z")),
    ],
)
def test_legacy_account_rejects_direct_buy_and_sell_without_mutation(method, args):
    account = CuentaSimulada(capital_inicial=1_000.0)
    before = {
        "cash": account.efectivo,
        "quantity": account.cantidad_btc,
        "operations": list(account.operaciones),
        "history": list(account.historial_capital),
    }

    with pytest.raises(RiskAuthorizationRequired, match="Risk Manager"):
        getattr(account, method)(*args)

    assert account.efectivo == before["cash"]
    assert account.cantidad_btc == before["quantity"]
    assert account.operaciones == before["operations"]
    assert account.historial_capital == before["history"]


def test_legacy_streamlit_view_has_no_direct_buy_or_sell_controls():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "EJECUTAR BUY" not in source
    assert "EJECUTAR SELL" not in source
    assert "cuenta.ejecutar_compra(" not in source
    assert "cuenta.ejecutar_venta(" not in source
    assert "solo lectura para BUY/SELL" in source


def test_production_python_has_no_calls_to_legacy_account_execution_methods():
    """Catch any future non-authorized call site outside tests and vendored code."""
    roots = (ROOT / "api", ROOT / "comun", ROOT / "servicios", ROOT / "modulos")
    files = [ROOT / "app.py", ROOT / "run_bot.py"]
    for directory in roots:
        files.extend(directory.rglob("*.py"))

    bypass_calls = []
    # `Database.buy/sell` son primitivas internas de persistencia; las rutas
    # operativas deben usar exclusivamente `*_in_transaction` desde PaperTrading
    # después de validar y consumir la autorización.
    blocked_names = {"ejecutar_compra", "ejecutar_venta", "buy", "sell"}
    for path in files:
        if any(part in {"__pycache__", "venv", ".venv"} for part in path.parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in blocked_names:
                    bypass_calls.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.func.attr}")

    assert bypass_calls == []

