"""Comprehensive v2.0 tests: BEP20, TON Native, Fiat, SVG QR, CryptoBot compat, Payment Links, CSV, Telegram."""

from __future__ import annotations

import pathlib
import re
import time
from decimal import Decimal

import aiosqlite
import httpx
import pytest
import pytest_asyncio

from app.config import BSC_USDT_CONTRACT, ERC20_TRANSFER_TOPIC, Settings
from app.cryptobot_compat import sign_cryptobot_webhook
from app.db import Database
from app.main import create_app
from app.notifier import format_paid_notification, send_telegram_alert
from app.qr import build_wallet_uri, render_qr_svg
from app.rates import RateCache, RateUnavailableError, convert_fiat_to_micro
from app.watchers import (
    match_and_settle_transfers,
    parse_bsc_rpc_logs,
    parse_ton_native_transfers,
)
from app.webhooks import dispatch_invoice_webhook
from sdk.zerofee_client import ZeroFeeClient, verify_cryptobot_signature
from tests.conftest import TEST_API_KEY, TEST_TON_WALLET, TEST_TRC20_WALLET, TEST_WEBHOOK_SECRET

TEST_BEP20_WALLET = "0x111122223333444455556666777788889999AaBb"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def _seeded_rates() -> RateCache:
    cache = RateCache(ttl_seconds=300)
    cache.seed(
        {
            "USDT_USD": Decimal("1.00"),
            "USDT_RUB": Decimal("90.00"),
            "USDT_EUR": Decimal("0.92"),
            "TON_USD": Decimal("5.00"),
            "TON_RUB": Decimal("450.00"),
            "TON_EUR": Decimal("4.60"),
        },
        source="test",
    )
    return cache


def _v2_settings(tmp_path: pathlib.Path, *, tg_token: str = "", tg_chat: str = "") -> Settings:
    return Settings(
        app_env="test",
        database_path=str(tmp_path / "v2_test.db"),
        api_key=TEST_API_KEY,
        webhook_secret=TEST_WEBHOOK_SECRET,
        ton_wallet_address=TEST_TON_WALLET,
        trc20_wallet_address=TEST_TRC20_WALLET,
        bep20_wallet_address=TEST_BEP20_WALLET,
        toncenter_api_key="",
        tron_pro_api_key="",
        telegram_bot_token=tg_token,
        telegram_admin_chat_id=tg_chat,
        public_base_url="https://pay.example.test",
        invoice_ttl_seconds=1800,
        watcher_interval_seconds=60,
        watcher_enabled=False,
        allow_private_webhooks=False,
    )


@pytest_asyncio.fixture
async def v2_app(tmp_path: pathlib.Path):
    settings = _v2_settings(tmp_path)
    app = create_app(settings, rates_cache=_seeded_rates())
    await app.state.db.connect()
    try:
        yield app
    finally:
        await app.state.db.close()


@pytest_asyncio.fixture
async def v2_client(v2_app):
    transport = httpx.ASGITransport(app=v2_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def test_bep20_log_parser_accepts_official_usdt_and_rejects_spoof():
    padded_from = "0x" + ("0" * 24) + "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    padded_to = "0x" + ("0" * 24) + TEST_BEP20_WALLET.lower().removeprefix("0x")
    amount_wei = 12_500_005 * (10**12)  # 12.500005 USDT in 18 decimals

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": [
            {
                "address": "0xdeadbeef00000000000000000000000000000000",  # Fake USDT
                "topics": [ERC20_TRANSFER_TOPIC, padded_from, padded_to],
                "data": hex(amount_wei),
                "transactionHash": "0xfake",
                "blockNumber": "0x10",
            },
            {
                "address": BSC_USDT_CONTRACT.lower(),  # Official BSC USDT
                "topics": [ERC20_TRANSFER_TOPIC, padded_from, padded_to],
                "data": hex(amount_wei),
                "transactionHash": "0xreal_bep20_tx",
                "blockNumber": "0x11",
            },
        ],
    }

    parsed = parse_bsc_rpc_logs(payload, block_timestamps={0x11: 1700000100})
    assert len(parsed) == 1
    assert parsed[0].network == "BEP20"
    assert parsed[0].tx_hash == "0xreal_bep20_tx"
    assert parsed[0].amount_micro == 12_500_005
    assert parsed[0].to_address == TEST_BEP20_WALLET.lower()
    assert parsed[0].timestamp_sec == 1700000100


