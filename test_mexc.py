"""Herramienta explícita de consulta pública; importar este módulo no usa red.

Este archivo no conecta con MEXC Demo, no configura credenciales y no envía
órdenes. El ticker swap público solo se consulta al ejecutar el archivo
directamente desde la línea de comandos.
"""

from __future__ import annotations

import argparse
from typing import Any


def create_public_client():
    """Crea un cliente CCXT sin credenciales y sin solicitudes de red."""
    try:
        import ccxt
    except ImportError as exc:
        raise RuntimeError("La consulta opcional requiere el paquete ccxt") from exc
    return ccxt.mexc({
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},
    })


def fetch_public_ticker(symbol: str) -> dict[str, Any]:
    """Consulta un ticker público swap; nunca envía órdenes ni usa API Keys."""
    if not symbol or not isinstance(symbol, str):
        raise ValueError("symbol debe ser un texto no vacío")
    client = create_public_client()
    return client.fetch_ticker(symbol)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Consulta puntual de solo lectura al ticker público MEXC Swap"
    )
    parser.add_argument("symbol", nargs="?", default="BTC/USDT:USDT")
    args = parser.parse_args()
    ticker = fetch_public_ticker(args.symbol)
    print(f"Ticker público MEXC Swap · {ticker.get('symbol', args.symbol)}")
    for field in ("last", "bid", "ask", "datetime"):
        print(f"{field}: {ticker.get(field)}")


if __name__ == "__main__":
    main()
