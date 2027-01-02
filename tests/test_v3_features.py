"""v3.0 tests: partial payments, crypto checks + PIN + race, promo codes, CryptoBot v3, SSE, static UI checks."""

from __future__ import annotations

import asyncio
import pathlib
import re
import time
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio

from app.config import Settings, TON_USDT_MASTER_FRIENDLY
from app.main import create_app
from app.rates import RateCache
from app.watchers import match_and_settle_transfers, parse_toncenter_transfers
from sdk.zerofee_client import ZeroFeeClient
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


@pytest_asyncio.fixture
async def v3_app(tmp_path: pathlib.Path):
    settings = Settings(
        app_env="test",
        database_path=str(tmp_path / "v3_test.db"),
        api_key=TEST_API_KEY,
        webhook_secret=TEST_WEBHOOK_SECRET,
        ton_wallet_address=TEST_TON_WALLET,
        trc20_wallet_address=TEST_TRC20_WALLET,
        bep20_wallet_address=TEST_BEP20_WALLET,
        toncenter_api_key="",
        tron_pro_api_key="",
        public_base_url="https://pay.example.test",
        invoice_ttl_seconds=1800,
        watcher_interval_seconds=60,
        watcher_enabled=False,
        allow_private_webhooks=False,
        allow_partial_payments=True,
    )
    app = create_app(settings, rates_cache=_seeded_rates())
    await app.state.db.connect()
    try:
        yield app
    finally:
        await app.state.db.close()


@pytest_asyncio.fixture
async def v3_client(v3_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=v3_app), base_url="http://testserver"
    ) as ac:
        yield ac


@pytest.mark.asyncio
async def test_partial_payment_lifecycle_and_duplicate_tx_rejection(v3_app, v3_client):
    db = v3_app.state.db
    cfg = v3_app.state.settings
    now = int(time.time())
    inv = await db.create_invoice(
        order_id="partial-1",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=20_000_000,
        ttl_seconds=600,
        now_ts=now,
    )

    # First leg: 8 USDT -> partially_paid (12 USDT remaining)
    leg1 = parse_toncenter_transfers({
        "jetton_transfers": [{
            "transaction_hash": "tx_leg_1",
            "jetton_master": TON_USDT_MASTER_FRIENDLY,
            "destination": TEST_TON_WALLET,
            "source": "EQPayer",
            "amount": "8000000",
            "transaction_now": now + 5,
            "comment": inv["memo"],
        }]
    })
    assert await match_and_settle_transfers(db, cfg, leg1, network="TON", now_ts=now + 6) == []
    mid = await db.get_invoice(inv["id"])
    assert mid["status"] == "partially_paid"
    assert mid["paid_amount_micro"] == 8_000_000

    # Duplicate leg1 tx_hash must NOT double credit
    await match_and_settle_transfers(db, cfg, leg1, network="TON", now_ts=now + 7)
    assert (await db.get_invoice(inv["id"]))["paid_amount_micro"] == 8_000_000

    # Public invoice & QR must encode remaining 12 USDT (12_000_000)
    pub = (await v3_client.get(f"/api/v1/public/invoices/{inv['id']}")).json()
    assert pub["remaining_amount_usdt"] == "12.00"
    assert "amount=12000000" in pub["wallet_uri"]
    assert len(pub["payments"]) == 1

    # Second leg: 12 USDT -> paid
    leg2 = parse_toncenter_transfers({
        "jetton_transfers": [{
            "transaction_hash": "tx_leg_2",
            "jetton_master": TON_USDT_MASTER_FRIENDLY,
            "destination": TEST_TON_WALLET,
            "source": "EQPayer",
            "amount": "12000000",
            "transaction_now": now + 10,
            "comment": inv["memo"],
        }]
    })
    settled = await match_and_settle_transfers(db, cfg, leg2, network="TON", now_ts=now + 11)
    assert settled == [inv["id"]]
    final = await db.get_invoice(inv["id"])
    assert final["status"] == "paid"
    assert final["paid_amount_micro"] == 20_000_000
    assert len(await db.list_invoice_payments(inv["id"])) == 2


