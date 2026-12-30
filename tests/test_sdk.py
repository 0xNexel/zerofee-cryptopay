"""Integration tests for the drop-in ZeroFeeClient Python SDK."""

from __future__ import annotations

import httpx
import pytest

from app.main import create_app
from sdk.zerofee_client import ZeroFeeClient
from tests.conftest import TEST_API_KEY


@pytest.mark.asyncio
async def test_sdk_create_get_and_stats(test_settings):
    app = create_app(test_settings)
    await app.state.db.connect()
    try:
        transport = httpx.ASGITransport(app=app)
        sdk = ZeroFeeClient("https://pay.local", TEST_API_KEY, transport=transport)
        inv = await sdk.create_invoice(
            order_id="sdk-order-42",
            network="TON",
            amount_usdt="19.99",
            description="SDK Test",
        )
        assert inv["expected_amount_usdt"] == "19.99"
        assert sdk.absolute_pay_url(inv) == f"https://pay.local/pay/{inv['id']}"

        fetched = await sdk.get_invoice(inv["id"])
        assert fetched["id"] == inv["id"]

        stats = await sdk.get_stats()
        assert stats["total_invoices"] == 1
        assert stats["pending_count"] == 1
    finally:
        await app.state.db.close()
