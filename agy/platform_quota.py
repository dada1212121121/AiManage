"""Per-agent quota refresh.

OAuth/SSO and API-key accounts do not share one endpoint.
Codex OAuth uses ChatGPT wham usage. Codex API keys do not.
Claude OAuth uses Anthropic oauth/usage. Claude API keys do not.
Grok OAuth uses the CLI billing proxy. Grok API keys do not.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .config import get_proxy_opener
from .core.atomic_fs import atomic_write_json

_CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
_CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_XAI_DISCOVERY = "https://auth.x.ai/.well-known/openid-configuration"
_XAI_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
_XAI_TOKEN_CACHE_LOCK = threading.Lock()
_XAI_TOKEN_URL: Optional[str] = None


def _http(
    url: str,
    headers: Dict[str, str],
    timeout: int = 20,
    *,
    form: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> tuple[int, Any, str]:
    hdrs = dict(headers)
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
        parsed: Any = json.loads(raw) if raw else {}
    except Exception:
        parsed = {}
    return code, parsed, raw[:300]


def _get_xai_token_url() -> Optional[str]:
    global _XAI_TOKEN_URL
    with _XAI_TOKEN_CACHE_LOCK:
        if _XAI_TOKEN_URL:
            return _XAI_TOKEN_URL
    code, body, _ = _http(_XAI_DISCOVERY, {"Accept": "application/json"}, timeout=15)
    if code == 200 and isinstance(body, dict) and body.get("token_endpoint"):
        ep = str(body["token_endpoint"])
        with _XAI_TOKEN_CACHE_LOCK:
            _XAI_TOKEN_URL = ep
        return ep
    return None


def _refresh_token_from(data: Dict[str, Any]) -> str:
    raw = data.get("raw_auth")
    if isinstance(raw, dict):
        rt = raw.get("refresh_token") or raw.get("refreshToken")
        if rt:
            return str(rt).strip()
        claude_oauth = raw.get("claudeAiOauth")
        if isinstance(claude_oauth, dict) and claude_oauth.get("refreshToken"):
            return str(claude_oauth["refreshToken"]).strip()
    if data.get("refresh_token") or data.get("refreshToken"):
        return str(data.get("refresh_token") or data.get("refreshToken")).strip()
    return ""


def _renew_oauth_token(platform: str, refresh_token: str) -> Tuple[bool, Dict[str, Any], str]:
    """Renew OAuth access_token using refresh_token for Codex, Claude, or Grok."""
    rt = (refresh_token or "").strip()
    if not rt:
        return False, {}, "缺少 refresh_token"

    if platform == "codex":
        code, payload, raw = _http(
            _CODEX_TOKEN_URL,
            {"Accept": "application/json", "User-Agent": "AiManage-OAuth/1.0"},
            timeout=20,
            form={
                "grant_type": "refresh_token",
                "client_id": _CODEX_CLIENT_ID,
                "refresh_token": rt,
            },
        )
    elif platform == "claude":
        code, payload, raw = _http(
            _CLAUDE_TOKEN_URL,
            {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "axios/1.15.2",
            },
            timeout=20,
            json_body={
                "grant_type": "refresh_token",
                "client_id": _CLAUDE_CLIENT_ID,
                "refresh_token": rt,
            },
        )
    elif platform == "grok":
        token_url = _get_xai_token_url()
        if not token_url:
            return False, {}, "无法获取 xAI token_endpoint"
        code, payload, raw = _http(
            token_url,
            {"Accept": "application/json", "User-Agent": "AiManage-OAuth/1.0"},
            timeout=20,
            form={
                "grant_type": "refresh_token",
                "client_id": _XAI_CLIENT_ID,
                "refresh_token": rt,
            },
        )
    else:
        return False, {}, f"{platform} 不支持 refresh_token 续期"

    if code != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        err = ""
        if isinstance(payload, dict):
            err = str(payload.get("error_description") or payload.get("error") or payload.get("message") or "")
        return False, {}, err or raw or f"HTTP {code}"
    return True, payload, ""


def _apply_renewed_token(platform: str, data: Dict[str, Any], payload: Dict[str, Any]) -> str:
    access = str(payload.get("access_token") or "")
    new_refresh = str(payload.get("refresh_token") or "")
    expires_in = payload.get("expires_in")
    raw = data.get("raw_auth")
    if not isinstance(raw, dict):
        raw = {}
        data["raw_auth"] = raw
    raw["access_token"] = access
    if new_refresh:
        raw["refresh_token"] = new_refresh
    if expires_in is not None:
        raw["expires_in"] = expires_in
    if payload.get("id_token"):
        raw["id_token"] = payload["id_token"]
    if platform == "claude":
        oauth_block = raw.get("claudeAiOauth")
        if not isinstance(oauth_block, dict):
            oauth_block = {}
            raw["claudeAiOauth"] = oauth_block
        oauth_block["accessToken"] = access
        if new_refresh:
            oauth_block["refreshToken"] = new_refresh
        if expires_in:
            try:
                oauth_block["expiresAt"] = int(time.time() * 1000) + int(expires_in) * 1000
            except (TypeError, ValueError):
                pass
    data["token"] = access
    data["updated_at"] = int(time.time())
    return access


def _remain_from_used(used: Any) -> Optional[int]:
    try:
        value = float(used)
    except (TypeError, ValueError):
        return None
    if value < 0:
        value = 0
    if value > 100:
        value = 100
    return int(round(100 - value))


def _window(label: str, remaining: Optional[int], reset: str = "") -> Dict[str, Any]:
    return {"label": label, "remaining": remaining, "reset": reset}


def _jwt_payload(token: str) -> Dict[str, Any]:
    import base64
    parts = (token or "").split(".")
    if len(parts) < 2:
        return {}
    padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _codex_oauth(access: str, account_id: str) -> Dict[str, Any]:
    if not account_id:
        claim = _jwt_payload(access).get("https://api.openai.com/auth")
        if isinstance(claim, dict):
            account_id = str(claim.get("chatgpt_account_id") or "")
    headers = {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    code, body, raw = _http("https://chatgpt.com/backend-api/wham/usage", headers)
    if code != 200 or not isinstance(body, dict):
        return {"ok": False, "http_status": code, "error": f"Codex OAuth 额度失败：HTTP {code} {raw[:120]}"}
    rate = body.get("rate_limit") if isinstance(body.get("rate_limit"), dict) else {}
    windows: List[Dict[str, Any]] = []
    for key, label in (("primary_window", "5h"), ("secondary_window", "Weekly")):
        window = rate.get(key) if isinstance(rate.get(key), dict) else None
        if not window or window.get("used_percent") is None:
            continue
        windows.append(_window(label, _remain_from_used(window.get("used_percent")), str(window.get("reset_at") or "")))
    return {
        "ok": True,
        "plan": body.get("plan_type") or "",
        "auth_mode": "oauth",
        "quota": {"mode": "oauth", "windows": windows, "plan": body.get("plan_type") or ""},
    }


def _claude_oauth(access: str) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json",
        "anthropic-beta": "oauth-2025-04-20",
        "anthropic-version": "2023-06-01",
    }
    code, body, raw = _http("https://api.anthropic.com/api/oauth/usage", headers)
    if code != 200 or not isinstance(body, dict):
        return {"ok": False, "http_status": code, "error": f"Claude OAuth 额度失败：HTTP {code} {raw[:120]}"}
    windows = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        item = body.get(key) if isinstance(body.get(key), dict) else None
        if not item:
            continue
        used = item.get("utilization")
        if used is None:
            used = item.get("percentage")
        if isinstance(used, (int, float)) and float(used) <= 1:
            used = float(used) * 100
        windows.append(_window(label, _remain_from_used(used), str(item.get("resets_at") or "")))
    return {"ok": True, "auth_mode": "oauth", "quota": {"mode": "oauth", "windows": windows}}


def _grok_oauth(access: str) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json",
    }
    code, body, raw = _http("https://cli-chat-proxy.grok.com/v1/billing?format=credits", headers)
    if code != 200 or not isinstance(body, dict):
        return {"ok": False, "http_status": code, "error": f"Grok OAuth 额度失败：HTTP {code} {raw[:120]}"}
    windows = []
    products = body.get("products") or body.get("balances") or []
    if isinstance(products, list):
        for item in products:
            if not isinstance(item, dict):
                continue
            label = str(item.get("name") or item.get("product") or "Credits")
            used = item.get("usage_percent") or item.get("percent_used")
            remaining = item.get("remaining_percent")
            if remaining is None and used is not None:
                remaining = _remain_from_used(used)
            elif remaining is not None:
                try:
                    remaining = int(round(float(remaining)))
                except (TypeError, ValueError):
                    remaining = None
            if remaining is not None:
                windows.append(_window(label, remaining))
    if not windows:
        prepaid = body.get("prepaidBalance") or body.get("prepaid_balance")
        if prepaid is not None:
            windows.append(_window("Credits", None))
            return {
                "ok": True,
                "auth_mode": "oauth",
                "quota": {"mode": "oauth", "windows": windows, "message": f"预付余额 {prepaid}"},
            }
    return {"ok": True, "auth_mode": "oauth", "quota": {"mode": "oauth", "windows": windows}}


def _api_key_notice(platform: str) -> Dict[str, Any]:
    notes = {
        "codex": "API Key 不走 ChatGPT 订阅额度。5h / Weekly 只对 OAuth 登录会话查询。",
        "claude": "API Key 不走 Claude OAuth 用量。5h / 7d 只对官方授权会话查询。",
        "grok": "API Key 不走 Grok CLI 账单。积分额度只对 OAuth 登录会话查询。",
    }
    return {
        "ok": True,
        "auth_mode": "api",
        "quota": {"mode": "api", "windows": [], "message": notes.get(platform, "API Key 与 OAuth 使用不同的额度接口")},
    }


def _classify(platform: str, data: Dict[str, Any]) -> str:
    raw = data.get("raw_auth")
    token = str(data.get("token") or "")
    if data.get("auth_mode") in ("api", "oauth"):
        return str(data["auth_mode"])
    if isinstance(raw, dict) and raw.get("authMode") in ("api", "oauth"):
        return str(raw["authMode"])
    blob = token
    if isinstance(raw, str):
        blob = raw.strip() or token
    if isinstance(raw, dict):
        if raw.get("api_key") or raw.get("apiKey") or str(raw.get("type")) == "api_key":
            return "api"
        if raw.get("refresh_token") or raw.get("refreshToken"):
            return "oauth"
        blob = str(raw.get("token") or raw.get("OPENAI_API_KEY") or token)
    if blob.startswith(("sk-", "sk-ant-", "xai-", "crsr_")):
        return "api"
    return "oauth"


def _access_from(data: Dict[str, Any]) -> str:
    raw = data.get("raw_auth")
    if isinstance(raw, dict):
        return str(raw.get("access_token") or raw.get("accessToken") or data.get("token") or "")
    if isinstance(raw, str) and raw.count(".") >= 2:
        return raw
    token = str(data.get("token") or "")
    return token if token.count(".") >= 2 else ""


def _account_id_from(data: Dict[str, Any]) -> str:
    raw = data.get("raw_auth")
    if isinstance(raw, dict):
        return str(raw.get("account_id") or "")
    return ""


def _saved_email(message: str) -> str:
    for prefix in ("已录入 ", "已更新 ", "账号已在号池中："):
        if message.startswith(prefix):
            return message[len(prefix):].strip()
    return ""


def import_one(platform: str, item: Any) -> Dict[str, Any]:
    if not isinstance(item, dict):
        item = {"raw_auth": item, "token": item}
    else:
        item = dict(item)
    email = str(item.get("email") or "")
    if email.endswith("@codeg.local"):
        item.pop("email", None)
    if platform == "cursor":
        from .cursor_login import import_submitted
        result = import_submitted(item)
        result["ok"] = bool(result.get("ok"))
        return result
    from .agents import add_platform_account
    ok, message = add_platform_account(platform, item)
    saved = _saved_email(message)
    if ok and saved and platform in ("codex", "claude", "grok"):
        refreshed = refresh_saved(platform, saved)
        if refreshed.get("ok"):
            message = refreshed.get("message") or message
    return {"ok": ok, "message": message, "error": "" if ok else message, "email": saved}


def import_many(platform: str, items: List[Any]) -> Dict[str, Any]:
    item_list = list(items or [])
    if not item_list:
        return {"ok": False, "count": 0, "failed": 0, "errors": [], "message": "成功录入 0 个"}

    def _safe_one(item: Any) -> Dict[str, Any]:
        try:
            return import_one(platform, item)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "message": str(exc)}

    workers = min(6, len(item_list))
    if workers <= 1:
        outcomes = [_safe_one(item_list[0])]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_safe_one, item_list))

    ok_n = 0
    errors: List[str] = []
    for result in outcomes:
        if result.get("ok"):
            ok_n += 1
        else:
            errors.append(str(result.get("error") or result.get("message") or "录入失败"))
    failed = len(errors)
    message = f"成功录入 {ok_n} 个"
    if failed:
        message += f"，失败 {failed} 个"
        if errors:
            message += "：" + "；".join(errors[:3])
    return {"ok": ok_n > 0, "count": ok_n, "failed": failed, "errors": errors[:8], "message": message}


def _fetch_oauth_quota(platform: str, access: str, account_id: str) -> Dict[str, Any]:
    if platform == "codex":
        return _codex_oauth(access, account_id)
    if platform == "claude":
        return _claude_oauth(access)
    if platform == "grok":
        return _grok_oauth(access)
    return {"ok": False, "error": f"{platform} 还没有对应的额度接口"}


def refresh_saved(platform: str, email: str) -> Dict[str, Any]:
    from .agents import PLATFORMS
    if platform == "cursor":
        from .cursor_login import refresh_saved as refresh_cursor
        return refresh_cursor(email)
    if platform == "kiro":
        return {"ok": False, "error": "Kiro 用量走官方 getUsageLimits，请用卡片上的额度刷新"}
    if platform == "antigravity":
        return {"ok": False, "error": "Antigravity 用量走 Google 官方额度接口"}
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return {"ok": False, "error": f"未知智能体 {platform}"}
    target = None
    data = None
    for path in cfg["pool_dir"].glob("*.json"):
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if current.get("email") == email or current.get("id") == email or path.stem == email:
            target = path
            data = current
            break
    if target is None or data is None:
        return {"ok": False, "error": "账号不存在"}
    mode = _classify(platform, data)
    if mode == "api":
        result = _api_key_notice(platform)
    elif platform in ("codex", "claude", "grok"):
        access = _access_from(data)
        account_id = _account_id_from(data)
        result = _fetch_oauth_quota(platform, access, account_id)
        if not result.get("ok") and result.get("http_status") == 401:
            rt = _refresh_token_from(data)
            if rt:
                renewed_ok, renewed_payload, _renew_err = _renew_oauth_token(platform, rt)
                if renewed_ok:
                    new_access = _apply_renewed_token(platform, data, renewed_payload)
                    atomic_write_json(target, data, indent=2, mode=0o600)
                    result = _fetch_oauth_quota(platform, new_access, account_id)
    else:
        return {"ok": False, "error": f"{platform} 还没有对应的额度接口"}
    if not result.get("ok"):
        return result
    data["auth_mode"] = result.get("auth_mode") or mode
    data["quota"] = result.get("quota") or {}
    if result.get("plan"):
        data["plan"] = result["plan"]
    data["updated_at"] = int(time.time())
    atomic_write_json(target, data, indent=2, mode=0o600)
    return {"ok": True, "message": f"已按{'API Key' if mode == 'api' else 'OAuth'}方式刷新 {data.get('email') or email}", "email": data.get("email")}