@pytest.mark.asyncio
async def test_check_pin_concurrent_claim_race_and_mark_sent(v3_client):
    auth = {"X-API-Key": TEST_API_KEY}

    # Create single-activation PIN-protected check
    r_chk = await v3_client.post(
        "/api/v1/checks",
        headers=auth,
        json={"network": "TON", "amount_usdt": "10.00", "max_activations": 1, "pin_code": "1337", "description": "Bonus"},
    )
    assert r_chk.status_code == 201
    chk = r_chk.json()
    assert chk["has_pin"] is True

    # Public page & metadata (never expose pin hash)
    assert (await v3_client.get(chk["claim_url"])).status_code == 200
    pub = (await v3_client.get(f"/api/v1/public/checks/{chk['code']}")).json()
    assert "pin_hash" not in pub
    assert pub["has_pin"] is True

    # Wrong PIN rejected with 403
    r_bad = await v3_client.post(
        f"/api/v1/public/checks/{chk['code']}/claim",
        json={"recipient_address": "UQRecipientWallet12345", "pin_code": "0000"},
    )
    assert r_bad.status_code == 403

    # 10 concurrent claims on max_activations=1 -> strictly 1 winner!
    async def _try_claim(i: int):
        return await v3_client.post(
            f"/api/v1/public/checks/{chk['code']}/claim",
            json={"recipient_address": f"UQRecipientWallet{i:05d}", "pin_code": "1337"},
        )

    results = await asyncio.gather(*[_try_claim(i) for i in range(10)])
    wins = [r for r in results if r.status_code == 201]
    conflicts = [r for r in results if r.status_code == 409]
    assert len(wins) == 1
    assert len(conflicts) == 9

    claim_id = wins[0].json()["claim_id"]
    r_sent = await v3_client.post(
        f"/api/v1/checks/claims/{claim_id}/mark-sent",
        headers=auth,
        json={"payout_tx_hash": "tx_payout_001"},
    )
    assert r_sent.status_code == 200
    assert r_sent.json()["payout_status"] == "sent"


@pytest.mark.asyncio
async def test_promo_code_discount_and_max_uses_race(v3_app, v3_client):
    auth = {"X-API-Key": TEST_API_KEY}
    r_p = await v3_client.post(
        "/api/v1/promos",
        headers=auth,
        json={"code": "endway20", "discount_type": "percent", "discount_value": "20", "max_uses": 2},
    )
    assert r_p.status_code == 201
    assert r_p.json()["code"] == "ENDWAY20"

    # Preview
    r_prev = await v3_client.get("/api/v1/public/promos/preview?code=endway20&amount=50.00")
    assert r_prev.status_code == 200
    assert r_prev.json()["final_amount"] == "40.00"
    assert r_prev.json()["discount_amount"] == "10.00"

    # Concurrent apply race with max_uses=2 -> strictly 2 succeed
    res = await asyncio.gather(*[v3_app.state.db.apply_promo_atomic("ENDWAY20", 10_000_000) for _ in range(6)])
    ok_count = sum(1 for ok, *_ in res if ok)
    assert ok_count == 2

    # Subsequent invoice with exhausted promo fails cleanly with 400
    r_inv = await v3_client.post(
        "/api/v1/invoices",
        headers=auth,
        json={"order_id": "over-limit", "network": "TON", "amount_usdt": "10.00", "promo_code": "ENDWAY20"},
    )
    assert r_inv.status_code == 400


