"""Local SVG QR generator and wallet deep-link URI builder (zero external trackers)."""

from __future__ import annotations

import io
from urllib.parse import quote

import segno

from app.config import TON_USDT_MASTER_FRIENDLY


def build_wallet_uri(
    network: str,
    wallet_address: str,
    expected_amount_micro: int,
    memo: str | None,
) -> tuple[str, str | None]:
    """Return ``(qr_payload, deep_link_url)`` for the given invoice network.

    TON and TON_NATIVE emit standard ``ton://transfer/...`` URIs plus Tonkeeper HTTPS links.
    TRC20 and BEP20 encode the raw destination address for maximum wallet compatibility.
    """
    if network == "TON":
        params = [
            f"jetton={quote(TON_USDT_MASTER_FRIENDLY, safe='')}",
            f"amount={expected_amount_micro}",
        ]
        if memo:
            params.append(f"text={quote(memo, safe='')}")
        query = "&".join(params)
        ton_uri = f"ton://transfer/{wallet_address}?{query}"
        tonkeeper_url = f"https://app.tonkeeper.com/transfer/{wallet_address}?{query}"
        return ton_uri, tonkeeper_url

    if network == "TON_NATIVE":
        nano_amount = expected_amount_micro * 1000
        params = [f"amount={nano_amount}"]
        if memo:
            params.append(f"text={quote(memo, safe='')}")
        query = "&".join(params)
        ton_uri = f"ton://transfer/{wallet_address}?{query}"
        tonkeeper_url = f"https://app.tonkeeper.com/transfer/{wallet_address}?{query}"
        return ton_uri, tonkeeper_url

    return wallet_address, None


def render_qr_svg(payload: str) -> bytes:
    """Render a crisp, minimal standalone SVG QR code locally via segno."""
    qr = segno.make(payload, error="m")
    buf = io.BytesIO()
    qr.save(
        buf,
        kind="svg",
        xmldecl=False,
        svgns=True,
        omitsize=False,
        scale=5,
        border=2,
        dark="#0b101b",
        light="#ffffff",
    )
    return buf.getvalue()
