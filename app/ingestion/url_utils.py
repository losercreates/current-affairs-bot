"""URL canonicalization, SSRF validation, and safe storage slug helpers."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "_gl", "ref", "ref_src"})
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")


class UnsafeURLError(ValueError):
    """Raised when a URL fails scheme, host allow-list, or SSRF safety checks."""


def canonicalize_url(url: str, *, keep_fragment: bool = False) -> str:
    """Normalize a URL and strip tracking query parameters."""
    stripped = url.strip()
    parts = urlsplit(stripped)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        raise UnsafeURLError(f"Invalid URL without scheme or host: {url!r}")

    port = parts.port
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"

    path = re.sub(r"/{2,}", "/", parts.path) or "/"

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith(_TRACKING_PARAM_PREFIXES) and k.lower() not in _TRACKING_PARAMS
    ]
    filtered_query.sort(key=lambda item: (item[0], item[1]))
    query = urlencode(filtered_query)

    fragment = parts.fragment.strip() if keep_fragment else ""
    return urlunsplit((scheme, netloc, path, query, fragment))


def _is_disallowed_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_safe_url(
    url: str,
    *,
    allowed_hosts: set[str] | frozenset[str],
    allow_http: bool = False,
) -> str:
    """Validate that a URL is safe against SSRF and matches the host allow-list."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if scheme not in allowed_schemes:
        raise UnsafeURLError(f"Disallowed URL scheme {scheme!r} in {url!r}")

    if parts.username or parts.password:
        raise UnsafeURLError("URLs containing embedded credentials are not allowed")

    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeURLError(f"Missing hostname in URL: {url!r}")

    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        raise UnsafeURLError(f"Disallowed local/internal hostname: {host!r}")

    if _is_disallowed_ip(host):
        raise UnsafeURLError(f"Disallowed non-public IP address: {host!r}")

    normalized_allowlist = {h.lower().strip() for h in allowed_hosts if h.strip()}
    if host not in normalized_allowlist:
        raise UnsafeURLError(f"Host {host!r} is not in allowed_hosts")

    return url.strip()


def is_safe_http_hyperlink(url: str) -> bool:
    """Return True if a link extracted from article content is an http(s) URL."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def safe_storage_slug(value: str, *, max_len: int = 80) -> str:
    """Convert an arbitrary string into a safe filename slug without path traversal."""
    cleaned = _SAFE_SLUG_RE.sub("-", value.lower().strip())
    cleaned = _MULTI_DASH_RE.sub("-", cleaned).strip("-_")
    if max_len > 0:
        cleaned = cleaned[:max_len].strip("-_")
    if not cleaned:
        raise ValueError(f"Cannot derive safe storage slug from {value!r}")
    return cleaned
