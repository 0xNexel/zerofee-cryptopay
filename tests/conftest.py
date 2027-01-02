"""Pytest fixtures using a real ephemeral SQLite DB and FastAPI ASGITransport."""

from __future__ import annotations

import pathlib

import httpx
import pytest_asyncio

from app.config import Settings
from app.db import Database
from app.main import create_app

TEST_API_KEY = "test_api_key_0123456789abcdef_prod"
TEST_WEBHOOK_SECRET = "test_webhook_secret_0123456789abcdef"
TEST_TON_WALLET = "UQTestWalletAddressForZeroFeeCryptoPayTON0001"
TEST_TRC20_WALLET = "TTestWalletAddressForZeroFeeTRC20001"


@pytest_asyncio.fixture
async def test_settings(tmp_path: pathlib.Path) -> Settings:
    return Settings(
        app_env="test",
        database_path=str(tmp_path / "zerofee_test.db"),
        api_key=TEST_API_KEY,
        webhook_secret=TEST_WEBHOOK_SECRET,
        ton_wallet_address=TEST_TON_WALLET,
        trc20_wallet_address=TEST_TRC20_WALLET,
        toncenter_api_key="",
        tron_pro_api_key="",
        invoice_ttl_seconds=1800,
        watcher_interval_seconds=60,
        watcher_enabled=False,
        allow_private_webhooks=False,
    )


@pytest_asyncio.fixture
async def db(test_settings: Settings):
    database = Database(test_settings.database_path)
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


@pytest_asyncio.fixture
async def client(test_settings: Settings):
    app = create_app(test_settings)
    await app.state.db.connect()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac
    finally:
        await app.state.db.close()
