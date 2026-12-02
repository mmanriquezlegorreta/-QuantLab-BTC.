# QuantLab BTC

Plataforma académica para monitorear el mercado Spot de MEXC, calcular señales técnicas, aplicar controles deterministas de riesgo y registrar ejecuciones exclusivamente en Paper Trading local.

> **Alcance de ejecución:** los precios y velas provienen del feed público Spot de MEXC. El ledger local `paper_50000` permanece separado. Se implementó un ejecutor opcional para Alpaca Paper con ledger SQLite propio y host fijo `https://paper-api.alpaca.markets`. Está **deshabilitado por defecto** (`QUANTLAB_ALPACA_EXECUTION_ENABLED=false`), no inicia con FastAPI y no se ha autorizado ni enviado una orden real Paper. No existe ejecución LIVE ni sincronización con MEXC Futures Demo.

## Objetivos

- Recibir cotizaciones y velas Min1 de un universo dinámico de pares Spot USDT.
- Calcular señales BUY, SELL y HOLD con la estrategia determinista `technical_v1`.
- Someter BUY y SELL al Risk Manager antes de cualquier ejecución simulada.
- Mantener saldos, posiciones, operaciones y resultados en SQLite.
- Consultar el sistema desde una API FastAPI y un dashboard React con TypeScript.

## Estado verificado

Lectura de la instancia activa el **26 de noviembre de 2026, aproximadamente a las 15:21 UTC**. El estado puede cambiar mientras el sistema sigue funcionando.

| Área | Evidencia de la verificación |
|---|---|
| FastAPI y SQLite | `/health` respondió HTTP 200; estado `ok`; integridad SQLite `ok`. |
| MEXC Spot | `/market/status` reportó `connected`, 30 símbolos suscritos. Las cotizaciones persistidas consultadas usan `source=MEXC_SPOT_WS`. |
| Calidad de cotizaciones | En la última muestra: 28 `FRESH`, 2 `LOW_ACTIVITY`, 0 `STALE` y 0 `DISCONNECTED`. |
| Signal Engine | `/health` reportó `running`; procesa velas cerradas y exige datos frescos. No se hizo una prueba prolongada en esta auditoría. |
| Cuenta Paper | `paper_50000`, capital inicial 50,000 USDT; ejecutor `stopped`; modo de emergencia `NORMAL`. |
| Ledger Paper | 6 ejecuciones `EXECUTED` (5 BUY, 1 SELL) y 4 posiciones abiertas: ADAUSDT, BNBUSDT, BTCUSDT y XRPUSDT. |
| Valoración | Las cuatro posiciones abiertas tenían precio actual en la última muestra. |

Los valores Paper leídos por la API, redondeados a dos decimales, fueron:

| Métrica | Valor |
|---|---:|
| Capital inicial | 50,000.00 USDT |
| Efectivo disponible | 47,991.59 USDT |
| Costo base de posiciones abiertas | 2,004.60 USDT |
| Valoración del portafolio reportada | 49,968.69 USDT |
| P&L realizado | −3.81 USDT |
| P&L no realizado reportado | −27.50 USDT |
| P&L neto frente al capital inicial | −31.31 USDT |

Las cuatro posiciones estaban marcadas con cotizaciones actuales en el último corte. Si alguna pierde frescura, la API la identifica y usa el costo base como referencia; entonces el resumen deja de ser un mark-to-market completo para esa posición.

## Arquitectura

```text
MEXC Spot REST ── catálogo y liquidez ─┐
                                      ├─ MarketDataEngine ─ SQLite
MEXC Spot WebSocket ─ Protobuf Min1 ──┘        │
                                               ├─ SignalEngine (technical_v1)
                                               │       │ BUY / SELL
                                               │       ▼
                                               │  RiskManager
                                               │       │ autorización vigente
                                               │       ▼
                                               │ PaperTradingEngine ─ SQLite
                                               │
                               FastAPI ─────────┼──────── React + TypeScript
                                                └─ Alpaca Paper GET adapter
                                                   Portfolio / risk context externo
```

### Módulos principales

