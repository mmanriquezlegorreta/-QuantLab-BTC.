"""Ejecutor independiente del Market Data Engine; no importa Streamlit."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal

from comun.base_datos import Database
from servicios.market_data import MarketDataEngine
from servicios.runtime_lock import MarketDataProcessLock


async def _main(args) -> None:
    database = Database(args.db)
    engine = MarketDataEngine(
        database,
        min_quote_volume=args.min_quote_volume,
        stale_after_seconds=args.stale_after,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    async def print_status() -> None:
        while not stop.is_set():
            await asyncio.sleep(5)
            print(json.dumps(engine.status_snapshot(), ensure_ascii=False), flush=True)

    status_task = asyncio.create_task(print_status())
    try:
        with MarketDataProcessLock():
            await engine.run_forever(stop)
    finally:
        stop.set()
        status_task.cancel()
        await asyncio.gather(status_task, return_exceptions=True)
        print(json.dumps(engine.status_snapshot(), ensure_ascii=False), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Market Data Engine MEXC Spot de QuantLab BTC")
    parser.add_argument("--db", help="Ruta SQLite; por defecto data/quantlab.db o QUANTLAB_DB_PATH")
    parser.add_argument("--min-quote-volume", type=float, default=1_000_000.0,
                        help="Volumen mínimo USDT de 24h para seleccionar cada par")
    parser.add_argument("--stale-after", type=float, default=5.0,
                        help="Segundos sin update antes de marcar un símbolo stale")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
