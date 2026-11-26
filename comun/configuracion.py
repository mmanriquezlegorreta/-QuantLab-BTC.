"""Configuración local de QuantLab sin dependencias externas.

Las variables ya presentes en el entorno del proceso tienen prioridad sobre
el archivo .env del proyecto. Los valores nunca se escriben en logs.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"
AUTH_VARIABLES = ("QUANTLAB_API_USERNAME", "QUANTLAB_API_PASSWORD")
MEXC_VARIABLES = ("MEXC_ACCESS_KEY", "MEXC_SECRET_KEY")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_env_line(line: str, line_number: int) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[7:].lstrip()
    name, separator, raw_value = stripped.partition("=")
    name = name.strip()
    if not separator or not _ENV_NAME.fullmatch(name):
        raise ValueError(f"Formato inválido en .env, línea {line_number}")
    try:
        parts = shlex.split(raw_value, comments=True, posix=True)
    except ValueError as exc:
        raise ValueError(f"Formato inválido en .env, línea {line_number}") from exc
    if len(parts) > 1:
        raise ValueError(f"Valor sin comillas en .env, línea {line_number}")
    return name, parts[0] if parts else ""


def load_project_env(path: str | os.PathLike[str] | None = None) -> None:
    """Carga un .env simple sin sobrescribir variables exportadas por el usuario."""
    env_path = Path(path or os.getenv("QUANTLAB_ENV_FILE") or ENV_FILE)
    if not env_path.is_file():
        return
    for line_number, line in enumerate(env_path.read_text(encoding="utf-8").splitlines(), 1):
        parsed = _parse_env_line(line, line_number)
        if parsed is None:
            continue
        name, value = parsed
        os.environ.setdefault(name, value)


def auth_configured() -> bool:
    return all(os.getenv(name, "").strip() for name in AUTH_VARIABLES)


def configure_auth(path: str | os.PathLike[str] = ENV_FILE) -> None:
    """Solicita credenciales ocultando la contraseña y actualiza .env atómicamente."""
    env_path = Path(path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    username = input("Usuario de control: ").strip()
    if not username or "\n" in username or ":" in username:
        raise ValueError("El usuario no puede estar vacío ni contener dos puntos")
    password = getpass.getpass("Contraseña de control (mínimo 12 caracteres): ")
    confirmation = getpass.getpass("Repite la contraseña: ")
    if len(password) < 12:
        raise ValueError("La contraseña debe tener al menos 12 caracteres")
    if password != confirmation:
        raise ValueError("Las contraseñas no coinciden")
    if "\n" in password or "\r" in password:
        raise ValueError("La contraseña no puede contener saltos de línea")

    existing_lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    retained: list[str] = []
    for line in existing_lines:
        try:
            parsed = _parse_env_line(line, 0)
        except ValueError:
            # Conservar contenido ajeno a las credenciales, pero no reemplazar
            # un archivo que no podamos interpretar de forma segura.
            raise ValueError("No se actualizó .env porque contiene una línea inválida")
        if parsed is None or parsed[0] not in AUTH_VARIABLES:
            retained.append(line)
    retained.extend((
        f"QUANTLAB_API_USERNAME={shlex.quote(username)}",
        f"QUANTLAB_API_PASSWORD={shlex.quote(password)}",
    ))
    payload = "\n".join(retained).rstrip() + "\n"

    fd, temporary_name = tempfile.mkstemp(prefix=".env.", dir=env_path.parent, text=True)
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, env_path)
        os.chmod(env_path, 0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    # Vaciar estas referencias no garantiza un borrado de memoria, pero evita
    # conservarlas en el estado del asistente de configuración.
    del password, confirmation


def configure_mexc_credentials(path: str | os.PathLike[str] = ENV_FILE) -> None:
    """Solicita las credenciales MEXC sin eco y actualiza .env con modo 600."""
    env_path = Path(path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    access_key = getpass.getpass("MEXC Access Key (entrada oculta): ")
    secret_key = getpass.getpass("MEXC Secret Key (entrada oculta): ")
    if (not access_key.strip() or not secret_key.strip()
            or any(c in access_key + secret_key for c in "\r\n")):
        raise ValueError("Las credenciales MEXC no son válidas")

    retained: list[str] = []
    for line_number, line in enumerate(
            env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else [], 1):
        try:
            parsed = _parse_env_line(line, line_number)
        except ValueError as exc:
            raise ValueError("No se actualizó .env porque contiene una línea inválida") from exc
        if parsed is None or parsed[0] not in MEXC_VARIABLES:
            retained.append(line)
    retained.extend((
        f"MEXC_ACCESS_KEY={shlex.quote(access_key)}",
        f"MEXC_SECRET_KEY={shlex.quote(secret_key)}",
    ))
    payload = "\n".join(retained).rstrip() + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=".env.", dir=env_path.parent, text=True)
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, env_path)
        os.chmod(env_path, 0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    del access_key, secret_key


def main() -> None:
    parser = argparse.ArgumentParser(description="Configuración local de autenticación QuantLab")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--configure-auth", action="store_true", help="Configura las credenciales de control")
    mode.add_argument("--check-auth", action="store_true", help="Comprueba si la autenticación está configurada")
    mode.add_argument("--configure-mexc", action="store_true", help="Guarda credenciales privadas MEXC de forma segura")
    args = parser.parse_args()
    if args.configure_auth:
        configure_auth()
        print("Autenticación configurada en .env con permisos privados. Reinicia FastAPI para aplicarla.")
        return
    if args.configure_mexc:
        configure_mexc_credentials()
        print("Credenciales MEXC guardadas en .env con permisos privados; reinicia FastAPI para aplicarlas.")
        return
    load_project_env()
    print("configurada" if auth_configured() else "no configurada")


if __name__ == "__main__":
    main()
