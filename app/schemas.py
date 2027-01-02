"""Strict Pydantic v2 schemas and exact Decimal <-> integer micro-unit helpers."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import MICRO_PER_USDT
from app.security import validate_return_url

Network = Literal["TON", "TRC20", "BEP20", "TON_NATIVE"]
Asset = Literal["USDT", "TON"]
FiatCurrency = Literal["RUB", "USD", "EUR"]
InvoiceStatus = Literal["pending", "partially_paid", "paid", "expired", "cancelled"]
PricingMode = Literal["fixed", "open"]
DiscountType = Literal["percent", "fixed_usdt"]
CheckStatus = Literal["active", "claimed", "expired", "deleted"]
PayoutStatus = Literal["pending", "sent"]

MAX_INVOICE_MICRO = 1_000_000_000_000  # 1,000,000 USDT/TON hard cap per invoice
MAX_FIAT_AMOUNT = Decimal("100000000")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,47}$")
_PROMO_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,31}$")


def asset_for_network(network: str) -> Asset:
    return "TON" if network == "TON_NATIVE" else "USDT"


def parse_decimal_amount(raw_amount: str | int | Decimal, *, maximum: Decimal = MAX_FIAT_AMOUNT) -> Decimal:
    """Parse a positive finite decimal amount strictly rejecting bool/float."""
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
    if dec > maximum:
        raise ValueError("Amount is outside allowed range")
    return dec


def parse_usdt_to_micro(raw_amount: str | int | Decimal) -> int:
    """Convert a decimal USDT/TON amount string/int/Decimal to integer micro-units without floats."""
    dec = parse_decimal_amount(raw_amount, maximum=Decimal(MAX_INVOICE_MICRO) / Decimal(MICRO_PER_USDT))
    scaled = (dec * Decimal(MICRO_PER_USDT)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    micro = int(scaled)
    if micro <= 0 or micro > MAX_INVOICE_MICRO:
        raise ValueError("Amount is outside allowed range")
    return micro


def format_micro_to_usdt(micro: int, *, trim_zeros: bool = True) -> str:
    """Format integer micro-units (1e6) cleanly without floating-point inaccuracy."""
    dec = Decimal(micro) / Decimal(MICRO_PER_USDT)
    fixed = f"{dec:.6f}"
    if not trim_zeros:
        return fixed
    whole, frac = fixed.split(".")
    frac = frac.rstrip("0")
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"{whole}.{frac}"


def format_decimal_clean(value: Decimal, *, places: int = 2) -> str:
    quant = Decimal(10) ** (-places)
    return str(value.quantize(quant, rounding=ROUND_HALF_UP))


class InvoicePaymentRecord(BaseModel):
    id: int
    tx_hash: str
    amount_usdt: str
    payer_address: str | None
    created_at: int


class CreateInvoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1, max_length=128)
    network: Network
    amount_usdt: str | None = Field(
        default=None, min_length=1, max_length=24, description="Decimal string, e.g. '19.99'"
    )
    fiat_currency: FiatCurrency | None = None
    fiat_amount: str | None = Field(default=None, min_length=1, max_length=24)
    promo_code: str | None = Field(default=None, max_length=32)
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
    def check_amount(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_usdt_to_micro(value)
        return value.strip()

    @field_validator("fiat_amount")
    @classmethod
    def check_fiat_amount(cls, value: str | None) -> str | None:
        if value is None:
            return None
        dec = parse_decimal_amount(value)
        return format_decimal_clean(dec, places=2)

    @field_validator("promo_code")
    @classmethod
    def normalize_promo(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return value.strip().upper()

    @field_validator("return_url")
    @classmethod
    def check_return_url(cls, value: str | None) -> str | None:
        return validate_return_url(value)

    @model_validator(mode="after")
    def check_pricing_choice(self) -> CreateInvoiceRequest:
        has_crypto = self.amount_usdt is not None
        has_fiat = self.fiat_currency is not None or self.fiat_amount is not None
        if has_crypto and has_fiat:
            raise ValueError("Provide either amount_usdt or (fiat_currency + fiat_amount), not both")
        if not has_crypto and not has_fiat:
            raise ValueError("Provide either amount_usdt or (fiat_currency + fiat_amount)")
        if has_fiat and (self.fiat_currency is None or self.fiat_amount is None):
            raise ValueError("Both fiat_currency and fiat_amount are required for fiat pricing")
        return self


class InvoiceAdminResponse(BaseModel):
    id: str
    order_id: str
    network: Network
    asset: Asset
    wallet_address: str
    base_amount_usdt: str
    expected_amount_usdt: str
    paid_amount_usdt: str
    remaining_amount_usdt: str
    fiat_currency: FiatCurrency | None = None
    fiat_amount: str | None = None
    exchange_rate: str | None = None
    promo_code: str | None = None
    discount_amount_usdt: str | None = None
    link_id: str | None = None
    memo: str | None
    status: InvoiceStatus
    tx_hash: str | None
    payer_address: str | None
    webhook_url: str | None
    return_url: str | None
    description: str | None
    pay_url: str
    qr_url: str
    wallet_uri: str | None = None
    payments: list[InvoicePaymentRecord] = Field(default_factory=list)
    created_at: int
    expires_at: int
    paid_at: int | None


class InvoicePublicResponse(BaseModel):
    """Minimal safe projection exposed to end-users on the hosted Checkout page."""

    id: str
    network: Network
    asset: Asset
    wallet_address: str
    expected_amount_usdt: str
    paid_amount_usdt: str
    remaining_amount_usdt: str
    fiat_currency: FiatCurrency | None = None
    fiat_amount: str | None = None
    exchange_rate: str | None = None
    promo_code: str | None = None
    discount_amount_usdt: str | None = None
    memo: str | None
    status: InvoiceStatus
    description: str | None
    return_url: str | None
    qr_url: str
    wallet_uri: str | None = None
    pay_url: str
    payments: list[InvoicePaymentRecord] = Field(default_factory=list)
    created_at: int
    expires_at: int
    paid_at: int | None


class CreatePaymentLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(..., min_length=3, max_length=48)
    title: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=240)
    pricing_mode: PricingMode = "fixed"
    amount_usdt: str | None = Field(default=None, min_length=1, max_length=24)
    fiat_currency: FiatCurrency | None = None
    fiat_amount: str | None = Field(default=None, min_length=1, max_length=24)
    allowed_networks: list[Network] = Field(default_factory=lambda: ["TON", "TRC20", "BEP20", "TON_NATIVE"])
    webhook_url: str | None = Field(default=None, max_length=512)
    return_url: str | None = Field(default=None, max_length=512)

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _SLUG_RE.match(cleaned):
            raise ValueError("slug must be 3-48 chars matching [a-z0-9][a-z0-9_-]*")
        return cleaned

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("title must not be blank")
        return cleaned

    @field_validator("amount_usdt")
    @classmethod
    def check_link_crypto(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_usdt_to_micro(value)
        return value.strip()

    @field_validator("fiat_amount")
    @classmethod
    def check_link_fiat(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return format_decimal_clean(parse_decimal_amount(value), places=2)

    @field_validator("return_url")
    @classmethod
    def check_return_url(cls, value: str | None) -> str | None:
        return validate_return_url(value)

    @model_validator(mode="after")
    def check_link_pricing(self) -> CreatePaymentLinkRequest:
        if not self.allowed_networks:
            raise ValueError("allowed_networks must contain at least one network")
        self.allowed_networks = list(dict.fromkeys(self.allowed_networks))
        has_crypto = self.amount_usdt is not None
        has_fiat = self.fiat_currency is not None or self.fiat_amount is not None
        if self.pricing_mode == "fixed":
            if has_crypto and has_fiat:
                raise ValueError("Provide either amount_usdt or fiat pricing, not both")
            if not has_crypto and not has_fiat:
                raise ValueError("Fixed payment link requires amount_usdt or fiat pricing")
            if has_fiat and (self.fiat_currency is None or self.fiat_amount is None):
                raise ValueError("Both fiat_currency and fiat_amount are required")
        else:
            if has_crypto or has_fiat:
                raise ValueError("Open payment link cannot specify a fixed amount")
        return self


class PaymentLinkResponse(BaseModel):
    id: str
    slug: str
    title: str
    description: str | None
    pricing_mode: PricingMode
    amount_usdt: str | None
    fiat_currency: FiatCurrency | None
    fiat_amount: str | None
    allowed_networks: list[Network]
    webhook_url: str | None
    return_url: str | None
    active: bool
    url_path: str
    total_invoices: int = 0
    paid_invoices: int = 0
    created_at: int


class PublicPaymentLinkResponse(BaseModel):
    slug: str
    title: str
    description: str | None
    pricing_mode: PricingMode
    amount_usdt: str | None
    fiat_currency: FiatCurrency | None
    fiat_amount: str | None
    allowed_networks: list[Network]
    rates: dict[str, str]
    rates_source: str


class PublicLinkCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: Network
    amount: str | None = Field(default=None, min_length=1, max_length=24)
    currency: Literal["USDT", "TON", "RUB", "USD", "EUR"] | None = None
    buyer_note: str | None = Field(default=None, max_length=120)
    promo_code: str | None = Field(default=None, max_length=32)

    @field_validator("amount")
    @classmethod
    def check_amt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_decimal_amount(value)
        return value.strip()

    @field_validator("promo_code")
    @classmethod
    def normalize_promo(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return value.strip().upper()


# --- Promo Codes ---

class CreatePromoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=3, max_length=32)
    discount_type: DiscountType
    discount_value: str = Field(..., min_length=1, max_length=24)
    max_uses: int | None = Field(default=None, ge=1, le=1_000_000)
    expires_at: int | None = Field(default=None, ge=1)

    @field_validator("code")
    @classmethod
    def check_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _PROMO_RE.match(cleaned):
            raise ValueError("code must be 3-32 chars matching [A-Z0-9][A-Z0-9_-]*")
        return cleaned

    @model_validator(mode="after")
    def check_discount(self) -> CreatePromoRequest:
        if self.discount_type == "percent":
            dec = parse_decimal_amount(self.discount_value, maximum=Decimal("95"))
            if dec != dec.to_integral_value() or dec < Decimal("1"):
                raise ValueError("percent discount_value must be an integer from 1 to 95")
        else:
            parse_usdt_to_micro(self.discount_value)
        return self


class PromoCodeResponse(BaseModel):
    id: str
    code: str
    discount_type: DiscountType
    discount_value: str
    max_uses: int | None
    uses_count: int
    active: bool
    expires_at: int | None
    created_at: int


# --- Crypto Checks / Vouchers ---

class CreateCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: Network
    amount_usdt: str = Field(..., min_length=1, max_length=24)
    max_activations: int = Field(default=1, ge=1, le=1000)
    pin_code: str | None = Field(default=None, min_length=4, max_length=16)
    description: str | None = Field(default=None, max_length=240)
    webhook_url: str | None = Field(default=None, max_length=512)
    ttl_seconds: int | None = Field(default=None, ge=60, le=30 * 86400)

    @field_validator("amount_usdt")
    @classmethod
    def check_amt(cls, value: str) -> str:
        parse_usdt_to_micro(value)
        return value.strip()


class CheckClaimRecord(BaseModel):
    id: int
    check_id: str
    check_code: str | None = None
    network: str | None = None
    asset: str | None = None
    recipient_address: str
    recipient_contact: str | None
    amount_usdt: str
    payout_status: PayoutStatus
    payout_tx_hash: str | None
    created_at: int


class CheckAdminResponse(BaseModel):
    id: str
    code: str
    network: Network
    asset: Asset
    amount_usdt: str
    max_activations: int
    activations_used: int
    has_pin: bool
    description: str | None
    webhook_url: str | None
    status: CheckStatus
    claim_url: str
    created_at: int
    expires_at: int | None
    claims: list[CheckClaimRecord] = Field(default_factory=list)


class PublicCheckResponse(BaseModel):
    code: str
    network: Network
    asset: Asset
    amount_usdt: str
    activations_left: int
    max_activations: int
    has_pin: bool
    description: str | None
    status: CheckStatus
    expires_at: int | None


class ClaimCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient_address: str = Field(..., min_length=8, max_length=128)
    recipient_contact: str | None = Field(default=None, max_length=64)
    pin_code: str | None = Field(default=None, max_length=16)

    @field_validator("recipient_address")
    @classmethod
    def strip_addr(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 8:
            raise ValueError("recipient_address is too short")
        return cleaned


class MarkClaimSentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payout_tx_hash: str = Field(..., min_length=4, max_length=128)


class DailyVolumePoint(BaseModel):
    day: str
    usdt_volume: str
    ton_volume: str
    paid_count: int


class RatesResponse(BaseModel):
    source: str
    fetched_at: int
    rates: dict[str, str]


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
    partially_paid_count: int
    paid_count: int
    expired_count: int
    cancelled_count: int
    ton_paid_volume_usdt: str
    trc20_paid_volume_usdt: str
    bep20_paid_volume_usdt: str
    ton_native_paid_volume_ton: str
    active_links_count: int
    active_checks_count: int
    pending_claims_count: int
    active_promos_count: int
    webhook_total: int
    webhook_success_rate: int
    active_networks: list[str]
    watcher_enabled: bool
    allow_partial_payments: bool = False
    daily_series: list[DailyVolumePoint] = Field(default_factory=list)
