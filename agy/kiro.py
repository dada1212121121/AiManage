"""Kiro IDE / CLI multi-account management, token sync, quota & switching engine.

Fully decoupled, standard-library based Kiro account pool manager.
Compatible with Kiro IDE, kiro-cli ACP, and kiro-manager-lite.
"""
from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import platform
import sys
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import (
    DEFAULT_PROXY,
    HOME_DIR,
    KIRO_ACCOUNTS_DIR,
    KIRO_ACTIVE_TOKEN_PATH,
    KIRO_BACKUPS_DIR,
    KIRO_DIR,
    KIRO_HISTORY_PATH,
    KIRO_LOCAL_MANAGER_DIR,
    KIRO_META_PATH,
    KIRO_SSO_CACHE_DIR,
    SHANGHAI_TZ,
    ensure_env,
    format_shanghai_time,
    get_now_shanghai,
    get_now_str,
    get_proxy_opener,
)
from .core.atomic_fs import atomic_write_json
from .kiro_cli_store import kiro_cli_store_available, sync_active_token_to_cli_store

logger = logging.getLogger("kiro.store")
_KIRO_LOCK = threading.RLock()
_KIRO_SWITCH_LOCK = threading.RLock()
_KIRO_SWITCH_GEN = 0
HISTORY_KEEP = 500


def get_kiro_switch_generation() -> int:
    with _KIRO_SWITCH_LOCK:
        return _KIRO_SWITCH_GEN


def _bump_kiro_switch_generation() -> int:
    global _KIRO_SWITCH_GEN
    with _KIRO_SWITCH_LOCK:
        _KIRO_SWITCH_GEN += 1
        return _KIRO_SWITCH_GEN


def _atomic_write_json_secure(path: Path, data: Any, indent: int = 2) -> None:
    """Atomically write JSON with 0o600 permissions, compatible before/after atomic_fs mode support."""
    try:
        atomic_write_json(path, data, indent=indent, mode=0o600)
    except TypeError:
        atomic_write_json(path, data, indent=indent)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

# Align with Kiro IDE and AWS SDK
KIRO_IDE_VERSION = "0.12.333"
AWS_SDK_VERSION = "1.0.39"
DEFAULT_REGION = "us-east-1"
KIRO_AUTH_BASE = "https://prod.us-east-1.auth.desktop.kiro.dev"
KIRO_START_URL = "https://view.awsapps.com/start"

KIRO_BUILDER_ID_PLACEHOLDER_ARN = (
    "arn:aws:codewhisperer:us-east-1:638616132270:profile/AAAACCCCXXXX"
)
KIRO_SOCIAL_PROFILE_ARN = (
    "arn:aws:codewhisperer:us-east-1:699475941385:profile/EHGA3GRVQMUK"
)
KIRO_OIDC_SCOPES = [
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
    "codewhisperer:transformations",
    "codewhisperer:taskassist",
]

_CACHED_MACHINE_ID: Optional[str] = None


def get_kiro_machine_id() -> str:
    """Derive stable 64-char hex machineId matching Kiro IDE format."""
    global _CACHED_MACHINE_ID
    if _CACHED_MACHINE_ID:
        return _CACHED_MACHINE_ID

    device_id = None
    for p in ("/var/lib/dbus/machine-id", "/etc/machine-id"):
        try:
            val = Path(p).read_text(encoding="utf-8").strip()
            if val:
                device_id = val
                break
        except Exception:
            continue

    if not device_id:
        try:
            device_id = f"kiro-ai-manage/{platform.node()}"
        except Exception:
            device_id = "kiro-ai-manage-default-id"

    _CACHED_MACHINE_ID = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return _CACHED_MACHINE_ID


def get_kiro_ua_os() -> str:
    s = os.name.lower()
    if "nt" in s:
        return "win32"
    if "darwin" in sys.platform.lower():
        return "macos"
    return "linux"


def kiro_user_agent() -> str:
    mid = get_kiro_machine_id()
    return (
        f"aws-sdk-js/{AWS_SDK_VERSION} ua/2.1 os/{get_kiro_ua_os()} lang/js "
        f"md/nodejs#22.23.2 api/codewhispererstreaming#{AWS_SDK_VERSION} "
        f"m/E KiroIDE-{KIRO_IDE_VERSION}-{mid}"
    )


def kiro_amz_user_agent() -> str:
    mid = get_kiro_machine_id()
    return f"aws-sdk-js/{AWS_SDK_VERSION} KiroIDE-{KIRO_IDE_VERSION}-{mid}"


def compute_client_id_hash(start_url: Optional[str] = None) -> str:
    url = (start_url or KIRO_START_URL).strip()
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def service_region(region: Optional[str] = None) -> str:
    if region and region.startswith("eu-"):
        return "eu-central-1"
    return "us-east-1"


def q_endpoint(region: Optional[str] = None) -> str:
    return f"https://q.{service_region(region)}.amazonaws.com"


def q_fallback_endpoint(region: Optional[str] = None) -> str:
    reg = "eu-central-1" if service_region(region) == "us-east-1" else "us-east-1"
    return f"https://q.{reg}.amazonaws.com"


# ============ Storage & Meta ============


def init_kiro_store() -> None:
    ensure_env()
    with _KIRO_LOCK:
        if not KIRO_META_PATH.exists():
            meta = {
                "accounts": {},
                "last_active_email": None,
                "version": 1,
                "updated_at": get_now_str(),
                "history": [],
            }
            KIRO_META_PATH.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json_secure(KIRO_META_PATH, meta)
            logger.info("Initialized Kiro store meta at %s", KIRO_META_PATH)

    # Auto sync on first startup if pool is empty
    meta = load_kiro_meta()
    if not meta.get("accounts"):
        auto_sync_local_kiro()

    # Self-heal: the IDE token file may be current while kiro-cli's own store still
    # holds the previous account (e.g. written by an older build or an external tool).
    try:
        active_token = get_active_kiro_token_data()
        if active_token and active_token.get("refreshToken"):
            hydrated = hydrate_kiro_client_registration(active_token)
            _sync_kiro_cli_store(
                hydrated,
                registration_path=(
                    KIRO_SSO_CACHE_DIR
                    / f"{hydrated.get('clientIdHash') or compute_client_id_hash(hydrated.get('startUrl'))}.json"
                ),
            )
    except Exception as exc:
        logger.warning("Kiro CLI store initial sync failed: %s", exc)


