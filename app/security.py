"""Cryptographic helpers, constant-time auth, HMAC webhook signing, and SSRF defense."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
import time
from urllib.parse import urlparse

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_METADATA_HOSTS = frozenset({
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
})


def constant_time_equals(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def sign_webhook_payload(raw_body: bytes, timestamp: int, secret: str) -> str:
    """Compute HMAC-SHA256 hex digest over ``{timestamp}.{raw_body}``."""
    if not secret:
        raise ValueError("Webhook secret must not be empty")
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(f"{timestamp}.".encode("utf-8"))
    mac.update(raw_body)
    return mac.hexdigest()


def verify_webhook_signature(
    raw_body: bytes,
    signature: str | None,
    timestamp_header: str | None,
    secret: str,
    max_age_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify HMAC signature and replay timestamp window in constant time."""
    if not signature or not timestamp_header or not secret:
        return False
    try:
        ts = int(timestamp_header.strip())
    except ValueError:
        return False
    current = int(time.time()) if now_ts is None else now_ts
    if abs(current - ts) > max_age_seconds:
        return False
    expected = sign_webhook_payload(raw_body, ts, secret)
    return hmac.compare_digest(expected, signature.strip().lower())


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def validate_safe_http_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an external HTTP/HTTPS URL against SSRF vectors."""
    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise ValueError("URL contains invalid control characters")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")

    host = parsed.hostname.lower().rstrip(".")
    if not allow_private:
        if host in _METADATA_HOSTS or host == "localhost" or host.endswith(".localhost"):
            raise ValueError("Webhook target host is forbidden")

        # Handle direct numeric/hex IP literals and DNS resolution
        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None

        if literal_ip is not None:
            if _is_forbidden_ip(literal_ip):
                raise ValueError("Webhook target IP is forbidden")
        else:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            try:
                infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
            except socket.gaierror as exc:
                raise ValueError(f"Webhook hostname could not be resolved: {host}") from exc
            if not infos:
                raise ValueError(f"Webhook hostname resolved to no addresses: {host}")
            for info in infos:
                addr_str = info[4][0].split("%", 1)[0]
                resolved_ip = ipaddress.ip_address(addr_str)
                if _is_forbidden_ip(resolved_ip):
                    raise ValueError("Webhook target resolves to a forbidden IP address")

    return cleaned


def validate_return_url(url: str | None) -> str | None:
    """Allow only clean http/https URLs or single-slash relative paths."""
    if url is None or url.strip() == "":
        return None
    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", "\\")):
        raise ValueError("Invalid return_url")
    if cleaned.startswith("/"):
        if cleaned.startswith("//"):
            raise ValueError("Protocol-relative return_url is not allowed")
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("return_url must be http(s) or a relative path")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("return_url must not contain credentials")
    return cleaned
