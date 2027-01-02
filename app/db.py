"""Atomic SQLite database layer using explicit BEGIN IMMEDIATE write transactions."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import aiosqlite

from app.schemas import asset_for_network, format_micro_to_usdt

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS invoices (
    id                    TEXT PRIMARY KEY,
    order_id              TEXT NOT NULL,
    network               TEXT NOT NULL CHECK (network IN ('TON', 'TRC20', 'BEP20', 'TON_NATIVE')),
    asset                 TEXT NOT NULL DEFAULT 'USDT' CHECK (asset IN ('USDT', 'TON')),
    wallet_address        TEXT NOT NULL,
    base_amount_micro     INTEGER NOT NULL CHECK (base_amount_micro > 0),
    expected_amount_micro INTEGER NOT NULL CHECK (expected_amount_micro > 0),
    paid_amount_micro     INTEGER NOT NULL DEFAULT 0 CHECK (paid_amount_micro >= 0),
    fiat_currency         TEXT,
    fiat_amount           TEXT,
    exchange_rate         TEXT,
    promo_code            TEXT,
    discount_micro        INTEGER NOT NULL DEFAULT 0 CHECK (discount_micro >= 0),
    link_id               TEXT,
    memo                  TEXT,
    status                TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'partially_paid', 'paid', 'expired', 'cancelled')),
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

CREATE INDEX IF NOT EXISTS idx_invoices_link_id
    ON invoices(link_id);

CREATE TABLE IF NOT EXISTS invoice_payments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id    TEXT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    network       TEXT NOT NULL,
    tx_hash       TEXT NOT NULL,
    amount_micro  INTEGER NOT NULL CHECK (amount_micro > 0),
    payer_address TEXT,
    created_at    INTEGER NOT NULL,
    UNIQUE(network, tx_hash)
);

CREATE INDEX IF NOT EXISTS idx_invoice_payments_invoice_id
    ON invoice_payments(invoice_id, created_at ASC);

CREATE TABLE IF NOT EXISTS payment_links (
    id               TEXT PRIMARY KEY,
    slug             TEXT UNIQUE NOT NULL,
    title            TEXT NOT NULL,
    description      TEXT,
    pricing_mode     TEXT NOT NULL CHECK (pricing_mode IN ('fixed', 'open')),
    amount_micro     INTEGER CHECK (amount_micro IS NULL OR amount_micro > 0),
    fiat_currency    TEXT,
    fiat_amount      TEXT,
    allowed_networks TEXT NOT NULL,
    webhook_url      TEXT,
    return_url       TEXT,
    active           INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payment_links_created_at
    ON payment_links(created_at DESC);

CREATE TABLE IF NOT EXISTS promo_codes (
    id             TEXT PRIMARY KEY,
    code           TEXT UNIQUE NOT NULL,
    discount_type  TEXT NOT NULL CHECK (discount_type IN ('percent', 'fixed_usdt')),
    discount_value INTEGER NOT NULL CHECK (discount_value > 0),
    max_uses       INTEGER CHECK (max_uses IS NULL OR max_uses >= 1),
    uses_count     INTEGER NOT NULL DEFAULT 0 CHECK (uses_count >= 0),
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    expires_at     INTEGER,
    created_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    id               TEXT PRIMARY KEY,
    code             TEXT UNIQUE NOT NULL,
    network          TEXT NOT NULL CHECK (network IN ('TON', 'TRC20', 'BEP20', 'TON_NATIVE')),
    asset            TEXT NOT NULL CHECK (asset IN ('USDT', 'TON')),
    amount_micro     INTEGER NOT NULL CHECK (amount_micro > 0),
    max_activations  INTEGER NOT NULL DEFAULT 1 CHECK (max_activations >= 1),
    activations_used INTEGER NOT NULL DEFAULT 0 CHECK (activations_used >= 0),
    pin_salt         TEXT,
    pin_hash         TEXT,
    description      TEXT,
    webhook_url      TEXT,
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'claimed', 'expired', 'deleted')),
    created_at       INTEGER NOT NULL,
    expires_at       INTEGER
);

CREATE INDEX IF NOT EXISTS idx_checks_created_at
    ON checks(created_at DESC);

CREATE TABLE IF NOT EXISTS check_claims (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    check_id          TEXT NOT NULL REFERENCES checks(id) ON DELETE CASCADE,
    recipient_address TEXT NOT NULL,
    recipient_contact TEXT,
    amount_micro      INTEGER NOT NULL CHECK (amount_micro > 0),
    payout_status     TEXT NOT NULL DEFAULT 'pending' CHECK (payout_status IN ('pending', 'sent')),
    payout_tx_hash    TEXT,
    created_at        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_check_claims_check_id
    ON check_claims(check_id, created_at DESC);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id    TEXT NOT NULL,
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


def _hash_pin(pin: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{pin}".encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._migrate_invoices_if_needed()
        await self._migrate_webhooks_if_needed()
        await self._conn.executescript(SCHEMA_SQL)

    async def _migrate_invoices_if_needed(self) -> None:
        """Safely upgrade an existing v1/v2 invoices table to v3 constraints and columns."""
        cur = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='invoices'"
        )
        row = await cur.fetchone()
        if row is None or not row[0]:
            return
        ddl = str(row[0])
        if (
            "'BEP20'" in ddl
            and "'TON_NATIVE'" in ddl
            and "'partially_paid'" in ddl
            and "promo_code" in ddl
            and "discount_micro" in ddl
        ):
            return

        has_asset = "asset" in ddl
        has_fiat = "fiat_currency" in ddl
        has_link = "link_id" in ddl

        async with self._write_lock:
            await self.conn.execute("PRAGMA foreign_keys=OFF;")
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute("ALTER TABLE invoices RENAME TO invoices_legacy_old")
                await self.conn.execute(
                    """
                    CREATE TABLE invoices (
                        id                    TEXT PRIMARY KEY,
                        order_id              TEXT NOT NULL,
                        network               TEXT NOT NULL CHECK (network IN ('TON', 'TRC20', 'BEP20', 'TON_NATIVE')),
                        asset                 TEXT NOT NULL DEFAULT 'USDT' CHECK (asset IN ('USDT', 'TON')),
                        wallet_address        TEXT NOT NULL,
                        base_amount_micro     INTEGER NOT NULL CHECK (base_amount_micro > 0),
                        expected_amount_micro INTEGER NOT NULL CHECK (expected_amount_micro > 0),
                        paid_amount_micro     INTEGER NOT NULL DEFAULT 0 CHECK (paid_amount_micro >= 0),
                        fiat_currency         TEXT,
                        fiat_amount           TEXT,
                        exchange_rate         TEXT,
                        promo_code            TEXT,
                        discount_micro        INTEGER NOT NULL DEFAULT 0 CHECK (discount_micro >= 0),
                        link_id               TEXT,
                        memo                  TEXT,
                        status                TEXT NOT NULL DEFAULT 'pending'
                                              CHECK (status IN ('pending', 'partially_paid', 'paid', 'expired', 'cancelled')),
                        tx_hash               TEXT,
                        payer_address         TEXT,
                        webhook_url           TEXT,
                        return_url            TEXT,
                        description           TEXT,
                        created_at            INTEGER NOT NULL,
                        expires_at            INTEGER NOT NULL,
                        paid_at               INTEGER,
                        UNIQUE(network, tx_hash)
                    )
                    """
                )
                asset_expr = "asset" if has_asset else "CASE WHEN network = 'TON_NATIVE' THEN 'TON' ELSE 'USDT' END"
                fiat_cur_expr = "fiat_currency" if has_fiat else "NULL"
                fiat_amt_expr = "fiat_amount" if has_fiat else "NULL"
                rate_expr = "exchange_rate" if has_fiat else "NULL"
                link_expr = "link_id" if has_link else "NULL"

                await self.conn.execute(
                    f"""
                    INSERT INTO invoices (
                        id, order_id, network, asset, wallet_address,
                        base_amount_micro, expected_amount_micro, paid_amount_micro,
                        fiat_currency, fiat_amount, exchange_rate, promo_code, discount_micro, link_id,
                        memo, status, tx_hash, payer_address, webhook_url,
                        return_url, description, created_at, expires_at, paid_at
                    )
                    SELECT
                        id, order_id, network, {asset_expr}, wallet_address,
                        base_amount_micro, expected_amount_micro, paid_amount_micro,
                        {fiat_cur_expr}, {fiat_amt_expr}, {rate_expr}, NULL, 0, {link_expr},
                        memo, status, tx_hash, payer_address, webhook_url,
                        return_url, description, created_at, expires_at, paid_at
                    FROM invoices_legacy_old
                    """
                )
                await self.conn.execute("DROP TABLE invoices_legacy_old")
                await self.conn.execute("COMMIT")
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise
            finally:
                await self.conn.execute("PRAGMA foreign_keys=ON;")

    async def _migrate_webhooks_if_needed(self) -> None:
        """Drop hard FK on webhook_deliveries.invoice_id so check.claimed webhooks log cleanly too."""
        cur = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='webhook_deliveries'"
        )
        row = await cur.fetchone()
        if row is None or not row[0]:
            return
        if "REFERENCES" not in str(row[0]):
            return
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute("ALTER TABLE webhook_deliveries RENAME TO webhook_deliveries_old")
                await self.conn.execute(
                    """
                    CREATE TABLE webhook_deliveries (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        invoice_id    TEXT NOT NULL,
                        target_url    TEXT NOT NULL,
                        event         TEXT NOT NULL,
                        status_code   INTEGER,
                        success       INTEGER NOT NULL DEFAULT 0 CHECK (success IN (0, 1)),
                        attempt       INTEGER NOT NULL DEFAULT 1,
                        error_message TEXT,
                        created_at    INTEGER NOT NULL
                    )
                    """
                )
                await self.conn.execute(
                    """
                    INSERT INTO webhook_deliveries (id, invoice_id, target_url, event, status_code, success, attempt, error_message, created_at)
                    SELECT id, invoice_id, target_url, event, status_code, success, attempt, error_message, created_at
                    FROM webhook_deliveries_old
                    """
                )
                await self.conn.execute("DROP TABLE webhook_deliveries_old")
                await self.conn.execute("COMMIT")
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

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
                    WHERE status IN ('pending', 'partially_paid') AND expires_at < ?
                    """,
                    (ts,),
                )
                count = cur.rowcount
                await self.conn.execute(
                    """
                    UPDATE checks
                    SET status = 'expired'
                    WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at < ?
                    """,
                    (ts,),
                )
                await self.conn.execute("COMMIT")
                return count
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    # --- Invoices & Partial Payments ---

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
        fiat_currency: str | None = None,
        fiat_amount: str | None = None,
        exchange_rate: str | None = None,
        promo_code: str | None = None,
        discount_micro: int = 0,
        link_id: str | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        expires_at = ts + ttl_seconds
        invoice_id = f"inv_{secrets.token_urlsafe(12)}"
        asset = asset_for_network(network)

        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    "UPDATE invoices SET status = 'expired' WHERE status IN ('pending', 'partially_paid') AND expires_at < ?",
                    (ts,),
                )

                memo: str | None = None
                expected_amount_micro = base_amount_micro

                if network in {"TON", "TON_NATIVE"}:
                    for _ in range(10):
                        candidate = f"ZF-{secrets.token_hex(5).upper()}"
                        cur = await self.conn.execute("SELECT 1 FROM invoices WHERE memo = ?", (candidate,))
                        if await cur.fetchone() is None:
                            memo = candidate
                            break
                    if memo is None:
                        raise RuntimeError("Failed to generate unique TON memo")
                elif network in {"TRC20", "BEP20"}:
                    cur = await self.conn.execute(
                        """
                        SELECT expected_amount_micro FROM invoices
                        WHERE network = ? AND status IN ('pending', 'partially_paid')
                          AND expected_amount_micro BETWEEN ? AND ?
                        """,
                        (network, base_amount_micro, base_amount_micro + 999),
                    )
                    taken = {row["expected_amount_micro"] for row in await cur.fetchall()}
                    chosen = None
                    for offset in range(0, 1000):
                        candidate_amt = base_amount_micro + offset
                        if candidate_amt not in taken:
                            chosen = candidate_amt
                            break
                    if chosen is None:
                        raise RuntimeError(f"Too many concurrent pending {network} invoices with the same amount")
                    expected_amount_micro = chosen
                else:
                    raise ValueError(f"Unsupported network: {network}")

                await self.conn.execute(
                    """
                    INSERT INTO invoices (
                        id, order_id, network, asset, wallet_address,
                        base_amount_micro, expected_amount_micro, paid_amount_micro,
                        fiat_currency, fiat_amount, exchange_rate, promo_code, discount_micro, link_id,
                        memo, status, webhook_url, return_url, description,
                        created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id,
                        order_id,
                        network,
                        asset,
                        wallet_address,
                        base_amount_micro,
                        expected_amount_micro,
                        fiat_currency,
                        fiat_amount,
                        exchange_rate,
                        promo_code,
                        discount_micro,
                        link_id,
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

    async def list_invoice_payments(self, invoice_id: str) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM invoice_payments WHERE invoice_id = ? ORDER BY created_at ASC, id ASC",
            (invoice_id,),
        )
        return [_row_to_dict(r) for r in await cur.fetchall()]

    async def list_invoices(
        self,
        *,
        status: str | None = None,
        network: str | None = None,
        asset: str | None = None,
        invoice_ids: list[str] | None = None,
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
        if asset is not None:
            clauses.append("asset = ?")
            params.append(asset)
        if invoice_ids is not None:
            if not invoice_ids:
                return []
            placeholders = ", ".join("?" for _ in invoice_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(invoice_ids)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, min(limit, 500)), max(0, offset)])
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
            WHERE network = ? AND status IN ('pending', 'partially_paid') AND expires_at >= ?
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
        """Atomically transition pending -> paid (strict full payment). Returns True ONLY for winner."""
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
                      AND status IN ('pending', 'partially_paid')
                      AND expires_at >= ?
                      AND expected_amount_micro <= ?
                    """,
                    (tx_hash, paid_amount_micro, payer_address, ts, invoice_id, network, ts, paid_amount_micro),
                )
                won = cur.rowcount == 1
                if won:
                    await self.conn.execute(
                        """
                        INSERT INTO invoice_payments (invoice_id, network, tx_hash, amount_micro, payer_address, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (invoice_id, network, tx_hash, paid_amount_micro, payer_address, ts),
                    )
                await self.conn.execute("COMMIT")
                return won
            except sqlite3.IntegrityError:
                await self.conn.execute("ROLLBACK")
                return False
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def record_invoice_payment_atomic(
        self,
        *,
        invoice_id: str,
        network: str,
        tx_hash: str,
        amount_micro: int,
        payer_address: str | None,
        now_ts: int | None = None,
    ) -> tuple[bool, str]:
        """Atomically apply a full or partial payment leg. Returns ``(applied, new_status)``."""
        if not tx_hash or amount_micro <= 0:
            return False, "invalid"
        ts = int(time.time()) if now_ts is None else now_ts
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    SELECT expected_amount_micro, paid_amount_micro, status, expires_at
                    FROM invoices
                    WHERE id = ? AND network = ?
                    """,
                    (invoice_id, network),
                )
                row = await cur.fetchone()
                if row is None:
                    await self.conn.execute("ROLLBACK")
                    return False, "not_found"
                if row["status"] not in ("pending", "partially_paid") or int(row["expires_at"]) < ts:
                    await self.conn.execute("ROLLBACK")
                    return False, str(row["status"])

                await self.conn.execute(
                    """
                    INSERT INTO invoice_payments (invoice_id, network, tx_hash, amount_micro, payer_address, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (invoice_id, network, tx_hash, amount_micro, payer_address, ts),
                )
                new_paid = int(row["paid_amount_micro"]) + amount_micro
                expected = int(row["expected_amount_micro"])
                new_status = "paid" if new_paid >= expected else "partially_paid"
                paid_at = ts if new_status == "paid" else None

                upd = await self.conn.execute(
                    """
                    UPDATE invoices
                    SET status = ?,
                        paid_amount_micro = ?,
                        tx_hash = ?,
                        payer_address = ?,
                        paid_at = COALESCE(paid_at, ?)
                    WHERE id = ? AND status IN ('pending', 'partially_paid')
                    """,
                    (new_status, new_paid, tx_hash, payer_address, paid_at, invoice_id),
                )
                if upd.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return False, "conflict"
                await self.conn.execute("COMMIT")
                return True, new_status
            except sqlite3.IntegrityError:
                await self.conn.execute("ROLLBACK")
                return False, "duplicate"
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def cancel_invoice_atomic(self, invoice_id: str) -> bool:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "UPDATE invoices SET status = 'cancelled' WHERE id = ? AND status IN ('pending', 'partially_paid')",
                    (invoice_id,),
                )
                won = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return won
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    # --- Promo Codes ---

    async def create_promo(
        self,
        *,
        code: str,
        discount_type: str,
        discount_value: int,
        max_uses: int | None = None,
        expires_at: int | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        promo_id = f"prm_{secrets.token_urlsafe(8)}"
        norm_code = code.strip().upper()
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    """
                    INSERT INTO promo_codes (id, code, discount_type, discount_value, max_uses, uses_count, active, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, 1, ?, ?)
                    """,
                    (promo_id, norm_code, discount_type, discount_value, max_uses, expires_at, ts),
                )
                cur = await self.conn.execute("SELECT * FROM promo_codes WHERE id = ?", (promo_id,))
                row = await cur.fetchone()
                await self.conn.execute("COMMIT")
                d = _row_to_dict(row)
                d["active"] = bool(d["active"])
                return d
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def list_promos(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM promo_codes ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = _row_to_dict(r)
            d["active"] = bool(d["active"])
            out.append(d)
        return out

    async def get_promo_by_code(self, code: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM promo_codes WHERE code = ?", (code.strip().upper(),))
        row = await cur.fetchone()
        if row is None:
            return None
        d = _row_to_dict(row)
        d["active"] = bool(d["active"])
        return d

    async def toggle_promo_active(self, promo_id: str) -> dict[str, Any] | None:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "UPDATE promo_codes SET active = CASE WHEN active = 1 THEN 0 ELSE 1 END WHERE id = ?",
                    (promo_id,),
                )
                if cur.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return None
                rcur = await self.conn.execute("SELECT * FROM promo_codes WHERE id = ?", (promo_id,))
                row = await rcur.fetchone()
                await self.conn.execute("COMMIT")
                d = _row_to_dict(row)
                d["active"] = bool(d["active"])
                return d
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def delete_promo(self, promo_id: str) -> bool:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute("DELETE FROM promo_codes WHERE id = ?", (promo_id,))
                ok = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return ok
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    @staticmethod
    def compute_discount_micro(base_micro: int, promo: dict[str, Any]) -> tuple[int, int]:
        if promo["discount_type"] == "percent":
            pct = Decimal(int(promo["discount_value"]))
            raw_disc = (Decimal(base_micro) * pct / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            disc = int(raw_disc)
        else:
            disc = int(promo["discount_value"])
        if disc >= base_micro:
            disc = max(0, base_micro - 1000)  # Floor at 0.001 USDT/TON
        return max(1000, base_micro - disc), disc

    async def preview_promo(self, code: str, base_micro: int, now_ts: int | None = None) -> tuple[bool, str, int, int]:
        ts = int(time.time()) if now_ts is None else now_ts
        promo = await self.get_promo_by_code(code)
        if promo is None:
            return False, "Promo code not found", base_micro, 0
        if not promo["active"]:
            return False, "Promo code is disabled", base_micro, 0
        if promo["expires_at"] is not None and int(promo["expires_at"]) < ts:
            return False, "Promo code has expired", base_micro, 0
        if promo["max_uses"] is not None and int(promo["uses_count"]) >= int(promo["max_uses"]):
            return False, "Promo code usage limit reached", base_micro, 0
        final_micro, disc_micro = self.compute_discount_micro(base_micro, promo)
        return True, "ok", final_micro, disc_micro

    async def apply_promo_atomic(
        self, code: str, base_micro: int, now_ts: int | None = None
    ) -> tuple[bool, str, int, int]:
        """Atomically reserve one use of a promo code. Returns ``(ok, reason, final_micro, discount_micro)``."""
        ts = int(time.time()) if now_ts is None else now_ts
        norm = code.strip().upper()
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute("SELECT * FROM promo_codes WHERE code = ?", (norm,))
                row = await cur.fetchone()
                if row is None:
                    await self.conn.execute("ROLLBACK")
                    return False, "Promo code not found", base_micro, 0
                promo = _row_to_dict(row)
                if not promo["active"]:
                    await self.conn.execute("ROLLBACK")
                    return False, "Promo code is disabled", base_micro, 0
                if promo["expires_at"] is not None and int(promo["expires_at"]) < ts:
                    await self.conn.execute("ROLLBACK")
                    return False, "Promo code has expired", base_micro, 0
                upd = await self.conn.execute(
                    """
                    UPDATE promo_codes
                    SET uses_count = uses_count + 1
                    WHERE id = ?
                      AND active = 1
                      AND (expires_at IS NULL OR expires_at >= ?)
                      AND (max_uses IS NULL OR uses_count < max_uses)
                    """,
                    (promo["id"], ts),
                )
                if upd.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return False, "Promo code usage limit reached", base_micro, 0
                final_micro, disc_micro = self.compute_discount_micro(base_micro, promo)
                await self.conn.execute("COMMIT")
                return True, norm, final_micro, disc_micro
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    # --- Crypto Checks / Vouchers ---

    async def create_check(
        self,
        *,
        network: str,
        amount_micro: int,
        max_activations: int = 1,
        pin_code: str | None = None,
        description: str | None = None,
        webhook_url: str | None = None,
        ttl_seconds: int | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        expires_at = (ts + ttl_seconds) if ttl_seconds is not None else None
        check_id = f"chk_{secrets.token_urlsafe(10)}"
        code = f"CQ-{secrets.token_urlsafe(8)}"
        asset = asset_for_network(network)
        pin_salt: str | None = None
        pin_hash: str | None = None
        if pin_code:
            pin_salt = secrets.token_hex(8)
            pin_hash = _hash_pin(pin_code, pin_salt)

        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    """
                    INSERT INTO checks (
                        id, code, network, asset, amount_micro,
                        max_activations, activations_used, pin_salt, pin_hash,
                        description, webhook_url, status, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        check_id,
                        code,
                        network,
                        asset,
                        amount_micro,
                        max_activations,
                        pin_salt,
                        pin_hash,
                        description,
                        webhook_url,
                        ts,
                        expires_at,
                    ),
                )
                cur = await self.conn.execute("SELECT * FROM checks WHERE id = ?", (check_id,))
                row = await cur.fetchone()
                await self.conn.execute("COMMIT")
                return _row_to_dict(row)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def get_check_by_id(self, check_id: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM checks WHERE id = ?", (check_id,))
        row = await cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def get_check_by_code(self, code: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM checks WHERE code = ?", (code.strip(),))
        row = await cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def list_checks(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if status is not None:
            cur = await self.conn.execute(
                "SELECT * FROM checks WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, max(1, min(limit, 200))),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM checks ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            )
        return [_row_to_dict(r) for r in await cur.fetchall()]

    async def list_claims_for_check(self, check_id: str) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM check_claims WHERE check_id = ? ORDER BY created_at DESC, id DESC",
            (check_id,),
        )
        return [_row_to_dict(r) for r in await cur.fetchall()]

    async def delete_check_atomic(self, check_id: str) -> bool:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "UPDATE checks SET status = 'deleted' WHERE id = ? AND status = 'active'",
                    (check_id,),
                )
                won = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return won
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def claim_check_atomic(
        self,
        *,
        code: str,
        recipient_address: str,
        recipient_contact: str | None = None,
        pin_code: str | None = None,
        now_ts: int | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Atomically claim one activation of a crypto check. Returns ``(ok, reason, claim_dict)``."""
        ts = int(time.time()) if now_ts is None else now_ts
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute("SELECT * FROM checks WHERE code = ?", (code.strip(),))
                row = await cur.fetchone()
                if row is None:
                    await self.conn.execute("ROLLBACK")
                    return False, "not_found", None
                chk = _row_to_dict(row)
                if chk["status"] != "active":
                    await self.conn.execute("ROLLBACK")
                    return False, str(chk["status"]), None
                if chk["expires_at"] is not None and int(chk["expires_at"]) < ts:
                    await self.conn.execute("UPDATE checks SET status = 'expired' WHERE id = ?", (chk["id"],))
                    await self.conn.execute("COMMIT")
                    return False, "expired", None
                if chk["pin_hash"] and chk["pin_salt"]:
                    provided = _hash_pin(pin_code or "", chk["pin_salt"])
                    if not hmac.compare_digest(provided, chk["pin_hash"]):
                        await self.conn.execute("ROLLBACK")
                        return False, "invalid_pin", None

                upd = await self.conn.execute(
                    """
                    UPDATE checks
                    SET activations_used = activations_used + 1,
                        status = CASE WHEN activations_used + 1 >= max_activations THEN 'claimed' ELSE 'active' END
                    WHERE id = ? AND status = 'active' AND activations_used < max_activations
                    """,
                    (chk["id"],),
                )
                if upd.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return False, "claimed", None

                ic = await self.conn.execute(
                    """
                    INSERT INTO check_claims (check_id, recipient_address, recipient_contact, amount_micro, payout_status, created_at)
                    VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (chk["id"], recipient_address.strip(), (recipient_contact or "").strip() or None, int(chk["amount_micro"]), ts),
                )
                claim_id = int(ic.lastrowid or 0)
                rc = await self.conn.execute("SELECT * FROM check_claims WHERE id = ?", (claim_id,))
                claim_row = await rc.fetchone()
                await self.conn.execute("COMMIT")
                return True, "ok", _row_to_dict(claim_row)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def mark_claim_sent_atomic(self, claim_id: int, payout_tx_hash: str) -> dict[str, Any] | None:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    UPDATE check_claims
                    SET payout_status = 'sent', payout_tx_hash = ?
                    WHERE id = ? AND payout_status = 'pending'
                    """,
                    (payout_tx_hash.strip(), claim_id),
                )
                if cur.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return None
                rc = await self.conn.execute("SELECT * FROM check_claims WHERE id = ?", (claim_id,))
                row = await rc.fetchone()
                await self.conn.execute("COMMIT")
                return _row_to_dict(row)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    # --- Payment Links CRUD ---

    async def create_payment_link(
        self,
        *,
        slug: str,
        title: str,
        description: str | None,
        pricing_mode: str,
        amount_micro: int | None,
        fiat_currency: str | None,
        fiat_amount: str | None,
        allowed_networks: list[str],
        webhook_url: str | None,
        return_url: str | None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        link_id = f"lnk_{secrets.token_urlsafe(10)}"
        nets_json = json.dumps(allowed_networks)
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    """
                    INSERT INTO payment_links (
                        id, slug, title, description, pricing_mode,
                        amount_micro, fiat_currency, fiat_amount,
                        allowed_networks, webhook_url, return_url, active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        link_id,
                        slug,
                        title,
                        description,
                        pricing_mode,
                        amount_micro,
                        fiat_currency,
                        fiat_amount,
                        nets_json,
                        webhook_url,
                        return_url,
                        ts,
                    ),
                )
                cur = await self.conn.execute("SELECT * FROM payment_links WHERE id = ?", (link_id,))
                row = await cur.fetchone()
                await self.conn.execute("COMMIT")
                return self._hydrate_link(row, 0, 0)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    def _hydrate_link(self, row: aiosqlite.Row, total_invoices: int, paid_invoices: int) -> dict[str, Any]:
        d = _row_to_dict(row)
        d["allowed_networks"] = json.loads(d["allowed_networks"])
        d["active"] = bool(d["active"])
        d["total_invoices"] = total_invoices
        d["paid_invoices"] = paid_invoices
        return d

    async def list_payment_links(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            """
            SELECT l.*,
                   COUNT(i.id) AS total_invoices,
                   COALESCE(SUM(CASE WHEN i.status = 'paid' THEN 1 ELSE 0 END), 0) AS paid_invoices
            FROM payment_links l
            LEFT JOIN invoices i ON i.link_id = l.id
            GROUP BY l.id
            ORDER BY l.created_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        )
        rows = await cur.fetchall()
        return [
            self._hydrate_link(row, int(row["total_invoices"] or 0), int(row["paid_invoices"] or 0))
            for row in rows
        ]

    async def get_payment_link_by_id(self, link_id: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM payment_links WHERE id = ?", (link_id,))
        row = await cur.fetchone()
        return self._hydrate_link(row, 0, 0) if row is not None else None

    async def get_payment_link_by_slug(self, slug: str) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM payment_links WHERE slug = ?", (slug,))
        row = await cur.fetchone()
        return self._hydrate_link(row, 0, 0) if row is not None else None

    async def toggle_payment_link_active(self, link_id: str) -> dict[str, Any] | None:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "UPDATE payment_links SET active = CASE WHEN active = 1 THEN 0 ELSE 1 END WHERE id = ?",
                    (link_id,),
                )
                if cur.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    return None
                rcur = await self.conn.execute("SELECT * FROM payment_links WHERE id = ?", (link_id,))
                row = await rcur.fetchone()
                await self.conn.execute("COMMIT")
                return self._hydrate_link(row, 0, 0)
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    async def delete_payment_link(self, link_id: str) -> bool:
        async with self._write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute("DELETE FROM payment_links WHERE id = ?", (link_id,))
                deleted = cur.rowcount == 1
                await self.conn.execute("COMMIT")
                return deleted
            except Exception:
                await self.conn.execute("ROLLBACK")
                raise

    # --- Webhooks & Stats ---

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

    async def get_stats(
        self,
        *,
        active_networks: list[str],
        watcher_enabled: bool,
        allow_partial_payments: bool = False,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        cur = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                COALESCE(SUM(CASE WHEN status = 'partially_paid' THEN 1 ELSE 0 END), 0) AS partially_paid_count,
                COALESCE(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END), 0) AS paid_count,
                COALESCE(SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END), 0) AS expired_count,
                COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count,
                COALESCE(SUM(CASE WHEN status = 'paid' AND asset = 'USDT' THEN paid_amount_micro ELSE 0 END), 0) AS total_usdt_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'TON' THEN paid_amount_micro ELSE 0 END), 0) AS ton_paid_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'TRC20' THEN paid_amount_micro ELSE 0 END), 0) AS trc20_paid_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'BEP20' THEN paid_amount_micro ELSE 0 END), 0) AS bep20_paid_micro,
                COALESCE(SUM(CASE WHEN status = 'paid' AND network = 'TON_NATIVE' THEN paid_amount_micro ELSE 0 END), 0) AS ton_native_paid_micro
            FROM invoices
            """
        )
        inv = await cur.fetchone()

        lcur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM payment_links WHERE active = 1")
        lrow = await lcur.fetchone()

        ccur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM checks WHERE status = 'active'")
        crow = await ccur.fetchone()

        clcur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM check_claims WHERE payout_status = 'pending'")
        clrow = await clcur.fetchone()

        pcur = await self.conn.execute("SELECT COUNT(*) AS cnt FROM promo_codes WHERE active = 1")
        prow = await pcur.fetchone()

        wcur = await self.conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(success), 0) AS ok FROM webhook_deliveries"
        )
        wh = await wcur.fetchone()
        wh_total = int(wh["total"] or 0)
        wh_ok = int(wh["ok"] or 0)
        rate = int((wh_ok * 100) // wh_total) if wh_total > 0 else 100

        # Build 7-day UTC settlement series (separate USDT and TON units!)
        today = datetime.fromtimestamp(ts, tz=timezone.utc).date()
        days_order = [(today - timedelta(days=i)) for i in range(6, -1, -1)]
        day_buckets: dict[str, dict[str, int]] = {
            d.isoformat(): {"usdt": 0, "ton": 0, "count": 0} for d in days_order
        }
        start_ts = int(datetime(days_order[0].year, days_order[0].month, days_order[0].day, tzinfo=timezone.utc).timestamp())
        scur = await self.conn.execute(
            """
            SELECT asset, paid_amount_micro, paid_at
            FROM invoices
            WHERE status = 'paid' AND paid_at IS NOT NULL AND paid_at >= ?
            """,
            (start_ts,),
        )
        for srow in await scur.fetchall():
            day_key = datetime.fromtimestamp(int(srow["paid_at"]), tz=timezone.utc).date().isoformat()
            if day_key in day_buckets:
                day_buckets[day_key]["count"] += 1
                if srow["asset"] == "TON":
                    day_buckets[day_key]["ton"] += int(srow["paid_amount_micro"])
                else:
                    day_buckets[day_key]["usdt"] += int(srow["paid_amount_micro"])

        daily_series = [
            {
                "day": d.strftime("%d.%m"),
                "usdt_volume": format_micro_to_usdt(day_buckets[d.isoformat()]["usdt"]),
                "ton_volume": format_micro_to_usdt(day_buckets[d.isoformat()]["ton"]),
                "paid_count": day_buckets[d.isoformat()]["count"],
            }
            for d in days_order
        ]

        return {
            "total_volume_usdt": format_micro_to_usdt(int(inv["total_usdt_micro"] or 0)),
            "total_invoices": int(inv["total"] or 0),
            "pending_count": int(inv["pending_count"] or 0),
            "partially_paid_count": int(inv["partially_paid_count"] or 0),
            "paid_count": int(inv["paid_count"] or 0),
            "expired_count": int(inv["expired_count"] or 0),
            "cancelled_count": int(inv["cancelled_count"] or 0),
            "ton_paid_volume_usdt": format_micro_to_usdt(int(inv["ton_paid_micro"] or 0)),
            "trc20_paid_volume_usdt": format_micro_to_usdt(int(inv["trc20_paid_micro"] or 0)),
            "bep20_paid_volume_usdt": format_micro_to_usdt(int(inv["bep20_paid_micro"] or 0)),
            "ton_native_paid_volume_ton": format_micro_to_usdt(int(inv["ton_native_paid_micro"] or 0)),
            "active_links_count": int(lrow["cnt"] or 0),
            "active_checks_count": int(crow["cnt"] or 0),
            "pending_claims_count": int(clrow["cnt"] or 0),
            "active_promos_count": int(prow["cnt"] or 0),
            "webhook_total": wh_total,
            "webhook_success_rate": rate,
            "active_networks": active_networks,
            "watcher_enabled": watcher_enabled,
            "allow_partial_payments": allow_partial_payments,
            "daily_series": daily_series,
        }