def load_kiro_meta() -> Dict[str, Any]:
    with _KIRO_LOCK:
        if not KIRO_META_PATH.exists():
            return {
                "accounts": {},
                "last_active_email": None,
                "version": 1,
                "updated_at": get_now_str(),
                "history": [],
            }
        try:
            with open(KIRO_META_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error("Error reading kiro meta: %s", e)
            return {"accounts": {}, "last_active_email": None, "history": []}


def save_kiro_meta(data: Dict[str, Any]) -> None:
    with _KIRO_LOCK:
        data["updated_at"] = get_now_str()
        KIRO_ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            _atomic_write_json_secure(KIRO_META_PATH, data)
        except Exception as e:
            logger.error("Error saving kiro meta: %s", e)


def update_kiro_meta(mutator: Callable[[Dict[str, Any]], Any]) -> Any:
    """Hold _KIRO_LOCK across load -> mutator(meta) -> save to prevent lost updates.

    If ``mutator`` returns ``False`` explicitly (sentinel for "no change / abort"),
    saving is skipped; any other return value saves the mutated meta and returns it.
    """
    with _KIRO_LOCK:
        meta = load_kiro_meta()
        result = mutator(meta)
        if result is not False:
            save_kiro_meta(meta)
        return result


def append_kiro_history(action: str, email: Optional[str], status: str, details: str = "") -> None:
    entry = {
        "time": get_now_str(),
        "action": action,
        "email": email or "",
        "status": status,
        "details": details,
    }
    with _KIRO_LOCK:
        KIRO_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        history: List[Dict[str, Any]] = []
        if KIRO_HISTORY_PATH.exists():
            try:
                with open(KIRO_HISTORY_PATH, "r", encoding="utf-8") as f:
                    history = json.load(f)
            except Exception:
                history = []
        if not isinstance(history, list):
            history = []
        history.insert(0, entry)
        history = history[:HISTORY_KEEP]
        try:
            _atomic_write_json_secure(KIRO_HISTORY_PATH, history)
        except Exception as exc:
            logger.warning("Failed writing kiro history: %s", exc)


def load_kiro_history(limit: int = 200) -> List[Dict[str, Any]]:
    if not KIRO_HISTORY_PATH.exists():
        return []
    try:
        with open(KIRO_HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data[:limit] if isinstance(data, list) else []
    except Exception:
        return []


def get_kiro_account_file(email: str) -> Path:
    safe = re.sub(r'[\/:*?"<>|]', "_", email)
    return KIRO_ACCOUNTS_DIR / f"{safe}.json"


def get_active_kiro_token_data() -> Optional[Dict[str, Any]]:
    """Read the active ~/.aws/sso/cache/kiro-auth-token.json."""
    if not KIRO_ACTIVE_TOKEN_PATH.exists():
        return None
    try:
        with open(KIRO_ACTIVE_TOKEN_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def get_active_kiro_account_email(strict: bool = False) -> Optional[str]:
    """Find which account matches current active token.

    strict=True returns only a real credential match (no last_active_email hint), for
    callers that WRITE the active token file: refreshing some other account's quota must
    never hijack the active token because the stored hint had drifted.
    """
    token = get_active_kiro_token_data()
    if not token:
        return None

    active_rt = token.get("refreshToken", "")
    active_at = token.get("accessToken", "")
    meta = load_kiro_meta()
    accounts = meta.get("accounts", {})

    for email, info in accounts.items():
        acct_file = get_kiro_account_file(email)
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    c = json.load(f)
                rt = c.get("refreshToken") or c.get("credentials", {}).get("refreshToken", "")
                at = c.get("accessToken") or c.get("credentials", {}).get("accessToken", "")
                if active_rt and rt == active_rt:
                    return email
                if active_at and at == active_at:
                    return email
            except Exception:
                continue

    if strict:
        return None

    # Fallback to last_active_email if token exists
    return meta.get("last_active_email")


# ============ Token Refresh & Quota ============

# Auth flow detection: AWS Builder ID / IAM Identity Center (OIDC) vs Social (Desktop Auth)
KIRO_BUILDER_ID_AUTH_METHODS = {
    "builder-id",
    "builderid",
    "builder_id",
    "idc",
    "iam",
    "sso",
    "enterprise",
    "organization",
}
KIRO_BUILDER_ID_PROVIDERS = {
    "builderid",
    "builder-id",
    "builder_id",
    "aws builder id",
    "organization",
    "enterprise",
    "idc",
    "sso",
}
KIRO_SOCIAL_PROVIDERS = {"", "github", "google", "social"}


def resolve_kiro_auth_flow(creds: Dict[str, Any]) -> str:
    """Return "builder-id" (AWS SSO/OIDC) or "social" (Kiro Desktop Auth).

    The credential shape wins over the stored label: every AWS Builder ID account
    carries a clientId/clientSecret registration, while imported Builder ID records
    are frequently mislabeled as authMethod="social". Trusting that label posted the
    Builder ID refresh token to the social desktop endpoint, which answers
    HTTP 401 Unauthorized.
    """
    if not isinstance(creds, dict):
        return "social"
    # A flow recorded by a previous successful refresh is authoritative.
    hint = str(creds.get("authFlow") or "").strip().lower()
    if hint in ("builder-id", "social"):
        return hint
    auth_method = str(creds.get("authMethod") or "").strip().lower()
    provider = str(creds.get("provider") or "").strip().lower()
    if creds.get("clientId") and creds.get("clientSecret"):
        return "builder-id"
    if auth_method in KIRO_BUILDER_ID_AUTH_METHODS or provider in KIRO_BUILDER_ID_PROVIDERS:
        return "builder-id"
    return "social"


def normalize_kiro_auth_identity(creds: Dict[str, Any]) -> Dict[str, Any]:
    """Align authMethod/provider with the real auth flow so token files stay consistent."""
    if not isinstance(creds, dict):
        return creds
    out = dict(creds)
    if resolve_kiro_auth_flow(out) == "builder-id":
        if str(out.get("authMethod") or "").strip().lower() in ("", "social", "github", "google"):
            out["authMethod"] = "builder-id"
        if str(out.get("provider") or "").strip().lower() in KIRO_SOCIAL_PROVIDERS:
            out["provider"] = "BuilderId"
    else:
        if str(out.get("authMethod") or "").strip().lower() in ("", "builder-id", "builderid", "idc", "iam", "sso"):
            out["authMethod"] = "social"
        if not str(out.get("provider") or "").strip():
            out["provider"] = "Github"
    return out


def hydrate_kiro_client_registration(creds: Dict[str, Any]) -> Dict[str, Any]:
    """Fill in clientId/clientSecret for Builder ID creds read from the token file.

    `kiro-auth-token.json` only carries `clientIdHash`; the actual SSO client
    registration lives in `<clientIdHash>.json` next to it. Without this, refreshing
    the *active* token (the 15s guard) fails with "缺少 clientId/clientSecret" and then
    falls back to the social endpoint, which answers 401/429.
    """
    if not isinstance(creds, dict):
        return creds
    if creds.get("clientId") and creds.get("clientSecret"):
        return creds

    out = dict(creds)
    hashes = [str(creds.get("clientIdHash") or "").strip()]
    hashes.append(compute_client_id_hash(creds.get("startUrl")))
    for h in hashes:
        if not h:
            continue
        reg_path = KIRO_SSO_CACHE_DIR / f"{h}.json"
        if not reg_path.is_file():
            continue
        try:
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        client_id = reg.get("clientId") or ""
        client_secret = reg.get("clientSecret") or ""
        if client_id and client_secret:
            out["clientId"] = client_id
            out["clientSecret"] = client_secret
            out.setdefault("clientIdHash", h)
            if reg.get("startUrl") and not out.get("startUrl"):
                out["startUrl"] = reg["startUrl"]
            return out
    return out


def _refresh_social_access_token(
    refresh_token: str, opener: urllib.request.OpenerDirector
) -> Dict[str, Any]:
    """Exchange a Social (Github/Google) refresh token on the Kiro Desktop Auth endpoint."""
    url = f"{KIRO_AUTH_BASE}/refreshToken"
    payload = json.dumps({"refreshToken": refresh_token}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": kiro_user_agent(),
        },
    )
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _refresh_builder_id_access_token(
    creds: Dict[str, Any],
    refresh_token: str,
    region: str,
    opener: urllib.request.OpenerDirector,
) -> Dict[str, Any]:
    """Exchange a Builder ID / IdC refresh token on the AWS SSO OIDC endpoint."""
    client_id = creds.get("clientId", "")
    client_secret = creds.get("clientSecret", "")
    if not client_id or not client_secret:
        raise ValueError("缺少 clientId/clientSecret，无法走 AWS OIDC 刷新")
    url = f"https://oidc.{region}.amazonaws.com/token"
    payload = json.dumps(
        {
            "clientId": client_id,
            "clientSecret": client_secret,
            "refreshToken": refresh_token,
            "grantType": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": kiro_user_agent(),
        },
    )
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh_kiro_token(
    token_or_account: Dict[str, Any], force: bool = False
) -> Tuple[bool, Dict[str, Any], str]:
    """Refresh Kiro access token via Desktop Auth (Social) or AWS OIDC.

    The flow is picked from the credential shape (see resolve_kiro_auth_flow) and, if
    that endpoint rejects the token, the other flow is tried once as a fallback.
    """
    creds = token_or_account.get("credentials") if isinstance(token_or_account.get("credentials"), dict) else token_or_account
    # The active token file only stores clientIdHash; hydrate the SSO client
    # registration so Builder ID refreshes work from the file too.
    creds = hydrate_kiro_client_registration(creds)
    refresh_token = creds.get("refreshToken", "")
    if not refresh_token:
        return False, creds, "缺少 refreshToken"

    expires_at_str = creds.get("expiresAt")
    if not force and expires_at_str:
        try:
            if isinstance(expires_at_str, (int, float)):
                exp_dt = datetime.fromtimestamp(expires_at_str / 1000.0, tz=timezone.utc) if expires_at_str > 1e11 else datetime.fromtimestamp(expires_at_str, tz=timezone.utc)
            else:
                clean = str(expires_at_str).replace("Z", "+00:00")
                exp_dt = datetime.fromisoformat(clean)
            if (exp_dt - datetime.now(timezone.utc)).total_seconds() > 300:
                # Still has more than 5 minutes of validity
                return True, creds, "Token 有效期充足，无需刷新"
        except Exception:
            pass

    region = creds.get("region") or DEFAULT_REGION
    opener = get_proxy_opener(use_proxy=True)

    primary_flow = resolve_kiro_auth_flow(creds)
    flows: List[str] = [primary_flow]
    fallback_flow = "social" if primary_flow == "builder-id" else "builder-id"
    if fallback_flow == "builder-id" and not (creds.get("clientId") and creds.get("clientSecret")):
        # No client registration on record -> the OIDC endpoint cannot work at all.
        fallback_flow = ""
    if fallback_flow:
        flows.append(fallback_flow)

    t0 = time.time()
    res: Dict[str, Any] = {}
    used_flow = primary_flow
    errors: List[str] = []
    for flow in flows:
        try:
            if flow == "builder-id":
                res = _refresh_builder_id_access_token(creds, refresh_token, region, opener)
            else:
                res = _refresh_social_access_token(refresh_token, opener)
            used_flow = flow
            if flow != primary_flow:
                logger.info(
                    "Kiro token refreshed via %s fallback (primary %s rejected the token)",
                    flow,
                    primary_flow,
                )
            break
        except Exception as e:
            label = "AWS OIDC" if flow == "builder-id" else "Social"
            errors.append(f"{label}: {e}")
            logger.warning("Kiro %s token refresh failed: %s", label, e)

    if not res:
        return False, creds, f"Token 刷新异常: {'；'.join(errors)}"

    rtt_ms = int((time.time() - t0) * 1000)
    new_at = res.get("accessToken")
    if not new_at:
        return False, creds, f"服务端未返回 accessToken: {res}"

    new_rt = res.get("refreshToken") or refresh_token
    expires_in = int(res.get("expiresIn") or 3600)
    exp_iso = (
        (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3]
        + "Z"
    )
    profile_arn = res.get("profileArn") or creds.get("profileArn") or (
        KIRO_SOCIAL_PROFILE_ARN if used_flow == "social" else KIRO_BUILDER_ID_PLACEHOLDER_ARN
    )

    updated = dict(creds)
    updated["accessToken"] = new_at
    updated["refreshToken"] = new_rt
    updated["expiresAt"] = exp_iso
    updated["profileArn"] = profile_arn
    updated["latency_refresh_ms"] = rtt_ms
    # Remember which endpoint minted this token, then keep the labels in sync with it.
    updated["authFlow"] = used_flow
    if used_flow == "builder-id":
        updated["authMethod"] = "builder-id"
        if str(updated.get("provider") or "").strip().lower() in KIRO_SOCIAL_PROVIDERS:
            updated["provider"] = "BuilderId"
    else:
        updated["authMethod"] = "social"
    return True, updated, ""


def check_kiro_quota(
    email_or_account: str | Dict[str, Any],
    force_refresh: bool = False,
    _retried: bool = False,
) -> Dict[str, Any]:
    """Online diagnose Kiro usage, credit limits, subscription and latency."""
    token_data: Dict[str, Any] = {}
    email = ""

    if isinstance(email_or_account, dict):
        token_data = email_or_account
        email = token_data.get("email", "")
    else:
        email = str(email_or_account)
        acct_file = get_kiro_account_file(email)
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    token_data = json.load(f)
            except Exception:
                pass

    creds = token_data.get("credentials") if isinstance(token_data.get("credentials"), dict) else token_data
    if not creds.get("refreshToken") and not creds.get("accessToken"):
        return {
            "ok": False,
            "valid": False,
            "email": email,
            "status_code": "NO_TOKEN",
            "status_text": "凭证为空",
            "error": "未找到有效凭证",
        }

    # Ensure valid access token (skip on 401/403 retry where creds were just force-refreshed)
    if not _retried:
        ok_ref, refreshed_creds, ref_err = refresh_kiro_token(creds, force=force_refresh)
        if ok_ref:
            creds = refreshed_creds
        elif not creds.get("accessToken"):
            return {
                "ok": False,
                "valid": False,
                "email": email,
                "status_code": "REFRESH_FAILED",
                "status_text": "Token刷新失败",
                "error": ref_err,
            }

    access_token = creds.get("accessToken", "")
    profile_arn = creds.get("profileArn") or (
        KIRO_SOCIAL_PROFILE_ARN
        if resolve_kiro_auth_flow(creds) == "social"
        else KIRO_BUILDER_ID_PLACEHOLDER_ARN
    )
    region = creds.get("region") or DEFAULT_REGION

    params = {
        "origin": "AI_EDITOR",
        "resourceType": "AGENTIC_REQUEST",
        "isEmailRequired": "true",
    }
    if profile_arn:
        params["profileArn"] = profile_arn

    query_str = urllib.parse.urlencode(params)
    url = f"{q_endpoint(region)}/getUsageLimits?{query_str}"
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
        "User-Agent": kiro_user_agent(),
        "x-amz-user-agent": kiro_amz_user_agent(),
        "amz-sdk-invocation-id": str(uuid.uuid4()),
        "amz-sdk-request": "attempt=1; max=1",
    }

    opener = get_proxy_opener(use_proxy=True)
    t0 = time.time()
    resp_data = None
    http_code = 200
    err_msg = ""

    try:
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=12) as resp:
            http_code = resp.status
            resp_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        http_code = he.code
        err_msg = str(he)
        if http_code == 403:
            # Fallback region endpoint
            try:
                fallback_url = f"{q_fallback_endpoint(region)}/getUsageLimits?{query_str}"
                req = urllib.request.Request(fallback_url, headers=headers)
                with opener.open(req, timeout=12) as resp:
                    http_code = resp.status
                    resp_data = json.loads(resp.read().decode("utf-8"))
                    err_msg = ""
            except Exception as fb_err:
                err_msg = f"HTTP 403 (主备端点均不可达: {fb_err})"
    except Exception as e:
        err_msg = str(e)

    rtt_ms = int((time.time() - t0) * 1000)

    # If 401/403 and haven't tried force refresh yet, retry once with the freshly minted accessToken
    if (
        not resp_data
        and (http_code in (401, 403) or "401" in err_msg or "403" in err_msg)
        and not force_refresh
        and not _retried
    ):
        logger.info("Kiro query 401/403, attempting force token refresh...")
        ok_force, force_creds, _ = refresh_kiro_token(creds, force=True)
        if ok_force:
            creds = force_creds
            return check_kiro_quota(
                {**token_data, "email": email, "credentials": creds},
                force_refresh=False,
                _retried=True,
            )

    if not resp_data:
        diag = {
            "ok": False,
            "valid": False,
            "email": email,
            "status_code": "RATE_LIMITED" if http_code == 429 else f"HTTP_{http_code}",
            "status_text": "请求受限" if http_code == 429 else "额度查询失败",
            "error": err_msg or f"HTTP {http_code}",
            "latency_ms": rtt_ms,
            "last_checked": get_now_str(),
        }
        _update_kiro_account_cache(email, creds, diag)
        return diag

    # Parse user info and usage
    user_info = resp_data.get("userInfo") or {}
    api_email = user_info.get("email") or email or f"kiro_{user_info.get('userId', 'user')[:8]}"
    user_id = user_info.get("userId", "")

    sub_info = resp_data.get("subscriptionInfo") or {}
    sub_title = sub_info.get("subscriptionTitle") or "KIRO FREE"
    sub_type = sub_info.get("type") or "FREE"

    breakdowns = resp_data.get("usageBreakdownList") or []
    current_usage = 0.0
    usage_limit = 2000.0
    next_reset = None
    reset_desc = "—"

    if breakdowns:
        b0 = breakdowns[0]
        current_usage = float(b0.get("currentUsageWithPrecision") or b0.get("currentUsage") or 0.0)
        usage_limit = float(b0.get("usageLimitWithPrecision") or b0.get("usageLimit") or 2000.0)
        nr = b0.get("nextDateReset")
        if nr:
            if isinstance(nr, (int, float)):
                dt = datetime.fromtimestamp(nr, tz=timezone.utc)
            else:
                dt = datetime.fromisoformat(str(nr).replace("Z", "+00:00"))
            next_reset = dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            reset_desc = format_shanghai_time(dt)

    pct_used = round(current_usage / usage_limit, 4) if usage_limit > 0 else 0.0

    diag = {
        "ok": True,
        "valid": True,
        "email": api_email,
        "userId": user_id,
        "status_code": "OK",
        "status_text": "正常在线",
        "subscription": {
            "title": sub_title,
            "type": sub_type,
            "raw": sub_info,
        },
        "usage": {
            "current": current_usage,
            "limit": usage_limit,
            "percent_used": pct_used,
            "next_reset_date": next_reset,
            "reset_desc": reset_desc,
            "breakdown": breakdowns,
        },
        "latency_ms": rtt_ms,
        "last_checked": get_now_str(),
    }

    _update_kiro_account_cache(api_email, creds, diag)
    return diag


