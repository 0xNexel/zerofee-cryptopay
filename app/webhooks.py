"""Outbound HMAC-signed webhook dispatcher with SSRF guardrails and retry backoff."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from app.config import Settings
from app.cryptobot_compat import sign_cryptobot_webhook
from app.db import Database
from app.notifier import format_webhook_failure_notification, send_telegram_alert
from app.schemas import format_micro_to_usdt
from app.security import sign_webhook_payload, validate_safe_http_url

logger = logging.getLogger(__name__)


def build_invoice_paid_event(invoice: dict[str, Any], *, event_name: str = "invoice.paid") -> dict[str, Any]:
    asset = str(invoice.get("asset") or "USDT")
    paid_micro = int(invoice["paid_amount_micro"])
    expected_micro = int(invoice["expected_amount_micro"])
    remaining_micro = max(0, expected_micro - paid_micro)
    payload: dict[str, Any] = {
        "event": event_name,
        "invoice_id": invoice["id"],
        "order_id": invoice["order_id"],
        "network": invoice["network"],
        "asset": asset,
        "amount_usdt": format_micro_to_usdt(paid_micro),
        "expected_amount_usdt": format_micro_to_usdt(expected_micro),
        "remaining_amount_usdt": format_micro_to_usdt(remaining_micro),
        "paid_amount_micro": paid_micro,
        "status": invoice["status"],
        "tx_hash": invoice["tx_hash"],
        "payer_address": invoice["payer_address"],
        "memo": invoice["memo"],
        "paid_at": invoice["paid_at"],
    }
    if invoice.get("fiat_currency") and invoice.get("fiat_amount"):
        payload["fiat_currency"] = invoice["fiat_currency"]
        payload["fiat_amount"] = invoice["fiat_amount"]
        payload["exchange_rate"] = invoice.get("exchange_rate")
    if invoice.get("promo_code"):
        payload["promo_code"] = invoice["promo_code"]
        payload["discount_amount_usdt"] = format_micro_to_usdt(int(invoice.get("discount_micro") or 0))
    if invoice.get("link_id"):
        payload["link_id"] = invoice["link_id"]
    return payload


def build_check_claimed_event(check: dict[str, Any], claim: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": "check.claimed",
        "check_id": check["id"],
        "check_code": check["code"],
        "claim_id": claim["id"],
        "network": check["network"],
        "asset": check["asset"],
        "amount_usdt": format_micro_to_usdt(int(claim["amount_micro"])),
        "recipient_address": claim["recipient_address"],
        "recipient_contact": claim.get("recipient_contact"),
        "activations_used": int(check["activations_used"]),
        "max_activations": int(check["max_activations"]),
        "created_at": claim["created_at"],
    }


async def dispatch_event_webhook(
    db: Database,
    *,
    subject_id: str,
    target_url: str | None,
    event_name: str,
    payload: dict[str, Any],
    webhook_secret: str,
    api_key: str | None = None,
    settings: Settings | None = None,
    allow_private: bool = False,
    http_client: httpx.AsyncClient | None = None,
    max_attempts: int = 3,
    backoff_seconds: float = 0.5,
) -> bool:
    """Send a signed event webhook with SSRF checks and bounded exponential backoff."""
    if not target_url:
        return False

    try:
        safe_url = validate_safe_http_url(target_url, allow_private=allow_private)
    except ValueError as exc:
        logger.warning("Blocked webhook URL for %s: %s", subject_id, exc)
        await db.record_webhook_delivery(
            invoice_id=subject_id,
            target_url=target_url,
            event=event_name,
            status_code=None,
            success=False,
            attempt=1,
            error_message=f"Blocked by SSRF policy: {exc}",
        )
        return False

    raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(connect=4.0, read=8.0, write=4.0, pool=4.0),
        follow_redirects=False,
    )
    last_error = "Delivery failed"
    try:
        for attempt in range(1, max_attempts + 1):
            ts = int(time.time())
            sig = sign_webhook_payload(raw_body, ts, webhook_secret)
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "ZeroFee-CryptoPay/3.0",
                "X-ZeroFee-Event": event_name,
                "X-ZeroFee-Timestamp": str(ts),
                "X-ZeroFee-Signature": sig,
                "Idempotency-Key": f"{subject_id}:{event_name}",
            }
            if api_key:
                headers["Crypto-Pay-API-Signature"] = sign_cryptobot_webhook(raw_body, api_key)

            status_code: int | None = None
            err: str | None = None
            try:
                resp = await client.post(safe_url, content=raw_body, headers=headers, follow_redirects=False)
                status_code = resp.status_code
                ok = 200 <= resp.status_code < 300
                if not ok:
                    err = f"HTTP {resp.status_code}"
                    last_error = err
            except httpx.HTTPError as exc:
                ok = False
                err = f"{type(exc).__name__}"
                last_error = err

            await db.record_webhook_delivery(
                invoice_id=subject_id,
                target_url=safe_url,
                event=event_name,
                status_code=status_code,
                success=ok,
                attempt=attempt,
                error_message=err,
            )
            if ok:
                return True
            if attempt < max_attempts:
                await asyncio.sleep(backoff_seconds * (2 ** (attempt - 1)))

        if settings is not None:
            await send_telegram_alert(
                settings,
                format_webhook_failure_notification(
                    {"id": subject_id, "order_id": payload.get("order_id") or payload.get("check_code") or ""},
                    last_error,
                ),
                http_client=http_client,
            )
        return False
    finally:
        if owns_client:
            await client.aclose()


async def dispatch_invoice_webhook(
    db: Database,
    invoice: dict[str, Any],
    *,
    webhook_secret: str,
    api_key: str | None = None,
    settings: Settings | None = None,
    event_name: str = "invoice.paid",
    allow_private: bool = False,
    http_client: httpx.AsyncClient | None = None,
    max_attempts: int = 3,
    backoff_seconds: float = 0.5,
) -> bool:
    payload = build_invoice_paid_event(invoice, event_name=event_name)
    return await dispatch_event_webhook(
        db,
        subject_id=invoice["id"],
        target_url=invoice.get("webhook_url"),
        event_name=event_name,
        payload=payload,
        webhook_secret=webhook_secret,
        api_key=api_key,
        settings=settings,
        allow_private=allow_private,
        http_client=http_client,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
    )