@pytest.mark.asyncio
async def test_cryptobot_v3_parity_endpoints(v3_client):
    cb_h = {"Crypto-Pay-API-Token": TEST_API_KEY}
    assert (await v3_client.get("/cryptobot/api/getBalance")).status_code == 401

    r_bal = await v3_client.get("/cryptobot/api/getBalance", headers=cb_h)
    assert r_bal.status_code == 200
    assert len(r_bal.json()["result"]) == 2

    r_cur = await v3_client.get("/cryptobot/api/getCurrencies", headers=cb_h)
    assert r_cur.status_code == 200
    assert any(c["code"] == "RUB" for c in r_cur.json()["result"])

    r_stats = await v3_client.get("/cryptobot/api/getStats", headers=cb_h)
    assert r_stats.status_code == 200
    assert "volume" in r_stats.json()["result"]

    r_chk = await v3_client.post(
        "/cryptobot/api/createCheck",
        headers=cb_h,
        json={"asset": "USDT", "amount": "3.00", "max_activations": 2},
    )
    assert r_chk.status_code == 200
    cid = r_chk.json()["result"]["check_id"]

    r_list = await v3_client.get("/cryptobot/api/getChecks", headers=cb_h)
    assert r_list.status_code == 200
    assert any(c["check_id"] == cid for c in r_list.json()["result"]["items"])

    r_del = await v3_client.post("/cryptobot/api/deleteCheck", headers=cb_h, json={"check_id": cid})
    assert r_del.status_code == 200
    assert r_del.json()["result"] is True


@pytest.mark.asyncio
async def test_sse_stream_emits_and_closes_on_paid_invoice(v3_app, v3_client):
    db = v3_app.state.db
    inv = await db.create_invoice(
        order_id="sse-1",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=5_000_000,
        ttl_seconds=600,
    )
    await db.mark_invoice_paid_atomic(
        invoice_id=inv["id"],
        network="TON",
        tx_hash="tx_sse_done",
        paid_amount_micro=5_000_000,
        payer_address="EQP",
    )
    resp = await v3_client.get(f"/api/v1/public/invoices/{inv['id']}/events")
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert '"status":"paid"' in resp.text


@pytest.mark.asyncio
async def test_sdk_v3_checks_and_promos(v3_app):
    sdk = ZeroFeeClient("http://testserver", TEST_API_KEY, transport=httpx.ASGITransport(app=v3_app))
    promo = await sdk.create_promo(code="VIP10", discount_type="percent", discount_value="10", max_uses=5)
    assert promo["code"] == "VIP10"
    inv = await sdk.create_invoice(order_id="sdk-promo", network="TON", amount_usdt="20.00", promo_code="VIP10")
    assert inv["expected_amount_usdt"] == "18.00"
    chk = await sdk.create_check(network="TON_NATIVE", amount_usdt="1.50")
    assert chk["asset"] == "TON"
    assert len(await sdk.list_checks()) == 1


def test_v3_static_assets_fonts_csp_zero_emoji():
    assert (ROOT / "static" / "fonts" / "font.css").exists()
    assert (ROOT / "static" / "fonts" / "OFL.txt").exists()

    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    forbidden_prod_markers = ("demo_mode", "/api/v1/demo", "window.prompt")
    for folder in ("app", "templates", "static"):
        for path in (ROOT / folder).iterdir():
            if path.is_dir() or path.suffix not in {".py", ".html", ".js", ".css"}:
                continue
            text = path.read_text(encoding="utf-8")
            for marker in forbidden_prod_markers:
                assert marker not in text.lower(), f"Forbidden marker {marker!r} found in {path}"
            if folder in {"templates", "static"}:
                assert not emoji_re.search(text), f"Emoji found in {path}"
                if path.suffix == ".js":
                    assert ".innerHTML" not in text, f"innerHTML found in {path}"
            if path.suffix == ".html":
                assert 'style="' not in text, f"Inline style in {path}"
                assert 'font.css' in text, f"Missing self-hosted Public Sans in {path}"
                assert 'color-scheme' in text, f"Missing color-scheme meta in {path}"