| Ruta | Responsabilidad |
|---|---|
| `api/main.py` | Aplicación FastAPI, ciclo de vida de motores, autenticación y endpoints. |
| `servicios/market_data.py` | Descubrimiento dinámico MEXC Spot, suscripción WebSocket, decodificación Protobuf, cotizaciones, velas y calidad por símbolo. |
| `servicios/historical_data.py` | Recuperación controlada de velas Min1 cerradas desde REST público, idempotente y con respeto a límites del servidor. |
| `servicios/signal_engine.py` | Indicadores y señales a partir de velas cerradas, consecutivas y cotizaciones frescas. |
| `servicios/risk_manager.py` | Autorizaciones, reservas, límites de exposición, pérdidas, precio fresco e interruptor de emergencia. No ejecuta operaciones. |
| `servicios/paper_trading.py` | Consumidor de autorizaciones y simulador local de BUY/SELL; no envía órdenes a un exchange. |
| `servicios/runtime_lock.py` | Exclusión interproceso para evitar instancias duplicadas de Market Data. |
| `servicios/ollama_agent.py` | Análisis consultivo local; no tiene autoridad operativa. La disponibilidad de Ollama no se validó en esta revisión. |
| `comun/base_datos.py` | Persistencia SQLite, transacciones financieras y resúmenes de cuenta. |
| `web/src/` | Dashboard React, tipos de API, componentes, vistas y pruebas frontend. |
| `app.py`, `modulos/` | Aplicación Streamlit y módulos heredados que se conservan. |

## Datos de mercado MEXC

Market Data utiliza las interfaces públicas de MEXC Spot:

- REST: `https://api.mexc.com`, incluyendo `GET /api/v3/exchangeInfo` y `GET /api/v3/ticker/24hr` para descubrir y filtrar pares.
- WebSocket: `wss://wbs-api.mexc.com/ws`.
- Suscripciones de velas Min1 en el formato Protobuf implementado en `servicios/market_data.py`.
- El universo se calcula dinámicamente. Se priorizan posiciones abiertas compatibles con el mercado y se completa hasta el límite configurado con pares disponibles de mayor liquidez.
- Los estados `FRESH`, `LOW_ACTIVITY`, `STALE` y `DISCONNECTED` describen calidad de datos por símbolo; no son estados de orden.
- Las lecturas verificadas se persistieron con la fuente `MEXC_SPOT_WS`. No se usaron fixtures como evidencia de mercado real.

El feed público no requiere API Key. Las claves privadas de MEXC no forman parte del flujo de datos Spot público ni del ejecutor Paper. El repositorio contiene un módulo de consulta Futures de solo lectura, pero la API activa auditada no lo expone y no interviene en la ejecución Paper. No existe integración confirmada con Futures Demo.

## Flujo de señales

`SignalEngine` ejecuta `technical_v1` sobre cierres Min1 y usa:

- SMA 20.
- EMA 9 y EMA 21, con cruce entre ambas.
- RSI 14.
- Volatilidad histórica de 20 retornos.
- Momentum de 10 periodos.

La configuración fuente define BUY cuando ocurre un cruce EMA alcista, el precio está sobre SMA20, RSI queda entre 50 y 70, momentum es positivo y volatilidad no supera 3%. SELL requiere cruce EMA bajista, precio bajo SMA20, RSI entre 30 y 50, momentum negativo y volatilidad bajo el mismo umbral. Los demás casos producen HOLD. El sistema exige al menos 22 velas Min1 cerradas y consecutivas para evaluar el cruce; rechaza velas incompletas, secuencias con huecos, datos atrasados y activos que no estén `FRESH`.

Las señales se registran separadas de las decisiones de riesgo y de las ejecuciones. HOLD no llega a ejecución.

## Risk Manager

Los valores por defecto definidos por `RiskConfig` incluyen:

| Control | Valor por defecto |
|---|---:|
| Tamaño máximo de operación | 1% del patrimonio |
| Exposición máxima por activo | 10% |
| Exposición máxima total | 50% |
| Posiciones abiertas máximas | 8 |
| Límite de pérdida diaria | 2% |
| Drawdown máximo | 10% |
| Pérdida realizada acumulada máxima | 5% |
| Pérdida no realizada máxima | 5% |
| Edad máxima de cotización | 10 s |
| Reserva temporal | 300 s |

