"""Cockpit-Style High Performance REST API & HTTP Server for Multi-Agent Suite."""
from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import (
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_PORT,
    ACTIVE_TOKEN_PATH,
    ACP_DIR,
    ACCOUNTS_DIR,
    BACKUPS_DIR,
    ensure_env,
)
from .core.events import (
    get_cached,
    invalidate_cache,
    refresh_all_projections,
    subscribe_sse,
    unsubscribe_sse,
)
from .core.pipeline import (
    cors_headers,
    is_allowed_origin,
    is_cross_site_blocked,
    process_response,
    serve_static_file,
)
from .core.router import Request, Response
from .db import init_db, db_save_platform_payload, db_get_platform_payload, db_get_all_overview
from .drivers import DriverRegistry
from .keepalive import start_keepalive
from .kiro import init_kiro_store, restore_active_kiro_token, start_kiro_token_guard
from .routes import router
from .store import (
    auto_import_existing,
    save_account_to_pool,
    append_history,
)

logger = logging.getLogger("agy.api")
WEB_DIR = Path(__file__).parent / "web"

OFFICIAL_CLIENT_ID = DEFAULT_CLIENT_ID
OFFICIAL_CLIENT_SECRET = DEFAULT_CLIENT_SECRET

_MAX_BODY_BYTES = 10 * 1024 * 1024  # 10 MB
_STATIC_PREFIXES = ("/css/", "/js/", "/favicon", "/apple-touch-icon", "/img_", "/icon_", "/official_")
_SSE_HEARTBEAT_SEC = 25.0


# Compatibility hooks for legacy imports
def get_cached_response(key, generator_fn):
    return get_cached(key, generator_fn)


def invalidate_api_cache(key=None):
    invalidate_cache(key)


def get_antigravity_status_fresh():
    drv = DriverRegistry.get("antigravity")
    return drv.get_status() if drv else {}


def get_kiro_status_fresh():
    drv = DriverRegistry.get("kiro")
    return drv.get_status() if drv else {}


def parse_token_items(content: str) -> List[Dict[str, Any]]:
    """Parse string, JSON, JSON arrays, single/double quotes, or lines into token items."""
    content = (content or "").strip()
    if not content:
        return []

    items: List[Dict[str, Any]] = []

    # 1. Try standard JSON
    parsed = None
    try:
        parsed = json.loads(content)
    except Exception:
        try:
            parsed = json.loads(content.replace("'", '"'))
        except Exception:
            parsed = None

    if isinstance(parsed, list):
        for el in parsed:
            if isinstance(el, dict):
                items.append(el)
            elif isinstance(el, str) and el.strip():
                items.append({"refresh_token": el.strip()})
    elif isinstance(parsed, dict):
        items.append(parsed)
    elif isinstance(parsed, str) and parsed.strip():
        items.append({"refresh_token": parsed.strip()})

    if not items:
        # 2. Line-by-line fallback — accepts refresh_token formats
        for line in content.splitlines():
            line = line.strip().strip(",").strip('"').strip("'")
            if not line or line.startswith("//") or line.startswith("#"):
                continue
            if line.startswith("{") and line.endswith("}"):
                try:
                    d = json.loads(line)
                    if isinstance(d, dict):
                        items.append(d)
                        continue
                except Exception:
                    pass
            lower = line.lower()
            for prefix in ("refresh_token=", "refresh_token:", "rt=", "token="):
                if lower.startswith(prefix):
                    line = line[len(prefix):].strip().strip('"').strip("'")
                    break
            if line.startswith("1//") or len(line) > 15:
                items.append({"refresh_token": line})

    if not items and len(content) > 15:
        items.append({"refresh_token": content})

    return items


