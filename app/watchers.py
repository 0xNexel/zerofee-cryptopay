"""On-chain watchers for official USDT (TON/TRC20/BEP20) and Native TON transfers."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import (
    BSC_USDT_CONTRACT,
    ERC20_TRANSFER_TOPIC,
    Settings,
    TON_USDT_MASTER_FRIENDLY,
    TON_USDT_MASTER_RAW,
    TRON_USDT_CONTRACT,
)
from app.db import Database
from app.notifier import (
    format_paid_notification,
    format_partial_payment_notification,
    send_telegram_alert,
)
from app.webhooks import dispatch_invoice_webhook

logger = logging.getLogger(__name__)

TRONGRID_BASE = "https://api.trongrid.io"
TONCENTER_V3_BASE = "https://toncenter.com"

_TON_OFFICIAL_MASTERS = frozenset({
    TON_USDT_MASTER_FRIENDLY.lower(),
    TON_USDT_MASTER_RAW.lower(),
})
_BSC_USDT_LOWER = BSC_USDT_CONTRACT.lower()
_WEI_TO_MICRO_DIVISOR = 10**12  # BEP20 USDT has 18 decimals; micro-USDT has 6 decimals
_NANOTON_TO_MICRO_DIVISOR = 1000  # 1 TON = 1e9 nanoTON; micro-TON = 1e6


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


def parse_ton_native_transfers(data: dict[str, Any]) -> list[IncomingTransfer]:
    """Extract incoming non-aborted native TON transfers from Toncenter v3 transactions."""
    results: list[IncomingTransfer] = []
    for tx in data.get("transactions") or []:
        if not isinstance(tx, dict):
            continue
        desc = tx.get("description") or {}
        if desc.get("aborted") is True:
            continue
        in_msg = tx.get("in_msg") or {}
        if not isinstance(in_msg, dict):
            continue
        if in_msg.get("bounced") is True:
            continue
        tx_hash = str(tx.get("hash") or "").strip()
        to_addr = str(in_msg.get("destination") or "").strip()
        from_addr = str(in_msg.get("source") or "").strip() or None
        raw_val = in_msg.get("value")
        ts_raw = tx.get("now")
        if not tx_hash or not to_addr or raw_val is None or ts_raw is None:
            continue

        msg_content = in_msg.get("message_content") or {}
        decoded = msg_content.get("decoded") if isinstance(msg_content, dict) else None
        memo_raw = ""
        if isinstance(decoded, dict):
            memo_raw = str(decoded.get("comment") or decoded.get("text") or "")
        elif isinstance(in_msg.get("comment"), str):
            memo_raw = in_msg["comment"]
        memo = memo_raw.strip() or None

        try:
            nano_val = int(str(raw_val))
            amount_micro = nano_val // _NANOTON_TO_MICRO_DIVISOR
            ts_sec = int(ts_raw)
        except (TypeError, ValueError):
            continue
        if nano_val <= 0 or amount_micro <= 0:
            continue
        results.append(
            IncomingTransfer(
                network="TON_NATIVE",
                tx_hash=tx_hash,
                to_address=to_addr,
                from_address=from_addr,
                amount_micro=amount_micro,
                timestamp_sec=ts_sec,
                contract_or_master="TON_NATIVE",
                memo=memo,
            )
        )
    return results


def _topic_to_evm_address(topic: str) -> str | None:
    cleaned = topic.strip().lower()
    if not cleaned.startswith("0x") or len(cleaned) != 66:
        return None
    return "0x" + cleaned[-40:]


def parse_bsc_rpc_logs(
    data: dict[str, Any],
    *,
    block_timestamps: dict[int, int] | None = None,
    default_timestamp_sec: int | None = None,
) -> list[IncomingTransfer]:
    """Parse eth_getLogs ERC20 Transfer events strictly from official BSC USDT contract."""
    results: list[IncomingTransfer] = []
    fallback_ts = int(time.time()) if default_timestamp_sec is None else default_timestamp_sec
    for log in data.get("result") or []:
        if not isinstance(log, dict):
            continue
        if log.get("removed") is True:
            continue
        contract = str(log.get("address") or "").strip().lower()
        if contract != _BSC_USDT_LOWER:
            continue
        topics = log.get("topics") or []
        if len(topics) < 3 or str(topics[0]).strip().lower() != ERC20_TRANSFER_TOPIC:
            continue
        from_addr = _topic_to_evm_address(str(topics[1]))
        to_addr = _topic_to_evm_address(str(topics[2]))
        tx_hash = str(log.get("transactionHash") or "").strip()
        raw_data = str(log.get("data") or "").strip()
        if not from_addr or not to_addr or not tx_hash or not raw_data.startswith("0x"):
            continue
        try:
            raw_wei = int(raw_data, 16)
            amount_micro = raw_wei // _WEI_TO_MICRO_DIVISOR
            blk_hex = str(log.get("blockNumber") or "").strip()
            blk_num = int(blk_hex, 16) if blk_hex.startswith("0x") else None
        except ValueError:
            continue
        if raw_wei <= 0 or amount_micro <= 0:
            continue
        ts_sec = fallback_ts
        if block_timestamps is not None and blk_num is not None and blk_num in block_timestamps:
            ts_sec = block_timestamps[blk_num]

        results.append(
            IncomingTransfer(
                network="BEP20",
                tx_hash=tx_hash,
                to_address=to_addr,
                from_address=from_addr,
                amount_micro=amount_micro,
                timestamp_sec=ts_sec,
                contract_or_master=BSC_USDT_CONTRACT,
            )
        )
    return results


async def match_and_settle_transfers(
    db: Database,
    settings: Settings,
    transfers: list[IncomingTransfer],
    *,
    network: str,
    allow_partial: bool | None = None,
    http_client: httpx.AsyncClient | None = None,
    now_ts: int | None = None,
) -> list[str]:
    """Match confirmed transfers against pending/partially_paid invoices atomically."""
    ts = int(time.time()) if now_ts is None else now_ts
    partial_ok = settings.allow_partial_payments if allow_partial is None else allow_partial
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

            if network == "TRC20":
                if tx.contract_or_master != TRON_USDT_CONTRACT:
                    continue
                if tx.to_address != inv["wallet_address"]:
                    continue
                if tx.amount_micro != int(inv["expected_amount_micro"]):
                    continue
            elif network == "BEP20":
                if tx.contract_or_master.lower() != _BSC_USDT_LOWER:
                    continue
                if tx.to_address.lower() != str(inv["wallet_address"]).lower():
                    continue
                if tx.amount_micro != int(inv["expected_amount_micro"]):
                    continue
            elif network == "TON":
                if tx.contract_or_master.lower() not in _TON_OFFICIAL_MASTERS:
                    continue
                if not inv["memo"] or not tx.memo or tx.memo.strip().upper() != str(inv["memo"]).upper():
                    continue
            elif network == "TON_NATIVE":
                if tx.contract_or_master != "TON_NATIVE":
                    continue
                if not inv["memo"] or not tx.memo or tx.memo.strip().upper() != str(inv["memo"]).upper():
                    continue
            else:
                continue

            if partial_ok and network in {"TON", "TON_NATIVE"}:
                applied, new_status = await db.record_invoice_payment_atomic(
                    invoice_id=inv["id"],
                    network=network,
                    tx_hash=tx.tx_hash,
                    amount_micro=tx.amount_micro,
                    payer_address=tx.from_address,
                    now_ts=ts,
                )
                if applied:
                    fresh = await db.get_invoice(inv["id"])
                    if fresh:
                        event_name = "invoice.paid" if new_status == "paid" else "invoice.partially_paid"
                        if fresh.get("webhook_url"):
                            await dispatch_invoice_webhook(
                                db,
                                fresh,
                                webhook_secret=settings.webhook_secret,
                                api_key=settings.api_key,
                                settings=settings,
                                event_name=event_name,
                                allow_private=settings.allow_private_webhooks,
                                http_client=http_client,
                            )
                        if new_status == "paid":
                            settled_ids.append(inv["id"])
                            await send_telegram_alert(
                                settings,
                                format_paid_notification(fresh),
                                http_client=http_client,
                            )
                            break
                        else:
                            await send_telegram_alert(
                                settings,
                                format_partial_payment_notification(fresh, tx.amount_micro),
                                http_client=http_client,
                            )
                continue

            if tx.amount_micro < int(inv["expected_amount_micro"]):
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
                if fresh:
                    if fresh.get("webhook_url"):
                        await dispatch_invoice_webhook(
                            db,
                            fresh,
                            webhook_secret=settings.webhook_secret,
                            api_key=settings.api_key,
                            settings=settings,
                            allow_private=settings.allow_private_webhooks,
                            http_client=http_client,
                        )
                    await send_telegram_alert(
                        settings,
                        format_paid_notification(fresh),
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


async def fetch_ton_native_transfers(client: httpx.AsyncClient, settings: Settings) -> list[IncomingTransfer]:
    wallet = settings.ton_wallet_address
    if not wallet:
        return []
    headers: dict[str, str] = {}
    if settings.toncenter_api_key:
        headers["X-API-Key"] = settings.toncenter_api_key
    url = f"{TONCENTER_V3_BASE}/api/v3/transactions"
    params = {"account": wallet, "limit": "50", "sort": "desc"}
    resp = await client.get(url, params=params, headers=headers)
    resp.raise_for_status()
    return parse_ton_native_transfers(resp.json())


async def fetch_bep20_transfers(client: httpx.AsyncClient, settings: Settings) -> list[IncomingTransfer]:
    wallet = settings.bep20_wallet_address
    if not wallet:
        return []
    rpc_url = settings.bsc_rpc_url
    blk_resp = await client.post(
        rpc_url,
        json={"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1},
    )
    blk_resp.raise_for_status()
    latest_hex = blk_resp.json().get("result")
    if not isinstance(latest_hex, str) or not latest_hex.startswith("0x"):
        return []
    latest_blk = int(latest_hex, 16)
    from_blk = max(0, latest_blk - 400)
    padded_wallet = "0x" + ("0" * 24) + wallet.lower().removeprefix("0x")
    logs_resp = await client.post(
        rpc_url,
        json={
            "jsonrpc": "2.0",
            "method": "eth_getLogs",
            "params": [
                {
                    "fromBlock": hex(from_blk),
                    "toBlock": hex(latest_blk),
                    "address": BSC_USDT_CONTRACT,
                    "topics": [ERC20_TRANSFER_TOPIC, None, padded_wallet],
                }
            ],
            "id": 2,
        },
    )
    logs_resp.raise_for_status()
    raw_logs = logs_resp.json()
    block_ts: dict[int, int] = {}
    unique_blocks = {
        str(log.get("blockNumber"))
        for log in (raw_logs.get("result") or [])
        if isinstance(log, dict) and isinstance(log.get("blockNumber"), str)
    }
    for blk_hex in list(unique_blocks)[:10]:
        try:
            bresp = await client.post(
                rpc_url,
                json={"jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": [blk_hex, False], "id": 3},
            )
            bresp.raise_for_status()
            ts_hex = (bresp.json().get("result") or {}).get("timestamp")
            if isinstance(ts_hex, str) and ts_hex.startswith("0x"):
                block_ts[int(blk_hex, 16)] = int(ts_hex, 16)
        except Exception:
            continue
    return parse_bsc_rpc_logs(raw_logs, block_timestamps=block_ts)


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
        try:
            native_txs = await fetch_ton_native_transfers(client, settings)
            await match_and_settle_transfers(db, settings, native_txs, network="TON_NATIVE", http_client=client)
        except Exception as exc:
            logger.warning("TON_NATIVE watcher cycle error: %s", type(exc).__name__)
    if settings.bep20_wallet_address:
        try:
            bep_txs = await fetch_bep20_transfers(client, settings)
            await match_and_settle_transfers(db, settings, bep_txs, network="BEP20", http_client=client)
        except Exception as exc:
            logger.warning("BEP20 watcher cycle error: %s", type(exc).__name__)