El modo efectivo se persiste en SQLite. Los modos son `NORMAL`, `BLOCK_BUYS` y `HALT_ALL`; el estado observado en la revisión fue `NORMAL`. Ollama no puede cambiar estos controles.

## Paper Trading y gestión de capital

- La cuenta activa se selecciona con `QUANTLAB_PAPER_ACCOUNT_ID`; el valor habitual del proyecto es `paper_50000`.
- El capital inicial configurado para esa cuenta es 50,000 USDT. `ensure_account` crea la cuenta una vez y falla si ya existe con otro capital inicial; no sobrescribe una cuenta existente.
- La cuenta anterior `default`, con capital inicial 100,000 USDT, permanece separada.
- El ejecutor exige una autorización de riesgo, valida vencimiento, cotización y reserva, y consume cada autorización una sola vez.
- Las tasas observadas del ejecutor fueron comisión 0.1% y slippage 0.1% por operación.
- El estado observado fue detenido. FastAPI no inicia Paper Trading automáticamente.
- No se utilizan API Keys para enviar órdenes a MEXC. No hay sincronización con MEXC Futures Demo.

### Fórmulas del ledger

Para BUY, el precio simulado incorpora slippage al alza; el costo se calcula como `cantidad × precio ejecutado + comisión`. El costo base de la posición incluye la comisión de entrada y el efectivo disminuye por ese costo.

Para SELL, el precio simulado incorpora slippage a la baja; el efectivo recibe `cantidad × precio ejecutado − comisión`. El P&L realizado es el ingreso neto menos el costo base asignado a la cantidad vendida. En ventas parciales, SQLite reduce costo base proporcionalmente; un cierre total elimina cualquier residuo tolerable.

El resumen de cuenta utiliza:

```text
valor de mercado = cantidad abierta × precio fresco
P&L no realizado = valor de mercado − costo base abierto
patrimonio = efectivo + valor de mercado
P&L neto total = patrimonio − capital inicial
```

Si falta un precio fresco, la API marca la posición sin precio y usa su costo base como referencia. La valoración resultante no es un mark-to-market completo.

### Conciliación observada

El ledger se reconstruyó de forma independiente, sin modificar operaciones:

- 5 compras consumieron 2,505.592139827178 USDT entre importe ejecutado y comisiones.
- 1 venta generó 497.1821890508361 USDT netos.
- Efectivo reconstruido: `50,000 − 2,505.592139827178 + 497.1821890508361 = 47,991.59004922366 USDT`, consistente con el efectivo guardado (diferencia de redondeo menor a 0.00000001 USDT).
- El SELL de ETHUSDT generó −3.809323671524112 USDT: 497.1821890508361 netos menos 500.9915127223602 de costo base cerrado.
- En el registro ETHUSDT, el precio ejecutado de entrada fue 1,708.80710 USDT y el de salida 1,699.20909 USDT; las comisiones registradas fueron 0.50049102 y 0.49767987 USDT, respectivamente.
- Efectivo más costo base abierto suma 49,996.19067632849 USDT. La diferencia de 3.80932367151 USDT frente al capital inicial coincide con el P&L realizado de −3.80932367152 USDT; no es un descuadre sin explicar.
- La valoración de cuenta dio 49,968.687191294004 USDT. Su diferencia frente a 50,000 USDT fue −31.312808705996, consistente con P&L realizado + P&L no realizado reportado.

`Portfolio` muestra capital inicial, efectivo, inversión, patrimonio y P&L realizado, no realizado y neto. La vista `Operations` muestra las ejecuciones persistidas, cantidades, precios ejecutados, comisiones, slippage y P&L realizado por venta. El detalle de operaciones y ejecuciones proviene del ledger; los datos MEXC de mercado son reales, pero las ejecuciones son simuladas localmente.

## API principal

Backend local predeterminado: `http://127.0.0.1:8000`. La interfaz Vite usa el proxy local de desarrollo para acceder a FastAPI.