def _import_single_token_item(item: Dict[str, Any]) -> Optional[Tuple[bool, Dict[str, Any], Optional[str]]]:
    rt = (
        item.get("refresh_token")
        or item.get("refreshToken")
        or item.get("token")
        or item.get("refresh")
    )
    if not rt and isinstance(item, str):
        rt = item

    if not rt or not isinstance(rt, str) or len(rt.strip()) < 10:
        return None

    rt = rt.strip()
    client_id = item.get("client_id") or item.get("clientId") or OFFICIAL_CLIENT_ID
    client_secret = item.get("client_secret") or item.get("clientSecret") or OFFICIAL_CLIENT_SECRET
    token_uri = item.get("token_uri") or item.get("tokenUri") or "https://oauth2.googleapis.com/token"
    email_hint = item.get("email") or item.get("user") or item.get("account")
    alias = item.get("alias") or item.get("name")

    token_data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": rt,
        "token_uri": token_uri,
        "email": email_hint,
        "alias": alias,
    }

    valid, email, info = save_account_to_pool(
        token_data, alias=alias, email=email_hint
    )

    status_text = info.get("status_text") or ("有效" if valid else "无效")
    err_detail = info.get("error")
    entry = {
        "email": email,
        "valid": valid,
        "status": info.get("status"),
        "status_text": status_text,
        "tier": info.get("tier"),
        "error": err_detail,
    }
    err_msg = None if valid else f"{email}: {status_text} ({err_detail or ''})"
    return valid, entry, err_msg


def import_tokens_payload(payload_str: str) -> Dict[str, Any]:
    """Parse raw string or JSON into accounts, verify with Google concurrently, and save to pool."""
    items_to_import = parse_token_items(payload_str)
    if not items_to_import:
        return {"ok": False, "error": "未能解析出有效的 refresh_token 或 JSON 数据"}

    results: List[Dict[str, Any]] = []
    success_count = 0
    errors: List[str] = []

    if len(items_to_import) <= 1:
        outcomes = [_import_single_token_item(item) for item in items_to_import]
    else:
        max_workers = min(6, len(items_to_import))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            outcomes = list(pool.map(_import_single_token_item, items_to_import))

    for outcome in outcomes:
        if outcome is None:
            continue
        valid, entry, err_msg = outcome
        results.append(entry)
        if valid:
            success_count += 1
        elif err_msg:
            errors.append(err_msg)

    if success_count > 0:
        append_history(
            "import_batch",
            None,
            "success",
            f"success={success_count} total={len(items_to_import)}",
        )
        return {
            "ok": True,
            "total": len(items_to_import),
            "success_count": success_count,
            "results": results,
            "message": f"成功导入 {success_count} 个账号凭证并已录入号池！",
        }
    else:
        err_msg = "; ".join(errors) if errors else "Token 校验未通过，请检查 refresh_token 是否过期或已被注销。"
        return {
            "ok": False,
            "total": len(items_to_import),
            "success_count": 0,
            "results": results,
            "error": f"导入失败（{err_msg}）",
            "message": f"导入失败：{err_msg}",
        }


def _is_sensitive_get_path(path: str) -> bool:
    if path in ("/api/export", "/api/kiro/export"):
        return True
    if path.startswith("/api/platform/") and path.endswith("/export"):
        return True
    return False


