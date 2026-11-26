# QuantLab BTC Web

Interfaz de lectura y control para la API FastAPI existente. El navegador nunca se conecta a SQLite ni al proveedor MEXC y no contiene funciones para enviar órdenes reales.

## Desarrollo local

1. Inicia la API desde la raíz del proyecto: `python -m api.main`.
2. Desde `web/`, ejecuta `npm run dev`.
3. Abre la URL local que muestra Vite. El proxy `/api/*` reenvía al backend `http://127.0.0.1:8000` y elimina el prefijo `/api`.
4. Para otro host de backend, define `VITE_API_PROXY_TARGET` antes de iniciar Vite.

Comprobaciones del frontend: `npm run build` y `npm test`. Las pruebas de los contratos FastAPI están en `../test_api.py`; desde la raíz se ejecuta `PYTHONPATH=venv/lib/python3.13/site-packages pytest -q` si pytest no utiliza automáticamente los paquetes de ese entorno.

## Basic Auth

Los controles del motor, Paper Trading, riesgo y análisis Ollama usan Basic Auth del backend. El formulario no guarda credenciales en localStorage, sessionStorage ni archivos; permanecen solo en el estado en memoria de la pestaña. Cerrar o recargar la página las descarta. En producción, Basic Auth debe viajar únicamente detrás de HTTPS y el backend debe estar restringido a la red de confianza.

## Endpoints y datos disponibles

La interfaz consume las rutas actuales: `/health`, `/market/assets`, `/market/status`, `/account`, `/positions`, `/signals`, `/operations`, `/risk/status`, `/risk/decisions`, `/engine/*`, `/paper/*` y `/ai/*`. Los precios se consultan cada segundo aproximadamente, con polling escalonado para los datos menos volátiles; la API no ofrece WebSocket para el dashboard.

FastAPI no entrega variación porcentual, volumen por activo ni series históricas de patrimonio/precios. Por ello esas celdas y gráficos se marcan como no disponibles; no se derivan datos inventados. Las opciones de estrategia y parámetros de riesgo se presentan en solo lectura porque no hay rutas de edición. La tabla de operaciones separa los registros marcados por Paper Engine de registros SQLite históricos cuyo origen no está identificado por la API.