| Método y ruta | Uso |
|---|---|
| `GET /health` | Salud de API, SQLite, autenticación configurada y runtime. |
| `GET /market/assets` | Activos, precio, hora, estado, frecuencia y calidad por símbolo. |
| `GET /market/status` | Conexión, suscripciones y runtime de Market Data. |
| `POST /engine/start`, `/engine/pause`, `/engine/stop` | Controles protegidos de Market Data y decisiones. |
| `GET /account`, `/positions`, `/operations` | Cuenta activa, posiciones abiertas e historial. |
| `GET /signals` | Señales persistidas. |
| `GET /risk/status`, `/risk/decisions` | Configuración efectiva, modo, autorizaciones y rechazos. |
| `POST /risk/emergency-mode`, `/risk/emergency-stop` | Controles de emergencia protegidos. |
| `GET /paper/status`, `/paper/executions`, `/paper/positions`, `/paper/operations` | Estado e historial del ejecutor Paper (autenticados). |
| `POST /paper/start`, `/paper/pause`, `/paper/stop` | Control explícito autenticado de Paper Trading. |
| `GET /ai/status`, `POST /ai/analyze/*`, `POST /ai/ask`, `GET /ai/analyses` | Estado y análisis consultivo de Ollama (autenticados). |
| `POST /auth/session`, `GET /auth/session`, `DELETE /auth/session` | Sesión web del operador. |

La API documenta sus rutas mediante OpenAPI en `/docs` cuando FastAPI está activo. No hay endpoint de órdenes reales en la API auditada.

## Tecnologías y versiones

`requirements.txt` define rangos, no fija un lock exacto para Python. La columna de runtime corresponde a `venv` consultado durante esta auditoría; puede variar entre instalaciones. `web/package-lock.json` fija versiones JavaScript exactas.

| Componente | Declaración o archivo | Runtime/lock consultado |
|---|---|---:|
| Python | Runtime de `venv` | 3.13.5 |
| FastAPI | `>=0.110.0,<1.0.0` | 0.165.0 |
| Uvicorn | `>=0.27.0,<1.0.0` | 0.54.0 |
| HTTPX | `>=0.27.0,<1.0.0` | 0.28.1 |
| websockets | `>=13.0` | 17.4 |
| protobuf | `>=4.25.0,<8.0.0` | 7.36.2 |
| Streamlit | `>=1.40.0` | 1.67.0 |
| pandas | `>=2.0.0` | 3.1.1 |
| NumPy | `>=1.24.0` | 2.5.5 |
| Plotly | `>=5.20.0` | 7.1.0 |
| TensorFlow | `>=2.15.0` | 2.21.0 |
| scikit-learn | `>=1.3.0` | 1.9.1 |
| Node.js | Entorno consultado | 24.14.1 |
| React / React DOM | `web/package-lock.json` | 18.3.1 / 18.3.1 |
| TypeScript | `web/package-lock.json` | 5.7.3 |
| Vite | `web/package-lock.json` | 6.4.6 |
| `@vitejs/plugin-react` | `web/package-lock.json` | 4.7.0 |
| Vitest | `web/package-lock.json` | 5.1.1 |

El frontend declara `0.1.0` en `web/package.json`. El proyecto Python no declara versión de paquete ni tags de release. El modelo `models/lstm_btc.h5` se conserva; `technical_v1` es la estrategia intradía y no usa el LSTM diario para generar estas señales.

## Requisitos y configuración

- macOS Apple Silicon M1 con 8 GB de memoria unificada (equipo objetivo informado por el usuario).
- Python compatible con los paquetes instalados y Node.js/npm.
- MEXC accesible por red para obtener feed público Spot.
- SQLite local.

Variables leídas por el código:

