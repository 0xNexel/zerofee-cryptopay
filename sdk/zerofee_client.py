"""Drop-in async Python client and webhook verifier for ZeroFee CryptoPay."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import httpx


def verify_webhook_signature(
    raw_body: bytes,
    signature: str | None,
    timestamp_header: str | None,
    webhook_secret: str,
    max_age_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify ``X-ZeroFee-Signature`` over ``{timestamp}.{raw_body}`` in constant time."""
    if not signature or not timestamp_header or not webhook_secret:
        return False
    try:
        ts = int(timestamp_header.strip())
    except ValueError:
        return False
    current = int(time.time()) if now_ts is None else now_ts
    if abs(current - ts) > max_age_seconds:
        return False
    mac = hmac.new(webhook_secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(f"{ts}.".encode("utf-8"))
    mac.update(raw_body)
    expected = mac.hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


class ZeroFeeClient:
    """Minimal async API client for ZeroFee CryptoPay (compatible with aiogram 3 & FastAPI)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._timeout = timeout
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers={"X-API-Key": self.api_key},
            timeout=self._timeout,
            transport=self._transport,
        )

    async def create_invoice(
        self,
        *,
        order_id: str,
        network: str,
        amount_usdt: str,
        description: str | None = None,
        webhook_url: str | None = None,
        return_url: str | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "order_id": order_id,
            "network": network,
            "amount_usdt": str(amount_usdt),
        }
        if description is not None:
            payload["description"] = description
        if webhook_url is not None:
            payload["webhook_url"] = webhook_url
        if return_url is not None:
            payload["return_url"] = return_url
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds

        async with self._client() as client:
            resp = await client.post("/api/v1/invoices", json=payload)
            resp.raise_for_status()
            return resp.json()

    async def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        async with self._client() as client:
            resp = await client.get(f"/api/v1/invoices/{invoice_id}")
            resp.raise_for_status()
            return resp.json()

    async def get_stats(self) -> dict[str, Any]:
        async with self._client() as client:
            resp = await client.get("/api/v1/stats")
            resp.raise_for_status()
            return resp.json()

    def absolute_pay_url(self, invoice: dict[str, Any]) -> str:
        return f"{self.base_url}{invoice['pay_url']}"
