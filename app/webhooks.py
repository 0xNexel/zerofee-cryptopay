"""Outbound HMAC-signed webhook dispatcher with SSRF guardrails and retry backoff."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from app.db import Database
from app.schemas import format_micro_to_usdt
from app.security import sign_webhook_payload, validate_safe_http_url

logger = logging.getLogger(__name__)


def build_invoice_paid_event(invoice: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": "invoice.paid",
        "invoice_id": invoice["id"],
        "order_id": invoice["order_id"],
        "network": invoice["network"],
        "amount_usdt": format_micro_to_usdt(int(invoice["paid_amount_micro"])),
        "expected_amount_usdt": format_micro_to_usdt(int(invoice["expected_amount_micro"])),
        "paid_amount_micro": int(invoice["paid_amount_micro"]),
        "tx_hash": invoice["tx_hash"],
        "payer_address": invoice["payer_address"],
        "memo": invoice["memo"],
        "paid_at": invoice["paid_at"],
    }


async def dispatch_invoice_webhook(
    db: Database,
    invoice: dict[str, Any],
    *,
    webhook_secret: str,
    allow_private: bool = False,
    http_client: httpx.AsyncClient | None = None,
    max_attempts: int = 3,
    backoff_seconds: float = 0.5,
) -> bool:
    """Send a signed webhook for a paid invoice. Returns True on 2xx delivery."""
    target_url = invoice.get("webhook_url")
    if not target_url:
        return False

    try:
        safe_url = validate_safe_http_url(target_url, allow_private=allow_private)
    except ValueError as exc:
        logger.warning("Blocked webhook URL for invoice %s: %s", invoice["id"], exc)
        await db.record_webhook_delivery(
            invoice_id=invoice["id"],
            target_url=target_url,
            event="invoice.paid",
            status_code=None,
            success=False,
            attempt=1,
            error_message=f"Blocked by SSRF policy: {exc}",
        )
        return False

    payload = build_invoice_paid_event(invoice)
    raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(connect=4.0, read=8.0, write=4.0, pool=4.0),
        follow_redirects=False,
    )
    try:
        for attempt in range(1, max_attempts + 1):
            ts = int(time.time())
            sig = sign_webhook_payload(raw_body, ts, webhook_secret)
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "ZeroFee-CryptoPay/1.0",
                "X-ZeroFee-Event": "invoice.paid",
                "X-ZeroFee-Timestamp": str(ts),
                "X-ZeroFee-Signature": sig,
                "Idempotency-Key": f"{invoice['id']}:paid",
            }
            status_code: int | None = None
            err: str | None = None
            try:
                resp = await client.post(safe_url, content=raw_body, headers=headers, follow_redirects=False)
                status_code = resp.status_code
                ok = 200 <= resp.status_code < 300
                if not ok:
                    err = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                ok = False
                err = f"{type(exc).__name__}"

            await db.record_webhook_delivery(
                invoice_id=invoice["id"],
                target_url=safe_url,
                event="invoice.paid",
                status_code=status_code,
                success=ok,
                attempt=attempt,
                error_message=err,
            )
            if ok:
                return True
            if attempt < max_attempts:
                await asyncio.sleep(backoff_seconds * (2 ** (attempt - 1)))
        return False
    finally:
        if owns_client:
            await client.aclose()