| Variable | Propósito |
|---|---|
| `QUANTLAB_API_USERNAME`, `QUANTLAB_API_PASSWORD` | Basic Auth/sesión de control. Guardar únicamente en `.env` local con permisos privados. |
| `QUANTLAB_DB_PATH` | Ruta SQLite; por defecto `data/quantlab.db`. |
| `QUANTLAB_PAPER_ACCOUNT_ID` | Cuenta Paper activa; valor habitual `paper_50000`. |
| `QUANTLAB_API_HOST`, `QUANTLAB_API_PORT` | Host/puerto FastAPI; por defecto `127.0.0.1:8000`. |
| `QUANTLAB_ENGINE_AUTOSTART` | Arranque de Market Data y Signal Engine al iniciar FastAPI; predeterminado `true`. |
| `QUANTLAB_HISTORICAL_BACKFILL_ENABLED` | Habilita la retrocarga automática; código/configuración de ejemplo indica `true` si no se define. |
| `QUANTLAB_HISTORICAL_CANDLES`, `QUANTLAB_HISTORICAL_CONCURRENCY`, `QUANTLAB_HISTORICAL_MIN_REQUEST_INTERVAL` | Límites de retrocarga. |
| `QUANTLAB_MAX_QUOTE_AGE_SECONDS` | Frescura máxima de cotización para componentes que la leen. |
| `QUANTLAB_MARKET_DATA_LOCK_PATH` | Ruta opcional del bloqueo interproceso. |
| `QUANTLAB_TRUSTED_BROWSER_ORIGINS` | Orígenes de navegador permitidos. |
| `QUANTLAB_ENV_FILE` | Archivo `.env` alternativo. |
| `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT_SECONDS`, `OLLAMA_NUM_CTX`, `OLLAMA_NUM_PREDICT`, `OLLAMA_PERSIST_ANALYSES`, `OLLAMA_SUMMARY_INTERVAL_SECONDS` | Configuración del agente consultivo local. El default del código para modelo es `llama3.1:8b`; verificar el modelo configurado antes de usar Ollama. |
| `MEXC_ACCESS_KEY`, `MEXC_SECRET_KEY`, `MEXC_REQUEST_TIMEOUT_SECONDS` | Configuración del módulo separado de consulta privada Futures. No se requieren para el feed público Spot y no se deben agregar al repositorio. |
| `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY` | Credenciales locales del adaptador de consultas Alpaca Paper. El host está fijado en `https://paper-api.alpaca.markets`; no existe opción de cambiarlo a LIVE. Mantenerlas únicamente en `.env` privado. |
| `ALPACA_REQUEST_TIMEOUT_SECONDS` | Timeout del adaptador Alpaca Paper; predeterminado `8`. |
| `QUANTLAB_ALPACA_EXECUTION_ENABLED` | Habilitación operativa explícita del ejecutor externo; default `false`. El proceso nunca lo inicia por sí solo. No habilitar antes de una autorización explícita de prueba. |
| `QUANTLAB_ALPACA_LEDGER_PATH` | Ledger externo separado; default `data/alpaca_paper_ledger.sqlite`. Nunca debe apuntar a la SQLite financiera local. |
| `ALPACA_EXECUTION_POLL_SECONDS`, `ALPACA_RECONCILE_SECONDS` | Intervalos de sondeo/reconciliación de órdenes y fills; defaults `0.5` y `10` segundos. |

El archivo `.env.example` contiene únicamente nombres de variables de autenticación vacíos y comentarios. No copiar valores sensibles a ese archivo, al código o al frontend.

## Instalación y ejecución

Desde la raíz del proyecto, crear el entorno y preparar el frontend:

```sh
python3 -m venv venv
./venv/bin/python -m pip install -r requirements.txt
cd web && npm ci && cd ..
```

Configurar el acceso operador desde una terminal local; el asistente oculta la contraseña:

```sh
./venv/bin/python -m comun.configuracion --configure-auth
./venv/bin/python -m comun.configuracion --check-auth
```

Arrancar o detener los LaunchAgents del proyecto:

```sh
./start_quantlab.sh
./stop_quantlab.sh
```

Abrir `http://127.0.0.1:5173`, iniciar sesión y verificar `http://127.0.0.1:8000/health`. FastAPI es el punto central del runtime integrado; no ejecutar simultáneamente los runners independientes `servicios/run_market_data.py` o `run_bot.py`.

Paper Trading no arranca automáticamente. Para una presentación, mantenerlo detenido salvo que el operador autorice explícitamente una prueba supervisada.

## Alpaca Paper: ejecución externa opt-in

El adaptador [`servicios/alpaca_paper_adapter.py`](servicios/alpaca_paper_adapter.py) fija el host en `https://paper-api.alpaca.markets`, consulta cuenta/activos/posiciones/órdenes/fills/fees y limita los POST/DELETE del ejecutor a ese host. Las órdenes BUY/SELL son limit IOC; no usa órdenes de mercado. FastAPI expone lecturas y controles autenticados bajo `/alpaca/*`.

