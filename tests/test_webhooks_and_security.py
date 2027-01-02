"""Security tests: HMAC signatures, replay windows, SSRF blocks, auth, headers, zero innerHTML/float."""

from __future__ import annotations

import pathlib
import time

import httpx
import pytest

from app.config import Settings
from app.security import sign_webhook_payload, validate_return_url, validate_safe_http_url
from app.webhooks import dispatch_invoice_webhook
from sdk.zerofee_client import verify_webhook_signature
from tests.conftest import TEST_API_KEY, TEST_TON_WALLET, TEST_WEBHOOK_SECRET

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_webhook_hmac_roundtrip_and_replay_rejection():
    raw = b'{"event":"invoice.paid","invoice_id":"inv_abc","amount_usdt":"15.00"}'
    now = int(time.time())
    sig = sign_webhook_payload(raw, now, TEST_WEBHOOK_SECRET)

    assert verify_webhook_signature(raw, sig, str(now), TEST_WEBHOOK_SECRET, max_age_seconds=300, now_ts=now + 10)
    # Tampered body fails
    assert not verify_webhook_signature(raw + b" ", sig, str(now), TEST_WEBHOOK_SECRET, max_age_seconds=300, now_ts=now)
    # Stale timestamp fails (replay attack)
    assert not verify_webhook_signature(
        raw, sig, str(now - 301), TEST_WEBHOOK_SECRET, max_age_seconds=300, now_ts=now
    )
    # Wrong secret fails
    assert not verify_webhook_signature(raw, sig, str(now), "wrong_secret_value", max_age_seconds=300, now_ts=now)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080/hook",
        "http://localhost/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.5/hook",
        "http://[::1]/hook",
        "http://[::ffff:127.0.0.1]/hook",
        "http://100.64.0.1/cgnat",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/",
        "https://user:pass@example.com/hook",
    ],
)
def test_ssrf_blocks_forbidden_urls(bad_url: str):
    with pytest.raises(ValueError):
        validate_safe_http_url(bad_url, allow_private=False)


def test_return_url_blocks_javascript_and_protocol_relative():
    assert validate_return_url("/thanks") == "/thanks"
    assert validate_return_url("https://shop.example/ok") == "https://shop.example/ok"
    for bad in ("javascript:alert(1)", "data:text/html,<script>", "//evil.com", r"https://a.com\@evil.com"):
        with pytest.raises(ValueError):
            validate_return_url(bad)


def test_prod_config_refuses_weak_secrets_and_private_webhooks(tmp_path: pathlib.Path):
    with pytest.raises(ValueError):
        Settings(
            app_env="prod",
            database_path=str(tmp_path / "p.db"),
            api_key="a" * 32,
            webhook_secret="b" * 32,
            ton_wallet_address=TEST_TON_WALLET,
            trc20_wallet_address="",
            toncenter_api_key="",
            tron_pro_api_key="",
            invoice_ttl_seconds=1800,
            watcher_interval_seconds=12,
            watcher_enabled=False,
            allow_private_webhooks=True,
        ).validate()
    with pytest.raises(ValueError):
        Settings(
            app_env="prod",
            database_path=str(tmp_path / "p.db"),
            api_key="change-me-short-key",
            webhook_secret="b" * 32,
            ton_wallet_address=TEST_TON_WALLET,
            trc20_wallet_address="",
            toncenter_api_key="",
            tron_pro_api_key="",
            invoice_ttl_seconds=1800,
            watcher_interval_seconds=12,
            watcher_enabled=False,
            allow_private_webhooks=False,
        ).validate()


@pytest.mark.asyncio
async def test_auth_401_404_and_security_headers(client):
    r_no_auth = await client.get("/api/v1/invoices")
    assert r_no_auth.status_code == 401
    assert r_no_auth.headers["x-content-type-options"] == "nosniff"
    assert r_no_auth.headers["x-frame-options"] == "DENY"
    assert r_no_auth.headers["cache-control"] == "no-store"
    assert "unsafe-inline" not in r_no_auth.headers["content-security-policy"]

    r_bad_auth = await client.get("/api/v1/stats", headers={"X-API-Key": "nope"})
    assert r_bad_auth.status_code == 401

    r_404 = await client.get("/api/v1/invoices/inv_does_not_exist", headers={"X-API-Key": TEST_API_KEY})
    assert r_404.status_code == 404

    r_pub_404 = await client.get("/api/v1/public/invoices/inv_does_not_exist")
    assert r_pub_404.status_code == 404


@pytest.mark.asyncio
async def test_outbound_webhook_signs_and_disables_redirects(db):
    now = int(time.time())
    inv = await db.create_invoice(
        order_id="wh-test",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=10_000_000,
        ttl_seconds=600,
        webhook_url="https://127.0.0.1/should-block",
        now_ts=now,
    )
    await db.mark_invoice_paid_atomic(
        invoice_id=inv["id"],
        network="TON",
        tx_hash="tx_wh_ssrf_block",
        paid_amount_micro=10_000_000,
        payer_address="EQP",
        now_ts=now + 1,
    )
    paid_inv = await db.get_invoice(inv["id"])
    ok_blocked = await dispatch_invoice_webhook(
        db, paid_inv, webhook_secret=TEST_WEBHOOK_SECRET, allow_private=False, max_attempts=1
    )
    assert ok_blocked is False

    # Now verify signed transport delivery with allow_private=True in isolated mock transport
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["sig"] = request.headers["X-ZeroFee-Signature"]
        captured["ts"] = request.headers["X-ZeroFee-Timestamp"]
        return httpx.Response(200, json={"status": "ok"})

    paid_inv["webhook_url"] = "http://bot.internal/webhook"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        ok = await dispatch_invoice_webhook(
            db,
            paid_inv,
            webhook_secret=TEST_WEBHOOK_SECRET,
            allow_private=True,
            http_client=mock_client,
            max_attempts=1,
        )
    assert ok is True
    assert verify_webhook_signature(captured["body"], captured["sig"], captured["ts"], TEST_WEBHOOK_SECRET)


def test_static_zero_innerhtml_and_zero_float_money_in_app():
    import re

    for js_file in (ROOT / "static").glob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        # Strip JS comments before scanning executable code for dangerous DOM sinks
        code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
        code = re.sub(r"//.*", "", code)
        assert "innerHTML" not in code, f"innerHTML found in {js_file}"
        assert "outerHTML" not in code, f"outerHTML found in {js_file}"
        assert "document.write" not in code, f"document.write found in {js_file}"

    for py_file in (ROOT / "app").glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "float(" not in src, f"float() cast found in {py_file}"
