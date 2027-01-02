"""FastAPI application for ZeroFee CryptoPay v3.0."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import csv
import io
import json
import logging
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, load_settings_from_env
from app.cryptobot_compat import cryptobot_router
from app.db import Database
from app.notifier import (
    format_check_claimed_notification,
    format_paid_notification,
    format_partial_payment_notification,
    send_telegram_alert,
)
from app.qr import build_wallet_uri, render_qr_svg
from app.rates import RateCache, RateUnavailableError, convert_fiat_to_micro
from app.schemas import (
    CheckAdminResponse,
    CheckClaimRecord,
    ClaimCheckRequest,
    CreateCheckRequest,
    CreateInvoiceRequest,
    CreatePaymentLinkRequest,
    CreatePromoRequest,
    InvoiceAdminResponse,
    InvoicePaymentRecord,
    InvoicePublicResponse,
    InvoiceStatus,
    MarkClaimSentRequest,
    Network,
    PaymentLinkResponse,
    PromoCodeResponse,
    PublicCheckResponse,
    PublicLinkCheckoutRequest,
    PublicPaymentLinkResponse,
    RatesResponse,
    StatsResponse,
    WebhookDeliveryResponse,
    asset_for_network,
    format_micro_to_usdt,
    parse_decimal_amount,
    parse_usdt_to_micro,
)
from app.security import constant_time_equals, validate_safe_http_url
from app.watchers import run_watcher_cycle
from app.webhooks import build_check_claimed_event, dispatch_event_webhook, dispatch_invoice_webhook

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

logger = logging.getLogger("zerofee")

_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "font-src 'self' data:; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _csv_safe(value: Any) -> str:
    """Neutralize CSV formula injection (Excel/Sheets DDE)."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _remaining_micro(row: dict[str, Any]) -> int:
    return max(0, int(row["expected_amount_micro"]) - int(row["paid_amount_micro"]))


def _wallet_uri_for_row(row: dict[str, Any]) -> tuple[str, str | None]:
    target_micro = _remaining_micro(row) if row["status"] == "partially_paid" else int(row["expected_amount_micro"])
    if target_micro <= 0:
        target_micro = int(row["expected_amount_micro"])
    return build_wallet_uri(
        row["network"],
        row["wallet_address"],
        target_micro,
        row.get("memo"),
    )


def _to_payment_records(rows: list[dict[str, Any]]) -> list[InvoicePaymentRecord]:
    return [
        InvoicePaymentRecord(
            id=int(p["id"]),
            tx_hash=p["tx_hash"],
            amount_usdt=format_micro_to_usdt(int(p["amount_micro"])),
            payer_address=p.get("payer_address"),
            created_at=int(p["created_at"]),
        )
        for p in rows
    ]


async def _to_admin_response(db: Database, row: dict[str, Any], *, include_payments: bool = False) -> InvoiceAdminResponse:
    _, deep_link = _wallet_uri_for_row(row)
    payments: list[InvoicePaymentRecord] = []
    if include_payments:
        payments = _to_payment_records(await db.list_invoice_payments(row["id"]))
    disc_micro = int(row.get("discount_micro") or 0)
    return InvoiceAdminResponse(
        id=row["id"],
        order_id=row["order_id"],
        network=row["network"],
        asset=row.get("asset") or asset_for_network(row["network"]),
        wallet_address=row["wallet_address"],
        base_amount_usdt=format_micro_to_usdt(int(row["base_amount_micro"])),
        expected_amount_usdt=format_micro_to_usdt(int(row["expected_amount_micro"])),
        paid_amount_usdt=format_micro_to_usdt(int(row["paid_amount_micro"])),
        remaining_amount_usdt=format_micro_to_usdt(_remaining_micro(row)),
        fiat_currency=row.get("fiat_currency"),
        fiat_amount=row.get("fiat_amount"),
        exchange_rate=row.get("exchange_rate"),
        promo_code=row.get("promo_code"),
        discount_amount_usdt=format_micro_to_usdt(disc_micro) if disc_micro > 0 else None,
        link_id=row.get("link_id"),
        memo=row["memo"],
        status=row["status"],
        tx_hash=row["tx_hash"],
        payer_address=row["payer_address"],
        webhook_url=row["webhook_url"],
        return_url=row["return_url"],
        description=row["description"],
        pay_url=f"/pay/{row['id']}",
        qr_url=f"/api/v1/public/invoices/{row['id']}/qr.svg",
        wallet_uri=deep_link,
        payments=payments,
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
        paid_at=int(row["paid_at"]) if row["paid_at"] is not None else None,
    )


