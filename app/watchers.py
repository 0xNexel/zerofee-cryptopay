"""On-chain watchers for official USDT transfers on TRON (TRC20) and TON (Jetton)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import (
    Settings,
    TON_USDT_MASTER_FRIENDLY,
    TON_USDT_MASTER_RAW,
    TRON_USDT_CONTRACT,
)
from app.db import Database
from app.webhooks import dispatch_invoice_webhook

logger = logging.getLogger(__name__)

TRONGRID_BASE = "https://api.trongrid.io"
TONCENTER_V3_BASE = "https://toncenter.com"

_TON_OFFICIAL_MASTERS = frozenset({
    TON_USDT_MASTER_FRIENDLY.lower(),
    TON_USDT_MASTER_RAW.lower(),
})


@dataclass(frozen=True)
class IncomingTransfer:
    network: str
    tx_hash: str
    to_address: str
    from_address: str | None
    amount_micro: int
    timestamp_sec: int
    contract_or_master: str
    memo: str | None = None


def parse_trongrid_transfers(data: dict[str, Any]) -> list[IncomingTransfer]:
    """Extract only confirmed official USDT TRC20 incoming transfers."""
    results: list[IncomingTransfer] = []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        token_info = item.get("token_info") or {}
        contract = str(token_info.get("address") or "").strip()
        if contract != TRON_USDT_CONTRACT:
            continue  # Strictly reject spoofed tokens masquerading as USDT
        tx_hash = str(item.get("transaction_id") or "").strip()
        to_addr = str(item.get("to") or "").strip()
        from_addr = str(item.get("from") or "").strip() or None
        raw_val = item.get("value")
        ts_ms = item.get("block_timestamp")
        if not tx_hash or not to_addr or raw_val is None or ts_ms is None:
            continue
        try:
            amount_micro = int(str(raw_val))
            ts_sec = int(ts_ms) // 1000
        except (TypeError, ValueError):
            continue
        if amount_micro <= 0:
            continue
        results.append(
            IncomingTransfer(
                network="TRC20",
                tx_hash=tx_hash,
                to_address=to_addr,
                from_address=from_addr,
                amount_micro=amount_micro,
                timestamp_sec=ts_sec,
                contract_or_master=contract,
            )
        )
    return results


def parse_toncenter_transfers(data: dict[str, Any]) -> list[IncomingTransfer]:
    """Extract only official TON USDT Jetton transfers with decoded comment memo."""
    results: list[IncomingTransfer] = []
    for item in data.get("jetton_transfers") or []:
        if not isinstance(item, dict):
            continue
        if item.get("transaction_aborted") is True:
            continue
        master = str(item.get("jetton_master") or "").strip()
        if master.lower() not in _TON_OFFICIAL_MASTERS:
            continue  # Strictly reject spoofed Jettons
        tx_hash = str(item.get("transaction_hash") or "").strip()
        to_addr = str(item.get("destination") or "").strip()
        from_addr = str(item.get("source") or "").strip() or None
        raw_amt = item.get("amount")
        ts_raw = item.get("transaction_now")
        memo_raw = item.get("decoded_forward_payload") or item.get("comment") or ""
        if isinstance(memo_raw, dict):
            memo_raw = str(memo_raw.get("text") or "")
        memo = str(memo_raw).strip() or None
        if not tx_hash or not to_addr or raw_amt is None or ts_raw is None:
            continue
        try:
            amount_micro = int(str(raw_amt))
            ts_sec = int(ts_raw)
        except (TypeError, ValueError):
            continue
        if amount_micro <= 0:
            continue
        results.append(
            IncomingTransfer(
                network="TON",
                tx_hash=tx_hash,
                to_address=to_addr,
                from_address=from_addr,
                amount_micro=amount_micro,
                timestamp_sec=ts_sec,
                contract_or_master=master,
                memo=memo,
            )
        )
    return results


async def match_and_settle_transfers(
    db: Database,
    settings: Settings,
    transfers: list[IncomingTransfer],
    *,
    network: str,
    http_client: httpx.AsyncClient | None = None,
    now_ts: int | None = None,
) -> list[str]:
    """Match confirmed transfers against pending invoices and settle atomically."""
    ts = int(time.time()) if now_ts is None else now_ts
    await db.expire_stale_invoices(ts)
    pending = await db.list_pending_invoices(network, now_ts=ts)
    if not pending or not transfers:
        return []

    settled_ids: list[str] = []
    for inv in pending:
        for tx in transfers:
            if tx.network != network:
                continue
            if tx.timestamp_sec < int(inv["created_at"]) or tx.timestamp_sec > int(inv["expires_at"]):
                continue
            if tx.amount_micro < int(inv["expected_amount_micro"]):
                continue

            if network == "TRC20":
                if tx.contract_or_master != TRON_USDT_CONTRACT:
                    continue
                if tx.to_address != inv["wallet_address"]:
                    continue
                if tx.amount_micro != int(inv["expected_amount_micro"]):
                    continue
            elif network == "TON":
                if tx.contract_or_master.lower() not in _TON_OFFICIAL_MASTERS:
                    continue
                if not inv["memo"] or not tx.memo or tx.memo.strip().upper() != str(inv["memo"]).upper():
                    continue
            else:
                continue

            won = await db.mark_invoice_paid_atomic(
                invoice_id=inv["id"],
                network=network,
                tx_hash=tx.tx_hash,
                paid_amount_micro=tx.amount_micro,
                payer_address=tx.from_address,
                now_ts=ts,
            )
            if won:
                settled_ids.append(inv["id"])
                fresh = await db.get_invoice(inv["id"])
                if fresh and fresh.get("webhook_url"):
                    await dispatch_invoice_webhook(
                        db,
                        fresh,
                        webhook_secret=settings.webhook_secret,
                        allow_private=settings.allow_private_webhooks,
                        http_client=http_client,
                    )
                break
    return settled_ids


async def fetch_trc20_transfers(client: httpx.AsyncClient, settings: Settings) -> list[IncomingTransfer]:
    wallet = settings.trc20_wallet_address
    if not wallet:
        return []
    headers: dict[str, str] = {}
    if settings.tron_pro_api_key:
        headers["TRON-PRO-API-KEY"] = settings.tron_pro_api_key
    url = f"{TRONGRID_BASE}/v1/accounts/{wallet}/transactions/trc20"
    params = {"only_confirmed": "true", "only_to": "true", "limit": "50"}
    resp = await client.get(url, params=params, headers=headers)
    resp.raise_for_status()
    return parse_trongrid_transfers(resp.json())


async def fetch_ton_transfers(client: httpx.AsyncClient, settings: Settings) -> list[IncomingTransfer]:
    wallet = settings.ton_wallet_address
    if not wallet:
        return []
    headers: dict[str, str] = {}
    if settings.toncenter_api_key:
        headers["X-API-Key"] = settings.toncenter_api_key
    url = f"{TONCENTER_V3_BASE}/api/v3/jetton/transfers"
    params = {"destination": wallet, "jetton_master": TON_USDT_MASTER_FRIENDLY, "limit": "50"}
    resp = await client.get(url, params=params, headers=headers)
    resp.raise_for_status()
    return parse_toncenter_transfers(resp.json())


async def run_watcher_cycle(db: Database, settings: Settings, client: httpx.AsyncClient) -> None:
    await db.expire_stale_invoices()
    if settings.trc20_wallet_address:
        try:
            trc_txs = await fetch_trc20_transfers(client, settings)
            await match_and_settle_transfers(db, settings, trc_txs, network="TRC20", http_client=client)
        except Exception as exc:
            logger.warning("TRC20 watcher cycle error: %s", type(exc).__name__)
    if settings.ton_wallet_address:
        try:
            ton_txs = await fetch_ton_transfers(client, settings)
            await match_and_settle_transfers(db, settings, ton_txs, network="TON", http_client=client)
        except Exception as exc:
            logger.warning("TON watcher cycle error: %s", type(exc).__name__)
