#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$ROOT"
UID_NUM=$(id -u)
DOMAIN="gui/$UID_NUM"
API_LABEL="com.quantlab.btc.api"
WEB_LABEL="com.quantlab.btc.web"
API_PLIST="$ROOT/.run/api.plist"
WEB_PLIST="$ROOT/.run/web.plist"

if [ ! -x "$ROOT/venv/bin/python" ]; then
  echo "No existe venv/bin/python. Usa el entorno venv del backend." >&2
  exit 1
fi
if [ ! -d "$ROOT/web/node_modules" ]; then
  echo "Falta web/node_modules. Instala las dependencias frontend siguiendo web/README.md." >&2
  exit 1
fi
if [ "$("$ROOT/venv/bin/python" -m comun.configuracion --check-auth)" != "configurada" ]; then
  echo "Autenticación sin configurar. Ejecuta: venv/bin/python -m comun.configuracion --configure-auth" >&2
  exit 1
fi
if ! command -v launchctl >/dev/null 2>&1; then
  echo "launchctl no está disponible; no se iniciarán procesos desacoplados." >&2
  exit 1
fi

check_port() {
  listener=$(lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$listener" ]; then
    echo "El puerto $1 ya está ocupado (PID $listener). No se inició otra instancia." >&2
    exit 1
  fi
}

clear_verified_stale_pid() {
  name=$1
  label=$2
  port=$3
  pid_file="$ROOT/.run/$name.pid"
  [ -f "$pid_file" ] || return 0

  if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    echo "El job $label ya está cargado; no se eliminará su PID file." >&2
    exit 1
  fi
  listener=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$listener" ]; then
    echo "El puerto $port tiene un listener (PID $listener); no se tocará $pid_file." >&2
    exit 1
  fi
  pid=$(cat "$pid_file")
  case "$pid" in *[!0-9]*|'') echo "PID inválido en $pid_file; requiere revisión manual." >&2; exit 1 ;; esac
  if kill -0 "$pid" 2>/dev/null; then
    echo "PID $pid sigue vivo pero su job no está cargado; no se eliminará $pid_file." >&2
    exit 1
  fi
  rm -f "$pid_file"
  echo "PID obsoleto verificado y retirado: $name ($pid)."
}

mkdir -p "$ROOT/.run"
clear_verified_stale_pid api "$API_LABEL" 8000
clear_verified_stale_pid web "$WEB_LABEL" 5173
check_port 8000
check_port 5173
if launchctl print "$DOMAIN/$API_LABEL" >/dev/null 2>&1 \
  || launchctl print "$DOMAIN/$WEB_LABEL" >/dev/null 2>&1; then
  echo "Un job QuantLab ya está cargado en launchd; no se iniciará otra instancia." >&2
  exit 1
fi

# Solo se pasa al job la opción temporal indicada en esta sesión; los secretos
# y el resto de configuración permanecen en .env y no van en argumentos del job.
BACKFILL_DEFINED=false
BACKFILL_VALUE=
if [ "${QUANTLAB_HISTORICAL_BACKFILL_ENABLED+x}" = x ]; then
  BACKFILL_DEFINED=true
  BACKFILL_VALUE=$QUANTLAB_HISTORICAL_BACKFILL_ENABLED
fi
NODE_PATH=$(dirname "$(command -v node)")
PATH_VALUE="$NODE_PATH:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
"$ROOT/venv/bin/python" - "$ROOT" "$API_PLIST" "$WEB_PLIST" \
  "$BACKFILL_DEFINED" "$BACKFILL_VALUE" "$PATH_VALUE" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
api_plist, web_plist = map(Path, sys.argv[2:4])
backfill_defined, backfill_value, path_value = sys.argv[4:7]
api_env = {}
if backfill_defined == "true":
    api_env["QUANTLAB_HISTORICAL_BACKFILL_ENABLED"] = backfill_value

jobs = (
    (api_plist, {
        "Label": "com.quantlab.btc.api",
        "ProgramArguments": [
            str(root / "venv/bin/python"), "-m", "uvicorn", "api.main:app",
            "--host", "127.0.0.1", "--port", "8000", "--workers", "1",
        ],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(root / ".run/api.log"),
        "StandardErrorPath": str(root / ".run/api.log"),
        **({"EnvironmentVariables": api_env} if api_env else {}),
    }),
    (web_plist, {
        "Label": "com.quantlab.btc.web",
        "ProgramArguments": [
            str(root / "web/node_modules/.bin/vite"), "--host", "127.0.0.1",
            "--port", "5173", "--strictPort",
        ],
        "WorkingDirectory": str(root / "web"),
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(root / ".run/web.log"),
        "StandardErrorPath": str(root / ".run/web.log"),
        "EnvironmentVariables": {"PATH": path_value},
    }),
)
for path, job in jobs:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        plistlib.dump(job, stream)
    os.chmod(path, 0o600)
PY

read_job_pid() {
  launchctl print "$DOMAIN/$1" 2>/dev/null \
    | awk '/^[[:space:]]*pid = [0-9]+/ {gsub(/;/, "", $3); print $3; exit}'
}

launchctl bootstrap "$DOMAIN" "$API_PLIST"
ready=0
attempt=0
while [ "$attempt" -lt 40 ]; do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then ready=1; break; fi
  if ! launchctl print "$DOMAIN/$API_LABEL" >/dev/null 2>&1; then break; fi
  attempt=$((attempt + 1))
  sleep 0.25
done
API_PID=$(read_job_pid "$API_LABEL")
if [ "$ready" -ne 1 ] || [ -z "$API_PID" ]; then
  launchctl bootout "$DOMAIN/$API_LABEL" >/dev/null 2>&1 || true
  echo "FastAPI no respondió como job de launchd. Revisa .run/api.log." >&2
  exit 1
fi
echo "$API_PID" > "$ROOT/.run/api.pid"

launchctl bootstrap "$DOMAIN" "$WEB_PLIST"
ready=0
attempt=0
while [ "$attempt" -lt 40 ]; do
  if curl -fsS http://127.0.0.1:5173/ >/dev/null 2>&1; then ready=1; break; fi
  if ! launchctl print "$DOMAIN/$WEB_LABEL" >/dev/null 2>&1; then break; fi
  attempt=$((attempt + 1))
  sleep 0.25
done
WEB_PID=$(read_job_pid "$WEB_LABEL")
if [ "$ready" -ne 1 ] || [ -z "$WEB_PID" ]; then
  launchctl bootout "$DOMAIN/$WEB_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$DOMAIN/$API_LABEL" >/dev/null 2>&1 || true
  if ! launchctl print "$DOMAIN/$API_LABEL" >/dev/null 2>&1 \
    && [ -z "$(lsof -nP -tiTCP:8000 -sTCP:LISTEN 2>/dev/null || true)" ]; then
    rm -f "$ROOT/.run/api.pid"
  fi
  echo "Vite no respondió como job de launchd. Revisa .run/web.log." >&2
  exit 1
fi
echo "$WEB_PID" > "$ROOT/.run/web.pid"

echo "FastAPI: http://127.0.0.1:8000 (PID $API_PID; launchd $API_LABEL)"
echo "QuantLab Web: http://127.0.0.1:5173 (PID $WEB_PID; launchd $WEB_LABEL)"
echo "FastAPI inicia Market Data y Signal Engine automáticamente (bloqueo de proceso activo)."
echo "Paper Trading permanece detenido hasta una acción explícita del operador."