def test_ton_native_parser_converts_nanoton_and_rejects_aborted():
    payload = {
        "transactions": [
            {
                "hash": "tx_aborted",
                "now": 1700000100,
                "description": {"aborted": True},
                "in_msg": {
                    "destination": TEST_TON_WALLET,
                    "source": "UQSender1",
                    "value": str(2_000_000_000),
                    "message_content": {"decoded": {"comment": "ZF-AAAA111111"}},
                },
            },
            {
                "hash": "tx_valid_native",
                "now": 1700000120,
                "description": {"aborted": False},
                "in_msg": {
                    "destination": TEST_TON_WALLET,
                    "source": "UQSender2",
                    "value": str(2_500_000_000),  # 2.5 TON
                    "bounced": False,
                    "message_content": {"decoded": {"comment": "ZF-NATIVE1234"}},
                },
            },
        ]
    }

    parsed = parse_ton_native_transfers(payload)
    assert len(parsed) == 1
    assert parsed[0].network == "TON_NATIVE"
    assert parsed[0].amount_micro == 2_500_000
    assert parsed[0].memo == "ZF-NATIVE1234"


@pytest.mark.asyncio
async def test_bep20_and_ton_native_settlement_and_telegram_alert(tmp_path: pathlib.Path):
    settings = _v2_settings(tmp_path, tg_token="123456:FAKE_TOKEN", tg_chat="999888777")
    db = Database(settings.database_path)
    await db.connect()
    try:
        now = int(time.time())
        bep1 = await db.create_invoice(
            order_id="bep-1",
            network="BEP20",
            wallet_address=TEST_BEP20_WALLET,
            base_amount_micro=10_000_000,
            ttl_seconds=600,
            now_ts=now,
        )
        bep2 = await db.create_invoice(
            order_id="bep-2",
            network="BEP20",
            wallet_address=TEST_BEP20_WALLET,
            base_amount_micro=10_000_000,
            ttl_seconds=600,
            now_ts=now,
        )
        # Distinct micro-USDT slots allocated on BEP20
        assert bep1["expected_amount_micro"] != bep2["expected_amount_micro"]

        padded_from = "0x" + ("0" * 24) + "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        padded_to = "0x" + ("0" * 24) + TEST_BEP20_WALLET.lower().removeprefix("0x")
        logs = {
            "result": [
                {
                    "address": BSC_USDT_CONTRACT,
                    "topics": [ERC20_TRANSFER_TOPIC, padded_from, padded_to],
                    "data": hex(bep2["expected_amount_micro"] * (10**12)),
                    "transactionHash": "0xbep_win_tx",
                    "blockNumber": "0x20",
                }
            ]
        }
        tg_calls: list[dict] = []

        def mock_handler(request: httpx.Request) -> httpx.Response:
            tg_calls.append({"url": str(request.url), "body": request.content.decode("utf-8")})
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as mock_client:
            txs = parse_bsc_rpc_logs(logs, block_timestamps={0x20: now + 5})
            settled = await match_and_settle_transfers(
                db, settings, txs, network="BEP20", http_client=mock_client, now_ts=now + 6
            )
            assert settled == [bep2["id"]]

            # Also settle a TON_NATIVE invoice
            tn = await db.create_invoice(
                order_id="ton-nat-1",
                network="TON_NATIVE",
                wallet_address=TEST_TON_WALLET,
                base_amount_micro=2_000_000,
                ttl_seconds=600,
                now_ts=now,
            )
            assert tn["asset"] == "TON"
            assert tn["memo"] is not None
            native_txs = parse_ton_native_transfers(
                {
                    "transactions": [
                        {
                            "hash": "tx_nat_win",
                            "now": now + 10,
                            "description": {"aborted": False},
                            "in_msg": {
                                "destination": TEST_TON_WALLET,
                                "source": "UQBuyer",
                                "value": str(2_000_000_000),
                                "message_content": {"decoded": {"comment": tn["memo"]}},
                            },
                        }
                    ]
                }
            )
            settled_nat = await match_and_settle_transfers(
                db, settings, native_txs, network="TON_NATIVE", http_client=mock_client, now_ts=now + 11
            )
            assert settled_nat == [tn["id"]]

        assert len(tg_calls) == 2
        assert "api.telegram.org/bot123456:FAKE_TOKEN/sendMessage" in tg_calls[0]["url"]
        assert "BEP20" in tg_calls[0]["body"]
        assert "TON_NATIVE" in tg_calls[1]["body"]

        # Telegram alert must HTML-escape untrusted order_id
        escaped = format_paid_notification(
            {
                "id": "inv_1",
                "order_id": "<script>alert(1)</script>",
                "network": "TON",
                "asset": "USDT",
                "paid_amount_micro": 1_000_000,
                "tx_hash": "tx123",
            }
        )
        assert "<script>" not in escaped
        assert "&lt;script&gt;" in escaped
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_telegram_alert_fails_softly_on_network_error(tmp_path: pathlib.Path):
    settings = _v2_settings(tmp_path, tg_token="123:tok", tg_chat="42")

    def boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as mock_client:
        ok = await send_telegram_alert(settings, "hello", http_client=mock_client)
        assert ok is False