def _update_kiro_account_cache(
    email: str, creds: Dict[str, Any], diag: Dict[str, Any]
) -> None:
    """Persist updated quota and refreshed token back to storage."""
    if not email:
        return
    try:
        acct_file = get_kiro_account_file(email)
        with _KIRO_LOCK:
            existing: Dict[str, Any] = {}
            if acct_file.exists():
                try:
                    with open(acct_file, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                except Exception:
                    pass

            existing["email"] = email
            # Merge, never replace: a refresh driven from the token file carries fewer
            # fields than the pool record (no clientId/clientSecret/authFlow), and
            # dropping them would break the next Builder ID refresh.
            prev_creds = existing.get("credentials") if isinstance(existing.get("credentials"), dict) else {}
            merged_creds = dict(prev_creds)
            merged_creds.update({k: v for k, v in (creds or {}).items() if v not in (None, "")})
            for key in ("clientId", "clientSecret", "startUrl", "authFlow", "region", "profileArn"):
                if not merged_creds.get(key) and prev_creds.get(key):
                    merged_creds[key] = prev_creds[key]
            existing["credentials"] = merged_creds
            existing["subscription"] = diag.get("subscription") or existing.get("subscription", {})
            existing["usage"] = diag.get("usage") or existing.get("usage", {})
            existing["last_checked"] = diag.get("last_checked") or get_now_str()
            existing["latency_ms"] = diag.get("latency_ms")

            KIRO_ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write_json_secure(acct_file, existing)

            def _mutate(meta: Dict[str, Any]) -> None:
                accs = meta.setdefault("accounts", {})
                entry = accs.get(email, {})
                entry["email"] = email
                # A token-only refresh passes an empty diag: keep the last known health
                # instead of resetting it to UNKNOWN.
                if diag.get("status_code"):
                    entry["valid"] = diag.get("valid", False)
                    entry["status_code"] = diag.get("status_code")
                    entry["status_text"] = diag.get("status_text", "")
                else:
                    entry.setdefault("valid", True)
                    entry.setdefault("status_code", "OK")
                    entry.setdefault("status_text", "正常在线")
                entry["latency_ms"] = diag.get("latency_ms") or entry.get("latency_ms")
                entry["subscription"] = diag.get("subscription") or entry.get("subscription", {})
                entry["usage"] = diag.get("usage") or entry.get("usage", {})
                entry["last_checked"] = diag.get("last_checked") or entry.get("last_checked") or get_now_str()
                if "enabled" not in entry:
                    entry["enabled"] = True
                accs[email] = entry

            update_kiro_meta(_mutate)

        # Strict match only, coordinated under _KIRO_SWITCH_LOCK so verifying another
        # account or background refresh can never race with an active account switch.
        with _KIRO_SWITCH_LOCK:
            active_email = get_active_kiro_account_email(strict=True)
            if email and email == active_email:
                write_active_kiro_token(merged_creds, force_write=False)
    except Exception as e:
        logger.error("Failed to update Kiro account cache for %s: %s", email, e)


# ============ Pool Operations ============


def save_kiro_account_to_pool(token_data: Dict[str, Any], alias: Optional[str] = None) -> Tuple[bool, str, str]:
    """Save or update a Kiro account into the pool."""
    creds = token_data.get("credentials") if isinstance(token_data.get("credentials"), dict) else token_data
    creds = normalize_kiro_auth_identity(creds)
    rf = creds.get("refreshToken", "")
    if not rf:
        return False, "凭证中未包含 refreshToken", ""

    email = token_data.get("email") or creds.get("email")
    if not email:
        # Probe online to fetch email from API
        diag = check_kiro_quota(token_data)
        email = diag.get("email")

    if not email:
        email = f"kiro_{hashlib.sha256(rf.encode()).hexdigest()[:8]}@kiro.dev"

    acct_file = get_kiro_account_file(email)
    record = {
        "id": token_data.get("id") or str(uuid.uuid4()),
        "email": email,
        "credentials": {
            "accessToken": creds.get("accessToken", ""),
            "refreshToken": rf,
            "region": creds.get("region") or DEFAULT_REGION,
            "expiresAt": creds.get("expiresAt", ""),
            "authMethod": creds.get("authMethod") or "social",
            "provider": creds.get("provider") or "Github",
            "profileArn": creds.get("profileArn") or (
                KIRO_SOCIAL_PROFILE_ARN if resolve_kiro_auth_flow(creds) == "social" else KIRO_BUILDER_ID_PLACEHOLDER_ARN
            ),
            "clientId": creds.get("clientId", ""),
            "clientSecret": creds.get("clientSecret", ""),
            "startUrl": creds.get("startUrl", ""),
            "authFlow": creds.get("authFlow") or resolve_kiro_auth_flow(creds),
        },
        "subscription": token_data.get("subscription") or {},
        "usage": token_data.get("usage") or {},
        "alias": alias or token_data.get("alias") or email.split("@")[0],
        "enabled": token_data.get("enabled", True),
        "created_at": token_data.get("created_at") or get_now_str(),
        "updated_at": get_now_str(),
    }

    with _KIRO_LOCK:
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    ex_rec = json.load(f)
                ex_c = ex_rec.get("credentials", {})
                if ex_c.get("refreshToken") == rf:
                    if not is_kiro_token_stale(ex_c, margin_seconds=60) and is_kiro_token_stale(record["credentials"], margin_seconds=60):
                        record["credentials"]["accessToken"] = ex_c.get("accessToken", record["credentials"]["accessToken"])
                        record["credentials"]["expiresAt"] = ex_c.get("expiresAt")
            except Exception:
                pass

        KIRO_ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json_secure(acct_file, record)

        def _mutate(meta: Dict[str, Any]) -> None:
            accs = meta.setdefault("accounts", {})
            entry = accs.get(email, {})
            entry["email"] = email
            entry["alias"] = record["alias"]
            entry["enabled"] = record["enabled"]
            entry["subscription"] = record["subscription"]
            entry["usage"] = record["usage"]
            entry["created_at"] = record["created_at"]
            accs[email] = entry

        update_kiro_meta(_mutate)

    append_kiro_history("SAVE", email, "SUCCESS", f"保存账号: {email}")
    return True, f"已保存 Kiro 账号: {email}", email


def _kiro_file_created_at(path: Path) -> str:
    """Best-effort add-time (Shanghai string) for records saved before created_at existed."""
    try:
        return format_shanghai_time(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
    except Exception:
        return ""


def list_kiro_accounts() -> Dict[str, Any]:
    """List all Kiro accounts with live active marker and status."""
    meta = load_kiro_meta()
    active_email = get_active_kiro_account_email()
    accs = meta.get("accounts", {})
    results: List[Dict[str, Any]] = []

    for email, info in accs.items():
        acct_file = get_kiro_account_file(email)
        disk_data: Dict[str, Any] = {}
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    disk_data = json.load(f)
            except Exception:
                pass

        creds = disk_data.get("credentials", {})
        # Display the auth flow that the credentials actually support, not a stale label.
        auth_identity = normalize_kiro_auth_identity(creds)
        sub = disk_data.get("subscription") or info.get("subscription", {})
        usage = disk_data.get("usage") or info.get("usage", {})

        is_active = email == active_email
        enabled = info.get("enabled", True) is not False

        # Token expiry calculation
        exp_iso = creds.get("expiresAt")
        ttl_seconds = 0
        ttl_desc = "—"
        if exp_iso:
            try:
                if isinstance(exp_iso, (int, float)):
                    exp_dt = datetime.fromtimestamp(exp_iso / 1000.0, tz=timezone.utc) if exp_iso > 1e11 else datetime.fromtimestamp(exp_iso, tz=timezone.utc)
                else:
                    exp_dt = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
                delta = (exp_dt - datetime.now(timezone.utc)).total_seconds()
                ttl_seconds = int(max(0, delta))
                if ttl_seconds <= 0:
                    ttl_desc = "已过期"
                elif ttl_seconds < 3600:
                    ttl_desc = f"{ttl_seconds // 60} 分钟"
                else:
                    ttl_desc = f"{ttl_seconds // 3600}小时{(ttl_seconds % 3600) // 60}分"
            except Exception:
                pass

        item = {
            "email": email,
            "alias": disk_data.get("alias") or info.get("alias") or email.split("@")[0],
            "provider": auth_identity.get("provider") or "Github",
            "authMethod": auth_identity.get("authMethod") or "social",
            "is_active": is_active,
            "enabled": enabled,
            "subscription": sub,
            "usage": usage,
            "ttl_seconds": ttl_seconds,
            "ttl_desc": ttl_desc,
            "latency_ms": info.get("latency_ms") or disk_data.get("latency_ms"),
            "status_code": info.get("status_code", "OK"),
            "status_text": info.get("status_text", "正常"),
            "last_checked": info.get("last_checked") or disk_data.get("last_checked") or "",
            "created_at": (
                disk_data.get("created_at")
                or info.get("created_at")
                or _kiro_file_created_at(acct_file)
            ),
            "region": creds.get("region") or DEFAULT_REGION,
        }
        results.append(item)

    # Sort: active first, then enabled, then by email
    results.sort(key=lambda x: (not x["is_active"], not x["enabled"], x["email"]))

    return {
        "ok": True,
        "accounts": results,
        "total": len(results),
        "active_account": active_email,
        "updated_at": meta.get("updated_at", get_now_str()),
    }


def write_active_kiro_token(creds: Dict[str, Any], force_write: bool = False) -> bool:
    """Safely format and atomic-write creds to KIRO_ACTIVE_TOKEN_PATH.
    If contents are unchanged and force_write is False, skips write to avoid unnecessary worker restarts.
    Returns False if writing fails or if kiro-cli's SQLite store is present and fails to sync.
    """
    try:
        # Normalize first: a Builder ID record mislabeled as "social" would otherwise
        # be written in the desktop-auth shape, which the Kiro CLI cannot refresh.
        creds = normalize_kiro_auth_identity(creds)
        auth_method = creds.get("authMethod") or "social"
        provider = creds.get("provider") or "Github"
        region = creds.get("region") or DEFAULT_REGION
        profile_arn = creds.get("profileArn")
        reg_path: Optional[Path] = None

        if auth_method == "social":
            token_out = {
                "accessToken": creds.get("accessToken", ""),
                "refreshToken": creds.get("refreshToken", ""),
                "profileArn": profile_arn or KIRO_SOCIAL_PROFILE_ARN,
                "expiresAt": creds.get("expiresAt", ""),
                "authMethod": "social",
                "provider": provider,
            }
        else:
            client_id_hash = compute_client_id_hash(creds.get("startUrl"))
            reg_path = KIRO_SSO_CACHE_DIR / f"{client_id_hash}.json"
            token_out = {
                "accessToken": creds.get("accessToken", ""),
                "refreshToken": creds.get("refreshToken", ""),
                "expiresAt": creds.get("expiresAt", ""),
                "clientIdHash": client_id_hash,
                "authMethod": auth_method,
                "provider": provider,
                "region": region,
                "profileArn": profile_arn,
            }
            if not profile_arn:
                token_out.pop("profileArn", None)

            if creds.get("clientId") and creds.get("clientSecret"):
                reg_data = {
                    "clientId": creds["clientId"],
                    "clientSecret": creds["clientSecret"],
                    "expiresAt": (
                        datetime.now(timezone.utc) + timedelta(days=90)
                    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3],
                    "scopes": KIRO_OIDC_SCOPES,
                }
                try:
                    KIRO_SSO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    _atomic_write_json_secure(reg_path, reg_data)
                except Exception as exc:
                    logger.warning("Failed writing Kiro client registration %s: %s", reg_path, exc)

        if reg_path is None:
            reg_path = KIRO_SSO_CACHE_DIR / f"{compute_client_id_hash(creds.get('startUrl'))}.json"

        if not force_write and KIRO_ACTIVE_TOKEN_PATH.exists():
            try:
                with open(KIRO_ACTIVE_TOKEN_PATH, "r", encoding="utf-8") as f:
                    curr = json.load(f)
                if (
                    curr.get("accessToken") == token_out.get("accessToken")
                    and curr.get("refreshToken") == token_out.get("refreshToken")
                    and curr.get("expiresAt") == token_out.get("expiresAt")
                ):
                    # File is already current; still make sure kiro-cli's own store
                    # matches, otherwise the CLI/ACP keeps the previous account.
                    cli_ok = _sync_kiro_cli_store(creds, registration_path=reg_path)
                    if kiro_cli_store_available() and not cli_ok:
                        logger.error("Kiro CLI store sync failed while active token file was current")
                        return False
                    return True
            except Exception:
                pass

        KIRO_SSO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json_secure(KIRO_ACTIVE_TOKEN_PATH, token_out)
        cli_ok = _sync_kiro_cli_store(creds, registration_path=reg_path)
        if kiro_cli_store_available() and not cli_ok:
            logger.error("Kiro CLI store sync failed after writing active token")
            return False
        return True
    except Exception as e:
        logger.error("Failed to write active kiro token: %s", e)
        return False


def _sync_kiro_cli_store(creds: Dict[str, Any], registration_path: Optional[Path] = None) -> bool:
    """Mirror the active credentials into kiro-cli's secret store (data.sqlite3).

    kiro-cli ignores ~/.aws/sso/cache/kiro-auth-token.json, so without this a switch
    never reaches `kiro-cli whoami` or the ACP worker.
    """
    try:
        return sync_active_token_to_cli_store(
            creds,
            resolve_kiro_auth_flow(creds),
            registration_path=registration_path,
        )
    except Exception as exc:
        logger.warning("Kiro CLI store sync failed: %s", exc)
        return False


def switch_kiro_account(
    target: str, clean_old_proc: bool = True
) -> Tuple[bool, str, Optional[str], Dict[str, Any]]:
    """Switch active Kiro account with atomic token file write & process cleanup."""
    meta = load_kiro_meta()
    accounts = meta.get("accounts", {})
    if not accounts:
        return False, "Kiro 号池为空，请先添加或导入账号", None, {}

    target_email: Optional[str] = None
    target_clean = str(target).strip()

    # Match by 1-based index from list_kiro_accounts
    if target_clean.isdigit():
        idx = int(target_clean) - 1
        all_list = list_kiro_accounts().get("accounts", [])
        if 0 <= idx < len(all_list):
            target_email = all_list[idx]["email"]
    else:
        # Match by email or alias
        for email, info in accounts.items():
            if email.lower() == target_clean.lower() or info.get("alias", "").lower() == target_clean.lower():
                target_email = email
                break

    if not target_email:
        return False, f"未找到匹配的 Kiro 账号: {target}", None, {}

    acct_file = get_kiro_account_file(target_email)
    if not acct_file.exists():
        return False, f"账号文件不存在: {acct_file}", None, {}

    try:
        with open(acct_file, "r", encoding="utf-8") as f:
            account_data = json.load(f)
    except Exception as e:
        return False, f"读取账号文件失败: {e}", None, {}

    creds = account_data.get("credentials", {})
    if not creds.get("refreshToken"):
        return False, f"账号 {target_email} 缺少 refreshToken", None, {}

    # Verify and refresh token before switching (network I/O outside switch lock)
    ok_ref, refreshed_creds, ref_err = refresh_kiro_token(creds, force=False)
    if not ok_ref and not creds.get("accessToken"):
        return False, f"切号前刷新 Token 失败: {ref_err}", None, {}

    if ok_ref:
        creds = refreshed_creds
        account_data["credentials"] = creds
        with _KIRO_LOCK:
            _atomic_write_json_secure(acct_file, account_data)

    backup_file: Optional[str] = None
    with _KIRO_SWITCH_LOCK:
        # 1. Backup current active token
        KIRO_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        if KIRO_ACTIVE_TOKEN_PATH.exists():
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            bak_path = KIRO_BACKUPS_DIR / f"kiro_token_backup_{ts}.json"
            try:
                shutil.copy2(KIRO_ACTIVE_TOKEN_PATH, bak_path)
                try:
                    os.chmod(bak_path, 0o600)
                except OSError:
                    pass
                backup_file = str(bak_path)
            except Exception as e:
                logger.warning("Failed to backup active kiro token: %s", e)

        # 2. Write active token file and sync kiro-cli SQLite store
        wrote_ok = write_active_kiro_token(creds, force_write=True)
        if not wrote_ok:
            if backup_file and Path(backup_file).is_file():
                try:
                    prev_data = json.loads(Path(backup_file).read_text(encoding="utf-8"))
                    _atomic_write_json_secure(KIRO_ACTIVE_TOKEN_PATH, prev_data)
                    prev_hydrated = hydrate_kiro_client_registration(prev_data)
                    _sync_kiro_cli_store(
                        prev_hydrated,
                        registration_path=(
                            KIRO_SSO_CACHE_DIR
                            / f"{prev_hydrated.get('clientIdHash') or compute_client_id_hash(prev_hydrated.get('startUrl'))}.json"
                        ),
                    )
                except Exception as rollback_exc:
                    logger.error("Failed to restore Kiro backup after write failure: %s", rollback_exc)
            append_kiro_history("SWITCH", target_email, "FAILED", "写入活跃凭据或同步 kiro-cli 失败")
            return False, f"写入 Kiro 活跃凭据或同步 kiro-cli 存储失败: {target_email}", backup_file, {}

        _bump_kiro_switch_generation()

        # 3. Update meta atomically
        update_kiro_meta(lambda m: m.__setitem__("last_active_email", target_email))

    # 4. Terminate old stuck kiro ACP child processes to force instant reload
    clean_info: Dict[str, Any] = {"killed_count": 0, "pids": []}
    if clean_old_proc:
        clean_info = kill_old_kiro_processes(force=False)

    append_kiro_history(
        "SWITCH", target_email, "SUCCESS", f"成功切换到 Kiro 账号: {target_email}"
    )

    return True, f"已成功切换至 Kiro 账号: {target_email}", backup_file, clean_info


def rollback_kiro_token(
    clean_old_proc: bool = True,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Rollback Kiro active token to latest backup file."""
    baks = sorted(KIRO_BACKUPS_DIR.glob("kiro_token_backup_*.json"), reverse=True)
    if not baks:
        return False, "没有可用的 Kiro 历史备份凭证", {}

    latest_bak = baks[0]
    with _KIRO_SWITCH_LOCK:
        try:
            restored = json.loads(latest_bak.read_text(encoding="utf-8"))
            KIRO_SSO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write_json_secure(KIRO_ACTIVE_TOKEN_PATH, restored)
        except Exception as e:
            return False, f"恢复凭证失败: {e}", {}

        # Hydrate Builder ID client registration before syncing kiro-cli's SQLite store.
        try:
            hydrated = hydrate_kiro_client_registration(restored)
            cli_ok = _sync_kiro_cli_store(
                hydrated,
                registration_path=(
                    KIRO_SSO_CACHE_DIR
                    / f"{hydrated.get('clientIdHash') or compute_client_id_hash(hydrated.get('startUrl'))}.json"
                ),
            )
            if kiro_cli_store_available() and not cli_ok:
                return False, "已恢复 Token 文件但同步 kiro-cli 存储失败", {}
        except Exception as exc:
            logger.warning("Kiro CLI store sync after rollback failed: %s", exc)
            if kiro_cli_store_available():
                return False, f"恢复后同步 kiro-cli 存储失败: {exc}", {}

        _bump_kiro_switch_generation()
        recovered_email = get_active_kiro_account_email() or "未知账号"
        update_kiro_meta(lambda m: m.__setitem__("last_active_email", recovered_email))

    clean_info = kill_old_kiro_processes(force=False) if clean_old_proc else {}

    append_kiro_history(
        "ROLLBACK",
        recovered_email,
        "SUCCESS",
        f"已回滚至备份: {latest_bak.name}",
    )
    return True, f"已回滚至 Kiro 备份凭证 (对应账号: {recovered_email})", clean_info


def auto_switch_next_kiro(
    clean_old_proc: bool = True,
) -> Tuple[bool, str, Optional[str], Dict[str, Any]]:
    """Rotate to the next enabled, healthy Kiro account."""
    accounts_info = list_kiro_accounts()
    accs = accounts_info.get("accounts", [])
    if len(accs) <= 1:
        return False, "号池中没有多余的可用 Kiro 账号进行轮换", None, {}

    active_email = accounts_info.get("active_account")
    candidates = [a for a in accs if a["enabled"] and a["email"] != active_email]
    if not candidates:
        return False, "号池中没有其他已启用的 Kiro 候选账号", None, {}

    # Prefer account with lowest percent used or highest available credits
    candidates.sort(
        key=lambda x: (
            x.get("usage", {}).get("percent_used", 1.0),
            -x.get("ttl_seconds", 0),
        )
    )

    next_acct = candidates[0]
    return switch_kiro_account(next_acct["email"], clean_old_proc=clean_old_proc)


# ============ Token Guard & Keepalive ============


def is_kiro_token_stale(token_dict: Dict[str, Any], margin_seconds: int = 600) -> bool:
    """Check if token is expired or expires within margin_seconds (default 10 min)."""
    creds = token_dict.get("credentials") if isinstance(token_dict.get("credentials"), dict) else token_dict
    exp_iso = creds.get("expiresAt")
    if not exp_iso:
        return True
    try:
        if isinstance(exp_iso, (int, float)):
            exp_dt = (
                datetime.fromtimestamp(exp_iso / 1000.0, tz=timezone.utc)
                if exp_iso > 1e11
                else datetime.fromtimestamp(exp_iso, tz=timezone.utc)
            )
        else:
            clean = str(exp_iso).replace("Z", "+00:00")
            exp_dt = datetime.fromisoformat(clean)
        remaining = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        return remaining <= margin_seconds
    except Exception:
        return True


def restore_active_kiro_token(force: bool = False) -> Dict[str, Any]:
    """Check active Kiro token and auto-refresh before expiry (keeping kiro-cli ACP workers alive).

    Coordinates with ``switch_kiro_account`` / ``rollback_kiro_token`` via
    ``_KIRO_SWITCH_LOCK`` and ``_KIRO_SWITCH_GEN`` (plus on-disk ``refreshToken`` check)
    so a background refresh can never revert a concurrent account switch.
    """
    gen_before = get_kiro_switch_generation()
    active_token = get_active_kiro_token_data()
    meta = load_kiro_meta()
    active_email = get_active_kiro_account_email() or meta.get("last_active_email")

    if not active_token or not active_token.get("refreshToken"):
        if active_email:
            acct_file = get_kiro_account_file(active_email)
            if acct_file.exists():
                try:
                    with open(acct_file, "r", encoding="utf-8") as f:
                        acct_data = json.load(f)
                    c = acct_data.get("credentials", {})
                    if c.get("refreshToken"):
                        ok_r, refreshed_c, err = refresh_kiro_token(c, force=True)
                        if ok_r:
                            c = refreshed_c
                        with _KIRO_SWITCH_LOCK:
                            if get_kiro_switch_generation() != gen_before:
                                return {
                                    "ok": True,
                                    "refreshed": False,
                                    "skipped": True,
                                    "email": active_email,
                                    "message": "检测到切号操作，已跳过过期恢复写入",
                                }
                            curr = get_active_kiro_token_data()
                            if curr and curr.get("refreshToken"):
                                return {
                                    "ok": True,
                                    "refreshed": False,
                                    "skipped": True,
                                    "email": active_email,
                                    "message": "检测到磁盘已有活跃凭据，已跳过覆盖",
                                }
                            write_active_kiro_token(c, force_write=True)
                        if ok_r:
                            _update_kiro_account_cache(active_email, c, {})
                        return {
                            "ok": True,
                            "refreshed": True,
                            "email": active_email,
                            "message": f"已恢复并写入 {active_email} 凭据",
                        }
                except Exception as e:
                    return {"ok": False, "error": f"恢复失败: {e}"}
        return {"ok": False, "error": "未找到当前活跃的 Kiro 凭据"}

    orig_rt = active_token.get("refreshToken", "")
    stale = is_kiro_token_stale(active_token, margin_seconds=600)
    if not force and not stale:
        if active_email:
            acct_file = get_kiro_account_file(active_email)
            if acct_file.exists():
                try:
                    with _KIRO_LOCK:
                        with open(acct_file, "r", encoding="utf-8") as f:
                            ad = json.load(f)
                        c = ad.get("credentials", {})
                        if c.get("refreshToken") == orig_rt:
                            if c.get("expiresAt") != active_token.get("expiresAt"):
                                c["accessToken"] = active_token.get("accessToken")
                                c["expiresAt"] = active_token.get("expiresAt")
                                ad["credentials"] = c
                                _atomic_write_json_secure(acct_file, ad)
                except Exception:
                    pass
        return {
            "ok": True,
            "refreshed": False,
            "email": active_email,
            "expiresAt": active_token.get("expiresAt"),
            "message": "Kiro Token 有效期充足，无需刷新",
        }

    # Stale or forced -> refresh OUTSIDE _KIRO_SWITCH_LOCK
    ok_ref, refreshed, err_msg = refresh_kiro_token(active_token, force=True)
    if not ok_ref:
        logger.warning("Active Kiro token refresh failed: %s", err_msg)
        return {"ok": False, "error": err_msg, "email": active_email}

    # Re-verify switch generation and on-disk refreshToken under lock before writing
    with _KIRO_SWITCH_LOCK:
        if get_kiro_switch_generation() != gen_before:
            logger.info("Skipping Kiro guard write for %s: switch generation changed", active_email)
            return {
                "ok": True,
                "refreshed": False,
                "skipped": True,
                "email": active_email,
                "message": "检测到切号操作，已跳过过期后台刷新写盘",
            }
        curr_disk = get_active_kiro_token_data()
        curr_rt = (curr_disk or {}).get("refreshToken", "")
        if curr_rt and curr_rt != orig_rt:
            logger.info("Skipping Kiro guard write for %s: on-disk refreshToken changed", active_email)
            return {
                "ok": True,
                "refreshed": False,
                "skipped": True,
                "email": active_email,
                "message": "检测到磁盘凭据已切换，已跳过覆盖",
            }
        wrote_ok = write_active_kiro_token(refreshed, force_write=True)
        if not wrote_ok:
            return {"ok": False, "error": "写入刷新后的 Kiro 凭据失败", "email": active_email}

    if active_email:
        _update_kiro_account_cache(active_email, refreshed, {})
    append_kiro_history("AUTO_REFRESH", active_email, "SUCCESS", "自动刷新活跃凭据成功")
    logger.info("Active Kiro token auto-refreshed successfully for %s", active_email)
    return {
        "ok": True,
        "refreshed": True,
        "email": active_email,
        "expiresAt": refreshed.get("expiresAt"),
        "message": f"Kiro 活跃凭据自动刷新成功 ({active_email})",
    }


_kiro_guard_started = False
_kiro_guard_lock = threading.Lock()


def _kiro_guard_loop() -> None:
    time.sleep(3)
    failures = 0
    while True:
        try:
            result = restore_active_kiro_token(force=False)
            failures = 0 if (result.get("ok") or not result.get("error")) else failures + 1
        except Exception as exc:
            failures += 1
            logger.warning("Kiro token guard error: %s", exc)
        # Back off on repeated failures (dead refresh token, 429 storms) instead of
        # retrying every 15s.
        delay = 15 if failures == 0 else min(300, 15 * (2 ** min(failures, 4)))
        time.sleep(delay)


def start_kiro_token_guard() -> None:
    """Keep active Kiro token valid by checking every 15s and refreshing when <10 min remaining."""
    global _kiro_guard_started
    with _kiro_guard_lock:
        if _kiro_guard_started:
            return
        _kiro_guard_started = True
    threading.Thread(target=_kiro_guard_loop, name="agy-kiro-token-guard", daemon=True).start()
    logger.info("Kiro token guard daemon started (15s polling)")


def verify_all_kiro_accounts(
    reason: str = "keep_alive",
    emails: Optional[List[str]] = None,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Parallel refresh of quota and tokens for enabled Kiro accounts in the pool."""
    if emails is not None:
        target_emails = [str(e) for e in emails if e]
    else:
        meta = load_kiro_meta()
        accounts = meta.get("accounts", {})
        target_emails = [
            email for email, info in accounts.items() if info.get("enabled", True) is not False
        ]

    if not target_emails:
        return []

    def _probe(email: str) -> Dict[str, Any]:
        try:
            return check_kiro_quota(email, force_refresh=force_refresh)
        except Exception as exc:
            return {"ok": False, "email": email, "valid": False, "error": str(exc)}

    results_by_email: Dict[str, Dict[str, Any]] = {}
    max_workers = min(6, len(target_emails))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_probe, em): em for em in target_emails}
        for fut in as_completed(future_map):
            em = future_map[fut]
            try:
                results_by_email[em] = fut.result()
            except Exception as exc:
                results_by_email[em] = {"ok": False, "email": em, "valid": False, "error": str(exc)}

    return [results_by_email[em] for em in target_emails]


def delete_kiro_account(email: str) -> Tuple[bool, str]:
    def _mutate(meta: Dict[str, Any]) -> bool:
        accs = meta.get("accounts", {})
        if email not in accs:
            return False
        del accs[email]
        meta["accounts"] = accs
        return True

    removed = update_kiro_meta(_mutate)
    if not removed:
        return False, f"账号不存在: {email}"

    acct_file = get_kiro_account_file(email)
    if acct_file.exists():
        try:
            acct_file.unlink()
        except OSError:
            pass

    append_kiro_history("DELETE", email, "SUCCESS", f"删除账号: {email}")
    return True, f"已删除 Kiro 账号: {email}"


def delete_kiro_accounts(emails: List[str]) -> Dict[str, Any]:
    deleted = []
    errors = []
    for e in emails:
        ok, msg = delete_kiro_account(e)
        if ok:
            deleted.append(e)
        else:
            errors.append(f"{e}: {msg}")
    count = len(deleted)
    message = f"已删除 {count} 个 Kiro 账号"
    if errors:
        message += f"（失败 {len(errors)} 个）"
    return {
        "ok": count > 0,
        "message": message,
        "deleted": deleted,
        "errors": errors,
        "count": count,
    }


def set_kiro_account_alias(email: str, alias: str) -> Tuple[bool, str]:
    clean_alias = alias.strip()

    with _KIRO_LOCK:
        def _mutate(meta: Dict[str, Any]) -> bool:
            accs = meta.get("accounts", {})
            if email not in accs:
                return False
            accs[email]["alias"] = clean_alias
            return True

        updated = update_kiro_meta(_mutate)
        if not updated:
            return False, f"账号不存在: {email}"

        acct_file = get_kiro_account_file(email)
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    d = json.load(f)
                d["alias"] = clean_alias
                _atomic_write_json_secure(acct_file, d)
            except Exception:
                pass

    return True, f"已更新备注为: {clean_alias or '无'}"


def set_kiro_account_enabled(email: str, enabled: bool) -> Tuple[bool, str]:
    with _KIRO_LOCK:
        def _mutate(meta: Dict[str, Any]) -> bool:
            accs = meta.get("accounts", {})
            if email not in accs:
                return False
            accs[email]["enabled"] = bool(enabled)
            return True

        updated = update_kiro_meta(_mutate)
        if not updated:
            return False, f"账号不存在: {email}"

        acct_file = get_kiro_account_file(email)
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    d = json.load(f)
                d["enabled"] = bool(enabled)
                _atomic_write_json_secure(acct_file, d)
            except Exception:
                pass

    status_str = "已启用" if enabled else "已停用"
    return True, f"账号 {email} {status_str}"


def set_kiro_accounts_enabled(emails: List[str], enabled: bool) -> Dict[str, Any]:
    updated = []
    for e in emails:
        ok, _ = set_kiro_account_enabled(e, enabled)
        if ok:
            updated.append(e)
    count = len(updated)
    action = "启用" if enabled else "停用"
    return {
        "ok": count > 0,
        "enabled": bool(enabled),
        "message": f"已{action} {count} 个 Kiro 账号",
        "updated": updated,
        "count": count,
    }


# ============ Import & Sync ============


def auto_sync_local_kiro() -> int:
    """Auto-discover existing Kiro accounts strictly oldest-to-newest:
    backups -> electron-store -> active token.
    """
    base_dir = Path(KIRO_LOCAL_MANAGER_DIR)
    seen_emails: set[str] = set()

    # 1. Local kiro-manager-lite backups (oldest -> newest so newer data wins)
    backups_dir = base_dir / "data" / "config" / "kiro-account-lite" / "backups"
    lite_backups = sorted(backups_dir.glob("*.json")) if backups_dir.is_dir() else []
    for b in lite_backups:
        try:
            with open(b, "r", encoding="utf-8") as f:
                b_data = json.load(f)
            accs = b_data.get("sections", {}).get("accounts", {}).get("accounts", [])
            for a in accs:
                ok, _, em = save_kiro_account_to_pool(a)
                if ok and em:
                    seen_emails.add(em)
        except Exception as e:
            logger.warning("Sync from backup %s error: %s", b, e)

    # 2. Decrypt directly from electron-store if binary exists (shell=False, safer & newer than backups)
    app_img_bin = base_dir / "runtime" / "squashfs-root" / "kiro-account-lite"
    if app_img_bin.is_file():
        store_mod = (
            base_dir
            / "runtime"
            / "squashfs-root"
            / "resources"
            / "app.asar"
            / "node_modules"
            / "electron-store"
        )
        store_cwd = base_dir / "data" / "config" / "kiro-account-lite"
        js_code = (
            "try {"
            f" let Store = require({json.dumps(str(store_mod))});"
            " if (Store.default) Store = Store.default;"
            f" const store = new Store({{ name: 'kiro-account-lite', cwd: {json.dumps(str(store_cwd))}, encryptionKey: 'kiro-account-lite-local-key' }});"
            " console.log(JSON.stringify(store.get('accountData')));"
            "} catch (e) { process.exit(1); }"
        )
        try:
            env = {**os.environ, "ELECTRON_RUN_AS_NODE": "1"}
            p = subprocess.run(
                [str(app_img_bin), "-e", js_code],
                shell=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if p.returncode == 0 and p.stdout.strip():
                store_data = json.loads(p.stdout)
                for a in (store_data or {}).get("accounts", []):
                    ok, _, em = save_kiro_account_to_pool(a)
                    if ok and em:
                        seen_emails.add(em)
        except Exception as e:
            logger.warning("Sync from electron store error: %s", e)

    # 3. Active token file (LAST, highest precedence)
    if KIRO_ACTIVE_TOKEN_PATH.exists():
        try:
            with open(KIRO_ACTIVE_TOKEN_PATH, "r", encoding="utf-8") as f:
                active_data = json.load(f)
            if active_data.get("refreshToken") or active_data.get("accessToken"):
                ok, _, em = save_kiro_account_to_pool(active_data)
                if ok and em:
                    seen_emails.add(em)
        except Exception as e:
            logger.warning("Sync from active token error: %s", e)

    imported = len(seen_emails)
    logger.info("Auto-sync completed. Imported/refreshed %d unique Kiro accounts.", imported)
    return imported


def import_kiro_accounts(content_or_data: Any) -> Tuple[int, List[str]]:
    """Import accounts from raw string (JSON or refreshToken), file upload, or dict."""
    items: List[Dict[str, Any]] = []
    errors: List[str] = []

    if isinstance(content_or_data, str):
        content = content_or_data.strip()
        if content.startswith("{") or content.startswith("["):
            try:
                parsed = json.loads(content)
                if isinstance(parsed, list):
                    items = parsed
                elif isinstance(parsed, dict):
                    # Check if backup export format
                    if "sections" in parsed and "accounts" in parsed["sections"]:
                        items = parsed["sections"]["accounts"].get("accounts", [])
                    elif "accounts" in parsed and isinstance(parsed["accounts"], list):
                        items = parsed["accounts"]
                    else:
                        items = [parsed]
            except Exception as e:
                errors.append(f"JSON 解析失败: {e}")
        else:
            # Maybe plain refresh tokens (one per line)
            lines = [line.strip() for line in content.splitlines() if line.strip()]
            for line in lines:
                items.append({"credentials": {"refreshToken": line, "authMethod": "social", "provider": "Github"}})
    elif isinstance(content_or_data, list):
        items = content_or_data
    elif isinstance(content_or_data, dict):
        if "sections" in content_or_data:
            items = content_or_data["sections"].get("accounts", {}).get("accounts", [])
        else:
            items = [content_or_data]

    imported = 0
    for it in items:
        try:
            ok, msg, _ = save_kiro_account_to_pool(it)
            if ok:
                imported += 1
            else:
                errors.append(msg)
        except Exception as e:
            errors.append(f"导入失败: {e}")

    return imported, errors


def export_kiro_accounts(emails: Optional[List[str]] = None) -> Dict[str, Any]:
    """Export accounts in format compatible with kiro-manager-lite backup export."""
    meta = load_kiro_meta()
    all_emails = list(meta.get("accounts", {}).keys())
    target_emails = emails if emails else all_emails

    export_list = []
    for e in target_emails:
        acct_file = get_kiro_account_file(e)
        if acct_file.exists():
            try:
                with open(acct_file, "r", encoding="utf-8") as f:
                    export_list.append(json.load(f))
            except Exception:
                continue

    return {
        "format": "kiro-manager-lite-export",
        "schemaVersion": 1,
        "appVersion": "1.0.0",
        "exportedAt": int(time.time() * 1000),
        "exportedAtText": get_now_str(),
        "platform": get_kiro_ua_os(),
        "sections": {
            "accounts": {
                "version": 1,
                "accounts": export_list,
                "activeAccountId": None,
                "groups": [],
            }
        },
        "accounts": export_list,
        "count": len(export_list),
    }


# ============ Process Management ============


def kill_old_kiro_processes(force: bool = False) -> Dict[str, Any]:
    """Clean up Kiro ACP worker processes via unified process policy (protects active sessions unless force=True)."""
    from .process import kill_agent_processes
    return kill_agent_processes("kiro", only_stuck=not force)


def get_kiro_processes() -> List[Dict[str, Any]]:
    """List running kiro-cli ACP workers."""
    from .process import list_agent_processes
    return list_agent_processes("kiro")
