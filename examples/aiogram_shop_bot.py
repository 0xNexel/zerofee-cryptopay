"""Example: Drop-in ZeroFee CryptoPay v3.0 integration for an aiogram 3 bot + FastAPI webhook."""

from __future__ import annotations

import json
import os

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from fastapi import FastAPI, HTTPException, Request

from sdk.zerofee_client import ZeroFeeClient, verify_webhook_signature

GATEWAY_URL = os.environ["ZEROFEE_URL"]
GATEWAY_API_KEY = os.environ["ZEROFEE_API_KEY"]
WEBHOOK_SECRET = os.environ["ZEROFEE_WEBHOOK_SECRET"]
PUBLIC_WEBHOOK_URL = os.environ["BOT_WEBHOOK_URL"]
BOT_TOKEN = os.environ["BOT_TOKEN"]

gateway = ZeroFeeClient(GATEWAY_URL, GATEWAY_API_KEY)
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
webhook_app = FastAPI()

# In production replace with atomic SQL: UPDATE payments SET status='credited' WHERE invoice_id=? AND status='pending'
CREDITED_INVOICES: set[str] = set()


@dp.message(Command("buy"))
async def cmd_buy(message: types.Message) -> None:
    kb = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="990 RUB -> USDT (TON)", callback_data="pay:TON:990")],
            [types.InlineKeyboardButton(text="990 RUB -> USDT (BEP20)", callback_data="pay:BEP20:990")],
            [types.InlineKeyboardButton(text="990 RUB -> USDT (TRC20)", callback_data="pay:TRC20:990")],
            [types.InlineKeyboardButton(text="990 RUB -> TON Native", callback_data="pay:TON_NATIVE:990")],
        ]
    )
    await message.answer("Выберите сеть оплаты (0% комиссия шлюза):", reply_markup=kb)


@dp.callback_query(F.data.startswith("pay:"))
async def cb_create_invoice(call: types.CallbackQuery) -> None:
    _, network, rub_amount = call.data.split(":")
    invoice = await gateway.create_invoice(
        order_id=f"user:{call.from_user.id}:order_1",
        network=network,
        fiat_currency="RUB",
        fiat_amount=rub_amount,
        description="Подписка Pro (30 дней)",
        webhook_url=PUBLIC_WEBHOOK_URL,
    )
    pay_url = gateway.absolute_pay_url(invoice)
    kb = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text="Открыть страницу оплаты", url=pay_url)]]
    )
    memo_line = f"\nMemo: <code>{invoice['memo']}</code>" if invoice["memo"] else ""
    await call.message.answer(
        f"Счёт создан ({network})\n"
        f"Сумма: <b>{invoice['expected_amount_usdt']} {invoice['asset']}</b>\n"
        f"Адрес: <code>{invoice['wallet_address']}</code>{memo_line}",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await call.answer()


@webhook_app.post("/webhook/zerofee")
async def zerofee_webhook(request: Request) -> dict[str, str]:
    raw_body = await request.body()
    sig = request.headers.get("X-ZeroFee-Signature")
    ts = request.headers.get("X-ZeroFee-Timestamp")
    if not verify_webhook_signature(raw_body, sig, ts, WEBHOOK_SECRET, max_age_seconds=300):
        raise HTTPException(status_code=401, detail="Invalid signature")

    event = json.loads(raw_body.decode("utf-8"))
    if event["event"] == "invoice.partially_paid":
        return {"status": "partial_recorded"}
    if event["event"] == "check.claimed":
        return {"status": "check_claim_logged"}

    invoice_id = event["invoice_id"]
    if invoice_id in CREDITED_INVOICES:
        return {"status": "duplicate_ignored"}
    CREDITED_INVOICES.add(invoice_id)

    user_id = int(event["order_id"].split(":")[1])
    await bot.send_message(
        user_id,
        f"Оплата {event['amount_usdt']} {event['asset']} ({event['network']}) подтверждена.",
    )
    return {"status": "ok"}
