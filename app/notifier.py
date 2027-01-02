"""Best-effort Telegram admin notifications via Bot API (HTML-escaped, no secret leaks)."""

from __future__ import annotations

import html
import logging
from typing import Any

import httpx

from app.config import Settings
from app.schemas import format_micro_to_usdt

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"


def format_paid_notification(invoice: dict[str, Any]) -> str:
    asset = html.escape(str(invoice.get("asset") or "USDT"))
    network = html.escape(str(invoice.get("network") or ""))
    order_id = html.escape(str(invoice.get("order_id") or ""))
    inv_id = html.escape(str(invoice.get("id") or ""))
    amount = html.escape(format_micro_to_usdt(int(invoice["paid_amount_micro"])))
    tx_hash = str(invoice.get("tx_hash") or "")
    tx_short = html.escape(f"{tx_hash[:10]}...{tx_hash[-6:]}" if len(tx_hash) > 18 else tx_hash)

    lines = [
        "<b>ZeroFee CryptoPay: оплата подтверждена</b>",
        f"Сумма: <code>{amount} {asset}</code> ({network})",
        f"Заказ: <code>{order_id}</code>",
        f"Инвойс: <code>{inv_id}</code>",
    ]
    if invoice.get("fiat_amount") and invoice.get("fiat_currency"):
        lines.append(
            f"Фиат: {html.escape(str(invoice['fiat_amount']))} {html.escape(str(invoice['fiat_currency']))}"
        )
    if tx_short:
        lines.append(f"TX: <code>{tx_short}</code>")
    return "\n".join(lines)


def format_partial_payment_notification(invoice: dict[str, Any], leg_micro: int) -> str:
    asset = html.escape(str(invoice.get("asset") or "USDT"))
    network = html.escape(str(invoice.get("network") or ""))
    inv_id = html.escape(str(invoice.get("id") or ""))
    leg_str = html.escape(format_micro_to_usdt(leg_micro))
    rem = max(0, int(invoice["expected_amount_micro"]) - int(invoice["paid_amount_micro"]))
    rem_str = html.escape(format_micro_to_usdt(rem))
    return (
        "<b>ZeroFee CryptoPay: частичная оплата</b>\n"
        f"Получено: <code>{leg_str} {asset}</code> ({network})\n"
        f"Осталось доплатить: <code>{rem_str} {asset}</code>\n"
        f"Инвойс: <code>{inv_id}</code>"
    )


def format_check_claimed_notification(check: dict[str, Any], claim: dict[str, Any]) -> str:
    asset = html.escape(str(check.get("asset") or "USDT"))
    network = html.escape(str(check.get("network") or ""))
    code = html.escape(str(check.get("code") or ""))
    amount = html.escape(format_micro_to_usdt(int(claim["amount_micro"])))
    addr = html.escape(str(claim.get("recipient_address") or ""))
    contact = str(claim.get("recipient_contact") or "").strip()
    lines = [
        "<b>ZeroFee CryptoPay: активирован чек</b>",
        f"Код: <code>{code}</code>",
        f"К выплате: <code>{amount} {asset}</code> ({network})",
        f"Адрес: <code>{addr}</code>",
    ]
    if contact:
        lines.append(f"Контакт: {html.escape(contact)}")
    return "\n".join(lines)


def format_webhook_failure_notification(invoice: dict[str, Any], error_msg: str) -> str:
    inv_id = html.escape(str(invoice.get("id") or ""))
    order_id = html.escape(str(invoice.get("order_id") or ""))
    err = html.escape(error_msg[:180])
    return (
        "<b>ZeroFee CryptoPay: ошибка вебхука</b>\n"
        f"Инвойс: <code>{inv_id}</code>\n"
        f"Заказ: <code>{order_id}</code>\n"
        f"Причина: <code>{err}</code>"
    )


async def send_telegram_alert(
    settings: Settings,
    text: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Send a Telegram HTML alert if configured. Never raises and never logs bot token."""
    token = settings.telegram_bot_token
    chat_id = settings.telegram_admin_chat_id
    if not token or not chat_id:
        return False

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0),
        follow_redirects=False,
    )
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    try:
        resp = await client.post(
            url,
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        if 200 <= resp.status_code < 300:
            return True
        logger.warning("Telegram alert returned HTTP %s", resp.status_code)
        return False
    except Exception as exc:
        logger.warning("Telegram alert failed: %s", type(exc).__name__)
        return False
    finally:
        if owns_client:
            await client.aclose()
