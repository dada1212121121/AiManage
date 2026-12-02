"""Official OAuth login for Codex, Claude Code, and Grok.

Same public clients CLIProxyAPI uses: PKCE callback for Codex and Claude,
device-code for xAI. The browser callback is pasted back, matching the
Antigravity add-account flow. Cursor has no equivalent public OAuth.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

from .agents import add_platform_account
from .config import get_proxy_opener
from .core.events import publish

_LOCK = threading.Lock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}

_CODEX = {
    "auth_url": "https://auth.openai.com/oauth/authorize",
    "token_url": "https://auth.openai.com/oauth/token",
    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
    "redirect_uri": "http://localhost:1455/auth/callback",
    "scope": "openid email profile offline_access",
    "mode": "callback",
}
_CLAUDE = {
    "auth_url": "https://claude.ai/oauth/authorize",
    "token_url": "https://platform.claude.com/v1/oauth/token",
    "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
    "redirect_uri": "http://localhost:54545/callback",
    "scope": "user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload",
    "mode": "callback",
}
_XAI_DISCOVERY = "https://auth.x.ai/.well-known/openid-configuration"
_XAI_CLIENT = "b1a00492-073a-47ea-816f-4c329264a828"
_XAI_SCOPE = "openid profile email offline_access grok-cli:access api:access"


def _pkce() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _jwt_payload(token: str) -> Dict[str, Any]:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return {}
    padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _http(
    url: str,
    *,
    form: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 30,
) -> Tuple[int, Any, str]:
    hdrs = {"Accept": "application/json", "User-Agent": "AiManage-OAuth/1.0"}
    if headers:
        hdrs.update(headers)
    data = None
    if form is not None:
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        data = urllib.parse.urlencode(form).encode("utf-8")
    elif json_body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs)
    opener = get_proxy_opener(use_proxy=True)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        code = exc.code
    except Exception as exc:
        return 0, {}, str(exc)
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {"raw": raw[:400]}
    return code, parsed, raw[:500]


def _extract_code(raw: str) -> Tuple[str, str]:
    text = (raw or "").strip()
    if not text:
        return "", ""
    if text.startswith("http://") or text.startswith("https://"):
        parsed = urllib.parse.urlparse(text)
        query = urllib.parse.parse_qs(parsed.query)
        frag = urllib.parse.parse_qs(parsed.fragment)
        code = (query.get("code") or frag.get("code") or [""])[0]
        state = (query.get("state") or frag.get("state") or [""])[0]
        if "#" in code and not state:
            code, state = code.split("#", 1)
        return code.strip(), state.strip()
    if "#" in text and " " not in text:
        code, state = text.split("#", 1)
        return code.strip(), state.strip()
    return text, ""


def _save(platform: str, email: str, raw_auth: Dict[str, Any], token: str) -> Tuple[bool, str]:
    ok, msg = add_platform_account(platform, {
        "email": email,
        "raw_auth": raw_auth,
        "token": token,
        "accessToken": token,
    })
    if ok:
        publish("account_imported", {"platform": platform, "email": email})
    return ok, msg


def start_platform_oauth(platform: str) -> Dict[str, Any]:
    if platform == "cursor":
        from .cursor_login import begin_login
        return begin_login()
    if platform == "codex":
        return _start_pkce("codex", _CODEX)
    if platform == "claude":
        return _start_pkce("claude", _CLAUDE, extra_query={"code": "true"})
    if platform == "grok":
        return _start_xai_device()
    return {"ok": False, "error": f"{platform} 暂不支持官方 OAuth 登录"}


def _start_pkce(platform: str, cfg: Dict[str, str], extra_query: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": cfg["redirect_uri"],
        "scope": cfg["scope"],
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if platform == "codex":
        params["prompt"] = "login"
        params["id_token_add_organizations"] = "true"
        params["codex_cli_simplified_flow"] = "true"
    if extra_query:
        params.update(extra_query)
    auth_url = cfg["auth_url"] + "?" + urllib.parse.urlencode(params)
    with _LOCK:
        _SESSIONS[platform] = {
            "mode": "callback",
            "verifier": verifier,
            "state": state,
            "redirect_uri": cfg["redirect_uri"],
            "client_id": cfg["client_id"],
            "token_url": cfg["token_url"],
            "created": time.time(),
        }
    return {
        "ok": True,
        "mode": "callback",
        "authUrl": auth_url,
        "message": "已生成授权链接。完成登录后，把浏览器地址栏的完整回调地址贴回来。",
    }


def _start_xai_device() -> Dict[str, Any]:
    code, discovery, err = _http(_XAI_DISCOVERY, timeout=20)
    if code != 200 or not isinstance(discovery, dict):
        return {"ok": False, "error": f"无法读取 xAI 登录配置: {err or discovery}"}
    device_ep = discovery.get("device_authorization_endpoint")
    token_ep = discovery.get("token_endpoint")
    if not device_ep or not token_ep:
        return {"ok": False, "error": "xAI 登录配置缺少 device/token 端点"}
    status, payload, raw = _http(device_ep, form={
        "client_id": _XAI_CLIENT,
        "scope": _XAI_SCOPE,
    }, timeout=20)
    if status != 200 or not isinstance(payload, dict) or not payload.get("device_code"):
        return {"ok": False, "error": f"xAI 设备码申请失败: {raw[:240]}"}
    interval = int(payload.get("interval") or 5)
    with _LOCK:
        _SESSIONS["grok"] = {
            "mode": "device",
            "device_code": payload.get("device_code"),
            "token_url": token_ep,
            "interval": max(3, interval),
            "expires": time.time() + int(payload.get("expires_in") or 600),
            "created": time.time(),
        }
    verify = payload.get("verification_uri_complete") or payload.get("verification_uri") or ""
    return {
        "ok": True,
        "mode": "device",
        "authUrl": verify,
        "userCode": payload.get("user_code") or "",
        "interval": max(3, interval),
        "message": "在浏览器打开链接并确认设备码，本页会自动完成录入。",
    }


def complete_platform_oauth(platform: str, callback_raw: str) -> Dict[str, Any]:
    with _LOCK:
        session = dict(_SESSIONS.get(platform) or {})
    if not session or session.get("mode") != "callback":
        return {"ok": False, "error": "请先启动 OAuth 授权，再粘贴回调地址"}
    if time.time() - float(session.get("created") or 0) > 900:
        return {"ok": False, "error": "授权已过期，请重新启动"}
    code, state = _extract_code(callback_raw)
    if not code:
        return {"ok": False, "error": "回调地址里没有 code"}
    if state and session.get("state") and state != session.get("state"):
        return {"ok": False, "error": "state 不匹配，请重新授权"}
    if platform == "claude":
        return _exchange_claude(session, code, state or session.get("state") or "")
    if platform == "codex":
        return _exchange_codex(session, code)
    return {"ok": False, "error": f"{platform} 不使用回调交换"}


def _exchange_codex(session: Dict[str, Any], code: str) -> Dict[str, Any]:
    status, payload, raw = _http(session["token_url"], form={
        "grant_type": "authorization_code",
        "client_id": session["client_id"],
        "code": code,
        "redirect_uri": session["redirect_uri"],
        "code_verifier": session["verifier"],
    })
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        return {"ok": False, "error": f"Codex 换票失败: {_err_text(payload, raw)}"}
    claims = _jwt_payload(payload.get("id_token") or payload.get("access_token") or "")
    email = (
        claims.get("email")
        or (claims.get("https://api.openai.com/auth") or {}).get("email")
        or ""
    )
    account_id = ""
    auth_claim = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claim, dict):
        account_id = str(auth_claim.get("chatgpt_account_id") or "")
    raw_auth = {
        "type": "oauth",
        "provider": "codex",
        "access_token": payload.get("access_token"),
        "refresh_token": payload.get("refresh_token"),
        "id_token": payload.get("id_token"),
        "account_id": account_id,
        "email": email,
        "expires_in": payload.get("expires_in"),
    }
    ok, msg = _save("codex", email, raw_auth, payload.get("access_token") or "")
    if ok:
        with _LOCK:
            _SESSIONS.pop("codex", None)
        _refresh_after_oauth("codex", email)
    return {"ok": ok, "message": msg, "email": email}


def _exchange_claude(session: Dict[str, Any], code: str, state: str) -> Dict[str, Any]:
    if "#" in code:
        code, extra = code.split("#", 1)
        state = extra or state
    status, payload, raw = _http(
        session["token_url"],
        json_body={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": session["redirect_uri"],
            "client_id": session["client_id"],
            "code_verifier": session["verifier"],
            "state": state,
        },
        headers={
            "User-Agent": "axios/1.15.2",
            "Accept": "application/json, text/plain, */*",
        },
    )
    if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        return {"ok": False, "error": f"Claude 换票失败: {_err_text(payload, raw)}"}
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    email = account.get("email_address") or account.get("email") or ""
    raw_auth = {
        "type": "oauth",
        "provider": "claude",
        "access_token": payload.get("access_token"),
        "refresh_token": payload.get("refresh_token"),
        "expires_in": payload.get("expires_in"),
        "email": email,
        "account": account,
        "organization": payload.get("organization"),
        "claudeAiOauth": {
            "accessToken": payload.get("access_token"),
            "refreshToken": payload.get("refresh_token"),
            "expiresAt": int(time.time() * 1000) + int(payload.get("expires_in") or 0) * 1000,
        },
    }
    ok, msg = _save("claude", email, raw_auth, payload.get("access_token") or "")
    if ok:
        with _LOCK:
            _SESSIONS.pop("claude", None)
        _refresh_after_oauth("claude", email)
    return {"ok": ok, "message": msg, "email": email}


def poll_platform_oauth(platform: str) -> Dict[str, Any]:
    if platform == "cursor":
        from .cursor_login import poll_login
        return poll_login()
    if platform != "grok":
        return {"ok": False, "pending": False, "error": "当前智能体不用设备码轮询"}
    with _LOCK:
        session = dict(_SESSIONS.get("grok") or {})
    if not session:
        return {"ok": False, "pending": False, "error": "请先启动 Grok 授权"}
    if time.time() > float(session.get("expires") or 0):
        return {"ok": False, "pending": False, "error": "设备码已过期，请重新授权"}
    status, payload, raw = _http(session["token_url"], form={
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "device_code": session["device_code"],
        "client_id": _XAI_CLIENT,
    })
    if not isinstance(payload, dict):
        payload = {}
    if status == 0 or (500 <= status < 600):
        return {
            "ok": False,
            "pending": True,
            "transient": True,
            "interval": int(session.get("interval") or 5),
            "message": f"网络或服务端暂时不可用，继续等待重试: {_err_text(payload, raw)}",
        }
    err = str(payload.get("error") or "")
    if err == "slow_down":
        with _LOCK:
            cur = _SESSIONS.get("grok")
            base = int((cur or session).get("interval") or 5)
            new_interval = min(30, base + 5)
            if cur is not None:
                cur["interval"] = new_interval
        return {
            "ok": False,
            "pending": True,
            "interval": new_interval,
            "message": f"请求过快，已放慢轮询间隔至 {new_interval}s",
        }
    if err == "authorization_pending":
        return {
            "ok": False,
            "pending": True,
            "interval": int(session.get("interval") or 5),
            "message": "等待你在浏览器里确认登录",
        }
    if status != 200 or not payload.get("access_token"):
        if err in ("access_denied", "expired_token"):
            with _LOCK:
                _SESSIONS.pop("grok", None)
        return {"ok": False, "pending": False, "error": f"Grok 授权失败: {_err_text(payload, raw)}"}
    claims = _jwt_payload(payload.get("id_token") or payload.get("access_token") or "")
    email = claims.get("email") or claims.get("preferred_username") or ""
    raw_auth = {
        "type": "oauth",
        "provider": "grok",
        "access_token": payload.get("access_token"),
        "refresh_token": payload.get("refresh_token"),
        "id_token": payload.get("id_token"),
        "email": email,
        "expires_in": payload.get("expires_in"),
    }
    ok, msg = _save("grok", email, raw_auth, payload.get("access_token") or "")
    if ok:
        with _LOCK:
            _SESSIONS.pop("grok", None)
        _refresh_after_oauth("grok", email)
    return {"ok": ok, "pending": False, "message": msg, "email": email}


def _refresh_after_oauth(platform: str, email: str) -> None:
    if not email:
        return
    try:
        from .platform_quota import refresh_saved
        refresh_saved(platform, email)
    except Exception:
        return


def _err_text(payload: Any, raw: str) -> str:
    if isinstance(payload, dict):
        for key in ("error_description", "error", "message"):
            val = payload.get(key)
            if val:
                return str(val)[:240]
    return (raw or "未知错误")[:240]