La cuenta consultada devolvió `status=ACTIVE`, `crypto_status=ACTIVE`, USD, efectivo y patrimonio de 50,000, Buying Power de 100,000, sin posiciones y sin órdenes/fills en la muestra. Portfolio ahora presenta este snapshot externo en una sección separada de la cuenta SQLite local `paper_50000`.

El mapa de ejecución usa equivalencias explícitas por ticker base: BTCUSDT→BTC/USD, ETHUSDT→ETH/USD, SOLUSDT→SOL/USD, DOGEUSDT→DOGE/USD, AVAXUSDT→AVAX/USD, BCHUSDT→BCH/USD, ADAUSDT→ADA/USD, HYPEUSDT→HYPE/USD, LINKUSDT→LINK/USD, LTCUSDT→LTC/USD, PEPEUSDT→PEPE/USD, UNIUSDT→UNI/USD y XRPUSDT→XRP/USD. La consulta de solo lectura al catálogo Alpaca Paper y el universo Spot MEXC confirmaron estos 13 pares activos y tradables al 27 de noviembre de 2026. El backend vuelve a validar dinámicamente el estado de cuenta, clase crypto, estado activo y `tradable=true` antes de considerarlos elegibles. El mapa no se calcula quitando sufijos y no supone paridad ni convierte USDT a USD. MEXC sigue produciendo señales; para riesgo y ejecución se utilizan bid/ask y timestamps del feed crypto de Alpaca en USD.

Con el motor explícitamente iniciado, `SignalEngine` enruta BUY/SELL al evaluador broker-aware de `RiskManager`, que conserva el `RiskConfig` actual y escribe autorizaciones en `AlpacaExecutionLedger`; HOLD no se ejecuta. Las reservas, decisiones, IDs, estados, fills y fees están en una SQLite separada. La cuenta local `paper_50000` no es fuente ni destino de esos movimientos. Buying Power no se utiliza y el capital de riesgo tiene tope fijo de 50,000 USD.

Cada autorización tiene `client_order_id` determinista y único; la fila se reclama atómicamente antes del envío. Si la respuesta del POST es ambigua, se consulta el ID del cliente y no se repite a ciegas. El conciliador recupera órdenes pendientes tras reinicio y deduplica actividades por ID. Las ejecuciones parciales permanecen rastreadas hasta estado terminal. Pausa, parada y parada de emergencia están protegidas por la sesión de operador; parada/emergencia solicita cancelar solo órdenes del ledger propio.