def test_fiat_conversion_and_sanity_bounds():
    cache = _seeded_rates()
    rates = cache.snapshot()["rates"]
    dec_rates = {k: Decimal(v) for k, v in rates.items()}
    micro_usdt, rate_str = convert_fiat_to_micro(Decimal("900"), "RUB", "USDT", dec_rates)
    assert micro_usdt == 10_000_000
    assert rate_str == "90.00"

    micro_ton, ton_rate = convert_fiat_to_micro(Decimal("900"), "RUB", "TON", dec_rates)
    assert micro_ton == 2_000_000
    assert ton_rate == "450.00"

    # Out-of-bounds rate rejected
    bad_cache = RateCache(ttl_seconds=60)
    with pytest.raises(RateUnavailableError):
        bad_cache.seed(
            {
                "USDT_USD": Decimal("5.00"),  # absurd depeg
                "USDT_RUB": Decimal("90.00"),
                "USDT_EUR": Decimal("0.92"),
                "TON_USD": Decimal("5.00"),
                "TON_RUB": Decimal("450.00"),
                "TON_EUR": Decimal("4.60"),
            }
        )


@pytest.mark.asyncio
async def test_fiat_invoice_fail_closed_503_when_rates_unavailable(tmp_path: pathlib.Path):
    settings = _v2_settings(tmp_path)
    empty_cache = RateCache(ttl_seconds=60)

    async def broken_fetch(_self, _client):
        raise httpx.ConnectError("offline")

    empty_cache._fetch_coingecko = broken_fetch.__get__(empty_cache, RateCache)  # type: ignore[method-assign]
    empty_cache._fetch_binance_cbr = broken_fetch.__get__(empty_cache, RateCache)  # type: ignore[method-assign]
    app = create_app(settings, rates_cache=empty_cache)
    await app.state.db.connect()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            r_rates = await ac.get("/api/v1/rates")
            assert r_rates.status_code == 503

            r_inv = await ac.post(
                "/api/v1/invoices",
                headers={"X-API-Key": TEST_API_KEY},
                json={"order_id": "fiat-fail", "network": "TON", "fiat_currency": "RUB", "fiat_amount": "900"},
            )
            assert r_inv.status_code == 503
    finally:
        await app.state.db.close()


