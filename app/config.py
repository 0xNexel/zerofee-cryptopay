"""Fail-fast configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

USDT_DECIMALS = 6
MICRO_PER_USDT = 1_000_000

# Official mainnet USDT contract/master identifiers (reject any spoofed lookalike token!)
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TON_USDT_MASTER_FRIENDLY = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
TON_USDT_MASTER_RAW = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"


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
    demo_mode: bool

    def wallet_for(self, network: str) -> str:
        if network == "TON":
            return self.ton_wallet_address
        if network == "TRC20":
            return self.trc20_wallet_address
        raise ValueError(f"Unsupported network: {network}")

    def validate(self) -> None:
        if self.app_env not in {"dev", "test", "prod"}:
            raise ValueError("APP_ENV must be one of: dev, test, prod")
        if not self.api_key or len(self.api_key) < 16:
            raise ValueError("API_KEY must be set and at least 16 characters long")
        if not self.webhook_secret or len(self.webhook_secret) < 16:
            raise ValueError("WEBHOOK_SECRET must be set and at least 16 characters long")
        if self.app_env == "prod":
            if self.demo_mode:
                raise ValueError("DEMO_MODE cannot be enabled when APP_ENV=prod")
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
        toncenter_api_key=os.getenv("TONCENTER_API_KEY", "").strip(),
        tron_pro_api_key=os.getenv("TRON_PRO_API_KEY", "").strip(),
        invoice_ttl_seconds=_parse_int(os.getenv("INVOICE_TTL_SECONDS"), 1800, 60, 86400, "INVOICE_TTL_SECONDS"),
        watcher_interval_seconds=_parse_int(
            os.getenv("WATCHER_INTERVAL_SECONDS"), 12, 3, 300, "WATCHER_INTERVAL_SECONDS"
        ),
        watcher_enabled=_parse_bool(os.getenv("WATCHER_ENABLED"), default=True),
        allow_private_webhooks=_parse_bool(os.getenv("ALLOW_PRIVATE_WEBHOOKS"), default=False),
        demo_mode=_parse_bool(os.getenv("DEMO_MODE"), default=False),
    )
    settings.validate()
    return settings
