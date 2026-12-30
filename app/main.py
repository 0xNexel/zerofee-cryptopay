"""FastAPI application for ZeroFee CryptoPay."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, load_settings_from_env
from app.db import Database
from app.schemas import (
    CreateInvoiceRequest,
    InvoiceAdminResponse,
    InvoicePublicResponse,
    InvoiceStatus,
    Network,
    StatsResponse,
    WebhookDeliveryResponse,
    format_micro_to_usdt,
    parse_usdt_to_micro,
)
from app.security import constant_time_equals, validate_safe_http_url
from app.watchers import run_watcher_cycle
from app.webhooks import dispatch_invoice_webhook

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

logger = logging.getLogger("zerofee")

_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _to_admin_response(row: dict[str, Any]) -> InvoiceAdminResponse:
    return InvoiceAdminResponse(
        id=row["id"],
        order_id=row["order_id"],
        network=row["network"],
        wallet_address=row["wallet_address"],
        base_amount_usdt=format_micro_to_usdt(int(row["base_amount_micro"])),
        expected_amount_usdt=format_micro_to_usdt(int(row["expected_amount_micro"])),
        paid_amount_usdt=format_micro_to_usdt(int(row["paid_amount_micro"])),
        memo=row["memo"],
        status=row["status"],
        tx_hash=row["tx_hash"],
        payer_address=row["payer_address"],
        webhook_url=row["webhook_url"],
        return_url=row["return_url"],
        description=row["description"],
        pay_url=f"/pay/{row['id']}",
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
        paid_at=int(row["paid_at"]) if row["paid_at"] is not None else None,
    )


def _to_public_response(row: dict[str, Any]) -> InvoicePublicResponse:
    return InvoicePublicResponse(
        id=row["id"],
        network=row["network"],
        wallet_address=row["wallet_address"],
        expected_amount_usdt=format_micro_to_usdt(int(row["expected_amount_micro"])),
        memo=row["memo"],
        status=row["status"],
        description=row["description"],
        return_url=row["return_url"],
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
        paid_at=int(row["paid_at"]) if row["paid_at"] is not None else None,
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


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings_from_env()
    cfg.validate()
    db = Database(cfg.database_path)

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

        stop_event = asyncio.Event()
        watcher_task: asyncio.Task[None] | None = None
        if cfg.watcher_enabled and not cfg.demo_mode and (cfg.ton_wallet_address or cfg.trc20_wallet_address):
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
        version="1.0.0",
        docs_url="/docs" if cfg.app_env != "prod" else None,
        redoc_url=None,
        openapi_url="/openapi.json" if cfg.app_env != "prod" else None,
        lifespan=lifespan,
    )
    application.state.db = db
    application.state.settings = cfg

    @application.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = _CSP_POLICY
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception):
        logger.error("Unhandled error: %s", type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
        if not constant_time_equals(x_api_key, cfg.api_key):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key")

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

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

    @application.get("/api/v1/public/invoices/{invoice_id}", response_model=InvoicePublicResponse)
    async def get_public_invoice(invoice_id: str) -> InvoicePublicResponse:
        await db.expire_stale_invoices()
        row = await db.get_invoice(invoice_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Invoice not found")
        return _to_public_response(row)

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

        base_micro = parse_usdt_to_micro(payload.amount_usdt)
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
        )
        return _to_admin_response(row)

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
        return [_to_admin_response(r) for r in rows]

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
        return _to_admin_response(row)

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
            raise HTTPException(status_code=409, detail="Only pending invoices can be cancelled")
        updated = await db.get_invoice(invoice_id)
        return _to_admin_response(updated)

    @application.get(
        "/api/v1/stats",
        response_model=StatsResponse,
        dependencies=[Depends(require_api_key)],
    )
    async def get_stats() -> StatsResponse:
        await db.expire_stale_invoices()
        active_nets = [n for n in ("TON", "TRC20") if cfg.wallet_for(n)]
        data = await db.get_stats(
            active_networks=active_nets,
            watcher_enabled=cfg.watcher_enabled and not cfg.demo_mode,
            demo_mode=cfg.demo_mode,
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
        if row["status"] != "paid":
            raise HTTPException(status_code=409, detail="Only paid invoices can trigger webhook retry")
        if not row.get("webhook_url"):
            raise HTTPException(status_code=400, detail="Invoice has no webhook_url configured")
        delivered = await dispatch_invoice_webhook(
            db,
            row,
            webhook_secret=cfg.webhook_secret,
            allow_private=cfg.allow_private_webhooks,
            max_attempts=1,
        )
        return {"invoice_id": invoice_id, "delivered": delivered}

    return application


def _build_default_app() -> FastAPI:
    # Lazily allow importing app.main in tests without crashing before fixtures run
    import os

    if os.getenv("API_KEY") and os.getenv("WEBHOOK_SECRET"):
        return create_app()
    return FastAPI(title="ZeroFee CryptoPay (unconfigured)")


app = _build_default_app()
