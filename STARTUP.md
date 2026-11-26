# Arranque y parada local de QuantLab BTC

## Configuración de autenticación (una sola vez)

Desde la raíz del proyecto:

```sh
./venv/bin/python -m comun.configuracion --configure-auth
```

El asistente solicita `QUANTLAB_API_USERNAME` y `QUANTLAB_API_PASSWORD`; la
contraseña no se muestra. Crea o actualiza `.env` atómicamente, conserva las
otras variables y deja el archivo con permisos `600`. FastAPI carga `.env` al
arrancar y respeta primero las variables que ya estén exportadas en el proceso.
No copies credenciales al frontend, scripts, comandos o repositorios.
La interfaz envía Basic Auth solo al login; FastAPI devuelve una cookie de
sesión `HttpOnly`, `SameSite=Strict` con vencimiento de ocho horas. El frontend
no conserva la contraseña ni la guarda en almacenamiento web. Las sesiones
viven en memoria del único proceso FastAPI y requieren un nuevo login después
de reiniciar. Los clientes API existentes aún pueden usar Basic Auth directo.

Comprobar configuración sin mostrar valores:

```sh
./venv/bin/python -m comun.configuracion --check-auth
```

## Inicio diario

```sh
./start_quantlab.sh
```

El script usa el entorno `venv`, FastAPI en `127.0.0.1:8000` con un worker y
Vite en `127.0.0.1:5173`. En macOS registra ambos como jobs de usuario de
`launchd`; así sobreviven al cierre del comando o terminal que los inició.
Los jobs tienen etiquetas `com.quantlab.btc.api` y `com.quantlab.btc.web` y
generan sus plist, PID y registros en `.run/`. Rechaza puertos ocupados y no
limpia PID files mientras un proceso, listener o job asociado siga activo.

Para una opción de entorno válida solo durante esta sesión de arranque:

```sh
QUANTLAB_HISTORICAL_BACKFILL_ENABLED=false ./start_quantlab.sh
```

El valor se pasa únicamente al proceso FastAPI; no se escribe en `.env`.

Después, abre `http://127.0.0.1:5173` y autentícate. FastAPI inicia Market Data
y Signal Engine al comenzar su ciclo de vida; la interfaz no necesita
iniciarlos al entrar. El bloqueo interproceso evita una segunda instancia.
Paper Trading permanece detenido y solo se inicia explícitamente desde su
sección de control.

La cuenta Paper activa se identifica mediante `QUANTLAB_PAPER_ACCOUNT_ID`; si
no se define, la aplicación usa `paper_50000` y la crea una sola vez con
50,000 USDT. La cuenta histórica `default` se conserva separada. Si la cuenta
seleccionada existe con otro capital inicial, FastAPI falla sin sobrescribirla.

## Parada diaria

```sh
./stop_quantlab.sh
```

El script descarga los jobs de `launchd` después de comprobar sus etiquetas,
programas, PID y puertos. FastAPI recibe el cierre ordenado antes de Vite. Si
un PID file está obsoleto, solo lo retira tras verificar que el job no está
cargado, el PID no está vivo y el puerto está libre. Nunca usa `kill -9`.

Si FastAPI o Vite se iniciaron manualmente en una terminal, detén cada proceso
con `Ctrl-C` en esa terminal. No uses `run_market_data.py` ni `run_bot.py` a la
vez que FastAPI.

## Ejecución de mercado independiente

`servicios/run_market_data.py` es un ejecutor autónomo para uso aislado; no
coordina señales ni dashboard. `run_bot.py` es también autónomo, utiliza la
base local `quantlab_demo.sqlite` y, si se ejecuta, puede inicializar saldo
local y arrancar Paper Trading. No se conecta ni sincroniza con MEXC Futures
Demo. Ambos ejecutores comparten un bloqueo de proceso con FastAPI para evitar
dos MarketDataEngine en este checkout.

Usa FastAPI como punto central durante el uso normal. No inicies procesos
independientes desde otra copia del checkout mientras este Market Data esté
activo.

## Verificaciones

```sh
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/market/status
```

`/health` muestra `control_auth` como `configured` o `unconfigured`, sin revelar
usuario ni contraseña. El estado de mercado debe cambiar al iniciar FastAPI.
La conexión configurada en Market Data es el feed público
MEXC Spot; no hay ejecución ni sincronización de órdenes con MEXC Demo.

## Consulta de saldo MEXC Futures LIVE (solo lectura)

La integración privada consulta exclusivamente `GET
/api/v1/private/account/asset/USDT` en `https://api.mexc.com`. MEXC documenta
este endpoint para Futures API en vivo; no corresponde a Futures Demo. Configura
una API Key con permiso mínimo de lectura de cuenta, sin permisos de trading, y
guárdala desde una terminal local con entrada oculta:

```sh
./venv/bin/python -m comun.configuracion --configure-mexc
```

El asistente guarda `MEXC_ACCESS_KEY` y `MEXC_SECRET_KEY` en `.env` con modo
`600`, preservando las demás variables. FastAPI toma la configuración al iniciar;
si las credenciales se cambian, requiere reiniciar FastAPI. El endpoint protegido
`GET /mexc/futures/balance` solo consulta y no modifica la cuenta local Paper,
SQLite financiero ni Risk Manager. El frontend consulta este endpoint únicamente
con la sesión del operador y etiqueta los datos como **MEXC FUTURES LIVE**.
La cuenta activa de Paper Trading de la aplicación se identifica mediante
`QUANTLAB_PAPER_ACCOUNT_ID`; por defecto es `paper_50000`, creada una sola vez
con 50,000 USDT. La cuenta histórica `default` se conserva como ledger separado.
Si la cuenta seleccionada ya existe con otro capital inicial, el backend falla
sin sobrescribirla.
