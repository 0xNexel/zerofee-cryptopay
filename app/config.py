"""Fail-fast configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

USDT_DECIMALS = 6
MICRO_PER_USDT = 1_000_000

# Official mainnet contract/master identifiers (reject any spoofed lookalike token!)
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TON_USDT_MASTER_FRIENDLY = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
TON_USDT_MASTER_RAW = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"
BSC_USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

ALL_NETWORKS = ("TON", "TON_NATIVE", "TRC20", "BEP20")
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, minimum: int, maximum: int, name: str) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not (minimum <= parsed <= maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _validate_http_origin(value: str, name: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{name} must be a valid http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not contain credentials")


@dataclass(frozen=True)
class Settings:
    app_env: str
    database_path: str
    api_key: str
    webhook_secret: str
    ton_wallet_address: str
    trc20_wallet_address: str
    toncenter_api_key: str
    tron_pro_api_key: str
    invoice_ttl_seconds: int
    watcher_interval_seconds: int
    watcher_enabled: bool
    allow_private_webhooks: bool
    bep20_wallet_address: str = ""
    bsc_rpc_url: str = "https://bsc-dataseed.binance.org"
    bscscan_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_admin_chat_id: str = ""
    public_base_url: str = ""
    rate_cache_ttl_seconds: int = 60
    allow_partial_payments: bool = False

    def wallet_for(self, network: str) -> str:
        if network in {"TON", "TON_NATIVE"}:
            return self.ton_wallet_address
        if network == "TRC20":
            return self.trc20_wallet_address
        if network == "BEP20":
            return self.bep20_wallet_address
        raise ValueError(f"Unsupported network: {network}")

    def active_networks(self) -> list[str]:
        return [net for net in ALL_NETWORKS if self.wallet_for(net)]

    def validate(self) -> None:
        if self.app_env not in {"dev", "test", "prod"}:
            raise ValueError("APP_ENV must be one of: dev, test, prod")
        if not self.api_key or len(self.api_key) < 16:
            raise ValueError("API_KEY must be set and at least 16 characters long")
        if not self.webhook_secret or len(self.webhook_secret) < 16:
            raise ValueError("WEBHOOK_SECRET must be set and at least 16 characters long")
        if self.bep20_wallet_address and not _EVM_ADDRESS_RE.match(self.bep20_wallet_address):
            raise ValueError("BEP20_WALLET_ADDRESS must be a valid 0x-prefixed 40-hex EVM address")
        if self.bsc_rpc_url:
            _validate_http_origin(self.bsc_rpc_url, "BSC_RPC_URL")
        if self.public_base_url:
            _validate_http_origin(self.public_base_url, "PUBLIC_BASE_URL")
        if not (10 <= self.rate_cache_ttl_seconds <= 3600):
            raise ValueError("RATE_CACHE_TTL_SECONDS must be between 10 and 3600")
        if self.app_env == "prod":
            if self.allow_private_webhooks:
                raise ValueError("ALLOW_PRIVATE_WEBHOOKS cannot be enabled when APP_ENV=prod")
            weak_markers = ("change-me", "example", "secret", "default")
            if any(m in self.api_key.lower() for m in weak_markers) and len(self.api_key) < 32:
                raise ValueError("API_KEY looks like a placeholder; generate a random secret")
            if any(m in self.webhook_secret.lower() for m in weak_markers) and len(self.webhook_secret) < 32:
                raise ValueError("WEBHOOK_SECRET looks like a placeholder; generate a random secret")
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)


def load_settings_from_env() -> Settings:
    settings = Settings(
        app_env=os.getenv("APP_ENV", "prod").strip().lower(),
        database_path=os.getenv("DATABASE_PATH", "./data/zerofee.db").strip(),
        api_key=os.getenv("API_KEY", "").strip(),
        webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
        ton_wallet_address=os.getenv("TON_WALLET_ADDRESS", "").strip(),
        trc20_wallet_address=os.getenv("TRC20_WALLET_ADDRESS", "").strip(),
        bep20_wallet_address=os.getenv("BEP20_WALLET_ADDRESS", "").strip(),
        bsc_rpc_url=os.getenv("BSC_RPC_URL", "https://bsc-dataseed.binance.org").strip(),
        bscscan_api_key=os.getenv("BSCSCAN_API_KEY", "").strip(),
        toncenter_api_key=os.getenv("TONCENTER_API_KEY", "").strip(),
        tron_pro_api_key=os.getenv("TRON_PRO_API_KEY", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_admin_chat_id=os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip(),
        public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        rate_cache_ttl_seconds=_parse_int(
            os.getenv("RATE_CACHE_TTL_SECONDS"), 60, 10, 3600, "RATE_CACHE_TTL_SECONDS"
        ),
        allow_partial_payments=_parse_bool(os.getenv("ALLOW_PARTIAL_PAYMENTS"), default=False),
        invoice_ttl_seconds=_parse_int(os.getenv("INVOICE_TTL_SECONDS"), 1800, 60, 86400, "INVOICE_TTL_SECONDS"),
        watcher_interval_seconds=_parse_int(
            os.getenv("WATCHER_INTERVAL_SECONDS"), 12, 3, 300, "WATCHER_INTERVAL_SECONDS"
        ),
        watcher_enabled=_parse_bool(os.getenv("WATCHER_ENABLED"), default=True),
        allow_private_webhooks=_parse_bool(os.getenv("ALLOW_PRIVATE_WEBHOOKS"), default=False),
    )
    settings.validate()
    return settings
