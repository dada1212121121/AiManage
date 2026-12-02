"""HTTP Response Pipeline & Middleware Handlers.

Handles Gzip compression, ETag calculation & 304 Not Modified cache headers,
CORS negotiation, and safe serialization.
"""
from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import mimetypes
import os
import threading
import urllib.parse
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .router import Response

_COMPRESSIBLE_STATIC_EXTS = frozenset((".js", ".css", ".svg", ".html", ".json"))
_CACHEABLE_STATIC_EXTS = frozenset((".js", ".css", ".png", ".svg", ".ico", ".woff", ".woff2"))
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE: "OrderedDict[Tuple[str, int, int], Dict[str, Any]]" = OrderedDict()
_STATIC_CACHE_MAX = 128


def _configured_allowed_origins() -> set[str]:
    raw = os.environ.get("AGY_ALLOWED_ORIGINS", "")
    if not raw.strip():
        return set()
    return {item.strip().rstrip("/").lower() for item in raw.split(",") if item.strip()}


def _is_local_or_private_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
            return True
    except ValueError:
        pass
    return False


def _extract_host_only(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end > 0 else h
    return h.split(":", 1)[0]


def is_allowed_origin(origin: str, host_header: str = "") -> bool:
    """Return True if Origin is allowed (same host, localhost/LAN/private IP, or configured)."""
    origin_clean = (origin or "").strip().rstrip("/")
    if not origin_clean:
        return False
    configured = _configured_allowed_origins()
    if "*" in configured or origin_clean.lower() in configured:
        return True
    try:
        parsed = urllib.parse.urlparse(origin_clean)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    req_host = (host_header or "").strip().lower()
    if req_host:
        if (parsed.netloc or "").lower() == req_host:
            return True
        if parsed.hostname.lower() == _extract_host_only(req_host):
            return True
    return _is_local_or_private_host(parsed.hostname)


def is_cross_site_blocked(headers: Dict[str, str], host_header: str = "") -> bool:
    """Reject cross-site browser requests on state-changing or sensitive routes.

    Same-origin browser requests (including behind Host-rewriting reverse
    proxies) and local CLI/curl calls (without Origin or Sec-Fetch-Site
    headers) pass seamlessly.
    """
    lower = {k.lower(): v for k, v in (headers or {}).items()}
    origin = (lower.get("origin") or "").strip()
    sec_fetch_site = (lower.get("sec-fetch-site") or "").strip().lower()
    host = host_header or lower.get("host") or ""
    forwarded_host = (lower.get("x-forwarded-host") or "").split(",", 1)[0].strip()

    if sec_fetch_site == "same-origin":
        return False

    if origin and not (
        is_allowed_origin(origin, host)
        or (forwarded_host and is_allowed_origin(origin, forwarded_host))
    ):
        return True

    if sec_fetch_site == "cross-site":
        configured = _configured_allowed_origins()
        origin_norm = origin.rstrip("/").lower()
        if not (origin_norm and (origin_norm in configured or "*" in configured)):
            return True

    return False


def _merge_vary(headers: Dict[str, str], token: str) -> None:
    existing = headers.get("Vary", "")
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    lower_parts = {p.lower() for p in parts}
    if token.lower() not in lower_parts:
        parts.append(token)
    headers["Vary"] = ", ".join(parts)


def cors_headers(origin: str = "", host_header: str = "") -> Dict[str, str]:
    """Build restricted CORS headers reflecting only allowed origins."""
    headers: Dict[str, str] = {}
    origin_clean = (origin or "").strip()
    if origin_clean and is_allowed_origin(origin_clean, host_header):
        headers["Access-Control-Allow-Origin"] = origin_clean
        headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, HEAD, OPTIONS"
        headers["Access-Control-Allow-Headers"] = "Content-Type, If-None-Match"
        headers["Vary"] = "Origin"
    return headers


def _etag_matches(client_etag: str, server_etag: str) -> bool:
    if not client_etag or not server_etag:
        return False
    target = server_etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    target = target.strip('"')
    for candidate in client_etag.split(","):
        c = candidate.strip()
        if c == "*":
            return True
        if c.startswith("W/"):
            c = c[2:].strip()
        if c.strip('"') == target:
            return True
    return False


def format_json_body(data: Any) -> bytes:
    """Format data as ultra-compact JSON bytes."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def process_response(
    res: Response,
    client_etag: str = "",
    client_accept_encoding: str = "",
    method: str = "GET",
    origin: str = "",
    host: str = "",
) -> Tuple[int, bytes, dict]:
    """Execute response pipeline and return (status_code, body_bytes, headers_dict)."""
    headers = dict(res.headers)
    for k, v in cors_headers(origin, host).items():
        if k == "Vary":
            _merge_vary(headers, v)
        else:
            headers[k] = v
    _merge_vary(headers, "Accept-Encoding")

    # Encode payload
    if isinstance(res.data, (bytes, bytearray)):
        raw_body = bytes(res.data)
    elif isinstance(res.data, str):
        raw_body = res.data.encode("utf-8")
    else:
        raw_body = format_json_body(res.data)

    accepts_gzip = "gzip" in (client_accept_encoding or "").lower()
    use_gzip = accepts_gzip and len(raw_body) > 512

    # Content Type & Cache Control
    if "Content-Type" not in headers:
        headers["Content-Type"] = res.content_type
    if "Cache-Control" not in headers:
        headers["Cache-Control"] = "no-cache"

    # Only compute/validate ETag and 304 on GET/HEAD with 200 status
    method_upper = (method or "GET").upper()
    if method_upper in ("GET", "HEAD") and res.status == 200:
        base_etag = hashlib.md5(raw_body).hexdigest()
        etag = f'"{base_etag}-gz"' if use_gzip else f'"{base_etag}"'
        headers["ETag"] = etag
        if client_etag and _etag_matches(client_etag, etag):
            headers["Content-Length"] = "0"
            return 304, b"", headers

    body = raw_body
    if use_gzip:
        body = gzip.compress(raw_body, compresslevel=6)
        headers["Content-Encoding"] = "gzip"

    headers["Content-Length"] = str(len(body))
    if method_upper == "HEAD":
        return res.status, b"", headers
    return res.status, body, headers


def _guess_static_mime(filepath: Path) -> str:
    suffix = filepath.suffix.lower()
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".ico":
        return "image/x-icon"
    if suffix == ".css":
        return "text/css; charset=utf-8"
    if suffix == ".js":
        return "text/javascript; charset=utf-8"
    if suffix == ".html":
        return "text/html; charset=utf-8"
    if suffix == ".json":
        return "application/json; charset=utf-8"
    mime, _ = mimetypes.guess_type(str(filepath))
    return mime or "application/octet-stream"


def _load_static_cached(target: Path) -> Optional[Dict[str, Any]]:
    try:
        st = target.stat()
    except OSError:
        return None
    cache_key = (str(target), st.st_mtime_ns, st.st_size)
    with _STATIC_CACHE_LOCK:
        hit = _STATIC_CACHE.get(cache_key)
        if hit is not None:
            _STATIC_CACHE.move_to_end(cache_key)
            return hit

    try:
        raw = target.read_bytes()
    except OSError:
        return None

    base_etag = hashlib.md5(raw).hexdigest()
    gz_bytes: Optional[bytes] = None
    if len(raw) > 512 and target.suffix.lower() in _COMPRESSIBLE_STATIC_EXTS:
        gz_bytes = gzip.compress(raw, compresslevel=6)

    entry = {
        "raw": raw,
        "gz": gz_bytes,
        "base_etag": base_etag,
        "mime": _guess_static_mime(target),
    }
    with _STATIC_CACHE_LOCK:
        _STATIC_CACHE[cache_key] = entry
        _STATIC_CACHE.move_to_end(cache_key)
        while len(_STATIC_CACHE) > _STATIC_CACHE_MAX:
            _STATIC_CACHE.popitem(last=False)
    return entry


def serve_static_file(
    filepath: Path,
    client_etag: str = "",
    client_accept_encoding: str = "",
    send_body: bool = True,
    root_dir: Optional[Path] = None,
    has_version_query: bool = False,
    origin: str = "",
    host: str = "",
) -> Tuple[int, bytes, dict]:
    """High-performance static file delivery with traversal protection, memory cache, and compression."""
    try:
        target = Path(filepath).resolve()
    except OSError:
        err_res = Response.error("Invalid file path", status=400)
        return process_response(err_res, method="GET" if send_body else "HEAD", origin=origin, host=host)

    if root_dir is not None:
        try:
            root = Path(root_dir).resolve()
            if not target.is_relative_to(root):
                err_res = Response.error("Forbidden", status=403)
                return process_response(err_res, method="GET" if send_body else "HEAD", origin=origin, host=host)
        except OSError:
            err_res = Response.error("Forbidden", status=403)
            return process_response(err_res, method="GET" if send_body else "HEAD", origin=origin, host=host)

    if not target.is_file():
        err_res = Response.error(f"File not found: {target.name}", status=404)
        return process_response(err_res, method="GET" if send_body else "HEAD", origin=origin, host=host)

    entry = _load_static_cached(target)
    if entry is None:
        err_res = Response.error(f"File not found: {target.name}", status=404)
        return process_response(err_res, method="GET" if send_body else "HEAD", origin=origin, host=host)

    accepts_gzip = "gzip" in (client_accept_encoding or "").lower()
    use_gzip = accepts_gzip and entry["gz"] is not None
    base_etag = entry["base_etag"]
    etag = f'"{base_etag}-gz"' if use_gzip else f'"{base_etag}"'

    headers: Dict[str, str] = {
        "Content-Type": entry["mime"],
        "ETag": etag,
    }
    for k, v in cors_headers(origin, host).items():
        if k == "Vary":
            _merge_vary(headers, v)
        else:
            headers[k] = v
    _merge_vary(headers, "Accept-Encoding")

    if has_version_query and target.suffix.lower() in _CACHEABLE_STATIC_EXTS:
        headers["Cache-Control"] = "public, max-age=604800, stale-while-revalidate=86400"
    else:
        headers["Cache-Control"] = "no-cache"

    if client_etag and _etag_matches(client_etag, etag):
        headers["Content-Length"] = "0"
        return 304, b"", headers

    payload = entry["gz"] if use_gzip else entry["raw"]
    if use_gzip:
        headers["Content-Encoding"] = "gzip"

    headers["Content-Length"] = str(len(payload))
    return 200, (payload if send_body else b""), headers