async def _to_public_response(db: Database, row: dict[str, Any]) -> InvoicePublicResponse:
    _, deep_link = _wallet_uri_for_row(row)
    payments = _to_payment_records(await db.list_invoice_payments(row["id"]))
    disc_micro = int(row.get("discount_micro") or 0)
    return InvoicePublicResponse(
        id=row["id"],
        network=row["network"],
        asset=row.get("asset") or asset_for_network(row["network"]),
        wallet_address=row["wallet_address"],
        expected_amount_usdt=format_micro_to_usdt(int(row["expected_amount_micro"])),
        paid_amount_usdt=format_micro_to_usdt(int(row["paid_amount_micro"])),
        remaining_amount_usdt=format_micro_to_usdt(_remaining_micro(row)),
        fiat_currency=row.get("fiat_currency"),
        fiat_amount=row.get("fiat_amount"),
        exchange_rate=row.get("exchange_rate"),
        promo_code=row.get("promo_code"),
        discount_amount_usdt=format_micro_to_usdt(disc_micro) if disc_micro > 0 else None,
        memo=row["memo"],
        status=row["status"],
        description=row["description"],
        return_url=row["return_url"],
        qr_url=f"/api/v1/public/invoices/{row['id']}/qr.svg",
        wallet_uri=deep_link,
        pay_url=f"/pay/{row['id']}",
        payments=payments,
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
        paid_at=int(row["paid_at"]) if row["paid_at"] is not None else None,
    )


def _to_link_response(row: dict[str, Any]) -> PaymentLinkResponse:
    return PaymentLinkResponse(
        id=row["id"],
        slug=row["slug"],
        title=row["title"],
        description=row.get("description"),
        pricing_mode=row["pricing_mode"],
        amount_usdt=format_micro_to_usdt(int(row["amount_micro"])) if row.get("amount_micro") else None,
        fiat_currency=row.get("fiat_currency"),
        fiat_amount=row.get("fiat_amount"),
        allowed_networks=row["allowed_networks"],
        webhook_url=row.get("webhook_url"),
        return_url=row.get("return_url"),
        active=bool(row["active"]),
        url_path=f"/l/{row['slug']}",
        total_invoices=int(row.get("total_invoices") or 0),
        paid_invoices=int(row.get("paid_invoices") or 0),
        created_at=int(row["created_at"]),
    )


def _to_promo_response(row: dict[str, Any]) -> PromoCodeResponse:
    disc_str = (
        str(int(row["discount_value"]))
        if row["discount_type"] == "percent"
        else format_micro_to_usdt(int(row["discount_value"]))
    )
    return PromoCodeResponse(
        id=row["id"],
        code=row["code"],
        discount_type=row["discount_type"],
        discount_value=disc_str,
        max_uses=int(row["max_uses"]) if row.get("max_uses") is not None else None,
        uses_count=int(row.get("uses_count") or 0),
        active=bool(row["active"]),
        expires_at=int(row["expires_at"]) if row.get("expires_at") is not None else None,
        created_at=int(row["created_at"]),
    )


async def _to_check_admin_response(db: Database, row: dict[str, Any]) -> CheckAdminResponse:
    claims_rows = await db.list_claims_for_check(row["id"])
    claims = [
        CheckClaimRecord(
            id=int(c["id"]),
            check_id=c["check_id"],
            check_code=row["code"],
            network=row["network"],
            asset=row["asset"],
            recipient_address=c["recipient_address"],
            recipient_contact=c.get("recipient_contact"),
            amount_usdt=format_micro_to_usdt(int(c["amount_micro"])),
            payout_status=c["payout_status"],
            payout_tx_hash=c.get("payout_tx_hash"),
            created_at=int(c["created_at"]),
        )
        for c in claims_rows
    ]
    return CheckAdminResponse(
        id=row["id"],
        code=row["code"],
        network=row["network"],
        asset=row["asset"],
        amount_usdt=format_micro_to_usdt(int(row["amount_micro"])),
        max_activations=int(row["max_activations"]),
        activations_used=int(row["activations_used"]),
        has_pin=bool(row.get("pin_hash")),
        description=row.get("description"),
        webhook_url=row.get("webhook_url"),
        status=row["status"],
        claim_url=f"/c/{row['code']}",
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]) if row.get("expires_at") is not None else None,
        claims=claims,
    )


