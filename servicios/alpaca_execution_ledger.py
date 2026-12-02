"""Ledger operativo aislado para autorizaciones y ejecuciones Alpaca Paper.

Este archivo SQLite no contiene ni modifica cuentas, operaciones o posiciones
del Paper local. Solo conserva las decisiones externas, IDs del broker y
actividades necesarias para idempotencia y conciliación.
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


_SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS alpaca_risk_decisions (
    id INTEGER PRIMARY KEY,
    signal_id INTEGER NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL','HOLD')),
    decision TEXT NOT NULL CHECK(decision IN ('AUTHORIZED','REJECTED')),
    reason TEXT NOT NULL,
    values_json TEXT NOT NULL CHECK(json_valid(values_json)),
    quantity REAL NOT NULL DEFAULT 0 CHECK(quantity >= 0),
    notional REAL NOT NULL DEFAULT 0 CHECK(notional >= 0),
    limit_price REAL,
    client_order_id TEXT UNIQUE,
    status TEXT NOT NULL,
    broker_order_id TEXT UNIQUE,
    broker_status TEXT,
    filled_quantity REAL NOT NULL DEFAULT 0 CHECK(filled_quantity >= 0),
    filled_average_price REAL,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alpaca_decisions_pending
    ON alpaca_risk_decisions(decision,status,expires_at,id);
CREATE TABLE IF NOT EXISTS alpaca_fills (
    activity_id TEXT PRIMARY KEY,
    broker_order_id TEXT NOT NULL,
    client_order_id TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL CHECK(quantity > 0),
    price REAL NOT NULL CHECK(price > 0),
    transaction_time TEXT NOT NULL,
    activity_json TEXT NOT NULL CHECK(json_valid(activity_json))
);
CREATE INDEX IF NOT EXISTS idx_alpaca_fills_order ON alpaca_fills(broker_order_id);
CREATE TABLE IF NOT EXISTS alpaca_fees (
    activity_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    activity_type TEXT NOT NULL,
    amount REAL,
    quantity REAL,
    price REAL,
    activity_date TEXT,
    activity_json TEXT NOT NULL CHECK(json_valid(activity_json))
);
CREATE TABLE IF NOT EXISTS alpaca_execution_events (
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    signal_id INTEGER,
    event_type TEXT NOT NULL,
    details_json TEXT NOT NULL CHECK(json_valid(details_json)),
    occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alpaca_risk_state (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


class AlpacaExecutionLedger:
    """Persistencia serializada y separada de la base financiera local."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if not self.path.exists():
            self.initialize()
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def authorize(self, *, signal_id: int, symbol: str, side: str,
                  decision: str, reason: str, values: dict[str, Any],
                  quantity: float = 0.0, notional: float = 0.0,
                  limit_price: float | None = None,
                  client_order_id: str | None = None,
                  expires_at: str | None = None,
                  created_at: str) -> dict[str, Any]:
        numbers = (quantity, notional)
        if (isinstance(signal_id, bool) or not isinstance(signal_id, int) or signal_id < 1
                or any(isinstance(v, bool) or not math.isfinite(v) or v < 0 for v in numbers)
                or (limit_price is not None and (not math.isfinite(limit_price) or limit_price <= 0))):
            raise ValueError("datos de autorización Alpaca inválidos")
        with self.transaction() as conn:
            return self.authorize_in_transaction(
                conn, signal_id=signal_id, symbol=symbol, side=side, decision=decision,
                reason=reason, values=values, quantity=quantity, notional=notional,
                limit_price=limit_price, client_order_id=client_order_id,
                expires_at=expires_at, created_at=created_at,
            )

    @classmethod
    def authorize_in_transaction(cls, conn: sqlite3.Connection, *, signal_id: int,
                                 symbol: str, side: str, decision: str, reason: str,
                                 values: dict[str, Any], quantity: float = 0.0,
                                 notional: float = 0.0, limit_price: float | None = None,
                                 client_order_id: str | None = None,
                                 expires_at: str | None = None,
                                 created_at: str) -> dict[str, Any]:
        prior = conn.execute("SELECT * FROM alpaca_risk_decisions WHERE signal_id=?",
                             (signal_id,)).fetchone()
        if prior:
            return cls._row(prior, duplicate=True)
        cursor = conn.execute(
            "INSERT INTO alpaca_risk_decisions(signal_id,symbol,side,decision,reason,values_json,"
            "quantity,notional,limit_price,client_order_id,status,expires_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (signal_id, symbol, side, decision, reason, _json(values), quantity, notional,
             limit_price, client_order_id, "AUTHORIZED" if decision == "AUTHORIZED" else "REJECTED",
             expires_at, created_at, created_at),
        )
        row = conn.execute("SELECT * FROM alpaca_risk_decisions WHERE id=?",
                           (cursor.lastrowid,)).fetchone()
        return cls._row(row, duplicate=False)

    @staticmethod
    def _row(row: sqlite3.Row, *, duplicate: bool = False) -> dict[str, Any]:
        item = dict(row)
        item["values"] = json.loads(item.pop("values_json"))
        item["duplicate"] = duplicate
        return item

    def list_pending(self, *, now: str, limit: int = 100) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM alpaca_risk_decisions WHERE decision='AUTHORIZED' "
                "AND status='AUTHORIZED' AND expires_at>? ORDER BY id LIMIT ?", (now, limit)
            ).fetchall()
            return [self._row(row) for row in rows]
        finally:
            conn.close()

    def expire_authorizations(self, *, now: str) -> int:
        """Mark unused authorizations expired; they can never become submit candidates."""
        with self.transaction() as conn:
            changed = conn.execute(
                "UPDATE alpaca_risk_decisions SET status='EXPIRED',updated_at=? "
                "WHERE decision='AUTHORIZED' AND status='AUTHORIZED' AND expires_at<=?",
                (now, now),
            )
            for row in conn.execute(
                "SELECT id FROM alpaca_risk_decisions WHERE decision='AUTHORIZED' "
                "AND status='EXPIRED' AND updated_at=?", (now,)
            ).fetchall():
                self._event(conn, int(row["id"]), "authorization_expired", {}, now)
            return changed.rowcount

    def get_by_signal_id(self, signal_id: int) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM alpaca_risk_decisions WHERE signal_id=?",
                               (signal_id,)).fetchone()
            return self._row(row, duplicate=True) if row else None
        finally:
            conn.close()

    def claim(self, decision_id: int, *, now: str) -> dict[str, Any] | None:
        with self.transaction() as conn:
            changed = conn.execute(
                "UPDATE alpaca_risk_decisions SET status='SUBMITTING',updated_at=? "
                "WHERE id=? AND decision='AUTHORIZED' AND status='AUTHORIZED' AND expires_at>?",
                (now, decision_id, now),
            ).rowcount
            if not changed:
                return None
            return self._row(conn.execute("SELECT * FROM alpaca_risk_decisions WHERE id=?",
                                          (decision_id,)).fetchone())

    def update_order(self, decision_id: int, *, status: str, updated_at: str,
                     broker_order_id: str | None = None, broker_status: str | None = None,
                     filled_quantity: float | None = None,
                     filled_average_price: float | None = None,
                     event_type: str | None = None, details: dict[str, Any] | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE alpaca_risk_decisions SET status=?,broker_order_id=COALESCE(?,broker_order_id),"
                "broker_status=COALESCE(?,broker_status),filled_quantity=COALESCE(?,filled_quantity),"
                "filled_average_price=COALESCE(?,filled_average_price),updated_at=? WHERE id=?",
                (status, broker_order_id, broker_status, filled_quantity,
                 filled_average_price, updated_at, decision_id),
            )
            if event_type:
                self._event(conn, decision_id, event_type, details or {}, updated_at)

    @staticmethod
    def _event(conn: sqlite3.Connection, decision_id: int | None, event_type: str,
               details: dict[str, Any], occurred_at: str) -> None:
        key = f"{decision_id or 'engine'}:{event_type}:{occurred_at}"
        conn.execute("INSERT OR IGNORE INTO alpaca_execution_events"
                     "(event_key,signal_id,event_type,details_json,occurred_at) VALUES (?,?,?,?,?)",
                     (key, decision_id, event_type, _json(details), occurred_at))

    def record_activity(self, *, fills: list[dict[str, Any]], fees: list[dict[str, Any]],
                        occurred_at: str) -> dict[str, int]:
        inserted_fills = inserted_fees = 0
        with self.transaction() as conn:
            for item in fills:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO alpaca_fills(activity_id,broker_order_id,client_order_id,"
                    "symbol,side,quantity,price,transaction_time,activity_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (item["activity_id"], item["order_id"], item.get("client_order_id"),
                     item["symbol"], item["side"], item["quantity"], item["price"],
                     item["transaction_time"], _json(item)),
                )
                inserted_fills += cur.rowcount
            for item in fees:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO alpaca_fees(activity_id,symbol,activity_type,amount,quantity,"
                    "price,activity_date,activity_json) VALUES (?,?,?,?,?,?,?,?)",
                    (item["activity_id"], item["symbol"], item["activity_type"],
                     item.get("amount"), item.get("quantity"), item.get("price"),
                     item.get("date"), _json(item)),
                )
                inserted_fees += cur.rowcount
        return {"fills_inserted": inserted_fills, "fees_inserted": inserted_fees}

    def list_orders(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            return [self._row(row) for row in conn.execute(
                "SELECT * FROM alpaca_risk_decisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()]
        finally:
            conn.close()

    def open_orders(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM alpaca_risk_decisions WHERE decision='AUTHORIZED' "
                "AND broker_order_id IS NOT NULL AND status IN "
                "('SUBMITTED','ACCEPTED','NEW','PARTIALLY_FILLED','PENDING_NEW','CANCEL_PENDING') ORDER BY id"
            ).fetchall()
            return [self._row(row) for row in rows]
        finally:
            conn.close()

    def snapshot(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"state": "stopped", "ledger": "not_initialized", "orders": 0,
                    "pending": 0, "fills": 0, "fees": 0}
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            counts = {}
            for table in ("alpaca_risk_decisions", "alpaca_fills", "alpaca_fees"):
                counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            pending = conn.execute("SELECT COUNT(*) FROM alpaca_risk_decisions WHERE status IN "
                                   "('AUTHORIZED','SUBMITTING','SUBMITTED','ACCEPTED','NEW',"
                                   "'PARTIALLY_FILLED','PENDING_NEW','UNKNOWN')").fetchone()[0]
            return {"ledger": "alpaca_paper_separate_sqlite", "orders": counts["alpaca_risk_decisions"],
                    "pending": pending, "fills": counts["alpaca_fills"], "fees": counts["alpaca_fees"]}
        finally:
            conn.close()

