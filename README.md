# ZeroFee CryptoPay

Self-hosted, **0% fee, no-KYC** USDT payment gateway for **TON (Jetton)** and **TRON (TRC20)** — built with **FastAPI**, an **atomic SQLite WAL ledger**, **HMAC-SHA256 webhooks with SSRF protection**, a **dark-mode Web UI & hosted Checkout page**, and a drop-in **`aiogram 3` SDK**.

> Funds go straight to your own non-custodial wallets. No intermediaries, no API percentage fees, no frozen merchant balances.

## Key Features

- **TON USDT (Jetton) + TRON TRC20:**
  - On **TON**, each invoice gets a unique cryptographic memo (`ZF-XXXXXXXXXX`).
  - On **TRC20**, each pending invoice gets a unique micro-USDT suffix (`+0.000001..0.000999 USDT`) — no memo required.
- **Anti-Spoof Token Verification:** Strictly checks official mainnet USDT contracts only (`TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t` on TRON and `EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs` on TON). Fake tokens with ticker `USDT` are rejected.
- **Zero `float` Money Math:** All amounts are parsed via `Decimal` (`ROUND_HALF_UP`) and stored as integer **micro-USDT** (`1 USDT = 1_000_000`).
- **Atomic Double-Credit & Race Protection:** Explicit `BEGIN IMMEDIATE` transactions with `UNIQUE(network, tx_hash)` and conditional `UPDATE ... WHERE status = 'pending'` + `rowcount == 1`.
- **HMAC-SHA256 Signed Webhooks + SSRF Defense:** Signs `{timestamp}.{raw_body}`, protects against replay (`X-ZeroFee-Timestamp`), retries with exponential backoff, and blocks private/loopback/metadata/redirect SSRF targets.
- **Hardened Web UI & Hosted Checkout:** Zero `innerHTML`, zero inline JS/CSS, strict CSP, `nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store` on `/api/*`.
- **Production Container:** Multi-stage non-root Dockerfile with `read_only: true`, bound strictly to `127.0.0.1:8080` so Docker never bypasses `ufw`.

## Quickstart (3 Steps)

1. Copy `.env.example` to `.env` and set random secrets + your wallet addresses:
   ```bash
   cp .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
2. Run via Docker Compose (recommended, behind Nginx/Caddy HTTPS) or directly:
   ```bash
   docker compose up -d --build
   # or locally:
   pip install -r requirements.txt
   uvicorn app.main:app --host 127.0.0.1 --port 8080
   ```
3. Open `http://127.0.0.1:8080`, enter your `API_KEY`, and connect your bot using `sdk/zerofee_client.py` (see `examples/aiogram_shop_bot.py`).

## Running Tests

```bash
pytest -v
```

Covers integer micro-USDT math, TRC20 unique suffix allocation, 10x concurrent settlement race tests, replay tx-hash blocking, spoofed fake-USDT contract rejection, TON memo matching, HMAC + timestamp replay verification, SSRF blocking, auth `401`/`404`, strict security headers, and static zero-`innerHTML` / zero-`float` checks.

## License

MIT — built by [0xNexel](https://github.com/0xNexel).
