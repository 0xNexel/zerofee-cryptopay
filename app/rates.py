"""Exact Decimal live exchange-rate cache for RUB/USD/EUR <-> USDT/TON."""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import httpx

from app.config import MICRO_PER_USDT

logger = logging.getLogger(__name__)

COINGECKO_SIMPLE_URL = "https://api.coingecko.com/api/v3/simple/price"
BINANCE_TON_TICKER_URL = "https://api.binance.com/api/v3/ticker/price"
CBR_DAILY_JSON_URL = "https://www.cbr-xml-daily.ru/daily_json.js"

# Conservative sanity bounds so malformed upstream responses fail closed
_RATE_BOUNDS: dict[str, tuple[Decimal, Decimal]] = {
    "USDT_USD": (Decimal("0.90"), Decimal("1.10")),
    "USDT_RUB": (Decimal("30"), Decimal("500")),
    "USDT_EUR": (Decimal("0.50"), Decimal("1.50")),
    "TON_USD": (Decimal("0.10"), Decimal("1000")),
    "TON_RUB": (Decimal("10"), Decimal("500000")),
    "TON_EUR": (Decimal("0.10"), Decimal("1000")),
}


class RateUnavailableError(RuntimeError):
    """Raised when live exchange rates cannot be fetched or fail sanity bounds."""