def _to_webhook_response(row: dict[str, Any]) -> WebhookDeliveryResponse:
    return WebhookDeliveryResponse(
        id=int(row["id"]),
        invoice_id=row["invoice_id"],
        target_url=row["target_url"],
        event=row["event"],
        status_code=int(row["status_code"]) if row["status_code"] is not None else None,
        success=bool(row["success"]),
        attempt=int(row["attempt"]),
        error_message=row["error_message"],
        created_at=int(row["created_at"]),
    )


def create_app(settings: Settings | None = None, *, rates_cache: RateCache | None = None) -> FastAPI:
    cfg = settings or load_settings_from_env()
    cfg.validate()
    db = Database(cfg.database_path)
    cache = rates_cache or RateCache(ttl_seconds=cfg.rate_cache_ttl_seconds)

    rate_buckets: dict[str, collections.deque[int]] = {}

    def _enforce_rate_limit(key: str, *, limit: int = 20, window: int = 60) -> None:
        now = int(time.time())
        bucket = rate_buckets.setdefault(key, collections.deque())
        while bucket and now - bucket[0] >= window:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests, try again shortly")
        bucket.append(now)

    async def _watcher_loop(stop_event: asyncio.Event) -> None:
        timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            while not stop_event.is_set():
                try:
                    await run_watcher_cycle(db, cfg, client)
                except Exception as exc:
                    logger.warning("Watcher loop error: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=cfg.watcher_interval_seconds)
                except asyncio.TimeoutError:
                    continue

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        await db.connect()
        application.state.db = db
        application.state.settings = cfg
        application.state.rates_cache = cache

        stop_event = asyncio.Event()
        watcher_task: asyncio.Task[None] | None = None
        if cfg.watcher_enabled and cfg.active_networks():
            watcher_task = asyncio.create_task(_watcher_loop(stop_event))
        try:
            yield
        finally:
            stop_event.set()
            if watcher_task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(watcher_task, timeout=5.0)
            await db.close()

    application = FastAPI(
        title="ZeroFee CryptoPay",
        version="3.0.0",
        docs_url="/docs" if cfg.app_env != "prod" else None,
        redoc_url=None,
        openapi_url="/openapi.json" if cfg.app_env != "prod" else None,
        lifespan=lifespan,
    )
    application.state.db = db
    application.state.settings = cfg
    application.state.rates_cache = cache

    @application.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = _CSP_POLICY
        if request.url.path.startswith("/api/") or request.url.path.startswith("/cryptobot/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception):
        logger.error("Unhandled error: %s", type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
        if not constant_time_equals(x_api_key, cfg.api_key):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key")

    application.include_router(cryptobot_router)

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": "3.0.0"}

    @application.get("/readyz")
    async def readyz():
        try:
            ok = await db.ping()
        except Exception:
            ok = False
        if not ok:
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ready"}

    @application.get("/")
    async def dashboard_page() -> FileResponse:
        return FileResponse(TEMPLATES_DIR / "dashboard.html", media_type="text/html; charset=utf-8")

    @application.get("/pay/{invoice_id}")
    async def checkout_page(invoice_id: str) -> FileResponse:
        if not invoice_id.startswith("inv_") or len(invoice_id) > 64:
            raise HTTPException(status_code=404, detail="Invoice not found")
        return FileResponse(TEMPLATES_DIR / "checkout.html", media_type="text/html; charset=utf-8")

    @application.get("/l/{slug}")
    async def payment_link_page(slug: str) -> FileResponse:
        if len(slug) < 3 or len(slug) > 48:
            raise HTTPException(status_code=404, detail="Payment link not found")
        return FileResponse(TEMPLATES_DIR / "link.html", media_type="text/html; charset=utf-8")

    @application.get("/c/{code}")
    async def check_claim_page(code: str) -> FileResponse:
        if not code.startswith("CQ-") or len(code) > 48:
            raise HTTPException(status_code=404, detail="Check not found")
        return FileResponse(TEMPLATES_DIR / "check.html", media_type="text/html; charset=utf-8")

    @application.get("/api/v1/rates", response_model=RatesResponse)
    async def get_rates() -> RatesResponse:
        try:
            await cache.get_rates()
            snap = cache.snapshot()
        except RateUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return RatesResponse(**snap)

    @application.get("/api/v1/public/invoices/{invoice_id}", response_model=InvoicePublicResponse)
    async def get_public_invoice(invoice_id: str) -> InvoicePublicResponse:
        await db.expire_stale_invoices()
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        return await _to_public_response(db, row)

    @application.get("/api/v1/public/invoices/{invoice_id}/events")
    async def invoice_sse_stream(invoice_id: str, request: Request):
        """Real-time SSE stream for hosted Checkout (terminates cleanly on final statuses)."""
        await db.expire_stale_invoices()
        initial = await db.get_invoice(invoice_id)
        if initial is None:
            raise HTTPException(status_code=404, detail="Invoice not found")

        async def _gen():
            last_sig = ""
            # Cap single SSE connection at ~30s (15 checks x 2s); EventSource reconnects automatically
            for step in range(15):
                if await request.is_disconnected():
                    break
                await db.expire_stale_invoices()
                row = await db.get_invoice(invoice_id)
                if row is None:
                    break
                sig = f"{row['status']}:{row['paid_amount_micro']}"
                if sig != last_sig or step == 0:
                    last_sig = sig
                    pub = await _to_public_response(db, row)
                    yield f"data: {json.dumps(pub.model_dump(), separators=(',', ':'))}\n\n"
                if row["status"] in {"paid", "expired", "cancelled"}:
                    break
                await asyncio.sleep(2.0)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @application.get("/api/v1/public/invoices/{invoice_id}/qr.svg")
    async def get_invoice_qr(invoice_id: str) -> Response:
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        qr_payload, _ = _wallet_uri_for_row(row)
        svg_bytes = render_qr_svg(qr_payload)
        return Response(content=svg_bytes, media_type="image/svg+xml")

    @application.post(
        "/api/v1/invoices",
        response_model=InvoiceAdminResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_api_key)],
    )
    async def create_invoice(payload: CreateInvoiceRequest) -> InvoiceAdminResponse:
        wallet = cfg.wallet_for(payload.network)
        if not wallet:
            raise HTTPException(
                status_code=400,
                detail=f"Network {payload.network} is not configured on this gateway",
            )
        webhook_url: str | None = None
        if payload.webhook_url:
            try:
                webhook_url = validate_safe_http_url(
                    payload.webhook_url,
                    allow_private=cfg.allow_private_webhooks,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        asset = asset_for_network(payload.network)
        fiat_currency: str | None = payload.fiat_currency
        fiat_amount: str | None = payload.fiat_amount
        exchange_rate: str | None = None

        if payload.amount_usdt is not None:
            base_micro = parse_usdt_to_micro(payload.amount_usdt)
        else:
            try:
                rates = await cache.get_rates()
                base_micro, exchange_rate = convert_fiat_to_micro(
                    parse_decimal_amount(payload.fiat_amount or "0"),
                    payload.fiat_currency or "USD",
                    asset,
                    rates,
                )
            except RateUnavailableError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        applied_promo: str | None = None
        discount_micro = 0
        if payload.promo_code:
            ok, reason, base_micro, discount_micro = await db.apply_promo_atomic(payload.promo_code, base_micro)
            if not ok:
                raise HTTPException(status_code=400, detail=reason)
            applied_promo = reason

        ttl = payload.ttl_seconds if payload.ttl_seconds is not None else cfg.invoice_ttl_seconds
        row = await db.create_invoice(
            order_id=payload.order_id,
            network=payload.network,
            wallet_address=wallet,
            base_amount_micro=base_micro,
            ttl_seconds=ttl,
            description=payload.description,
            webhook_url=webhook_url,
            return_url=payload.return_url,
            fiat_currency=fiat_currency,
            fiat_amount=fiat_amount,
            exchange_rate=exchange_rate,
            promo_code=applied_promo,
            discount_micro=discount_micro,
        )
        return await _to_admin_response(db, row)

    @application.get(
        "/api/v1/invoices/export.csv",
        dependencies=[Depends(require_api_key)],
    )
    async def export_invoices_csv(
        status_filter: InvoiceStatus | None = Query(default=None, alias="status"),
        network: Network | None = Query(default=None),
    ) -> Response:
        await db.expire_stale_invoices()
        rows = await db.list_invoices(status=status_filter, network=network, limit=500, offset=0)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "order_id", "network", "asset", "status",
            "expected_amount", "paid_amount", "promo_code", "discount_amount",
            "fiat_currency", "fiat_amount", "exchange_rate",
            "memo", "tx_hash", "payer_address", "created_at", "paid_at",
        ])
        for r in rows:
            writer.writerow([
                _csv_safe(r["id"]),
                _csv_safe(r["order_id"]),
                _csv_safe(r["network"]),
                _csv_safe(r.get("asset") or asset_for_network(r["network"])),
                _csv_safe(r["status"]),
                _csv_safe(format_micro_to_usdt(int(r["expected_amount_micro"]))),
                _csv_safe(format_micro_to_usdt(int(r["paid_amount_micro"]))),
                _csv_safe(r.get("promo_code")),
                _csv_safe(format_micro_to_usdt(int(r.get("discount_micro") or 0))),
                _csv_safe(r.get("fiat_currency")),
                _csv_safe(r.get("fiat_amount")),
                _csv_safe(r.get("exchange_rate")),
                _csv_safe(r.get("memo")),
                _csv_safe(r.get("tx_hash")),
                _csv_safe(r.get("payer_address")),
                _csv_safe(r["created_at"]),
                _csv_safe(r.get("paid_at")),
            ])
        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="zerofee-invoices.csv"'},
        )

    @application.get(
        "/api/v1/invoices",
        response_model=list[InvoiceAdminResponse],
        dependencies=[Depends(require_api_key)],
    )
    async def list_invoices(
        status_filter: InvoiceStatus | None = Query(default=None, alias="status"),
        network: Network | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[InvoiceAdminResponse]:
        await db.expire_stale_invoices()
        rows = await db.list_invoices(status=status_filter, network=network, limit=limit, offset=offset)
        return [await _to_admin_response(db, r) for r in rows]

    @application.get(
        "/api/v1/invoices/{invoice_id}",
        response_model=InvoiceAdminResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def get_invoice(invoice_id: str) -> InvoiceAdminResponse:
        await db.expire_stale_invoices()
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        return await _to_admin_response(db, row, include_payments=True)

    @application.post(
        "/api/v1/invoices/{invoice_id}/cancel",
        response_model=InvoiceAdminResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def cancel_invoice(invoice_id: str) -> InvoiceAdminResponse:
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        ok = await db.cancel_invoice_atomic(invoice_id)
        if not ok:
            raise HTTPException(status_code=409, detail="Only pending or partially paid invoices can be cancelled")
        updated = await db.get_invoice(invoice_id)
        return await _to_admin_response(db, updated, include_payments=True)

    # --- Promo Codes ---

    @application.post(
        "/api/v1/promos",
        response_model=PromoCodeResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_api_key)],
    )
    async def create_promo(payload: CreatePromoRequest) -> PromoCodeResponse:
        val = (
            int(payload.discount_value)
            if payload.discount_type == "percent"
            else parse_usdt_to_micro(payload.discount_value)
        )
        try:
            row = await db.create_promo(
                code=payload.code,
                discount_type=payload.discount_type,
                discount_value=val,
                max_uses=payload.max_uses,
                expires_at=payload.expires_at,
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Promo code already exists") from exc
        return _to_promo_response(row)

    @application.get(
        "/api/v1/promos",
        response_model=list[PromoCodeResponse],
        dependencies=[Depends(require_api_key)],
    )
    async def list_promos() -> list[PromoCodeResponse]:
        return [_to_promo_response(r) for r in await db.list_promos()]

    @application.post(
        "/api/v1/promos/{promo_id}/toggle",
        response_model=PromoCodeResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def toggle_promo(promo_id: str) -> PromoCodeResponse:
        row = await db.toggle_promo_active(promo_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Promo code not found")
        return _to_promo_response(row)

    @application.delete(
        "/api/v1/promos/{promo_id}",
        dependencies=[Depends(require_api_key)],
    )
    async def delete_promo(promo_id: str) -> dict[str, Any]:
        if not await db.delete_promo(promo_id):
            raise HTTPException(status_code=404, detail="Promo code not found")
        return {"deleted": True, "id": promo_id}

    @application.get("/api/v1/public/promos/preview")
    async def preview_promo(
        request: Request,
        code: str = Query(..., min_length=2, max_length=32),
        amount: str = Query(..., min_length=1, max_length=24),
    ) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        _enforce_rate_limit(f"promo:{client_ip}", limit=30, window=60)
        try:
            base_micro = parse_usdt_to_micro(amount)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ok, reason, final_micro, disc_micro = await db.preview_promo(code, base_micro)
        if not ok:
            raise HTTPException(status_code=400, detail=reason)
        return {
            "valid": True,
            "code": code.strip().upper(),
            "original_amount": format_micro_to_usdt(base_micro),
            "discount_amount": format_micro_to_usdt(disc_micro),
            "final_amount": format_micro_to_usdt(final_micro),
        }

    # --- Crypto Checks / Vouchers ---

    @application.post(
        "/api/v1/checks",
        response_model=CheckAdminResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_api_key)],
    )
    async def create_check(payload: CreateCheckRequest) -> CheckAdminResponse:
        webhook_url: str | None = None
        if payload.webhook_url:
            try:
                webhook_url = validate_safe_http_url(payload.webhook_url, allow_private=cfg.allow_private_webhooks)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        amount_micro = parse_usdt_to_micro(payload.amount_usdt)
        row = await db.create_check(
            network=payload.network,
            amount_micro=amount_micro,
            max_activations=payload.max_activations,
            pin_code=payload.pin_code,
            description=payload.description,
            webhook_url=webhook_url,
            ttl_seconds=payload.ttl_seconds,
        )
        return await _to_check_admin_response(db, row)

    @application.get(
        "/api/v1/checks",
        response_model=list[CheckAdminResponse],
        dependencies=[Depends(require_api_key)],
    )
    async def list_checks() -> list[CheckAdminResponse]:
        await db.expire_stale_invoices()
        rows = await db.list_checks()
        return [await _to_check_admin_response(db, r) for r in rows]

    @application.delete(
        "/api/v1/checks/{check_id}",
        dependencies=[Depends(require_api_key)],
    )
    async def delete_check(check_id: str) -> dict[str, Any]:
        ok = await db.delete_check_atomic(check_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Active check not found")
        return {"deleted": True, "id": check_id}

    @application.post(
        "/api/v1/checks/claims/{claim_id}/mark-sent",
        dependencies=[Depends(require_api_key)],
    )
    async def mark_claim_sent(claim_id: int, payload: MarkClaimSentRequest) -> dict[str, Any]:
        updated = await db.mark_claim_sent_atomic(claim_id, payload.payout_tx_hash)
        if updated is None:
            raise HTTPException(status_code=404, detail="Pending claim not found")
        return {
            "id": int(updated["id"]),
            "payout_status": updated["payout_status"],
            "payout_tx_hash": updated["payout_tx_hash"],
        }

    @application.get("/api/v1/public/checks/{code}", response_model=PublicCheckResponse)
    async def get_public_check(code: str) -> PublicCheckResponse:
        await db.expire_stale_invoices()
        row = await db.get_check_by_code(code)
        if row is None or row["status"] == "deleted":
            raise HTTPException(status_code=404, detail="Check not found")
        left = max(0, int(row["max_activations"]) - int(row["activations_used"]))
        return PublicCheckResponse(
            code=row["code"],
            network=row["network"],
            asset=row["asset"],
            amount_usdt=format_micro_to_usdt(int(row["amount_micro"])),
            activations_left=left,
            max_activations=int(row["max_activations"]),
            has_pin=bool(row.get("pin_hash")),
            description=row.get("description"),
            status=row["status"],
            expires_at=int(row["expires_at"]) if row.get("expires_at") is not None else None,
        )

    @application.post("/api/v1/public/checks/{code}/claim", status_code=status.HTTP_201_CREATED)
    async def claim_public_check(code: str, payload: ClaimCheckRequest, request: Request) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        _enforce_rate_limit(f"check:{client_ip}", limit=15, window=60)

        ok, reason, claim = await db.claim_check_atomic(
            code=code,
            recipient_address=payload.recipient_address,
            recipient_contact=payload.recipient_contact,
            pin_code=payload.pin_code,
        )
        if not ok:
            if reason == "not_found":
                raise HTTPException(status_code=404, detail="Check not found")
            if reason == "invalid_pin":
                raise HTTPException(status_code=403, detail="Invalid PIN code")
            raise HTTPException(status_code=409, detail=f"Check cannot be claimed ({reason})")

        fresh_check = await db.get_check_by_code(code)
        if fresh_check and claim:
            if fresh_check.get("webhook_url"):
                await dispatch_event_webhook(
                    db,
                    subject_id=fresh_check["id"],
                    target_url=fresh_check["webhook_url"],
                    event_name="check.claimed",
                    payload=build_check_claimed_event(fresh_check, claim),
                    webhook_secret=cfg.webhook_secret,
                    api_key=cfg.api_key,
                    settings=cfg,
                    allow_private=cfg.allow_private_webhooks,
                )
            await send_telegram_alert(cfg, format_check_claimed_notification(fresh_check, claim))

        return {
            "claimed": True,
            "claim_id": int(claim["id"]) if claim else None,
            "amount_usdt": format_micro_to_usdt(int(claim["amount_micro"])) if claim else None,
            "asset": fresh_check["asset"] if fresh_check else None,
            "network": fresh_check["network"] if fresh_check else None,
            "payout_status": "pending",
        }

    # --- Reusable Payment Links ---

    @application.post(
        "/api/v1/links",
        response_model=PaymentLinkResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_api_key)],
    )
    async def create_payment_link(payload: CreatePaymentLinkRequest) -> PaymentLinkResponse:
        webhook_url: str | None = None
        if payload.webhook_url:
            try:
                webhook_url = validate_safe_http_url(
                    payload.webhook_url,
                    allow_private=cfg.allow_private_webhooks,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        amount_micro = parse_usdt_to_micro(payload.amount_usdt) if payload.amount_usdt is not None else None
        try:
            row = await db.create_payment_link(
                slug=payload.slug,
                title=payload.title,
                description=payload.description,
                pricing_mode=payload.pricing_mode,
                amount_micro=amount_micro,
                fiat_currency=payload.fiat_currency,
                fiat_amount=payload.fiat_amount,
                allowed_networks=list(payload.allowed_networks),
                webhook_url=webhook_url,
                return_url=payload.return_url,
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="A payment link with this slug already exists") from exc
        return _to_link_response(row)

    @application.get(
        "/api/v1/links",
        response_model=list[PaymentLinkResponse],
        dependencies=[Depends(require_api_key)],
    )
    async def list_payment_links() -> list[PaymentLinkResponse]:
        return [_to_link_response(r) for r in await db.list_payment_links()]

    @application.post(
        "/api/v1/links/{link_id}/toggle",
        response_model=PaymentLinkResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def toggle_payment_link(link_id: str) -> PaymentLinkResponse:
        row = await db.toggle_payment_link_active(link_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Payment link not found")
        return _to_link_response(row)

    @application.delete(
        "/api/v1/links/{link_id}",
        dependencies=[Depends(require_api_key)],
    )
    async def delete_payment_link(link_id: str) -> dict[str, Any]:
        if not await db.delete_payment_link(link_id):
            raise HTTPException(status_code=404, detail="Payment link not found")
        return {"deleted": True, "id": link_id}

    @application.get("/api/v1/public/links/{slug}", response_model=PublicPaymentLinkResponse)
    async def get_public_link(slug: str) -> PublicPaymentLinkResponse:
        link = await db.get_payment_link_by_slug(slug.strip().lower())
        if link is None or not link["active"]:
            raise HTTPException(status_code=404, detail="Payment link not found")
        active_set = set(cfg.active_networks())
        allowed = [n for n in link["allowed_networks"] if n in active_set]
        if not allowed:
            raise HTTPException(status_code=503, detail="No active payment networks configured for this link")
        try:
            await cache.get_rates()
            snap = cache.snapshot()
        except RateUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return PublicPaymentLinkResponse(
            slug=link["slug"],
            title=link["title"],
            description=link.get("description"),
            pricing_mode=link["pricing_mode"],
            amount_usdt=format_micro_to_usdt(int(link["amount_micro"])) if link.get("amount_micro") else None,
            fiat_currency=link.get("fiat_currency"),
            fiat_amount=link.get("fiat_amount"),
            allowed_networks=allowed,
            rates=snap["rates"],
            rates_source=snap["source"],
        )

    @application.post(
        "/api/v1/public/links/{slug}/checkout",
        response_model=InvoicePublicResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def checkout_public_link(
        slug: str,
        payload: PublicLinkCheckoutRequest,
        request: Request,
    ) -> InvoicePublicResponse:
        client_ip = request.client.host if request.client else "unknown"
        _enforce_rate_limit(f"checkout:{client_ip}", limit=20, window=60)

        link = await db.get_payment_link_by_slug(slug.strip().lower())
        if link is None or not link["active"]:
            raise HTTPException(status_code=404, detail="Payment link not found")
        if payload.network not in link["allowed_networks"]:
            raise HTTPException(status_code=400, detail="Network is not enabled for this payment link")
        wallet = cfg.wallet_for(payload.network)
        if not wallet:
            raise HTTPException(status_code=400, detail=f"Network {payload.network} is not configured")

        asset = asset_for_network(payload.network)
        fiat_currency: str | None = None
        fiat_amount: str | None = None
        exchange_rate: str | None = None

        if link["pricing_mode"] == "fixed":
            if link.get("fiat_currency") and link.get("fiat_amount"):
                fiat_currency = link["fiat_currency"]
                fiat_amount = link["fiat_amount"]
                try:
                    rates = await cache.get_rates()
                    base_micro, exchange_rate = convert_fiat_to_micro(
                        parse_decimal_amount(fiat_amount),
                        fiat_currency,
                        asset,
                        rates,
                    )
                except RateUnavailableError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
            elif link.get("amount_micro"):
                if asset == "USDT":
                    base_micro = int(link["amount_micro"])
                else:
                    try:
                        rates = await cache.get_rates()
                        usd_val = parse_decimal_amount(format_micro_to_usdt(int(link["amount_micro"])))
                        base_micro, exchange_rate = convert_fiat_to_micro(usd_val, "USD", "TON", rates)
                    except RateUnavailableError as exc:
                        raise HTTPException(status_code=503, detail=str(exc)) from exc
            else:
                raise HTTPException(status_code=500, detail="Payment link pricing is invalid")
        else:
            if not payload.amount:
                raise HTTPException(status_code=400, detail="Amount is required for open payment link")
            cur = (payload.currency or asset).upper()
            amt_dec = parse_decimal_amount(payload.amount)
            if cur in {"RUB", "USD", "EUR"}:
                fiat_currency = cur
                fiat_amount = str(amt_dec)
                try:
                    rates = await cache.get_rates()
                    base_micro, exchange_rate = convert_fiat_to_micro(amt_dec, cur, asset, rates)
                except RateUnavailableError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
            elif cur == asset:
                base_micro = parse_usdt_to_micro(amt_dec)
            else:
                try:
                    rates = await cache.get_rates()
                    base_micro, exchange_rate = convert_fiat_to_micro(amt_dec, "USD", asset, rates)
                except RateUnavailableError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc

        applied_promo: str | None = None
        discount_micro = 0
        if payload.promo_code:
            ok, reason, base_micro, discount_micro = await db.apply_promo_atomic(payload.promo_code, base_micro)
            if not ok:
                raise HTTPException(status_code=400, detail=reason)
            applied_promo = reason

        desc = link["title"]
        if payload.buyer_note and payload.buyer_note.strip():
            desc = f"{link['title']} ({payload.buyer_note.strip()})"[:240]

        order_id = f"link:{link['slug']}:{secrets.token_hex(4)}"
        row = await db.create_invoice(
            order_id=order_id,
            network=payload.network,
            wallet_address=wallet,
            base_amount_micro=base_micro,
            ttl_seconds=cfg.invoice_ttl_seconds,
            description=desc,
            webhook_url=link.get("webhook_url"),
            return_url=link.get("return_url"),
            fiat_currency=fiat_currency,
            fiat_amount=fiat_amount,
            exchange_rate=exchange_rate,
            promo_code=applied_promo,
            discount_micro=discount_micro,
            link_id=link["id"],
        )
        return await _to_public_response(db, row)

    @application.get(
        "/api/v1/stats",
        response_model=StatsResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def get_stats() -> StatsResponse:
        await db.expire_stale_invoices()
        data = await db.get_stats(
            active_networks=cfg.active_networks(),
            watcher_enabled=cfg.watcher_enabled,
            allow_partial_payments=cfg.allow_partial_payments,
        )
        return StatsResponse(**data)

    @application.get(
        "/api/v1/webhooks",
        response_model=list[WebhookDeliveryResponse],
        dependencies=[Depends(require_api_key)],
    )
    async def list_webhooks(limit: int = Query(default=50, ge=1, le=200)) -> list[WebhookDeliveryResponse]:
        rows = await db.list_webhook_deliveries(limit=limit)
        return [_to_webhook_response(r) for r in rows]

    @application.post(
        "/api/v1/webhooks/{invoice_id}/retry",
        dependencies=[Depends(require_api_key)],
    )
    async def retry_webhook(invoice_id: str) -> dict[str, Any]:
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        if row["status"] not in {"paid", "partially_paid"}:
            raise HTTPException(status_code=409, detail="Only paid or partially paid invoices can retry webhooks")
        if not row.get("webhook_url"):
            raise HTTPException(status_code=400, detail="Invoice has no webhook_url configured")
        delivered = await dispatch_invoice_webhook(
            db,
            row,
            webhook_secret=cfg.webhook_secret,
            api_key=cfg.api_key,
            settings=cfg,
            event_name="invoice.paid" if row["status"] == "paid" else "invoice.partially_paid",
            allow_private=cfg.allow_private_webhooks,
            max_attempts=1,
        )
        return {"invoice_id": invoice_id, "delivered": delivered}

    return application


def _build_default_app() -> FastAPI:
    import os

    if os.getenv("API_KEY") and os.getenv("WEBHOOK_SECRET"):
        return create_app()
    return FastAPI(title="ZeroFee CryptoPay (unconfigured)")


app = _build_default_app()
