"""Drop-in @CryptoBot (Crypto Pay API) compatibility router mounted at /cryptobot/api."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from app.config import Settings
from app.db import Database
from app.rates import RateCache, RateUnavailableError, convert_fiat_to_micro
from app.schemas import asset_for_network, format_micro_to_usdt, parse_decimal_amount, parse_usdt_to_micro
from app.security import constant_time_equals, validate_return_url

cryptobot_router = APIRouter(prefix="/cryptobot/api", tags=["cryptobot-compat"])


def sign_cryptobot_webhook(raw_body: bytes, api_key: str) -> str:
    """Compute ``Crypto-Pay-API-Signature``: HMAC-SHA256(key=SHA256(token), msg=raw_body)."""
    if not api_key:
        raise ValueError("API key must not be empty")
    secret = hashlib.sha256(api_key.encode("utf-8")).digest()
    return hmac.new(secret, raw_body, hashlib.sha256).hexdigest()


def verify_cryptobot_signature(raw_body: bytes, signature: str | None, api_key: str) -> bool:
    if not signature or not api_key:
        return False
    expected = sign_cryptobot_webhook(raw_body, api_key)
    return hmac.compare_digest(expected, signature.strip().lower())


def _iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _cb_error(code: int, name: str) -> JSONResponse:
    return JSONResponse(status_code=code, content={"ok": False, "error": {"code": code, "name": name}})


def _map_status_to_cb(status: str) -> str:
    if status in {"pending", "partially_paid"}:
        return "active"
    return status


def _to_cb_invoice(row: dict[str, Any], base_url: str) -> dict[str, Any]:
    pay_url = f"{base_url.rstrip('/')}/pay/{row['id']}" if base_url else f"/pay/{row['id']}"
    is_fiat = bool(row.get("fiat_currency") and row.get("fiat_amount"))
    result: dict[str, Any] = {
        "invoice_id": row["id"],
        "hash": row["id"],
        "currency_type": "fiat" if is_fiat else "crypto",
        "asset": row["asset"],
        "amount": row["fiat_amount"] if is_fiat else format_micro_to_usdt(int(row["expected_amount_micro"])),
        "pay_url": pay_url,
        "bot_invoice_url": pay_url,
        "mini_app_invoice_url": pay_url,
        "web_app_invoice_url": pay_url,
        "description": row["description"],
        "status": _map_status_to_cb(row["status"]),
        "internal_status": row["status"],
        "created_at": _iso_utc(int(row["created_at"])),
        "expiration_date": _iso_utc(int(row["expires_at"])),
        "payload": row["order_id"],
        "network": row["network"],
    }
    if is_fiat:
        result["fiat"] = row["fiat_currency"]
        result["accepted_assets"] = [row["asset"]]
    if row.get("return_url"):
        result["paid_btn_url"] = row["return_url"]
    if row.get("paid_at") is not None:
        result["paid_at"] = _iso_utc(int(row["paid_at"]))
        result["paid_asset"] = row["asset"]
        result["paid_amount"] = format_micro_to_usdt(int(row["paid_amount_micro"]))
    return result


def _to_cb_check(row: dict[str, Any], base_url: str) -> dict[str, Any]:
    claim_url = f"{base_url.rstrip('/')}/c/{row['code']}" if base_url else f"/c/{row['code']}"
    return {
        "check_id": row["id"],
        "hash": row["code"],
        "asset": row["asset"],
        "network": row["network"],
        "amount": format_micro_to_usdt(int(row["amount_micro"])),
        "bot_check_url": claim_url,
        "status": "active" if row["status"] == "active" else row["status"],
        "activations_used": int(row["activations_used"]),
        "max_activations": int(row["max_activations"]),
        "created_at": _iso_utc(int(row["created_at"])),
    }


async def _read_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = dict(request.query_params)
    if request.method == "POST":
        try:
            body = await request.json()
            if isinstance(body, dict):
                params.update(body)
        except Exception:
            pass
    return params


def _resolve_base_url(request: Request, cfg: Settings) -> str:
    if cfg.public_base_url:
        return cfg.public_base_url
    return str(request.base_url).rstrip("/")


@cryptobot_router.get("/getMe")
async def cb_get_me(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")
    return {
        "ok": True,
        "result": {
            "app_id": 1,
            "name": "ZeroFee CryptoPay",
            "payment_processing_bot_username": "zerofee_cryptopay",
        },
    }


@cryptobot_router.get("/getBalance")
async def cb_get_balance(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    """Non-custodial ledger view: returns settled volume tracked by this gateway."""
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")
    db: Database = request.app.state.db
    stats = await db.get_stats(
        active_networks=cfg.active_networks(),
        watcher_enabled=cfg.watcher_enabled,
        allow_partial_payments=cfg.allow_partial_payments,
    )
    return {
        "ok": True,
        "result": [
            {"currency_code": "USDT", "available": stats["total_volume_usdt"], "onhold": "0.00"},
            {"currency_code": "TON", "available": stats["ton_native_paid_volume_ton"], "onhold": "0.00"},
        ],
    }


@cryptobot_router.get("/getCurrencies")
async def cb_get_currencies(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")
    return {
        "ok": True,
        "result": [
            {"is_blockchain": True, "is_stablecoin": True, "is_fiat": False, "name": "Tether", "code": "USDT", "decimals": 6},
            {"is_blockchain": True, "is_stablecoin": False, "is_fiat": False, "name": "Toncoin", "code": "TON", "decimals": 6},
            {"is_blockchain": False, "is_stablecoin": False, "is_fiat": True, "name": "Russian Ruble", "code": "RUB", "decimals": 2},
            {"is_blockchain": False, "is_stablecoin": False, "is_fiat": True, "name": "US Dollar", "code": "USD", "decimals": 2},
            {"is_blockchain": False, "is_stablecoin": False, "is_fiat": True, "name": "Euro", "code": "EUR", "decimals": 2},
        ],
    }


@cryptobot_router.get("/getStats")
async def cb_get_stats(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")
    db: Database = request.app.state.db
    stats = await db.get_stats(
        active_networks=cfg.active_networks(),
        watcher_enabled=cfg.watcher_enabled,
        allow_partial_payments=cfg.allow_partial_payments,
    )
    return {
        "ok": True,
        "result": {
            "volume": stats["total_volume_usdt"],
            "volume_ton": stats["ton_native_paid_volume_ton"],
            "conversion": (
                (stats["paid_count"] * 100 // stats["total_invoices"]) if stats["total_invoices"] > 0 else 0
            ),
            "unique_users_count": stats["paid_count"],
            "created_invoice_count": stats["total_invoices"],
            "paid_invoice_count": stats["paid_count"],
        },
    }


@cryptobot_router.api_route("/createInvoice", methods=["GET", "POST"])
async def cb_create_invoice(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    db: Database = request.app.state.db
    rates_cache: RateCache = request.app.state.rates_cache
    params = await _read_params(request)

    currency_type = str(params.get("currency_type") or "crypto").strip().lower()
    raw_amount = params.get("amount")
    if raw_amount is None or isinstance(raw_amount, (bool, float)):
        return _cb_error(400, "AMOUNT_INVALID")

    requested_net = str(params.get("network") or "").strip().upper()
    requested_asset = str(params.get("asset") or "").strip().upper()

    if requested_net:
        if requested_net not in {"TON", "TRC20", "BEP20", "TON_NATIVE"}:
            return _cb_error(400, "NETWORK_INVALID")
        network = requested_net
    elif requested_asset == "TON":
        network = "TON_NATIVE"
    else:
        if cfg.wallet_for("TON"):
            network = "TON"
        elif cfg.wallet_for("TRC20"):
            network = "TRC20"
        elif cfg.wallet_for("BEP20"):
            network = "BEP20"
        else:
            network = "TON"

    wallet = cfg.wallet_for(network)
    if not wallet:
        return _cb_error(400, "NETWORK_NOT_CONFIGURED")

    asset = asset_for_network(network)
    fiat_currency: str | None = None
    fiat_amount: str | None = None
    exchange_rate: str | None = None

    try:
        if currency_type == "fiat":
            fiat_currency = str(params.get("fiat") or "USD").strip().upper()
            if fiat_currency not in {"RUB", "USD", "EUR"}:
                return _cb_error(400, "FIAT_INVALID")
            fiat_dec = parse_decimal_amount(raw_amount)
            rates = await rates_cache.get_rates()
            base_micro, exchange_rate = convert_fiat_to_micro(fiat_dec, fiat_currency, asset, rates)
            fiat_amount = str(fiat_dec)
        elif currency_type == "crypto":
            base_micro = parse_usdt_to_micro(raw_amount)
        else:
            return _cb_error(400, "CURRENCY_TYPE_INVALID")
    except RateUnavailableError:
        return _cb_error(503, "RATES_UNAVAILABLE")
    except ValueError:
        return _cb_error(400, "AMOUNT_INVALID")

    try:
        ttl = int(params.get("expires_in") or cfg.invoice_ttl_seconds)
    except (TypeError, ValueError):
        return _cb_error(400, "EXPIRES_IN_INVALID")
    if not (60 <= ttl <= 86400):
        return _cb_error(400, "EXPIRES_IN_INVALID")

    try:
        return_url = validate_return_url(
            str(params["paid_btn_url"]) if params.get("paid_btn_url") is not None else None
        )
    except ValueError:
        return _cb_error(400, "RETURN_URL_INVALID")

    order_id = str(params.get("payload") or "cryptobot-order").strip()[:128] or "cryptobot-order"
    description = str(params["description"]).strip()[:240] if params.get("description") else None

    row = await db.create_invoice(
        order_id=order_id,
        network=network,
        wallet_address=wallet,
        base_amount_micro=base_micro,
        ttl_seconds=ttl,
        description=description,
        return_url=return_url,
        fiat_currency=fiat_currency,
        fiat_amount=fiat_amount,
        exchange_rate=exchange_rate,
    )
    return {"ok": True, "result": _to_cb_invoice(row, _resolve_base_url(request, cfg))}


@cryptobot_router.api_route("/getInvoices", methods=["GET", "POST"])
async def cb_get_invoices(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    db: Database = request.app.state.db
    await db.expire_stale_invoices()
    params = await _read_params(request)

    raw_ids = params.get("invoice_ids")
    invoice_ids: list[str] | None = None
    if isinstance(raw_ids, str) and raw_ids.strip():
        invoice_ids = [s.strip() for s in raw_ids.split(",") if s.strip()]
    elif isinstance(raw_ids, list):
        invoice_ids = [str(s).strip() for s in raw_ids if str(s).strip()]

    raw_status = str(params.get("status") or "").strip().lower() or None
    status_filter: str | None = None
    if raw_status == "active":
        status_filter = "pending"
    elif raw_status in {"paid", "expired", "cancelled", "pending", "partially_paid"}:
        status_filter = raw_status

    raw_asset = str(params.get("asset") or "").strip().upper() or None
    asset_filter = raw_asset if raw_asset in {"USDT", "TON"} else None

    try:
        offset = max(0, int(params.get("offset") or 0))
        count = max(1, min(100, int(params.get("count") or 50)))
    except (TypeError, ValueError):
        return _cb_error(400, "PAGINATION_INVALID")

    rows = await db.list_invoices(
        status=status_filter,
        asset=asset_filter,
        invoice_ids=invoice_ids,
        limit=count,
        offset=offset,
    )
    base_url = _resolve_base_url(request, cfg)
    return {"ok": True, "result": {"items": [_to_cb_invoice(r, base_url) for r in rows]}}


@cryptobot_router.post("/deleteInvoice")
async def cb_delete_invoice(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    db: Database = request.app.state.db
    params = await _read_params(request)
    invoice_id = str(params.get("invoice_id") or "").strip()
    if not invoice_id:
        return _cb_error(400, "INVOICE_ID_REQUIRED")

    row = await db.get_invoice(invoice_id)
    if row is None:
        return _cb_error(404, "INVOICE_NOT_FOUND")
    ok = await db.cancel_invoice_atomic(invoice_id)
    if not ok:
        return _cb_error(409, "INVOICE_NOT_ACTIVE")
    return {"ok": True, "result": True}


@cryptobot_router.post("/createCheck")
async def cb_create_check(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    db: Database = request.app.state.db
    params = await _read_params(request)
    raw_amount = params.get("amount")
    if raw_amount is None or isinstance(raw_amount, (bool, float)):
        return _cb_error(400, "AMOUNT_INVALID")
    try:
        amount_micro = parse_usdt_to_micro(raw_amount)
    except ValueError:
        return _cb_error(400, "AMOUNT_INVALID")

    asset = str(params.get("asset") or "USDT").strip().upper()
    requested_net = str(params.get("network") or "").strip().upper()
    if requested_net in {"TON", "TRC20", "BEP20", "TON_NATIVE"}:
        network = requested_net
    else:
        network = "TON_NATIVE" if asset == "TON" else "TON"

    try:
        max_act = int(params.get("max_activations") or 1)
    except (TypeError, ValueError):
        return _cb_error(400, "MAX_ACTIVATIONS_INVALID")
    if not (1 <= max_act <= 1000):
        return _cb_error(400, "MAX_ACTIVATIONS_INVALID")

    row = await db.create_check(
        network=network,
        amount_micro=amount_micro,
        max_activations=max_act,
        description=str(params["description"]).strip()[:240] if params.get("description") else None,
    )
    return {"ok": True, "result": _to_cb_check(row, _resolve_base_url(request, cfg))}


@cryptobot_router.api_route("/getChecks", methods=["GET", "POST"])
async def cb_get_checks(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    db: Database = request.app.state.db
    params = await _read_params(request)
    status_filter = str(params.get("status") or "").strip().lower() or None
    if status_filter not in {None, "active", "claimed", "expired", "deleted"}:
        return _cb_error(400, "STATUS_INVALID")
    rows = await db.list_checks(status=status_filter)
    base_url = _resolve_base_url(request, cfg)
    return {"ok": True, "result": {"items": [_to_cb_check(r, base_url) for r in rows]}}


@cryptobot_router.post("/deleteCheck")
async def cb_delete_check(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")
    db: Database = request.app.state.db
    params = await _read_params(request)
    check_id = str(params.get("check_id") or "").strip()
    if not check_id:
        return _cb_error(400, "CHECK_ID_REQUIRED")
    ok = await db.delete_check_atomic(check_id)
    if not ok:
        return _cb_error(404, "CHECK_NOT_ACTIVE")
    return {"ok": True, "result": True}


@cryptobot_router.get("/getExchangeRates")
async def cb_get_exchange_rates(
    request: Request,
    token: str | None = Header(default=None, alias="Crypto-Pay-API-Token"),
):
    cfg: Settings = request.app.state.settings
    if not constant_time_equals(token, cfg.api_key):
        return _cb_error(401, "UNAUTHORIZED")

    rates_cache: RateCache = request.app.state.rates_cache
    try:
        rates = await rates_cache.get_rates()
    except RateUnavailableError:
        return _cb_error(503, "RATES_UNAVAILABLE")

    items = []
    for asset in ("USDT", "TON"):
        for fiat in ("USD", "RUB", "EUR"):
            key = f"{asset}_{fiat}"
            items.append(
                {
                    "is_valid": True,
                    "is_crypto": True,
                    "is_fiat": False,
                    "source": asset,
                    "target": fiat,
                    "rate": str(rates[key]),
                }
            )
    return {"ok": True, "result": items}