def _to_bounded_decimal(raw_value: Any, key: str) -> Decimal:
    if isinstance(raw_value, bool) or raw_value is None:
        raise RateUnavailableError(f"Missing exchange rate for {key}")
    try:
        dec = Decimal(str(raw_value).strip())
    except InvalidOperation as exc:
        raise RateUnavailableError(f"Invalid exchange rate for {key}") from exc
    if not dec.is_finite() or dec <= 0:
        raise RateUnavailableError(f"Non-positive exchange rate for {key}")
    low, high = _RATE_BOUNDS[key]
    if not (low <= dec <= high):
        raise RateUnavailableError(f"Exchange rate {key} out of sanity bounds")
    return dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def convert_fiat_to_micro(
    fiat_amount: Decimal,
    fiat_currency: str,
    asset: str,
    rates: dict[str, Decimal],
) -> tuple[int, str]:
    """Convert fiat amount to integer micro-units of USDT/TON using exact Decimal math.

    Returns ``(amount_micro, rate_str)`` where ``rate_str`` is fiat units per 1 asset.
    """
    cur = fiat_currency.upper()
    sym = asset.upper()
    rate_key = f"{sym}_{cur}"
    rate = rates.get(rate_key)
    if rate is None or rate <= 0:
        raise RateUnavailableError(f"Rate {rate_key} is unavailable")
    crypto_amount = fiat_amount / rate
    micro = int((crypto_amount * Decimal(MICRO_PER_USDT)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if micro <= 0:
        raise RateUnavailableError("Converted crypto amount is too small")
    rate_str = str(rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return micro, rate_str


class RateCache:
    """Thread-safe/async-friendly in-memory cache of exact Decimal exchange rates."""

    def __init__(self, ttl_seconds: int = 60) -> None:
        self.ttl_seconds = ttl_seconds
        self._rates: dict[str, Decimal] | None = None
        self._fetched_at: int = 0
        self._source: str = "uninitialized"

    def seed(self, rates: dict[str, Decimal], *, source: str = "manual", now_ts: int | None = None) -> None:
        validated: dict[str, Decimal] = {}
        for key in _RATE_BOUNDS:
            validated[key] = _to_bounded_decimal(rates[key], key)
        self._rates = validated
        self._source = source
        self._fetched_at = int(time.time()) if now_ts is None else now_ts

    def snapshot(self) -> dict[str, Any]:
        if self._rates is None:
            raise RateUnavailableError("Rates have not been loaded")
        return {
            "source": self._source,
            "fetched_at": self._fetched_at,
            "rates": {k: str(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) for k, v in self._rates.items()},
        }

    async def get_rates(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Decimal]:
        ts = int(time.time()) if now_ts is None else now_ts
        if self._rates is not None and (ts - self._fetched_at) <= self.ttl_seconds:
            return dict(self._rates)

        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=4.0, read=6.0, write=4.0, pool=4.0),
            follow_redirects=False,
        )
        try:
            try:
                fetched = await self._fetch_coingecko(http)
                source = "coingecko"
            except Exception as cg_exc:
                logger.warning("CoinGecko rate fetch failed (%s), trying Binance+CBR", type(cg_exc).__name__)
                fetched = await self._fetch_binance_cbr(http)
                source = "binance+cbr"
            self._rates = fetched
            self._source = source
            self._fetched_at = ts
            return dict(fetched)
        except Exception as exc:
            logger.warning("Exchange rate fetch failed: %s", type(exc).__name__)
            # Allow slightly stale cache up to 5x TTL before failing closed
            if self._rates is not None and (ts - self._fetched_at) <= self.ttl_seconds * 5:
                return dict(self._rates)
            raise RateUnavailableError("Live exchange rates are temporarily unavailable") from exc
        finally:
            if owns_client:
                await http.aclose()

    async def _fetch_binance_cbr(self, client: httpx.AsyncClient) -> dict[str, Decimal]:
        bresp = await client.get(BINANCE_TON_TICKER_URL, params={"symbol": "TONUSDT"})
        bresp.raise_for_status()
        ton_usd = _to_bounded_decimal(bresp.json().get("price"), "TON_USD")

        cresp = await client.get(CBR_DAILY_JSON_URL)
        cresp.raise_for_status()
        valutes = (cresp.json() or {}).get("Valute") or {}
        usd_rub_raw = (valutes.get("USD") or {}).get("Value")
        eur_rub_raw = (valutes.get("EUR") or {}).get("Value")

        usdt_usd = Decimal("1.0000")
        usdt_rub = _to_bounded_decimal(usd_rub_raw, "USDT_RUB")
        eur_rub = _to_bounded_decimal(eur_rub_raw, "USDT_RUB")
        usdt_eur = _to_bounded_decimal(usdt_rub / eur_rub, "USDT_EUR")
        ton_rub = _to_bounded_decimal(ton_usd * usdt_rub, "TON_RUB")
        ton_eur = _to_bounded_decimal(ton_usd * usdt_eur, "TON_EUR")

        return {
            "USDT_USD": usdt_usd,
            "USDT_RUB": usdt_rub,
            "USDT_EUR": usdt_eur,
            "TON_USD": ton_usd,
            "TON_RUB": ton_rub,
            "TON_EUR": ton_eur,
        }

    async def _fetch_coingecko(self, client: httpx.AsyncClient) -> dict[str, Decimal]:
        resp = await client.get(
            COINGECKO_SIMPLE_URL,
            params={"ids": "tether,the-open-network", "vs_currencies": "usd,rub,eur"},
        )
        resp.raise_for_status()
        payload = resp.json()
        usdt = payload.get("tether") or {}
        ton = payload.get("the-open-network") or {}

        usdt_usd = _to_bounded_decimal(usdt.get("usd"), "USDT_USD")
        usdt_rub = _to_bounded_decimal(usdt.get("rub"), "USDT_RUB")
        usdt_eur = _to_bounded_decimal(usdt.get("eur"), "USDT_EUR")

        ton_usd_raw = ton.get("usd")
        if ton_usd_raw is None:
            # Fallback ticker for TON/USDT only if CoinGecko omitted TON
            bresp = await client.get(BINANCE_TON_TICKER_URL, params={"symbol": "TONUSDT"})
            bresp.raise_for_status()
            ton_usd_raw = bresp.json().get("price")

        ton_usd = _to_bounded_decimal(ton_usd_raw, "TON_USD")
        ton_rub = _to_bounded_decimal(ton.get("rub") if ton.get("rub") is not None else (ton_usd * usdt_rub), "TON_RUB")
        ton_eur = _to_bounded_decimal(ton.get("eur") if ton.get("eur") is not None else (ton_usd * usdt_eur), "TON_EUR")

        return {
            "USDT_USD": usdt_usd,
            "USDT_RUB": usdt_rub,
            "USDT_EUR": usdt_eur,
            "TON_USD": ton_usd,
            "TON_RUB": ton_rub,
            "TON_EUR": ton_eur,
        }
