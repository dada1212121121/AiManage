"""Cursor login and usage, following Cockpit Tools.

Login opens https://cursor.com/loginDeepControl and polls
https://api2.cursor.sh/auth/poll. Quota comes from cursor.com/api/usage-summary
using the WorkOS session cookie built from the access token subject.
A bare crsr_ API key is not an account.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .agents import add_platform_account
from .config import get_proxy_opener
from .core.atomic_fs import atomic_write_json
from .core.events import publish

LOGIN_URL = "https://cursor.com/loginDeepControl"
POLL_URL = "https://api2.cursor.sh/auth/poll"
USER_META_URL = "https://api2.cursor.sh/aiserver.v1.AuthService/GetUserMeta"
STRIPE_URL = "https://api2.cursor.sh/auth/full_stripe_profile"
USAGE_URL = "https://cursor.com/api/usage-summary"
EXCHANGE_URL = "https://api2.cursor.sh/auth/exchange_user_api_key"
PERIOD_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
AGG_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetAggregatedUsageEvents"
PLAN_INFO_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetPlanInfo"
TOKEN_URL = "https://api2.cursor.sh/oauth/token"
CLIENT_ID = "KbZUR41cY7W6zRSdpSUJ7I7mLYBKOCmB"

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {"pending": None}


def _http(
    url: str,
    *,
    method: str = "GET",
    json_body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
) -> Tuple[int, Any, str]:
    hdrs = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
    }
    if headers:
        hdrs.update(headers)
    data = None
    if json_body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(json_body).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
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
    return code, parsed, raw[:400]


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


def _workos_user_id(access_token: str) -> Optional[str]:
    sub = str(_jwt_payload(access_token).get("sub") or "")
    user_id = sub.rsplit("|", 1)[-1]
    if user_id.startswith("user_"):
        return user_id
    return None


def _session_cookie(access_token: str) -> Optional[str]:
    user_id = _workos_user_id(access_token)
    if not user_id:
        return None
    return f"WorkosCursorSessionToken={user_id}%3A%3A{access_token}"


def _pkce() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _clamp_pct(value: Any) -> Optional[int]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return 0
    if number > 100:
        return 100
    return int(round(number))


def _pick(obj: Any, *keys: str) -> Any:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def _usage_remaining(summary: Dict[str, Any]) -> Dict[str, Optional[int]]:
    direct = summary.get("planUsage") if isinstance(summary.get("planUsage"), dict) else None
    if direct and any(key in direct for key in ("totalPercentUsed", "autoPercentUsed", "apiPercentUsed")):
        plan = direct
    else:
        nested = summary.get("individualUsage") or summary.get("individual_usage") or {}
        plan = nested.get("plan") if isinstance(nested, dict) and isinstance(nested.get("plan"), dict) else nested
    used = _pick(plan, "used", "totalSpend", "total_spend")
    limit = _pick(plan, "limit")
    ratio = None
    try:
        if used is not None and limit is not None and float(limit) > 0:
            ratio = float(used) / float(limit) * 100
    except (TypeError, ValueError):
        ratio = None
    total_used = _clamp_pct(_pick(plan, "totalPercentUsed", "total_percent_used"))
    if total_used is None:
        total_used = _clamp_pct(ratio)
    auto_used = _clamp_pct(_pick(plan, "autoPercentUsed", "auto_percent_used"))
    api_used = _clamp_pct(_pick(plan, "apiPercentUsed", "api_percent_used"))

    def remain(used_pct: Optional[int]) -> Optional[int]:
        if used_pct is None:
            return None
        return max(0, 100 - used_pct)

    result = {
        "total_remaining": remain(total_used),
        "auto_remaining": remain(auto_used),
        "api_remaining": remain(api_used),
    }
    for src, dst in (
        ("totalSpend", "total_spend_cents"),
        ("limit", "limit_cents"),
        ("includedSpend", "included_spend_cents"),
        ("bonusSpend", "bonus_spend_cents"),
    ):
        if isinstance(plan, dict) and plan.get(src) is not None:
            result[dst] = plan.get(src)
    return result


def _split_model_spend(period: Dict[str, Any], aggregated: Dict[str, Any]) -> Tuple[int, int]:
    """Auto-bucket models vs named/API models, both in cents."""
    autos = set(period.get("autoBucketModels") or [])
    auto = api = 0.0
    for item in aggregated.get("aggregations") or []:
        if not isinstance(item, dict):
            continue
        try:
            cents = float(item.get("totalCents") or 0)
        except (TypeError, ValueError):
            continue
        name = str(item.get("modelIntent") or "")
        if name and name in autos:
            auto += cents
        else:
            api += cents
    return int(round(auto)), int(round(api))


def _dashboard_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Connect-Protocol-Version": "1",
    }


def exchange_api_key(api_key: str) -> Tuple[str, str, str]:
    """Turn a crsr_ user API key into a short-lived access token."""
    code, body, raw = _http(
        EXCHANGE_URL,
        json_body={},
        headers={"Authorization": f"Bearer {api_key.strip()}"},
    )
    if code != 200 or not isinstance(body, dict):
        message = ""
        if isinstance(body, dict):
            message = str(body.get("message") or body.get("error") or "")
        return "", "", message or raw or f"HTTP {code}"
    access = str(body.get("accessToken") or body.get("access_token") or "")
    refresh = str(body.get("refreshToken") or body.get("refresh_token") or "")
    if not access:
        return "", "", "兑换成功但没有 accessToken"
    return access, refresh, ""


def _is_jwt_expired(token: str, margin_sec: int = 60) -> bool:
    payload = _jwt_payload(token)
    exp = payload.get("exp")
    if exp is None:
        return False
    try:
        return time.time() >= float(exp) - margin_sec
    except (TypeError, ValueError):
        return False


def refresh_cursor_token(refresh_token: str) -> Tuple[str, str, str]:
    """Renew Cursor OAuth accessToken using refresh_token via TOKEN_URL + CLIENT_ID."""
    rt = (refresh_token or "").strip()
    if not rt:
        return "", "", "缺少 refresh_token"
    code, body, raw = _http(
        TOKEN_URL,
        json_body={
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": rt,
        },
        timeout=20,
    )
    if code != 200 or not isinstance(body, dict):
        msg = ""
        if isinstance(body, dict):
            msg = str(body.get("error_description") or body.get("error") or body.get("message") or "")
        return "", "", msg or raw or f"HTTP {code}"
    access = str(body.get("access_token") or body.get("accessToken") or "")
    new_refresh = str(body.get("refresh_token") or body.get("refreshToken") or "")
    if not access:
        return "", "", "刷新成功但响应缺少 access_token"
    return access, new_refresh, ""


def describe_account(access_token: str, mode: str = "oauth") -> Dict[str, Any]:
    """API keys use DashboardService. OAuth sessions use the web usage-summary cookie.

    Executes independent HTTPS requests concurrently via ThreadPoolExecutor(max_workers=4).
    """
    info: Dict[str, Any] = {
        "email": "",
        "plan": "",
        "usage": {},
        "quota": {},
        "mode": mode,
        "auth_failed": False,
    }
    headers = _dashboard_headers(access_token)

    if mode == "api":
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_meta = pool.submit(_http, USER_META_URL, json_body={}, headers=headers)
            f_plan = pool.submit(_http, PLAN_INFO_URL, json_body={}, headers=headers)
            f_period = pool.submit(_http, PERIOD_USAGE_URL, json_body={}, headers=headers)
            f_agg = pool.submit(_http, AGG_USAGE_URL, json_body={}, headers=headers)
            meta_code, meta, _ = f_meta.result()
            plan_code, plan_info, _ = f_plan.result()
            period_code, period, _ = f_period.result()
            agg_code, aggregated, _ = f_agg.result()

        if 401 in (meta_code, plan_code, period_code):
            info["auth_failed"] = True
        if meta_code == 200 and isinstance(meta, dict):
            email = str(meta.get("email") or "")
            if "@" in email:
                info["email"] = email.lower()
        if plan_code == 200 and isinstance(plan_info, dict):
            nested = plan_info.get("planInfo") if isinstance(plan_info.get("planInfo"), dict) else {}
            info["plan"] = str(nested.get("planName") or "")
        if period_code == 200 and isinstance(period, dict) and isinstance(period.get("planUsage"), dict):
            info["usage"] = period
            info["quota"] = _usage_remaining(period)
            info["quota"]["mode"] = "api"
        if isinstance(period, dict):
            if period.get("displayMessage"):
                info["quota"]["message"] = str(period.get("displayMessage"))
            if period.get("billingCycleEnd"):
                info["quota"]["reset_time"] = period.get("billingCycleEnd")
        if agg_code == 200 and isinstance(aggregated, dict):
            auto_cents, api_cents = _split_model_spend(period if isinstance(period, dict) else {}, aggregated)
            info["quota"]["auto_spend_cents"] = auto_cents
            info["quota"]["api_spend_cents"] = api_cents
        elif not info["quota"].get("total_spend_cents") and info["quota"].get("total_remaining") is None:
            info["quota"] = {"mode": "api", "message": "API Key 用量接口没有返回当前周期"}
        return info

    cookie = _session_cookie(access_token)
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_meta = pool.submit(_http, USER_META_URL, json_body={}, headers=headers)
        f_stripe = pool.submit(_http, STRIPE_URL, headers={"Authorization": f"Bearer {access_token}"})
        f_usage = (
            pool.submit(_http, USAGE_URL, headers={"Cookie": cookie, "Origin": "https://cursor.com"})
            if cookie
            else None
        )
        meta_code, meta, _ = f_meta.result()
        stripe_code, profile, _ = f_stripe.result()
        usage_code, summary = (0, {})
        if f_usage is not None:
            usage_code, summary, _ = f_usage.result()

    if 401 in (meta_code, stripe_code, usage_code):
        info["auth_failed"] = True
    if meta_code == 200 and isinstance(meta, dict):
        email = str(meta.get("email") or "")
        if "@" in email:
            info["email"] = email.lower()
    if stripe_code == 200 and isinstance(profile, dict):
        info["plan"] = str(
            profile.get("individualMembershipType")
            or profile.get("membershipType")
            or ""
        )
    if not cookie:
        info["quota"] = {"mode": "oauth", "message": "OAuth 会话里没有 WorkOS 用户编号，无法查网页用量"}
        return info
    if usage_code == 200 and isinstance(summary, dict):
        info["usage"] = summary
        info["quota"] = _usage_remaining(summary)
        info["quota"]["mode"] = "oauth"
    else:
        info["quota"] = {"mode": "oauth", "message": "网页会话用量接口未授权"}
    return info


def _cursor_pool():
    from .agents import PLATFORMS
    return PLATFORMS["cursor"]["pool_dir"]


def _matching_account(api_key: str, email: str, access_token: str):
    user_id = _workos_user_id(access_token)
    for path in _cursor_pool().glob("*.json"):
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        raw = current.get("raw_auth") if isinstance(current.get("raw_auth"), dict) else {}
        if api_key and raw.get("apiKey") == api_key:
            return path, current
        if email and current.get("email") == email:
            return path, current
        old_access = str(raw.get("accessToken") or "")
        if user_id and _workos_user_id(old_access) == user_id:
            return path, current
    return None, None


def _write_cursor_record(
    path: Path,
    data: Dict[str, Any],
    access_token: str,
    refresh_token: str,
    auth_id: str,
    email: str,
    profile: Dict[str, Any],
    api_key: str = "",
    mode: str = "oauth",
) -> None:
    raw = data.get("raw_auth") if isinstance(data.get("raw_auth"), dict) else {}
    raw.update({
        "accessToken": access_token,
        "refreshToken": refresh_token or raw.get("refreshToken") or "",
        "authId": auth_id or raw.get("authId") or str(_jwt_payload(access_token).get("sub") or ""),
        "cachedEmail": email if "@" in email else raw.get("cachedEmail") or "",
        "authMode": mode,
    })
    if api_key:
        raw["apiKey"] = api_key
    quota = {"cursor": profile.get("quota") or {}}
    if profile.get("plan"):
        quota["cursor"]["plan"] = profile["plan"]
    data["raw_auth"] = raw
    data["token"] = access_token
    data["email"] = email
    data["plan"] = profile.get("plan") or data.get("plan") or "PRO"
    if profile.get("plan") and not data.get("alias"):
        data["alias"] = profile["plan"]
    data["auth_mode"] = mode
    data["quota"] = quota
    data["cursor_usage"] = profile.get("usage") or {}
    data["updated_at"] = int(time.time())
    atomic_write_json(path, data, indent=2, mode=0o600)


def _save_cursor(access_token: str, refresh_token: str = "", auth_id: str = "", email: str = "", api_key: str = "", mode: str = "oauth") -> Dict[str, Any]:
    profile = describe_account(access_token, mode)
    email = profile.get("email") or email
    if email and "@" not in email:
        email = ""
    if not email:
        sub = str(_jwt_payload(access_token).get("sub") or "")
        email = sub or "cursor-session"
    existing_path, existing = _matching_account(api_key, email if "@" in email else "", access_token)
    if existing_path is not None and existing is not None:
        _write_cursor_record(existing_path, existing, access_token, refresh_token, auth_id, email, profile, api_key, mode=mode)
        return {"ok": True, "message": f"已更新 {email}", "email": email}
    raw_auth = {
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "authId": auth_id or str(_jwt_payload(access_token).get("sub") or ""),
        "cachedEmail": email if "@" in email else "",
        "authMode": mode,
    }
    if api_key:
        raw_auth["apiKey"] = api_key
    quota = {"cursor": profile.get("quota") or {}}
    if profile.get("plan"):
        quota["cursor"]["plan"] = profile["plan"]
    ok, msg = add_platform_account("cursor", {
        "email": email,
        "alias": profile.get("plan") or "",
        "raw_auth": raw_auth,
        "token": access_token,
        "plan": profile.get("plan") or "PRO",
        "quota": quota,
        "cursor_usage": profile.get("usage") or {},
        "auth_mode": mode,
    })
    return {"ok": ok, "message": msg, "email": email}


def begin_login() -> Dict[str, Any]:
    verifier, challenge = _pkce()
    login_uuid = secrets.token_hex(16)
    auth_url = (
        f"{LOGIN_URL}?challenge={urllib.parse.quote(challenge)}"
        f"&uuid={login_uuid}&mode=login"
    )
    with _LOCK:
        _STATE["pending"] = {
            "uuid": login_uuid,
            "verifier": verifier,
            "expires": time.time() + 300,
        }
    return {
        "ok": True,
        "mode": "device",
        "authUrl": auth_url,
        "interval": 2,
        "message": "在打开的 Cursor 页面登录。完成后这里会自动把账号收进号池。",
    }


def poll_login() -> Dict[str, Any]:
    with _LOCK:
        pending = dict(_STATE.get("pending") or {})
    if not pending:
        return {"ok": False, "pending": False, "error": "请先启动 Cursor 登录"}
    if time.time() > float(pending.get("expires") or 0):
        with _LOCK:
            _STATE["pending"] = None
        return {"ok": False, "pending": False, "error": "登录已过期，请重新开始"}
    query = urllib.parse.urlencode({
        "uuid": pending["uuid"],
        "verifier": pending["verifier"],
    })
    code, payload, raw = _http(f"{POLL_URL}?{query}")
    if code == 404:
        return {"ok": False, "pending": True, "message": "等待 Cursor 登录完成"}
    if code == 0 or code == 429 or (500 <= code < 600):
        return {
            "ok": False,
            "pending": True,
            "transient": True,
            "message": f"网络波动，继续等待 Cursor 登录 (HTTP {code})",
        }
    if code in (400, 401, 403):
        with _LOCK:
            _STATE["pending"] = None
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("error_description") or payload.get("error") or payload.get("message") or "")
        detail = detail or raw[:180]
        return {
            "ok": False,
            "pending": False,
            "error": f"Cursor 授权被拒绝或已失效 (HTTP {code}): {detail}",
        }
    if code != 200 or not isinstance(payload, dict):
        return {"ok": False, "pending": True, "message": "仍在等待登录"}
    access = payload.get("accessToken") or payload.get("access_token") or ""
    refresh = payload.get("refreshToken") or payload.get("refresh_token") or ""
    auth_id = payload.get("authId") or payload.get("auth_id") or ""
    if not access or not refresh:
        return {"ok": False, "pending": True, "message": "仍在等待登录"}
    with _LOCK:
        _STATE["pending"] = None
    email = auth_id if isinstance(auth_id, str) and "@" in auth_id else ""
    saved = _save_cursor(access, refresh, auth_id if isinstance(auth_id, str) else "", email, mode="oauth")
    if saved.get("ok"):
        publish("account_imported", {"platform": "cursor", "email": saved.get("email")})
    return saved


def import_submitted(body: Dict[str, Any]) -> Dict[str, Any]:
    raw = body.get("raw_auth")
    token = body.get("token") or ""
    access = ""
    refresh = ""
    email = ""
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{"):
            try:
                raw = json.loads(text)
            except Exception:
                raw = text
        else:
            token = token or text
    if isinstance(raw, dict):
        access = str(raw.get("accessToken") or raw.get("access_token") or raw.get("token") or "")
        refresh = str(raw.get("refreshToken") or raw.get("refresh_token") or "")
        email = str(raw.get("email") or raw.get("cachedEmail") or "")
    if not access and isinstance(token, str) and token.count(".") >= 2:
        access = token.strip()
    pasted = ""
    if isinstance(raw, str):
        pasted = raw.strip()
    if isinstance(token, str) and token.strip().startswith("crsr_"):
        pasted = token.strip()
    if pasted.startswith("crsr_"):
        access, exchanged_refresh, err = exchange_api_key(pasted)
        if not access:
            return {"ok": False, "error": f"API Key 兑换失败：{err or '无效的 crsr_ Key'}"}
        return _save_cursor(access, exchanged_refresh or refresh, "", email, api_key=pasted, mode="api")
    if not access:
        return {
            "ok": False,
            "error": "请粘贴 crsr_ API Key，或包含 accessToken 的 auth.json。",
        }
    return _save_cursor(access, refresh, "", email)


def _read_vscdb(db_path: Path) -> Dict[str, str]:
    found: Dict[str, str] = {}
    if not db_path.is_file():
        return found
    keys = (
        "cursorAuth/accessToken",
        "cursorAuth/refreshToken",
        "cursorAuth/cachedEmail",
        "cursorAuth/authId",
        "cursorAuth/stripeMembershipType",
    )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return found
    try:
        for key in keys:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
            if row and str(row[0]).strip():
                found[key] = str(row[0]).strip()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return found


def refresh_saved(email: str) -> Dict[str, Any]:
    from .agents import PLATFORMS
    pool = PLATFORMS["cursor"]["pool_dir"]
    target = None
    data = None
    for path in pool.glob("*.json"):
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if current.get("email") == email or current.get("id") == email or path.stem == email:
            target = path
            data = current
            break
    if not data or target is None:
        return {"ok": False, "error": "账号不存在"}
    raw = data.get("raw_auth") if isinstance(data.get("raw_auth"), dict) else {}
    access = str(raw.get("accessToken") or raw.get("access_token") or data.get("token") or "")
    refresh_tok = str(raw.get("refreshToken") or raw.get("refresh_token") or "")
    if access.count(".") < 2 and not refresh_tok:
        return {"ok": False, "error": "这个账号没有 Cursor accessToken，无法查询用量"}
    raw_mode = str(raw.get("authMode") or "")
    mode = data.get("auth_mode") or raw_mode
    if not mode:
        jwt_type = str(_jwt_payload(access).get("type") or "")
        has_key = str(raw.get("apiKey") or "").startswith("crsr_")
        mode = "api" if has_key or jwt_type == "api_key_token" else "oauth"

    if mode == "api" and raw.get("apiKey"):
        exchanged, new_refresh, err = exchange_api_key(str(raw["apiKey"]))
        if exchanged:
            access = exchanged
            data.setdefault("raw_auth", {})["accessToken"] = exchanged
            data["token"] = exchanged
            if new_refresh:
                data["raw_auth"]["refreshToken"] = new_refresh
        elif err:
            return {"ok": False, "error": f"API Key 兑换失败：{err}"}
    elif mode == "oauth" and refresh_tok and (access.count(".") < 2 or _is_jwt_expired(access)):
        new_access, new_refresh, _err = refresh_cursor_token(refresh_tok)
        if new_access:
            access = new_access
            data.setdefault("raw_auth", {})["accessToken"] = new_access
            data["token"] = new_access
            if new_refresh:
                refresh_tok = new_refresh
                data["raw_auth"]["refreshToken"] = new_refresh
            atomic_write_json(target, data, indent=2, mode=0o600)

    if access.count(".") < 2:
        return {"ok": False, "error": "这个账号没有有效的 Cursor accessToken，无法查询用量"}

    profile = describe_account(access, mode)
    if mode == "oauth" and profile.get("auth_failed") and refresh_tok:
        new_access, new_refresh, _err = refresh_cursor_token(refresh_tok)
        if new_access:
            access = new_access
            data.setdefault("raw_auth", {})["accessToken"] = new_access
            data["token"] = new_access
            if new_refresh:
                data["raw_auth"]["refreshToken"] = new_refresh
            atomic_write_json(target, data, indent=2, mode=0o600)
            profile = describe_account(access, mode)

    if profile.get("email"):
        data["email"] = profile["email"]
    if profile.get("plan"):
        data["plan"] = profile["plan"]
        if not data.get("alias"):
            data["alias"] = profile["plan"]
    quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}
    quota["cursor"] = profile.get("quota") or {}
    if profile.get("plan"):
        quota["cursor"]["plan"] = profile["plan"]
    data["quota"] = quota
    data["cursor_usage"] = profile.get("usage") or {}
    data["auth_mode"] = mode
    data["updated_at"] = int(time.time())
    atomic_write_json(target, data, indent=2, mode=0o600)
    try:
        from .db import db_save_platform_payload
        from .agents import get_platform_accounts
        db_save_platform_payload("cursor", get_platform_accounts("cursor"))
    except Exception:
        pass
    shown = data.get("email") or email
    return {"ok": True, "message": f"已按{'API Key' if mode == 'api' else 'OAuth'}方式刷新 {shown}", "email": shown}


def import_local() -> Dict[str, Any]:
    candidates = []
    for root in (Path("/var/lib/codeg/.config/Cursor"), Path.home() / ".config" / "Cursor"):
        candidates.append(root / "User" / "globalStorage" / "state.vscdb")
    for db_path in candidates:
        items = _read_vscdb(db_path)
        access = items.get("cursorAuth/accessToken") or ""
        if access:
            return _save_cursor(
                access,
                items.get("cursorAuth/refreshToken") or "",
                items.get("cursorAuth/authId") or "",
                items.get("cursorAuth/cachedEmail") or "",
            )
    auth_path = Path("/var/lib/codeg/.config/cursor/auth.json")
    if auth_path.is_file():
        try:
            parsed = json.loads(auth_path.read_text(encoding="utf-8"))
        except Exception:
            parsed = {}
        if isinstance(parsed, dict) and str(parsed.get("apiKey") or "").startswith("crsr_"):
            return import_submitted({"token": parsed["apiKey"], "raw_auth": parsed["apiKey"]})
        if isinstance(parsed, dict) and (parsed.get("accessToken") or parsed.get("access_token")):
            return import_submitted({"raw_auth": parsed})
    return {"ok": False, "error": "本机没有可用的 Cursor accessToken。请用官方授权登录。"}
