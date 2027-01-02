# ZeroFee CryptoPay v3.0

Self-hosted, **0% fee, no-KYC** non-custodial alternative to `@CryptoBot` for **TON (USDT Jetton)**, **TON Native**, **TRON (TRC20 USDT)**, and **BSC (BEP20 USDT)** — built with **FastAPI**, **atomic SQLite WAL ledger**, **local SVG QR codes**, **SSE live Checkout**, **partial payments**, **Crypto Checks with PINs**, **Promo Codes**, **reusable Payment Links**, **drop-in Crypto Pay API compatibility**, and a **Swiss Clearing Ledger UI** (Public Sans, dark/light themes, native `<dialog>` inspector, responsive container-query tables).

## Key Features in v3.0

- **4 Non-Custodial Networks:** `TON` (USDT Jetton + Memo), `TON_NATIVE` (nanoTON + Memo + Tonkeeper URI), `TRC20` (exact micro-USDT suffix), and `BEP20` (BSC `eth_getLogs` strictly checking official USDT contract `0x55d398326f99059fF775485246999027B3197955`).
- **Partial Payments (`partially_paid`):** Multi-leg `invoice_payments` ledger (`UNIQUE(network, tx_hash)`), live remaining-balance progress strip, and auto-updated QR code encoding the remaining balance (`ALLOW_PARTIAL_PAYMENTS=true`).
- **Crypto Checks / Vouchers (`/c/{code}`):** Single or multi-activation checks with optional salted SHA-256 PIN codes, atomic `claim_check_atomic` race protection, payout queue with TX hash tracking, and `check.claimed` webhooks.
- **Promo Codes:** Percent (`1–95%`) or fixed USDT discounts with atomic `max_uses` limits, live preview endpoint, and checkout integration on both API and `/l/{slug}` Payment Links.
- **Full `@CryptoBot` Compatibility (`/cryptobot/api`):** `getMe`, `getBalance`, `getCurrencies`, `getStats`, `createInvoice`, `getInvoices`, `deleteInvoice`, `createCheck`, `getChecks`, `deleteCheck`, `getExchangeRates`, plus dual `X-ZeroFee-Signature` + `Crypto-Pay-API-Signature` webhook headers.
- **Real-Time SSE Checkout (`/pay/{id}`):** Server-Sent Events (`/events`) with graceful polling fallback, local `segno` SVG QR, Tonkeeper deep link, RU/EN switch, and dark/light theme support.
- **Admin Dashboard (Swiss Clearing Ledger):** Left navigation rail, self-hosted Public Sans typography, 7-day UTC settlement SVG bar chart (USDT and TON kept strictly separate), native `<dialog closedby="any">` Invoice Inspector, Telegram admin alerts, and formula-injection-safe CSV export.
- **Hardened Security:** Zero `float()` money math, `BEGIN IMMEDIATE` atomic state transitions, anti-spoof contract allowlists, SSRF-safe webhooks (`follow_redirects=False`), strict CSP (`script-src 'self'; style-src 'self'; font-src 'self' data:;`), zero `innerHTML`, zero inline styles, zero emojis.

## Quickstart

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose up -d --build
# or locally:
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

## Running Tests

```bash
python -m pytest -v
```

## License

MIT — built by [0xNexel](https://github.com/0xNexel).