@pytest.mark.asyncio
async def test_fiat_invoice_and_local_svg_qr_and_tonkeeper_uri(v2_client):
    resp = await v2_client.post(
        "/api/v1/invoices",
        headers={"X-API-Key": TEST_API_KEY},
        json={"order_id": "fiat-rub-1", "network": "TON", "fiat_currency": "RUB", "fiat_amount": "900"},
    )
    assert resp.status_code == 201
    inv = resp.json()
    assert inv["expected_amount_usdt"] == "10.00"
    assert inv["fiat_currency"] == "RUB"
    assert inv["fiat_amount"] == "900.00"
    assert inv["exchange_rate"] == "90.00"
    assert inv["wallet_uri"].startswith("https://app.tonkeeper.com/transfer/")

    # Public QR SVG endpoint
    qr_resp = await v2_client.get(inv["qr_url"])
    assert qr_resp.status_code == 200
    assert "image/svg+xml" in qr_resp.headers["content-type"]
    svg_text = qr_resp.text
    assert "<svg" in svg_text
    assert "<script" not in svg_text.lower()

    # Unknown QR returns 404
    assert (await v2_client.get("/api/v1/public/invoices/inv_missing/qr.svg")).status_code == 404

    # Direct builder check for TON_NATIVE (nanoTON = micro * 1000)
    uri, tk = build_wallet_uri("TON_NATIVE", TEST_TON_WALLET, 2_000_000, "ZF-TEST1")
    assert "amount=2000000000" in uri
    assert tk is not None and "text=ZF-TEST1" in tk
    assert b"<svg" in render_qr_svg(uri)


@pytest.mark.asyncio
async def test_cryptobot_compat_endpoints_and_dual_webhook_signature(v2_client, v2_app):
    # Auth required
    r_unauth = await v2_client.get("/cryptobot/api/getMe")
    assert r_unauth.status_code == 401
    assert r_unauth.json()["ok"] is False
    assert r_unauth.headers["cache-control"] == "no-store"

    cb_headers = {"Crypto-Pay-API-Token": TEST_API_KEY}
    r_me = await v2_client.get("/cryptobot/api/getMe", headers=cb_headers)
    assert r_me.status_code == 200
    assert r_me.json()["ok"] is True

    # Crypto invoice
    r_inv = await v2_client.post(
        "/cryptobot/api/createInvoice",
        headers=cb_headers,
        json={"asset": "USDT", "amount": "25.50", "payload": "cb-order-1", "description": "VIP"},
    )
    assert r_inv.status_code == 200
    item = r_inv.json()["result"]
    assert item["status"] == "active"
    assert item["asset"] == "USDT"
    assert item["pay_url"].startswith("https://pay.example.test/pay/inv_")

    # Fiat invoice
    r_fiat = await v2_client.post(
        "/cryptobot/api/createInvoice",
        headers=cb_headers,
        json={"currency_type": "fiat", "fiat": "RUB", "amount": "900", "asset": "TON"},
    )
    assert r_fiat.status_code == 200
    assert r_fiat.json()["result"]["network"] == "TON_NATIVE"

    # List & filter
    r_list = await v2_client.get(
        "/cryptobot/api/getInvoices",
        headers=cb_headers,
        params={"status": "active", "invoice_ids": item["invoice_id"]},
    )
    assert r_list.status_code == 200
    assert len(r_list.json()["result"]["items"]) == 1

    # Exchange rates
    r_rates = await v2_client.get("/cryptobot/api/getExchangeRates", headers=cb_headers)
    assert r_rates.status_code == 200
    assert any(x["source"] == "USDT" and x["target"] == "RUB" for x in r_rates.json()["result"])

    # Delete (cancel)
    r_del = await v2_client.post(
        "/cryptobot/api/deleteInvoice",
        headers=cb_headers,
        json={"invoice_id": item["invoice_id"]},
    )
    assert r_del.status_code == 200
    assert r_del.json()["result"] is True

    # Dual webhook signature header
    raw = b'{"event":"invoice.paid","amount_usdt":"10.00"}'
    cb_sig = sign_cryptobot_webhook(raw, TEST_API_KEY)
    assert verify_cryptobot_signature(raw, cb_sig, TEST_API_KEY)
    assert not verify_cryptobot_signature(raw + b"!", cb_sig, TEST_API_KEY)

    inv_row = await v2_app.state.db.create_invoice(
        order_id="dual-wh",
        network="BEP20",
        wallet_address=TEST_BEP20_WALLET,
        base_amount_micro=5_000_000,
        ttl_seconds=600,
        webhook_url="http://bot.internal/hook",
    )
    await v2_app.state.db.mark_invoice_paid_atomic(
        invoice_id=inv_row["id"],
        network="BEP20",
        tx_hash="0xdual_tx",
        paid_amount_micro=5_000_000,
        payer_address="0xsender",
    )
    paid = await v2_app.state.db.get_invoice(inv_row["id"])
    captured: dict = {}

    def wh_handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["cb_sig"] = request.headers.get("Crypto-Pay-API-Signature")
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wh_handler)) as mock_client:
        ok = await dispatch_invoice_webhook(
            v2_app.state.db,
            paid,
            webhook_secret=TEST_WEBHOOK_SECRET,
            api_key=TEST_API_KEY,
            allow_private=True,
            http_client=mock_client,
            max_attempts=1,
        )
    assert ok is True
    assert verify_cryptobot_signature(captured["body"], captured["cb_sig"], TEST_API_KEY)