La cuenta reporta cash y equity en USD, y el mapa USD permite utilizar esa unidad de cuenta sin conversiones. La valoración de riesgo tiene tope de 50,000 USD e ignora Buying Power. Cada operación exige además un bid/ask Alpaca reciente y tamaño de cotización disponible; señales de MEXC solo se usan para el análisis y el control de frescura. La API de cotizaciones usada es `https://data.alpaca.markets/v1beta3/crypto/us/latest/quotes`, exclusivamente GET; las órdenes continúan fijadas a `https://paper-api.alpaca.markets`. [Referencia oficial de últimas cotizaciones](https://docs.alpaca.markets/us/reference/cryptolatestquotes-1)

Una consulta de catálogo valida disponibilidad, pero no garantiza disponibilidad o frescura continua de cotizaciones. Cada autorización requiere una consulta Alpaca reciente para el par concreto; si falta bid/ask o su antigüedad supera 10 segundos, se rechaza. Esto no valida el comportamiento prolongado ni el ciclo de una orden.

El P&L realizado se deriva FIFO de los fills reportados y las actividades de fees; queda marcado incompleto si faltan fees, hay más actividades que el límite leído o las posiciones no concilian. El P&L no realizado se toma de las posiciones Alpaca. Este tratamiento aún requiere una validación GET real posterior a cualquier fill Paper antes de presentarlo como resultado conciliado.

Rutas autenticadas:

- `GET /alpaca/account`
- `GET /alpaca/assets`
- `GET /alpaca/positions`
- `GET /alpaca/orders?limit=20`
- `GET /alpaca/fills?limit=100`
- `GET /alpaca/risk-context`
- `GET /alpaca/portfolio`
- `GET /alpaca/execution/status`
- `GET /alpaca/execution/orders?limit=100`
- `POST /alpaca/execution/start` (autenticado; responde bloqueado si el flag está `false`)
- `POST /alpaca/execution/pause`
- `POST /alpaca/execution/stop`
- `POST /alpaca/execution/halt` (parada y solicitud de cancelación de órdenes propias)

La aceptación de una orden requiere habilitación manual de configuración y llamada al endpoint start; no se habilita en este cambio. La primera operación de prueba requiere autorización independiente. Referencias: [Create Order](https://docs.alpaca.markets/us/reference/postorder), [Crypto Orders](https://docs.alpaca.markets/us/docs/crypto-orders), [Get order by client ID](https://docs.alpaca.markets/us/reference/getorderbyclientorderid), [Account Activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1) y [Crypto Trading and non-USD pairs](https://docs.alpaca.markets/us/docs/crypto-trading-1).

## Pruebas

La suite existente contiene pruebas de SQLite, Market Data, paginación histórica, señales, riesgo, Paper Trading, integración FastAPI, autenticación, Ollama, seguridad y ciclo de vida. La mayoría de las pruebas financieras usa bases temporales; para evitar que una prueba que cree una app por defecto toque el archivo local, dirigir `QUANTLAB_DB_PATH` a un archivo temporal antes de ejecutar la suite.

Validación realizada en esta preparación: **206 pruebas Python aprobadas** (1 advertencia deprecación de Starlette/httpx), **7 pruebas frontend aprobadas** y build TypeScript/Vite aprobado. La prueba Python inicial se ejecutó con `QUANTLAB_DB_PATH` temporal; no tocó `data/quantlab.db`. El entorno `venv` del proyecto no incluye pytest, que tampoco aparece en `requirements.txt`.

```sh
QUANTLAB_DB_PATH=/private/tmp/quantlab-tests.sqlite \
QUANTLAB_ENGINE_AUTOSTART=false \
QUANTLAB_HISTORICAL_BACKFILL_ENABLED=true \
pytest -q
cd web
npm test
npm run build
```

`pytest` no figura en `requirements.txt` y debe estar disponible en el entorno de desarrollo. El build frontend ejecuta TypeScript (`tsc -b`) y Vite.

## Git y protección de datos

El repositorio Git local se inicializó en la rama `main`. No se configuró ni publicó ningún remote. La identidad Git disponible en el equipo se usa para el historial local; el primer commit agrupa el código fuente y la documentación preparados para esta entrega. `.gitignore` excluye `.env`, secretos, bases SQLite, `data/`, `venv`, `.venv`, `node_modules`, logs, PID files y artefactos generados.

Las bases, incluidos `data/quantlab.db` y `quantlab_demo.sqlite`, contienen datos locales y no pertenecen al repositorio. Verificar la lista preparada para commit antes de crear commits futuros.

## Limitaciones conocidas

- El dashboard está conectado al feed Spot y al ledger local; no es MEXC Futures Demo.
- La calidad del feed varía por activo. En el corte final, 2 de 30 símbolos estaban `LOW_ACTIVITY`; esta muestra puntual no demuestra estabilidad continua.
- Una posición sin precio fresco se mantiene en el resumen al costo base, lo que reduce la exactitud temporal del mark-to-market. El dashboard ahora identifica esa condición.
- No se ejecutó una prueba de estabilidad prolongada en esta auditoría.
- Las dependencias Python tienen rangos abiertos dentro de límites amplios; `requirements.txt` no es un lock de instalación.
- La disponibilidad y latencia del modelo Ollama no se validaron aquí.
- La aplicación incluye componentes Streamlit heredados; React/FastAPI es la interfaz moderna.

## Próximas mejoras

1. Añadir lock de dependencias Python y dependencias de desarrollo separadas.
2. Ampliar observación de estabilidad del feed y revisar los símbolos no `FRESH` antes de usar señales en pruebas supervisadas.
3. Documentar y automatizar exportes contables reproducibles sin incluir el ledger privado en Git.
4. Incorporar pruebas de integración de despliegue en un entorno aislado.
5. Mantener el flujo de órdenes exclusivamente local Paper hasta diseñar y autorizar por separado cualquier otro conector.
