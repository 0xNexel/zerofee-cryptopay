"""Atomic SQLite database layer using explicit BEGIN IMMEDIATE write transactions."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from typing import Any

import aiosqlite

from app.schemas import format_micro_to_usdt

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS invoices (
    id                    TEXT PRIMARY KEY,
    order_id              TEXT NOT NULL,
    network               TEXT NOT NULL CHECK (network IN ('TON', 'TRC20')),
    wallet_address        TEXT NOT NULL,
    base_amount_micro     INTEGER NOT NULL CHECK (base_amount_micro > 0),
    expected_amount_micro INTEGER NOT NULL CHECK (expected_amount_micro > 0),
    paid_amount_micro     INTEGER NOT NULL DEFAULT 0 CHECK (paid_amount_micro >= 0),
    memo                  TEXT,
    status                TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'paid', 'expired', 'cancelled')),
    tx_hash               TEXT,
    payer_address         TEXT,
    webhook_url           TEXT,
    return_url            TEXT,
    description           TEXT,
    created_at            INTEGER NOT NULL,
    expires_at            INTEGER NOT NULL,
    paid_at               INTEGER,
    UNIQUE(network, tx_hash)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_memo_unique
    ON invoices(memo) WHERE memo IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_invoices_status_network
    ON invoices(status, network, expires_at);

CREATE INDEX IF NOT EXISTS idx_invoices_created_at
    ON invoices(created_at DESC);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id    TEXT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    target_url    TEXT NOT NULL,
    event         TEXT NOT NULL,
    status_code   INTEGER,
    success       INTEGER NOT NULL DEFAULT 0 CHECK (success IN (0, 1)),
    attempt       INTEGER NOT NULL DEFAULT 1,
    error_message TEXT,
    created_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_created_at
    ON webhook_deliveries(created_at DESC);
"""


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return dict(row)


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        # Serializes BEGIN IMMEDIATE blocks across concurrent coroutines sharing one connection;
        # BEGIN IMMEDIATE + busy_timeout handles cross-process writers.
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        # isolation_level=None lets us manage explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK safely
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def ping(self) -> bool:
        cur = await self.conn.execute("SELECT 1")
        row = await cur.fetchone()
        return row is not None and row[0] == 1

    async def expire_stale_invoices(self, now_ts: int | None = None) -> int:
        ts = int(time.time()) if now_ts is None else now_ts
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'expired'
                    WHERE status = 'pending' AND expires_at < ?
                    """,
                    (ts,),
                )
                count = cur.rowcount
                await self.conn.execute("COMMIT")
                return count
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def create_invoice(
        self,
        *,
        order_id: str,
        network: str,
        wallet_address: str,
        base_amount_micro: int,
        ttl_seconds: int,
        description: str | None = None,
        webhook_url: str | None = None,
        return_url: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        expires_at = ts + ttl_seconds
        invoice_id = f"inv_{secrets.token_urlsafe(12)}"

        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                # First expire stale pending invoices so TRC20 micro-amount slots free up cleanly
                await self.conn.execute(
                    "UPDATE invoices SET status = 'expired' WHERE status = 'pending' AND expires_at < ?",
                    (ts,),
                )

                memo: str | None = None
                expected_amount_micro = base_amount_micro

                if network == "TON":
                    # Cryptographically unique short memo for unambiguous Jetton transfer matching
                    for _ in range(10):
                        candidate = f"ZF-{secrets.token_hex(5).upper()}"
                        cur = await self.conn.execute("SELECT 1 FROM invoices WHERE memo = ?", (candidate,))
                        if await cur.fetchone() is None:
                            memo = candidate
                            break
                    if memo is None:
                        raise RuntimeError("Failed to generate unique TON memo")
                elif network == "TRC20":
                    # Assign a unique micro-USDT suffix (1..999, i.e., +0.000001..+0.000999 USDT)
                    # among currently pending TRC20 invoices so no memo is required on TRON.
                    cur = await self.conn.execute(
                        """
                        SELECT expected_amount_micro FROM invoices
                        WHERE network = 'TRC20' AND status = 'pending'
                          AND expected_amount_micro BETWEEN ? AND ?
                        """,
                        (base_amount_micro, base_amount_micro + 999),
                    )
                    taken = {row["expected_amount_micro"] for row in await cur.fetchall()}
                    chosen = None
                    for offset in range(0, 1000):
                        candidate_amt = base_amount_micro + offset
                        if candidate_amt not in taken:
                            chosen = candidate_amt
                            break
                    if chosen is None:
                        raise RuntimeError("Too many concurrent pending TRC20 invoices with the same amount")
                    expected_amount_micro = chosen
                else:
                    raise ValueError(f"Unsupported network: {network}")

                await self.conn.execute(
                    """
                    INSERT INTO invoices (
                        id, order_id, network, wallet_address,
                        base_amount_micro, expected_amount_micro, paid_amount_micro,
                        memo, status, webhook_url, return_url, description,
                        created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'pending', ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id,
                        order_id,
                        network,
                        wallet_address,
                        base_amount_micro,
                        expected_amount_micro,
                        memo,
                        webhook_url,
                        return_url,
                        description,
                        ts,
                        expires_at,
                    ),
                )
                cur = await self.conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
                row = await cur.fetchone()
                await self.conn.execute("COMMIT")
                return _row_to_dict(row)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def get_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
        row = await cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def list_invoices(
        self,
        *,
        status: str | None = None,
        network: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if network is not None:
            clauses.append("network = ?")
            params.append(network)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, min(limit, 200)), max(0, offset)])
        cur = await self.conn.execute(
            f"SELECT * FROM invoices {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params,
        )
        return [_row_to_dict(row) for row in await cur.fetchall()]

    async def list_pending_invoices(self, network: str, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = int(time.time()) if now_ts is None else now_ts
        cur = await self.conn.execute(
            """
            SELECT * FROM invoices
            WHERE network = ? AND status = 'pending' AND expires_at >= ?
            ORDER BY created_at ASC
            """,
            (network, ts),
        )
        return [_row_to_dict(row) for row in await cur.fetchall()]

    async def mark_invoice_paid_atomic(
        self,
        *,
        invoice_id: str,
        network: str,
        tx_hash: str,
        paid_amount_micro: int,
        payer_address: str | None,
        now_ts: int | None = None,
    ) -> bool:
        """Atomically transition pending -> paid. Returns True ONLY for the winning caller."""
        if not tx_hash or paid_amount_micro <= 0:
            return False
        ts = int(time.time()) if now_ts is None else now_ts
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'paid',
                        tx_hash = ?,
                        paid_amount_micro = ?,
                        payer_address = ?,
                        paid_at = ?
                    WHERE id = ?
                      AND network = ?
                      AND status = 'pending'
                      AND expires_at >= ?
                      AND expected_amount_micro <= ?
                    """,
                    (tx_hash, paid_amount_micro, payer_address, ts, invoice_id, network, ts, paid_amount_micro),
                )
                won = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return won
            except sqlite3.IntegrityError:
                # Duplicate (network, tx_hash) — replay blocked cleanly
                await self.conn.execute("ROLLBACK")
                return False
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def cancel_invoice_atomic(self, invoice_id: str) -> bool:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "UPDATE invoices SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                    (invoice_id,),
                )
                won = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return won
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def record_webhook_delivery(
        self,
        *,
        invoice_id: str,
        target_url: str,
        event: str,
        status_code: int | None,
        success: bool,
        attempt: int,
        error_message: str | None,
        now_ts: int | None = None,
    ) -> int:
        ts = int(time.time()) if now_ts is None else now_ts
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    invoice_id, target_url, event, status_code, success, attempt, error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (invoice_id, target_url, event, status_code, 1 if success else 0, attempt, error_message, ts),
            )
            return int(cur.lastrowid or 0)

    async def list_webhook_deliveries(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM webhook_deliveries ORDER BY created_at DESC, id DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        return [_row_to_dict(row) for row in await cur.fetchall()]

    async def get_stats(self, *, active_networks: list[str], watcher_enabled: bool, demo_mode: bool) -> dict[str, Any]:
        cur = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                COALESCE(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END), 0) AS paid_count,
                COALESCE(SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END), 0) AS expired_count,
                COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count,
                COALESCE(SUM(CASE WHEN status = 'paid' THEN paid_amount_micro ELSE 0 END), 0) AS total_paid_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'TON' THEN paid_amount_micro ELSE 0 END), 0) AS ton_paid_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'TRC20' THEN paid_amount_micro ELSE 0 END), 0) AS trc20_paid_micro
            FROM invoices
            """
        )
        inv = await cur.fetchone()

        wcur = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(success), 0) AS ok
            FROM webhook_deliveries
            """
        )
        wh = await wcur.fetchone()
        wh_total = int(wh["total"] or 0)
        wh_ok = int(wh["ok"] or 0)
        rate = int((wh_ok * 100) // wh_total) if wh_total > 0 else 100

        return {
            "total_volume_usdt": format_micro_to_usdt(int(inv["total_paid_micro"] or 0)),
            "total_invoices": int(inv["total"] or 0),
            "pending_count": int(inv["pending_count"] or 0),
            "paid_count": int(inv["paid_count"] or 0),
            "expired_count": int(inv["expired_count"] or 0),
            "cancelled_count": int(inv["cancelled_count"] or 0),
            "ton_paid_volume_usdt": format_micro_to_usdt(int(inv["ton_paid_micro"] or 0)),
            "trc20_paid_volume_usdt": format_micro_to_usdt(int(inv["trc20_paid_micro"] or 0)),
            "webhook_total": wh_total,
            "webhook_success_rate": rate,
            "active_networks": active_networks,
            "watcher_enabled": watcher_enabled,
            "demo_mode": demo_mode,
        }