@pytest.mark.asyncio
async def test_payment_links_fixed_open_toggle_and_rate_limit(v2_client):
    auth = {"X-API-Key": TEST_API_KEY}

    # SSRF rejected on link webhook_url
    r_ssrf = await v2_client.post(
        "/api/v1/links",
        headers=auth,
        json={
            "slug": "bad-link",
            "title": "Bad",
            "pricing_mode": "fixed",
            "amount_usdt": "5.00",
            "webhook_url": "http://127.0.0.1:9000/hook",
        },
    )
    assert r_ssrf.status_code == 400

    # Create fixed fiat link
    r_create = await v2_client.post(
        "/api/v1/links",
        headers=auth,
        json={
            "slug": "pro-sub",
            "title": "Pro Subscription",
            "pricing_mode": "fixed",
            "fiat_currency": "RUB",
            "fiat_amount": "900",
            "allowed_networks": ["TON", "BEP20", "TON_NATIVE"],
        },
    )
    assert r_create.status_code == 201
    lnk = r_create.json()
    assert lnk["url_path"] == "/l/pro-sub"

    # Public page & JSON
    assert (await v2_client.get("/l/pro-sub")).status_code == 200
    r_pub = await v2_client.get("/api/v1/public/links/pro-sub")
    assert r_pub.status_code == 200
    assert r_pub.json()["fiat_amount"] == "900.00"

    # Checkout creates invoice with BEP20
    r_co = await v2_client.post(
        "/api/v1/public/links/pro-sub/checkout",
        json={"network": "BEP20", "buyer_note": "@roman"},
    )
    assert r_co.status_code == 201
    assert r_co.json()["expected_amount_usdt"] == "10.00"
    assert r_co.json()["network"] == "BEP20"

    # Toggle off -> 404 on public checkout
    r_tog = await v2_client.post(f"/api/v1/links/{lnk['id']}/toggle", headers=auth)
    assert r_tog.status_code == 200
    assert r_tog.json()["active"] is False
    assert (await v2_client.get("/api/v1/public/links/pro-sub")).status_code == 404

    # Open link checkout & rate limit (20/min)
    r_open = await v2_client.post(
        "/api/v1/links",
        headers=auth,
        json={"slug": "donate", "title": "Donate", "pricing_mode": "open", "allowed_networks": ["TON"]},
    )
    assert r_open.status_code == 201
    hit_429 = False
    for _ in range(22):
        rc = await v2_client.post(
            "/api/v1/public/links/donate/checkout",
            json={"network": "TON", "amount": "5", "currency": "USDT"},
        )
        if rc.status_code == 429:
            hit_429 = True
            break
    assert hit_429 is True


