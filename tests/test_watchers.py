"""Tests for TRC20/TON transfer parsers and anti-spoofing settlement rules."""

from __future__ import annotations

import time

import pytest

from app.config import TON_USDT_MASTER_FRIENDLY, TRON_USDT_CONTRACT
from app.watchers import (
    match_and_settle_transfers,
    parse_toncenter_transfers,
    parse_trongrid_transfers,
)
from tests.conftest import TEST_TON_WALLET, TEST_TRC20_WALLET


def test_trongrid_rejects_spoofed_usdt_contract():
    now_ms = int(time.time()) * 1000
    raw = {
        "data": [
            {
                "transaction_id": "fake_tx_1",
                "token_info": {"address": "TFakeSpoofedUSDTContractAddress999", "symbol": "USDT"},
                "to": TEST_TRC20_WALLET,
                "from": "TSpoofer",
                "value": "50000000",
                "block_timestamp": now_ms,
            },
            {
                "transaction_id": "real_tx_1",
                "token_info": {"address": TRON_USDT_CONTRACT, "symbol": "USDT"},
                "to": TEST_TRC20_WALLET,
                "from": "TRealPayer",
                "value": "15000000",
                "block_timestamp": now_ms,
            },
        ]
    }
    parsed = parse_trongrid_transfers(raw)
    assert len(parsed) == 1
    assert parsed[0].tx_hash == "real_tx_1"
    assert parsed[0].amount_micro == 15_000_000


def test_toncenter_rejects_spoofed_jetton_and_aborted_tx():
    now = int(time.time())
    raw = {
        "jetton_transfers": [
            {
                "transaction_hash": "fake_master",
                "jetton_master": "EQFakeJettonMasterAddress123",
                "destination": TEST_TON_WALLET,
                "source": "EQAttacker",
                "amount": "20000000",
                "transaction_now": now,
                "decoded_forward_payload": {"text": "ZF-AABBCCDDEE"},
            },
            {
                "transaction_hash": "aborted_tx",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQAttacker",
                "amount": "20000000",
                "transaction_now": now,
                "transaction_aborted": True,
                "decoded_forward_payload": {"text": "ZF-AABBCCDDEE"},
            },
            {
                "transaction_hash": "valid_ton_tx",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQBuyer",
                "amount": "20000000",
                "transaction_now": now,
                "decoded_forward_payload": {"text": "ZF-1122334455"},
            },
        ]
    }
    parsed = parse_toncenter_transfers(raw)
    assert len(parsed) == 1
    assert parsed[0].tx_hash == "valid_ton_tx"
    assert parsed[0].memo == "ZF-1122334455"


@pytest.mark.asyncio
async def test_settle_ton_memo_and_reject_underpayment_and_expired(db, test_settings):
    now = int(time.time())
    inv = await db.create_invoice(
        order_id="ton-settle-1",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=20_000_000,
        ttl_seconds=600,
        now_ts=now,
    )
    memo = inv["memo"]

    # Wrong memo + underpayment -> neither settles
    txs_bad = parse_toncenter_transfers({
        "jetton_transfers": [
            {
                "transaction_hash": "wrong_memo_tx",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQBuyer",
                "amount": "20000000",
                "transaction_now": now + 10,
                "comment": "ZF-WRONGBAD00",
            },
            {
                "transaction_hash": "underpaid_tx",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQBuyer",
                "amount": "19999999",
                "transaction_now": now + 10,
                "comment": memo,
            },
        ]
    })
    assert await match_and_settle_transfers(db, test_settings, txs_bad, network="TON", now_ts=now + 20) == []

    # Exact valid transfer arrives after expiration -> rejected
    tx_late = parse_toncenter_transfers({
        "jetton_transfers": [
            {
                "transaction_hash": "late_tx",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQBuyer",
                "amount": "20000000",
                "transaction_now": now + 601,
                "comment": memo,
            }
        ]
    })
    assert await match_and_settle_transfers(db, test_settings, tx_late, network="TON", now_ts=now + 602) == []
    assert (await db.get_invoice(inv["id"]))["status"] == "expired"

    # Fresh invoice settles cleanly with exact memo and amount
    inv2 = await db.create_invoice(
        order_id="ton-settle-2",
        network="TON",
        wallet_address=TEST_TON_WALLET,
        base_amount_micro=20_000_000,
        ttl_seconds=600,
        now_ts=now + 700,
    )
    tx_ok = parse_toncenter_transfers({
        "jetton_transfers": [
            {
                "transaction_hash": "ok_ton_tx_777",
                "jetton_master": TON_USDT_MASTER_FRIENDLY,
                "destination": TEST_TON_WALLET,
                "source": "EQBuyer",
                "amount": "20000000",
                "transaction_now": now + 710,
                "comment": inv2["memo"],
            }
        ]
    })
    settled = await match_and_settle_transfers(db, test_settings, tx_ok, network="TON", now_ts=now + 715)
    assert settled == [inv2["id"]]
    assert (await db.get_invoice(inv2["id"]))["status"] == "paid"
