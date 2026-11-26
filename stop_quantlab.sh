#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
UID_NUM=$(id -u)
DOMAIN="gui/$UID_NUM"

stop_one() {
  name=$1
  label=$2
  port=$3
  expected=$4
  pid_file="$ROOT/.run/$name.pid"
  plist="$ROOT/.run/$name.plist"
  target="$DOMAIN/$label"

  if launchctl print "$target" >/dev/null 2>&1; then
    info=$(launchctl print "$target")
    case "$info" in
      *"$expected"*) ;;
      *) echo "El job $label no coincide con $expected; no se detuvo." >&2; return 1 ;;
    esac
    job_pid=$(printf '%s\n' "$info" | awk '/^[[:space:]]*pid = [0-9]+/ {gsub(/;/, "", $3); print $3; exit}')
    if [ -f "$pid_file" ]; then
      saved_pid=$(cat "$pid_file")
      case "$saved_pid" in *[!0-9]*|'') echo "PID inválido en $pid_file; no se detuvo el job." >&2; return 1 ;; esac
      if [ -n "$job_pid" ] && [ "$saved_pid" != "$job_pid" ]; then
        echo "PID file $saved_pid no coincide con el job $job_pid; no se detuvo." >&2
        return 1
      fi
    fi
    launchctl bootout "$target"
    attempt=0
    while launchctl print "$target" >/dev/null 2>&1 && [ "$attempt" -lt 40 ]; do
      attempt=$((attempt + 1))
      sleep 0.25
    done
    if launchctl print "$target" >/dev/null 2>&1; then
      echo "$label no se descargó dentro del tiempo de espera." >&2
      return 1
    fi
    listener=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
    if [ -n "$listener" ]; then
      echo "El puerto $port sigue ocupado por PID $listener; no se borró $pid_file." >&2
      return 1
    fi
    if [ -f "$pid_file" ]; then
      if [ -n "$job_pid" ] && [ "$saved_pid" != "$job_pid" ]; then
        echo "No se eliminó $pid_file porque su identidad cambió." >&2
        return 1
      fi
      rm -f "$pid_file"
    fi
    rm -f "$plist"
    echo "$name detenido ordenadamente por launchd."
    return 0
  fi

  if [ -f "$pid_file" ]; then
    saved_pid=$(cat "$pid_file")
    case "$saved_pid" in *[!0-9]*|'') echo "PID inválido en $pid_file; no se envió señal." >&2; return 1 ;; esac
    if kill -0 "$saved_pid" 2>/dev/null; then
      command_line=$(ps -p "$saved_pid" -o command= 2>/dev/null || true)
      case "$command_line" in
        *"$expected"*) ;;
        *) echo "PID $saved_pid está vivo pero no se pudo verificar como $name; no se tocó." >&2; return 1 ;;
      esac
      kill -TERM "$saved_pid"
      attempt=0
      while kill -0 "$saved_pid" 2>/dev/null && [ "$attempt" -lt 40 ]; do
        attempt=$((attempt + 1))
        sleep 0.25
      done
      if kill -0 "$saved_pid" 2>/dev/null; then
        echo "$name (PID $saved_pid) no terminó dentro del tiempo de espera." >&2
        return 1
      fi
    fi
    listener=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
    if [ -n "$listener" ]; then
      echo "No se verificó el cierre del PID file: puerto $port ocupado por $listener." >&2
      return 1
    fi
    rm -f "$pid_file"
    rm -f "$plist"
    echo "$name detenido o PID obsoleto verificado y retirado."
    return 0
  fi

  listener=$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$listener" ]; then
    echo "Puerto $port ocupado por PID $listener sin PID file/job verificable; no se detuvo." >&2
    return 1
  fi
  echo "$name ya estaba detenido."
}

# FastAPI recibe SIGTERM vía launchd y ejecuta su lifespan de cierre antes de Vite.
stop_one api "com.quantlab.btc.api" 8000 "$ROOT/venv/bin/python"
stop_one web "com.quantlab.btc.web" 5173 "$ROOT/web/node_modules/.bin/vite"