@pytest.mark.asyncio
async def test_csv_export_auth_and_formula_injection_defense(v2_client):
    assert (await v2_client.get("/api/v1/invoices/export.csv")).status_code == 401

    auth = {"X-API-Key": TEST_API_KEY}
    await v2_client.post(
        "/api/v1/invoices",
        headers=auth,
        json={"order_id": "=cmd|' /C calc'!A0", "network": "TRC20", "amount_usdt": "7.00"},
    )
    r_csv = await v2_client.get("/api/v1/invoices/export.csv", headers=auth)
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    assert "'=cmd|" in r_csv.text


@pytest.mark.asyncio
async def test_v1_to_v2_sqlite_migration(tmp_path: pathlib.Path):
    db_path = tmp_path / "legacy_v1.db"
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.executescript(
            """
            CREATE TABLE invoices (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                network TEXT NOT NULL CHECK (network IN ('TON', 'TRC20')),
                wallet_address TEXT NOT NULL,
                base_amount_micro INTEGER NOT NULL,
                expected_amount_micro INTEGER NOT NULL,
                paid_amount_micro INTEGER NOT NULL DEFAULT 0,
                memo TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                tx_hash TEXT,
                payer_address TEXT,
                webhook_url TEXT,
                return_url TEXT,
                description TEXT,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                paid_at INTEGER,
                UNIQUE(network, tx_hash)
            );
            INSERT INTO invoices VALUES (
                'inv_legacy1', 'old-order', 'TON', 'UQOld', 10000000, 10000000, 10000000,
                'ZF-OLD12345', 'paid', 'tx_old_1', 'UQBuyer', NULL, NULL, 'Old', 1700000000, 1700001800, 1700000100
            );
            """
        )
        await conn.commit()

    db = Database(str(db_path))
    await db.connect()
    try:
        old = await db.get_invoice("inv_legacy1")
        assert old is not None and old["asset"] == "USDT" and old["order_id"] == "old-order"

        # New BEP20 invoice must now succeed after migration
        new_bep = await db.create_invoice(
            order_id="post-mig-bep",
            network="BEP20",
            wallet_address=TEST_BEP20_WALLET,
            base_amount_micro=5_000_000,
            ttl_seconds=600,
        )
        assert new_bep["network"] == "BEP20"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sdk_v2_fiat_and_payment_link_and_demo_guard(v2_app, v2_client):
    # demo pay endpoint must return 404 when DEMO_MODE=false
    r_demo = await v2_client.post(
        "/api/v1/demo/invoices/inv_any/pay",
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert r_demo.status_code == 404

    sdk = ZeroFeeClient(
        "http://testserver",
        TEST_API_KEY,
        transport=httpx.ASGITransport(app=v2_app),
    )
    inv = await sdk.create_invoice(
        order_id="sdk-fiat",
        network="BEP20",
        fiat_currency="RUB",
        fiat_amount="450",
    )
    assert inv["expected_amount_usdt"] == "5.00"
    lnk = await sdk.create_payment_link(
        slug="sdk-link",
        title="SDK Link",
        amount_usdt="12.00",
    )
    assert lnk["slug"] == "sdk-link"
    rates = await sdk.get_rates()
    assert rates["rates"]["USDT_RUB"] == "90.00"


def test_templates_and_static_zero_emojis_and_zero_inline_styles():
    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    for folder in ("templates", "static"):
        for path in (ROOT / folder).iterdir():
            if path.suffix not in {".html", ".js", ".css"}:
                continue
            text = path.read_text(encoding="utf-8")
            assert not emoji_re.search(text), f"Emoji/dingbat found in {path}"
            if path.suffix == ".html":
                assert 'style="' not in text, f"Inline style found in {path}"