class CockpitHTTPServer(ThreadingHTTPServer):
    """Hardened threaded HTTP server with daemon worker threads and larger backlog."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class CockpitHandler(BaseHTTPRequestHandler):
    """Declarative High-Performance HTTP Request Handler."""

    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt, *args):
        print(f"[cockpit-oauth] {fmt % args}", flush=True)

    def _safe_write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return False

    def _safe_flush(self) -> bool:
        try:
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return False

    def _write_pipeline_output(self, code: int, body: bytes, headers: dict):
        try:
            self.send_response(code)
            has_len = False
            for k, v in headers.items():
                if k.lower() == "content-length":
                    has_len = True
                self.send_header(k, v)
            if not has_len:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _resolve_static_path(self, raw_path: str) -> Optional[Path]:
        decoded = urllib.parse.unquote(raw_path or "")
        if decoded in ("/", "/index.html", ""):
            return WEB_DIR / "index.html"
        if decoded.startswith(_STATIC_PREFIXES):
            name = "favicon.ico" if decoded == "/favicon.ico" else decoded.lstrip("/")
            return WEB_DIR / name
        return None

    def _handle_sse_events(self, origin: str, host: str, headers_dict: Dict[str, str]) -> None:
        if is_cross_site_blocked(headers_dict, host):
            res = Response.error("Forbidden cross-site request", status=403)
            code, body, hdrs = process_response(res, method="GET", origin=origin, host=host)
            self._write_pipeline_output(code, body, hdrs)
            return

        self.close_connection = True
        q = subscribe_sse()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            for k, v in cors_headers(origin, host).items():
                self.send_header(k, v)
            self.end_headers()

            if not (self._safe_write(b": connected\n\n") and self._safe_flush()):
                return

            while True:
                try:
                    evt = q.get(timeout=_SSE_HEARTBEAT_SEC)
                    payload = json.dumps(evt, ensure_ascii=False, separators=(",", ":"))
                    frame = f"event: change\ndata: {payload}\n\n".encode("utf-8")
                except queue.Empty:
                    frame = b": keepalive\n\n"
                if not (self._safe_write(frame) and self._safe_flush()):
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            unsubscribe_sse(q)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and not is_allowed_origin(origin, host):
            self._write_pipeline_output(403, b"", {"Content-Length": "0"})
            return
        hdrs = cors_headers(origin, host)
        hdrs["Content-Length"] = "0"
        self._write_pipeline_output(200, b"", hdrs)

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(u.query))
        etag = self.headers.get("If-None-Match", "")
        accept_enc = self.headers.get("Accept-Encoding", "")
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")

        static_path = self._resolve_static_path(u.path)
        if static_path is not None:
            code, body, headers = serve_static_file(
                static_path,
                client_etag=etag,
                client_accept_encoding=accept_enc,
                send_body=False,
                root_dir=WEB_DIR,
                has_version_query=("v" in query),
                origin=origin,
                host=host,
            )
            return self._write_pipeline_output(code, body, headers)

        if u.path.startswith("/api/"):
            headers_dict = {k: v for k, v in self.headers.items()}
            if _is_sensitive_get_path(u.path) and is_cross_site_blocked(headers_dict, host):
                res = Response.error("Forbidden cross-site request", status=403)
            else:
                req = Request(method="GET", path=u.path, query=query, body={}, headers=headers_dict)
                res = router.dispatch(req)
            code, body, headers = process_response(
                res,
                client_etag=etag,
                client_accept_encoding=accept_enc,
                method="HEAD",
                origin=origin,
                host=host,
            )
            return self._write_pipeline_output(code, body, headers)

        res = Response.error("Not Found", status=404)
        code, body, headers = process_response(res, method="HEAD", origin=origin, host=host)
        self._write_pipeline_output(code, body, headers)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(u.query))
        etag = self.headers.get("If-None-Match", "")
        accept_enc = self.headers.get("Accept-Encoding", "")
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        headers_dict = {k: v for k, v in self.headers.items()}

        # 1. SSE Event Stream
        if u.path == "/api/events":
            return self._handle_sse_events(origin, host, headers_dict)

        # 2. Static Web Assets
        static_path = self._resolve_static_path(u.path)
        if static_path is not None:
            code, body, headers = serve_static_file(
                static_path,
                client_etag=etag,
                client_accept_encoding=accept_enc,
                root_dir=WEB_DIR,
                has_version_query=("v" in query),
                origin=origin,
                host=host,
            )
            return self._write_pipeline_output(code, body, headers)

        # 3. Sensitive GET cross-site check
        if _is_sensitive_get_path(u.path) and is_cross_site_blocked(headers_dict, host):
            res = Response.error("Forbidden cross-site request", status=403)
            code, body, headers = process_response(res, method="GET", origin=origin, host=host)
            return self._write_pipeline_output(code, body, headers)

        # 4. REST API Dispatch via Micro-Router
        req = Request(method="GET", path=u.path, query=query, body={}, headers=headers_dict)
        res = router.dispatch(req)
        code, body, headers = process_response(
            res,
            client_etag=etag,
            client_accept_encoding=accept_enc,
            method="GET",
            origin=origin,
            host=host,
        )
        self._write_pipeline_output(code, body, headers)

    def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[Response], bool]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            return {}, None, False
        try:
            content_len = int(raw_len.strip())
        except ValueError:
            return None, Response.error("Invalid Content-Length", status=400), True
        if content_len < 0:
            return None, Response.error("Invalid Content-Length", status=400), True
        if content_len > _MAX_BODY_BYTES:
            return None, Response.error("Request body too large", status=413), True
        if content_len == 0:
            return {}, None, False

        raw_body = self.rfile.read(content_len)
        if not raw_body or not raw_body.strip():
            return {}, None, False
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, Response.error("Invalid JSON body", status=400), False
        if not isinstance(parsed, dict):
            return None, Response.error("JSON body must be an object", status=400), False
        return parsed, None, False

    def _handle_mutation(self, method: str) -> None:
        u = urllib.parse.urlparse(self.path)
        accept_enc = self.headers.get("Accept-Encoding", "")
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        headers_dict = {k: v for k, v in self.headers.items()}

        if is_cross_site_blocked(headers_dict, host):
            self.close_connection = True
            res = Response.error("Forbidden cross-site request", status=403)
            code, body, headers = process_response(res, method=method, origin=origin, host=host)
            headers["Connection"] = "close"
            return self._write_pipeline_output(code, body, headers)

        parsed_body, err_res, must_close = self._read_json_body()
        if err_res is not None:
            if must_close:
                self.close_connection = True
            code, body, headers = process_response(err_res, method=method, origin=origin, host=host)
            if must_close:
                headers["Connection"] = "close"
            return self._write_pipeline_output(code, body, headers)

        query = dict(urllib.parse.parse_qsl(u.query))
        req = Request(method=method, path=u.path, query=query, body=parsed_body or {}, headers=headers_dict)
        res = router.dispatch(req)
        code, body, headers = process_response(
            res,
            client_accept_encoding=accept_enc,
            method=method,
            origin=origin,
            host=host,
        )
        self._write_pipeline_output(code, body, headers)

    def do_POST(self):
        self._handle_mutation("POST")

    def do_PUT(self):
        self._handle_mutation("PUT")

    def do_DELETE(self):
        self._handle_mutation("DELETE")


def _run_startup_background() -> None:
    """Execute blocking startup restores, imports, projections, and guards off the bind path."""
    try:
        from .acp_compat import ensure_acp_scope_patch, start_token_guard, restore_active_access_token
        patch = ensure_acp_scope_patch()
        print(f"[acp-compat] {patch.get('message')}", flush=True)
        try:
            restored = restore_active_access_token(force=True)
            print(f"[acp-compat] {restored.get('message')}", flush=True)
        except Exception as exc:
            print(f"[acp-compat] restore failed: {exc}", flush=True)
    except Exception as exc:
        logger.warning("acp_compat startup failed: %s", exc)
        start_token_guard = None  # type: ignore[assignment]

    try:
        k_res = restore_active_kiro_token(force=False)
        print(f"[kiro-compat] {k_res.get('message') or k_res.get('error')}", flush=True)
    except Exception as exc:
        print(f"[kiro-compat] restore failed: {exc}", flush=True)

    try:
        auto_import_existing()
    except Exception as exc:
        logger.warning("auto_import_existing failed: %s", exc)

    try:
        refresh_all_projections()
    except Exception as exc:
        logger.warning("initial projection refresh failed: %s", exc)

    try:
        start_keepalive()
    except Exception as exc:
        logger.warning("start_keepalive failed: %s", exc)

    try:
        if start_token_guard is not None:
            start_token_guard()
    except Exception as exc:
        logger.warning("start_token_guard failed: %s", exc)

    try:
        start_kiro_token_guard()
    except Exception as exc:
        logger.warning("start_kiro_token_guard failed: %s", exc)


def run_app(port: int = DEFAULT_PORT, host: str = "0.0.0.0"):
    ensure_env()
    init_db()
    init_kiro_store()
    server = CockpitHTTPServer((host, port), CockpitHandler)
    print(f"⚡ Cockpit Multi-Account Suite (Antigravity + Kiro) listening on http://{host}:{port}/", flush=True)
    threading.Thread(
        target=_run_startup_background,
        daemon=True,
        name="agy-startup-bootstrap",
    ).start()
    server.serve_forever()
