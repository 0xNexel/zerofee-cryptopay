"""Strict Pydantic v2 schemas and exact Decimal <-> integer micro-USDT helpers."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import MICRO_PER_USDT
from app.security import validate_return_url

Network = Literal["TON", "TRC20"]
InvoiceStatus = Literal["pending", "paid", "expired", "cancelled"]

MAX_INVOICE_MICRO = 1_000_000_000_000  # 1,000,000 USDT hard cap per invoice


def parse_usdt_to_micro(raw_amount: str | int | Decimal) -> int:
    """Convert a decimal USDT amount string/int/Decimal to integer micro-USDT without floats."""
    if isinstance(raw_amount, bool) or isinstance(raw_amount, float):
        raise ValueError("Amount must be provided as a decimal string or integer, never float")
    try:
        dec = Decimal(str(raw_amount).strip())
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal amount") from exc
    if not dec.is_finite():
        raise ValueError("Amount must be finite")
    if dec <= 0:
        raise ValueError("Amount must be greater than zero")
    scaled = (dec * Decimal(MICRO_PER_USDT)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    micro = int(scaled)
    if micro <= 0 or micro > MAX_INVOICE_MICRO:
        raise ValueError("Amount is outside allowed range")
    return micro


def format_micro_to_usdt(micro: int, *, trim_zeros: bool = True) -> str:
    """Format integer micro-USDT cleanly without floating-point inaccuracy."""
    dec = Decimal(micro) / Decimal(MICRO_PER_USDT)
    fixed = f"{dec:.6f}"
    if not trim_zeros:
        return fixed
    whole, frac = fixed.split(".")
    frac = frac.rstrip("0")
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"{whole}.{frac}"


class CreateInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1, max_length=128)
    network: Network
    amount_usdt: str = Field(..., min_length=1, max_length=24, description="Decimal string, e.g. '19.99'")
    description: str | None = Field(default=None, max_length=240)
    webhook_url: str | None = Field(default=None, max_length=512)
    return_url: str | None = Field(default=None, max_length=512)
    ttl_seconds: int | None = Field(default=None, ge=60, le=86400)

    @field_validator("order_id")
    @classmethod
    def strip_order_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("order_id must not be blank")
        return cleaned

    @field_validator("amount_usdt")
    @classmethod
    def check_amount(cls, value: str) -> str:
        parse_usdt_to_micro(value)
        return value.strip()

    @field_validator("return_url")
    @classmethod
    def check_return_url(cls, value: str | None) -> str | None:
        return validate_return_url(value)


class InvoiceAdminResponse(BaseModel):
    id: str
    order_id: str
    network: Network
    wallet_address: str
    base_amount_usdt: str
    expected_amount_usdt: str
    paid_amount_usdt: str
    memo: str | None
    status: InvoiceStatus
    tx_hash: str | None
    payer_address: str | None
    webhook_url: str | None
    return_url: str | None
    description: str | None
    pay_url: str
    created_at: int
    expires_at: int
    paid_at: int | None


class InvoicePublicResponse(BaseModel):
    """Minimal safe projection exposed to end-users on the hosted Checkout page."""

    id: str
    network: Network
    wallet_address: str
    expected_amount_usdt: str
    memo: str | None
    status: InvoiceStatus
    description: str | None
    return_url: str | None
    created_at: int
    expires_at: int
    paid_at: int | None


class WebhookDeliveryResponse(BaseModel):
    id: int
    invoice_id: str
    target_url: str
    event: str
    status_code: int | None
    success: bool
    attempt: int
    error_message: str | None
    created_at: int


class StatsResponse(BaseModel):
    total_volume_usdt: str
    total_invoices: int
    pending_count: int
    paid_count: int
    expired_count: int
    cancelled_count: int
    ton_paid_volume_usdt: str
    trc20_paid_volume_usdt: str
    webhook_total: int
    webhook_success_rate: int
    active_networks: list[str]
    watcher_enabled: bool
    demo_mode: bool
