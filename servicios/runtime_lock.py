"""Bloqueo interproceso para impedir dos MarketDataEngine locales simultáneos."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class MarketDataAlreadyRunning(RuntimeError):
    """Otro proceso ya posee el Market Data Engine de este checkout."""


class MarketDataProcessLock:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        configured = path or os.getenv("QUANTLAB_MARKET_DATA_LOCK_PATH")
        self.path = Path(configured) if configured else (
            Path(__file__).resolve().parents[1] / ".quantlab-market-data.lock"
        )
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise MarketDataAlreadyRunning(
                "Market Data ya está controlado por otro proceso; detén esa instancia antes de iniciar otra"
            ) from exc
        self._fd = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> "MarketDataProcessLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
