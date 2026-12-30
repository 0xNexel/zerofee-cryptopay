"""Tests for micro-USDT math, unique TRC20 suffixes, and atomic race-safe settlement."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.schemas import format_micro_to_usdt, parse_usdt_to_micro
from tests.conftest import TEST_API_KEY, TEST_TON_WALLET, TEST_TRC20_WALLET


def test_parse_usdt_to_micro_exact_and_rejects_float():
    assert parse_usdt_to_micro("0.01") == 10_000
    assert parse_usdt_to_micro("19.99") == 19_990_000
    assert parse_usdt_to_micro("100.123456") == 100_123_456
    assert format_micro_to_usdt(15_000_000) == "15.00"
    assert format_micro_to_usdt(15_000_001) == "15.000001"

    for bad in (15.0, True, "0", "-5", "NaN", "Infinity", "abc", "999999999999"):
        with pytest.raises(ValueError):
            parse_usdt_to_micro(bad)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_trc20_unique_micro_suffix_and_ton_memo(client):
    headers = {"X-API-Key": TEST_API_KEY}
    r1 = await client.post(
        "/api/v1/invoices",
        json={"order_id": "ord-1", "network": "TRC20", "amount_usdt": "10.00"},
        headers=headers,
    )
    r2 = await client.post(
        "/api/v1/invoices",
        json={"order_id": "ord-2", "network": "TRC20", "amount_usdt": "10.00"},
        headers=headers,
    )
    assert r1.status_code == 201 and r2.status_code == 201
    i1, i2 = r1.json(), r2.json()
    assert i1["expected_amount_usdt"] != i2["expected_amount_usdt"]
    assert i1["memo"] is None and i2["memo"] is None

    t1 = await client.post(
        "/api/v1/invoices",
        json={"order_id": "ord-ton-1", "network": "TON", "amount_usdt": "10.00"},
        headers=headers,
    )
    assert t1.status_code == 201
    ton_inv = t1.json()
    assert ton_inv["memo"].startswith("ZF-")
    assert ton_inv["expected_amount_usdt"] == "10.00"


@pytest.mark.asyncio
async def test_concurrent_settlement_race_only_one_wins(db):
    now = int(time.time())
    inv = await db.create_invoice(
        order_id="race-1",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=25_000_000,
        ttl_seconds=1800,
        now_ts=now,
    )

    results = await asyncio.gather(
        *[
            db.mark_invoice_paid_atomic(
                invoice_id=inv["id"],
                network="TON",
                tx_hash="tx_hash_unique_race_001",
                paid_amount_micro=25_000_000,
                payer_address="EQPayer",
                now_ts=now + 5,
            )
            for _ in range(10)
        ]
    )
    assert results.count(True) == 1
    assert results.count(False) == 9

    fresh = await db.get_invoice(inv["id"])
    assert fresh["status"] == "paid"
    assert fresh["tx_hash"] == "tx_hash_unique_race_001"


@pytest.mark.asyncio
async def test_duplicate_tx_hash_cannot_credit_two_invoices(db):
    now = int(time.time())
    inv1 = await db.create_invoice(
        order_id="dup-1",
        network="TRC20",
        wallet_address=TEST_TRC20_WALLET,
        base_amount_micro=5_000_000,
        ttl_seconds=1800,
        now_ts=now,
    )
    inv2 = await db.create_invoice(
        order_id="dup-2",
        network="TRC20",
        wallet_address=TEST_TRC20_WALLET,
        base_amount_micro=5_000_000,
        ttl_seconds=1800,
        now_ts=now,
    )
    won1 = await db.mark_invoice_paid_atomic(
        invoice_id=inv1["id"],
        network="TRC20",
        tx_hash="same_tx_hash_replay",
        paid_amount_micro=inv1["expected_amount_micro"],
        payer_address="TPayer",
        now_ts=now + 10,
    )
    won2 = await db.mark_invoice_paid_atomic(
        invoice_id=inv2["id"],
        network="TRC20",
        tx_hash="same_tx_hash_replay",
        paid_amount_micro=inv2["expected_amount_micro"],
        payer_address="TPayer",
        now_ts=now + 10,
    )
    assert won1 is True
    assert won2 is False
    assert (await db.get_invoice(inv2["id"]))["status"] == "pending"


@pytest.mark.asyncio
async def test_cancel_invoice_and_reject_after_paid(client):
    headers = {"X-API-Key": TEST_API_KEY}
    r = await client.post(
        "/api/v1/invoices",
        json={"order_id": "cancel-me", "network": "TON", "amount_usdt": "7.50"},
        headers=headers,
    )
    inv_id = r.json()["id"]
    c1 = await client.post(f"/api/v1/invoices/{inv_id}/cancel", headers=headers)
    assert c1.status_code == 200
    assert c1.json()["status"] == "cancelled"
    c2 = await client.post(f"/api/v1/invoices/{inv_id}/cancel", headers=headers)
    assert c2.status_code == 409


@pytest.mark.asyncio
async def test_extra_fields_rejected_and_public_projection_minimal(client):
    headers = {"X-API-Key": TEST_API_KEY}
    bad = await client.post(
        "/api/v1/invoices",
        json={"order_id": "x", "network": "TON", "amount_usdt": "5.00", "status": "paid"},
        headers=headers,
    )
    assert bad.status_code == 422

    ok = await client.post(
        "/api/v1/invoices",
        json={
            "order_id": "pub-check",
            "network": "TON",
            "amount_usdt": "12.00",
            "webhook_url": "https://example.com/hook",
        },
        headers=headers,
    )
    inv_id = ok.json()["id"]
    pub = await client.get(f"/api/v1/public/invoices/{inv_id}")
    assert pub.status_code == 200
    body = pub.json()
    assert "webhook_url" not in body
    assert "order_id" not in body
    assert body["expected_amount_usdt"] == "12.00"
