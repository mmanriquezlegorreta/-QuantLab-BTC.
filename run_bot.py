import asyncio
import logging
from comun.base_datos import Database, ValidationError
from servicios.market_data import MarketDataEngine
from servicios.signal_engine import SignalEngine
from servicios.paper_trading import PaperTradingEngine
from servicios.risk_manager import RiskManager
from servicios.runtime_lock import MarketDataProcessLock

# Configurar los logs para ver qué pasa en la consola
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

async def _run_standalone():
    print("Iniciando ejecutor independiente de QuantLab BTC (Paper Trading local).")
    print("La cuenta local quantlab_demo.sqlite no está sincronizada con MEXC Futures Demo.")
    
    # 1. Conectar a la base de datos local
    # (Se creará un archivo nuevo llamado quantlab_demo.sqlite)
    db = Database("quantlab_demo.sqlite")
    db.initialize()

    # 2. Configurar tu saldo virtual de MEXC
    try:
        db.initialize_account(49895.8429)
        print("✅ Cuenta inicializada con: 49,895.8429 USDT virtuales.")
    except ValidationError:
        print("ℹ️ La cuenta ya existía. Usando el saldo guardado previamente.")

    # 3. Iniciar motores
    market_engine = MarketDataEngine(db)
    risk_manager = RiskManager(db)
    paper_engine = PaperTradingEngine(db, risk_manager=risk_manager)
    signal_engine = SignalEngine(db)

    # 4. Iniciar conexión WebSocket con MEXC en segundo plano
    stop_event = asyncio.Event()
    task_mercado = asyncio.create_task(market_engine.run_forever(stop_event))
    
    print("Conectando a MEXC... esperando 5 segundos para recibir datos reales.")
    await asyncio.sleep(5) 

    # 5. Arrancar el motor de simulación de órdenes
    await paper_engine.start()
    print("🚀 Motor de Paper Trading ACTIVADO.")

    # 6. Bucle principal (El "cerebro" del bot)
    try:
        while not stop_event.is_set():
            states = market_engine.status_snapshot()["symbols"]
            
            if not states:
                await asyncio.sleep(5)
                continue

            # Analizar velas para buscar señales de compra/venta
                        # Intenta solo pasar los símbolos
            resultados = await signal_engine.analyze_once(
                symbols=list(states.keys()),
                market_states=states
            )
            
            # Mostrar señales en consola
            for symbol, data in resultados.items():
                if data.get("signal") in ["BUY", "SELL"]:
                    print(f"🚨 SEÑAL DETECTADA: {symbol} -> {data['signal']} | Motivo: {data['reason']}")
                    
            # Esperar 10 segundos antes de volver a analizar
            await asyncio.sleep(10)

    except KeyboardInterrupt:
        print("\nDeteniendo el bot manualmente...")
        stop_event.set()
        await task_mercado
        await paper_engine.stop()
        print("Bot detenido.")

if __name__ == "__main__":
    try:
        with MarketDataProcessLock():
            asyncio.run(_run_standalone())
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
