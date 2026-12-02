"""Account Pool Storage, Multi-Account State Management & Switching SOP."""
from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import (
    ACCOUNTS_DIR,
    ACTIVE_TOKEN_PATH,
    BACKUPS_DIR,
    BUILTIN_TOKEN_MIRROR_DIRS,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    META_PATH,
    SETTINGS_PATH,
    get_builtin_token_mirror_dirs,
    get_now_shanghai,
    get_now_str,
)
from .acp_compat import ensure_acp_scope_patch
from .core.atomic_fs import atomic_write_json
from .process import kill_old_acp_processes
from .quota import check_quota, format_reset_desc, mint_access_token, onboard_with_project

logger = logging.getLogger("antigravity.store")
_META_LOCK = threading.RLock()
_SWITCH_LOCK = threading.RLock()
_SWITCH_GENERATION = 0
_RT_CACHE_LOCK = threading.Lock()
_RT_EMAIL_CACHE: Dict[str, str] = {}
_RT_CACHE_DIR_MTIME: Optional[int] = None
HISTORY_KEEP = 500


def get_switch_generation() -> int:
    """Monotonic counter incremented before and after active-token switches."""
    with _SWITCH_LOCK:
        return _SWITCH_GENERATION


def get_switch_lock() -> threading.RLock:
    """Shared reentrant lock serializing active-token switches and token guard restores."""
    return _SWITCH_LOCK


def _bump_switch_generation() -> int:
    global _SWITCH_GENERATION
    with _SWITCH_LOCK:
        _SWITCH_GENERATION += 1
        return _SWITCH_GENERATION


def _invalidate_rt_cache() -> None:
    global _RT_CACHE_DIR_MTIME
    with _RT_CACHE_LOCK:
        _RT_EMAIL_CACHE.clear()
        _RT_CACHE_DIR_MTIME = None


def _lookup_email_by_rt(refresh_token: str) -> Optional[str]:
    global _RT_CACHE_DIR_MTIME
    if not refresh_token:
        return None
    try:
        dir_mtime = ACCOUNTS_DIR.stat().st_mtime_ns if ACCOUNTS_DIR.is_dir() else None
    except OSError:
        dir_mtime = None

    with _RT_CACHE_LOCK:
        if _RT_CACHE_DIR_MTIME is not None and _RT_CACHE_DIR_MTIME == dir_mtime:
            return _RT_EMAIL_CACHE.get(refresh_token)

    mapping: Dict[str, str] = {}
    if ACCOUNTS_DIR.is_dir():
        for p in ACCOUNTS_DIR.glob("*.json"):
            if p.name == "meta.json":
                continue
            try:
                ad = json.loads(p.read_text(encoding="utf-8"))
                rt = ad.get("refresh_token")
                if rt:
                    mapping[str(rt)] = str(ad.get("email") or p.stem)
            except Exception:
                continue

    with _RT_CACHE_LOCK:
        _RT_EMAIL_CACHE.clear()
        _RT_EMAIL_CACHE.update(mapping)
        _RT_CACHE_DIR_MTIME = dir_mtime
        return _RT_EMAIL_CACHE.get(refresh_token)

# Official google.oauth2 authorized-user shape used by built-in Antigravity ACP.
OFFICIAL_TOKEN_KEYS = (
    "client_id",
    "client_secret",
    "refresh_token",
    "token_uri",
    "token",
    "expiry",
    "scopes",
    "project_id",
)


def account_is_enabled(info: Optional[Dict[str, Any]]) -> bool:
    """Missing/legacy accounts default to enabled. Only explicit False disables."""
    if not info:
        return True
    return info.get("enabled", True) is not False


def build_active_token(
    token_data: Dict[str, Any],
    diag: Optional[Dict[str, Any]] = None,
    force_mint: bool = False,
) -> Dict[str, Any]:
    """Shape acp_token.json for Codeg built-in Antigravity (agy_acp_server).

    Official shape (Credentials.from_authorized_user_info)::

        client_id, client_secret, refresh_token, token_uri,
        token (access), expiry (UTC), scopes[], project_id?

    ACP may force default scopes (incl. aicode) on refresh. A live ``token`` +
    UTC ``expiry`` lets the first get_access_token skip refresh. mint is always
    without a scope parameter.
    """
    diag = diag or {}
    minted = mint_access_token(token_data, force=force_mint)
    project_id = diag.get("project_id") or token_data.get("project_id")
    payload: Dict[str, Any] = {
        "client_id": token_data.get("client_id") or DEFAULT_CLIENT_ID,
        "client_secret": token_data.get("client_secret") or DEFAULT_CLIENT_SECRET,
        "refresh_token": token_data.get("refresh_token"),
        "token_uri": token_data.get("token_uri") or "https://oauth2.googleapis.com/token",
    }
    # Prefer freshly minted access token; fall back to already-official fields.
    if minted.get("access_token") and minted.get("expiry"):
        payload["token"] = minted["access_token"]
        payload["expiry"] = minted["expiry"]
    elif token_data.get("token") and token_data.get("expiry"):
        payload["token"] = token_data["token"]
        payload["expiry"] = token_data["expiry"]
    elif token_data.get("access_token") and token_data.get("expiry_date"):
        # Gemini CLI style oauth_creds.json
        payload["token"] = token_data["access_token"]
        exp = token_data["expiry_date"]
        if isinstance(exp, (int, float)):
            import datetime as _dt

            payload["expiry"] = (
                _dt.datetime.utcfromtimestamp(exp / 1000.0 if exp > 1e12 else exp)
                .strftime("%Y-%m-%dT%H:%M:%S")
            )
        else:
            payload["expiry"] = str(exp).replace("Z", "").split(".")[0]

    scopes = minted.get("scopes") or diag.get("scopes") or token_data.get("scopes") or []
    if isinstance(scopes, str):
        scopes = [part for part in scopes.split() if part]
    scopes = [str(s).strip() for s in scopes if str(s).strip()]
    # Never persist aicode unless Google actually granted it on this RT.
    scopes = [s for s in scopes if "aicode" not in s]
    if scopes:
        payload["scopes"] = scopes
    if project_id:
        payload["project_id"] = project_id
    return payload


def _write_token_file(path: Path, token_data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Only official keys in active files (pool account files may keep email/alias).
    slim = {k: token_data[k] for k in OFFICIAL_TOKEN_KEYS if k in token_data and token_data[k] is not None}
    if not slim.get("refresh_token"):
        raise ValueError(f"拒绝写入没有 refresh_token 的 {path}")
    atomic_write_json(path, slim, indent=2, mode=0o600)
    settings = path.parent / "settings.json"
    if not settings.is_file():
        atomic_write_json(settings, {"auth": {"type": "oauth-personal"}}, indent=2)


def write_active_token(token_data: Dict[str, Any]) -> None:
    """Write official-format acp_token.json for built-in Antigravity (+ mirrors)."""
    if not token_data.get("refresh_token"):
        raise ValueError("拒绝写入没有 refresh_token 的 acp_token.json")

    # Already official (has token+expiry+rt) → slim & mirror without re-mint.
    if token_data.get("token") and token_data.get("expiry"):
        official = {k: token_data[k] for k in OFFICIAL_TOKEN_KEYS if k in token_data and token_data[k] is not None}
        official.setdefault("token_uri", "https://oauth2.googleapis.com/token")
        official.setdefault("client_id", DEFAULT_CLIENT_ID)
        official.setdefault("client_secret", DEFAULT_CLIENT_SECRET)
    else:
        official = build_active_token(token_data, force_mint=True)

    written: List[str] = []
    for d in get_builtin_token_mirror_dirs():
        target = d / "acp_token.json"
        try:
            _write_token_file(target, official)
            written.append(str(target))
        except OSError as exc:
            logger.warning("mirror write failed %s: %s", target, exc)
    if str(ACTIVE_TOKEN_PATH) not in written:
        _write_token_file(ACTIVE_TOKEN_PATH, official)
        written.append(str(ACTIVE_TOKEN_PATH))
    if not SETTINGS_PATH.is_file():
        atomic_write_json(SETTINGS_PATH, {"auth": {"type": "oauth-personal"}}, indent=2)
    logger.info("wrote built-in antigravity tokens: %s", ", ".join(written))


def init_store() -> None:
    """Ensure account storage and backup directories exist."""
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    if not META_PATH.exists():
        save_meta({"version": 1, "accounts": {}, "history": []})


def _read_meta_unlocked() -> Dict[str, Any]:
    try:
        data = json.loads(META_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {"version": 1, "accounts": {}, "history": []}
        if not isinstance(data.get("accounts"), dict):
            data["accounts"] = {}
        if not isinstance(data.get("history"), list):
            data["history"] = []
        return data
    except Exception:
        return {"version": 1, "accounts": {}, "history": []}


def load_meta() -> Dict[str, Any]:
    """Load metadata index JSON."""
    init_store()
    with _META_LOCK:
        return _read_meta_unlocked()


def save_meta(data: Dict[str, Any]) -> None:
    """Save metadata index JSON atomically with 0o600 permissions."""
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = get_now_str()
    with _META_LOCK:
        atomic_write_json(META_PATH, data, indent=2, mode=0o600)


def update_meta(mutator_fn: Callable[[Dict[str, Any]], Any]) -> Any:
    """Atomically load fresh meta.json under _META_LOCK, mutate, and persist."""
    init_store()
    with _META_LOCK:
        data = _read_meta_unlocked()
        result = mutator_fn(data)
        data["updated_at"] = get_now_str()
        atomic_write_json(META_PATH, data, indent=2, mode=0o600)
        return result


def append_history(action: str, email: Optional[str], status: str, details: str = "") -> None:
    """Append one operation to the persistent history log."""
    entry = {
        "timestamp": get_now_str(),
        "action": action,
        "email": email,
        "status": status,
        "details": details or "",
    }

    def _mutate(data: Dict[str, Any]) -> None:
        history = data.get("history") or []
        history.append(entry)
        data["history"] = history[-HISTORY_KEEP:]

    update_meta(_mutate)


def load_history(limit: int = 200) -> List[Dict[str, Any]]:
    """Get recent operational history logs, newest first."""
    meta = load_meta()
    items = list(reversed(meta.get("history", [])))
    if limit and limit > 0:
        return items[:limit]
    return items


def get_account_file(email: str) -> Path:
    """Get sanitized account credential JSON path."""
    safe_name = "".join(c if c.isalnum() or c in ("@", ".", "-", "_") else "_" for c in email)
    return ACCOUNTS_DIR / f"{safe_name}.json"


def save_account_to_pool(
    token_data: Dict[str, Any],
    alias: Optional[str] = None,
    verify: bool = True,
    email: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Save/update an account token file and metadata.

    `email` is optional — raw refresh_token imports resolve it from Google userinfo.

    Returns (is_valid, email, diagnostic_dict).
    """
    init_store()
    if email and not token_data.get("email"):
        token_data["email"] = email
    if not token_data.get("client_id"):
        token_data["client_id"] = DEFAULT_CLIENT_ID
    if not token_data.get("client_secret"):
        token_data["client_secret"] = DEFAULT_CLIENT_SECRET

    diag: Dict[str, Any] = {}
    if verify:
        diag = check_quota(token_data, timeout=8, detail=not bool(token_data.get("email")))
        valid = diag.get("valid", False)
        acct_email = diag.get("email") or token_data.get("email") or email
    else:
        valid = True
        acct_email = token_data.get("email")

    if not acct_email:
        acct_email = f"unknown_{int(time.time())}@antigravity.local"

    uinfo = diag.get("userinfo", {})
    token_data_to_save = dict(token_data)
    token_data_to_save["email"] = acct_email
    if alias:
        token_data_to_save["alias"] = alias
    official = build_active_token(token_data_to_save, diag)
    if official.get("scopes"):
        token_data_to_save["scopes"] = official["scopes"]
    if official.get("project_id"):
        token_data_to_save["project_id"] = official["project_id"]

    acct_file = get_account_file(acct_email)
    atomic_write_json(acct_file, token_data_to_save, indent=2, mode=0o600)
    _invalidate_rt_cache()

    now_str = get_now_str()

    def _mutate_save(meta: Dict[str, Any]) -> None:
        existing = meta["accounts"].get(acct_email, {})
        meta["accounts"][acct_email] = {
            "email": acct_email,
            "alias": alias or existing.get("alias") or acct_email.split("@")[0],
            "name": uinfo.get("name") or existing.get("name") or acct_email,
            "picture": uinfo.get("picture") or existing.get("picture"),
            "google_id": uinfo.get("id") or existing.get("google_id"),
            "status": diag.get("status_code"),
            "status_text": diag.get("status_text"),
            "latency_ms": diag.get("latency_refresh_ms"),
            "expires_in": diag.get("expires_in"),
            "tier": diag.get("tier"),
            "tier_id": diag.get("tier_id"),
            "tier_badge": diag.get("tier_badge"),
            "paid_tier_id": diag.get("paid_tier_id"),
            "current_tier_id": diag.get("current_tier_id"),
            "credits": diag.get("credits") or [],
            "project_id": diag.get("project_id"),
            "scopes": diag.get("scopes", []),
            "quota": diag.get("quota", {}),
            "last_verified": now_str,
            "added_at": existing.get("added_at") or now_str,
            "last_switched": existing.get("last_switched"),
            "file": acct_file.name,
            "error": diag.get("error"),
            "enabled": account_is_enabled(existing),
        }

    update_meta(_mutate_save)

    append_history("import_account", acct_email, "success" if valid else "warning", f"valid={valid}")
    return valid, acct_email, diag


def delete_account_from_pool(email: str) -> bool:
    """Remove account completely from pool and metadata."""
    removed_file: List[Optional[str]] = [None]

    def _mutate_delete(meta: Dict[str, Any]) -> bool:
        if email not in meta["accounts"]:
            return False
        removed_file[0] = meta["accounts"][email].get("file")
        del meta["accounts"][email]
        return True

    deleted = update_meta(_mutate_delete)
    if deleted:
        if removed_file[0]:
            p = ACCOUNTS_DIR / removed_file[0]
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
        _invalidate_rt_cache()
        append_history("delete_account", email, "success")
        return True
    return False


def delete_account(email: str) -> Tuple[bool, str]:
    """Remove one account and return (ok, message)."""
    if delete_account_from_pool(email):
        return True, f"已从号池移除 {email}"
    return False, f"账号不存在: {email}"


def delete_accounts(emails: List[str]) -> Dict[str, Any]:
    """Batch-remove accounts. Returns counts and per-email results."""
    results = []
    ok_count = 0
    for email in emails or []:
        email = (email or "").strip()
        if not email:
            continue
        ok, msg = delete_account(email)
        results.append({"email": email, "ok": ok, "message": msg})
        if ok:
            ok_count += 1
    payload = {
        "ok": ok_count > 0,
        "success_count": ok_count,
        "total": len(results),
        "results": results,
        "message": f"已删除 {ok_count} / {len(results)} 个账号",
    }
    append_history(
        "delete_batch",
        ",".join(r["email"] for r in results[:4]),
        "success" if ok_count == len(results) and results else "warning",
        payload["message"],
    )
    return payload


def export_accounts(emails: Optional[List[str]] = None) -> Dict[str, Any]:
    """Export account credentials as importable JSON objects."""
    meta = load_meta()
    pool = meta.get("accounts", {})
    if emails:
        targets = [e.strip() for e in emails if e and e.strip()]
    else:
        targets = list(pool.keys())

    items: List[Dict[str, Any]] = []
    missing: List[str] = []
    for email in targets:
        info = pool.get(email) or {}
        path = ACCOUNTS_DIR / info.get("file", f"{email}.json")
        if not path.is_file():
            path = get_account_file(email)
        if not path.is_file():
            missing.append(email)
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            missing.append(email)
            continue
        items.append({
            "email": data.get("email") or email,
            "alias": data.get("alias") or info.get("alias"),
            "refresh_token": data.get("refresh_token"),
            "client_id": data.get("client_id"),
            "client_secret": data.get("client_secret"),
            "token_uri": data.get("token_uri") or "https://oauth2.googleapis.com/token",
        })

    append_history("export_accounts", ",".join(targets[:3]), "success" if items else "warning", f"n={len(items)}")
    return {
        "ok": True,
        "count": len(items),
        "missing": missing,
        "accounts": items,
        "message": f"已导出 {len(items)} 个账号凭证",
    }


def set_account_alias(email: str, alias: str) -> Tuple[bool, str]:
    """Persist a display note/alias for an account."""
    email = (email or "").strip()
    alias = (alias or "").strip()
    if not email:
        return False, "缺少邮箱"

    def _mutate_alias(meta: Dict[str, Any]) -> bool:
        if email not in meta.get("accounts", {}):
            return False
        meta["accounts"][email]["alias"] = alias
        return True

    if not update_meta(_mutate_alias):
        return False, f"账号不存在: {email}"

    path = get_account_file(email)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["alias"] = alias
            atomic_write_json(path, data, indent=2, mode=0o600)
        except Exception:
            pass
    append_history("set_alias", email, "success", alias)
    return True, "备注已保存"


def set_accounts_enabled(emails: List[str], enabled: bool) -> Dict[str, Any]:
    """Enable or disable accounts so quota poll / RT keepalive skip them."""
    enabled = bool(enabled)
    changed: List[str] = []
    missing: List[str] = []

    def _mutate_enabled(meta: Dict[str, Any]) -> None:
        pool = meta.get("accounts", {})
        for raw in emails or []:
            email = (raw or "").strip()
            if not email:
                continue
            if email not in pool:
                missing.append(email)
                continue
            pool[email]["enabled"] = enabled
            changed.append(email)

    update_meta(_mutate_enabled)
    if changed:
        action = "enable_account" if enabled else "disable_account"
        append_history(
            action,
            ",".join(changed[:4]),
            "success",
            f"enabled={enabled} n={len(changed)}",
        )
    verb = "启用" if enabled else "停用"
    if not changed and missing:
        return {
            "ok": False,
            "message": f"账号不存在: {', '.join(missing[:4])}",
            "enabled": enabled,
            "count": 0,
            "failed": missing,
        }
    extra = f"，未找到 {len(missing)} 个" if missing else ""
    return {
        "ok": bool(changed) and not missing,
        "message": f"已{verb} {len(changed)} 个账号{extra}",
        "enabled": enabled,
        "count": len(changed),
        "failed": missing,
    }


def set_account_enabled(email: str, enabled: bool) -> Tuple[bool, str]:
    """Persist enabled flag for one account."""
    email = (email or "").strip()
    if not email:
        return False, "缺少邮箱"
    res = set_accounts_enabled([email], enabled)
    return bool(res.get("ok")), res.get("message") or ""


def _is_transient_quota_failure(diag: Dict[str, Any]) -> bool:
    status_code = str(diag.get("status_code") or diag.get("status") or "").upper()
    quota = diag.get("quota") if isinstance(diag.get("quota"), dict) else {}
    if quota.get("rate_limited"):
        return True
    if status_code in ("NETWORK_ERROR", "RATE_LIMITED", "TIMEOUT"):
        return True
    if status_code.startswith("HTTP_5") or status_code == "HTTP_429":
        return True
    err_text = str(diag.get("error") or "").lower()
    if any(
        marker in err_text
        for marker in ("http 5", "http 429", "http none", "timed out", "timeout", "connection", "eof", "reset by peer", "urlopen error")
    ):
        return True
    return False


def _apply_quota_diag(meta: Dict[str, Any], email: str, diag: Dict[str, Any]) -> None:
    if email not in meta.get("accounts", {}):
        return
    acct = meta["accounts"][email]
    acct["status"] = diag.get("status_code")
    acct["status_text"] = diag.get("status_text")
    acct["latency_ms"] = diag.get("latency_refresh_ms")

    new_quota = diag.get("quota") if isinstance(diag.get("quota"), dict) else {}
    existing_quota = acct.get("quota") if isinstance(acct.get("quota"), dict) else {}
    if new_quota.get("source") is None and _is_transient_quota_failure(diag) and existing_quota:
        # Preserve previous quota snapshot on transient network/5xx/429 failure
        acct["last_quota_error"] = diag.get("error") or diag.get("status_text")
    else:
        acct["quota"] = new_quota
        if new_quota.get("source"):
            acct["last_quota_error"] = None
        elif diag.get("error"):
            acct["last_quota_error"] = diag.get("error")

    if diag.get("tier"):
        acct["tier"] = diag.get("tier")
    if diag.get("tier_id"):
        acct["tier_id"] = diag.get("tier_id")
    if diag.get("tier_badge"):
        acct["tier_badge"] = diag.get("tier_badge")
    if diag.get("paid_tier_id"):
        acct["paid_tier_id"] = diag.get("paid_tier_id")
    if diag.get("current_tier_id"):
        acct["current_tier_id"] = diag.get("current_tier_id")
    if diag.get("credits") is not None:
        acct["credits"] = diag.get("credits")
    if diag.get("project_id"):
        acct["project_id"] = diag.get("project_id")
        try:
            path = get_account_file(email)
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("project_id") != diag["project_id"]:
                    data["project_id"] = diag["project_id"]
                    atomic_write_json(path, data, indent=2, mode=0o600)
        except Exception:
            pass
    if "has_aicode" in diag:
        acct["has_aicode"] = bool(diag.get("has_aicode"))
    if diag.get("eligibility_code"):
        acct["eligibility_code"] = diag.get("eligibility_code")
    if diag.get("ineligible") is not None:
        acct["ineligible"] = diag.get("ineligible")
    if diag.get("allowed_tiers") is not None:
        acct["allowed_tiers"] = diag.get("allowed_tiers")
    acct["last_verified"] = get_now_str()


def verify_accounts(emails: Optional[List[str]] = None, reason: str = "verify_accounts") -> List[Dict[str, Any]]:
    """Refresh official quota in parallel. Fast path only hits the summary API."""
    snapshot = load_meta()
    pool = snapshot.get("accounts", {})
    if emails:
        targets = [e.strip() for e in emails if e and e.strip()]
    else:
        targets = [e for e, info in pool.items() if account_is_enabled(info)]

    jobs: List[Tuple[str, Path]] = []
    results: List[Dict[str, Any]] = []
    for email in targets:
        info = pool.get(email) or {}
        if not account_is_enabled(info):
            results.append({"email": email, "valid": False, "status": "已停用", "skipped": True})
            continue
        f_path = ACCOUNTS_DIR / info.get("file", f"{email}.json")
        if not f_path.is_file():
            f_path = get_account_file(email)
        if not f_path.is_file():
            results.append({"email": email, "valid": False, "status": "凭证文件不存在"})
            continue
        jobs.append((email, f_path))

    def _one(email: str, path: Path) -> Tuple[str, Dict[str, Any]]:
        tdata = json.loads(path.read_text(encoding="utf-8"))
        return email, check_quota(tdata, timeout=8, detail=False)

    # Execute all network checks OUTSIDE _META_LOCK so concurrent mutations never block or get clobbered
    workers = min(8, max(1, len(jobs)))
    fetched: List[Tuple[str, Dict[str, Any]]] = []
    if jobs:
        with ThreadPoolExecutor(max_workers=workers) as pool_ex:
            futs = {pool_ex.submit(_one, email, path): email for email, path in jobs}
            for fut in as_completed(futs):
                email = futs[fut]
                try:
                    fetched.append(fut.result())
                except Exception as exc:
                    results.append({"email": email, "valid": False, "status": str(exc)})

    if fetched:
        def _merge_verified(fresh_meta: Dict[str, Any]) -> None:
            for email, diag in fetched:
                # Only update accounts that still exist in fresh meta.json
                if email in fresh_meta.get("accounts", {}):
                    _apply_quota_diag(fresh_meta, email, diag)

        update_meta(_merge_verified)
        for email, diag in fetched:
            results.append({
                "email": email,
                "valid": diag.get("valid", False),
                "status": diag.get("status_text"),
            })

    ok_n = sum(1 for r in results if r.get("valid"))
    fail_n = len(results) - ok_n
    detail_bits = [f"{r.get('email')}:{'ok' if r.get('valid') else r.get('status')}" for r in results]
    append_history(
        reason or "verify_accounts",
        ",".join(targets[:4]) if targets else None,
        "success" if fail_n == 0 and results else "warning",
        f"ok={ok_n} fail={fail_n} | " + "; ".join(detail_bits[:12]),
    )
    return results


def get_active_token_info() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Retrieve active token data and active email (using cached RT->email lookup)."""
    if not ACTIVE_TOKEN_PATH.is_file():
        return None, None
    try:
        data = json.loads(ACTIVE_TOKEN_PATH.read_text(encoding="utf-8"))
        email = data.get("email")
        if not email:
            rt = data.get("refresh_token")
            if rt:
                email = _lookup_email_by_rt(str(rt))
        return data, email
    except Exception:
        return None, None


def get_active_account_email() -> Optional[str]:
    """Inspect ACTIVE_TOKEN_PATH to determine which account is currently active."""
    _, email = get_active_token_info()
    return email


def refresh_live_quota_desc(quota: Dict[str, Any]) -> Dict[str, Any]:
    """Refresh countdown text only. Never invent weekly remaining or weekly reset."""
    if not quota:
        return quota
    q_copy = dict(quota)
    for pool_key in ("gemini", "claude", "gpt"):
        family = q_copy.get(pool_key)
        if not isinstance(family, dict):
            continue
        p_data = dict(family)
        reset_5h = p_data.get("reset_time")
        reset_weekly = p_data.get("weekly_reset_time")
        if reset_5h:
            desc_5h = format_reset_desc(reset_5h)
            if desc_5h:
                p_data["five_hour_desc"] = desc_5h
                p_data["reset_desc"] = desc_5h
        if reset_weekly:
            desc_w = format_reset_desc(reset_weekly)
            if desc_w:
                p_data["weekly_desc"] = desc_w
        q_copy[pool_key] = p_data
    return q_copy


def list_accounts() -> Dict[str, Any]:
    """List all accounts in pool, annotated with active status and live countdowns."""
    meta = load_meta()
    active_email = get_active_account_email()
    accounts_list = []

    for email, info in meta.get("accounts", {}).items():
        acct_copy = dict(info)
        acct_copy["is_active"] = bool(active_email and email == active_email)
        acct_copy["enabled"] = account_is_enabled(info)
        f_path = ACCOUNTS_DIR / info.get("file", f"{email}.json")
        acct_copy["file_exists"] = f_path.is_file()
        if "quota" in acct_copy:
            acct_copy["quota"] = refresh_live_quota_desc(acct_copy["quota"])
        accounts_list.append(acct_copy)

    accounts_list.sort(key=lambda x: (not x.get("is_active"), not x.get("enabled"), x.get("added_at", "")))
    enabled_n = sum(1 for a in accounts_list if a.get("enabled"))

    return {
        "active_email": active_email,
        "total": len(accounts_list),
        "enabled_count": enabled_n,
        "disabled_count": len(accounts_list) - enabled_n,
        "accounts": accounts_list,
        "updated_at": meta.get("updated_at"),
    }


def switch_account(
    email: str,
    clean_old_proc: bool = True,
    verify_first: bool = True,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Execute zero-downtime atomic account switch SOP."""
    with _SWITCH_LOCK:
        meta = load_meta()
        if email not in meta.get("accounts", {}):
            return False, f"账号 {email} 不在号池中", {}
        if not account_is_enabled(meta["accounts"][email]):
            return False, f"账号已停用，无法切换: {email}", {}

        acct_file = ACCOUNTS_DIR / meta["accounts"][email].get("file", f"{email}.json")
        if not acct_file.is_file():
            return False, f"凭证文件不存在: {acct_file.name}", {}

        try:
            target_token_data = json.loads(acct_file.read_text(encoding="utf-8"))
        except Exception as e:
            return False, f"读取凭证文件失败: {e}", {}

        # 1. Pre-validation to avoid dead switching
        diag: Dict[str, Any] = {}
        if verify_first:
            diag = check_quota(target_token_data)
            if not diag.get("valid", False):
                append_history("switch_account", email, "failed", f"Token pre-check failed: {diag.get('status_text')}")
                return False, f"账号校验失败，无法切换: {diag.get('status_text')}", diag

        # 2. Mint live access_token BEFORE killing any running ACP processes!
        ensure_acp_scope_patch()
        official = build_active_token(target_token_data, diag, force_mint=True)
        if not official.get("token"):
            append_history("switch_account", email, "failed", "mint access_token failed")
            return False, "无法向 Google 换取 access_token，未切换", diag

        # 3. Backup current active token with 0o600
        if ACTIVE_TOKEN_PATH.is_file():
            ts = int(time.time())
            backup_file = BACKUPS_DIR / f"token_backup_{ts}.json"
            try:
                cur_data = json.loads(ACTIVE_TOKEN_PATH.read_text(encoding="utf-8"))
                atomic_write_json(backup_file, cur_data, indent=2, mode=0o600)
            except Exception:
                try:
                    shutil.copy2(ACTIVE_TOKEN_PATH, backup_file)
                    backup_file.chmod(0o600)
                except OSError:
                    pass

        # 4. Bump generation before killing/writing so concurrent token guard sees switch in progress
        _bump_switch_generation()

        # 5. Stop ACP workers (force=True so active workers holding old creds are recycled).
        #    Never kill codeg-mcp.
        killed_count = 0
        if clean_old_proc:
            res = kill_old_acp_processes(kinds=("agy_acp_server",), force=True)
            killed_count = res.get("killed_count", 0)
            if killed_count > 0:
                time.sleep(0.4)

        # 6. Write live access token to active path + all mirrors, then bump generation again
        write_active_token(official)
        _bump_switch_generation()

        try:
            if official.get("scopes"):
                target_token_data["scopes"] = official["scopes"]
            if official.get("project_id"):
                target_token_data["project_id"] = official["project_id"]
            target_token_data["email"] = email
            atomic_write_json(acct_file, target_token_data, indent=2, mode=0o600)
            _invalidate_rt_cache()
        except OSError:
            pass

        # 7. Update metadata atomically
        def _mutate_switch(fresh_meta: Dict[str, Any]) -> None:
            if email not in fresh_meta.get("accounts", {}):
                return
            acct = fresh_meta["accounts"][email]
            acct["last_switched"] = get_now_str()
            if official.get("project_id"):
                acct["project_id"] = official["project_id"]
            if official.get("scopes"):
                acct["scopes"] = official["scopes"]
            if diag:
                _apply_quota_diag(fresh_meta, email, diag)

        update_meta(_mutate_switch)

        append_history("switch_account", email, "success", f"Killed {killed_count} agy_acp_server")
        return True, f"已切换到 {email}。请在 T3 继续或新建会话（已清理 {killed_count} 个旧 ACP）。", diag


def rollback_token(clean_old_proc: bool = True) -> Tuple[bool, str]:
    """Roll back active token (and all mirrors) to the most recent backup in BACKUPS_DIR."""
    with _SWITCH_LOCK:
        backups = sorted(BACKUPS_DIR.glob("token_backup_*.json"), reverse=True)
        if not backups:
            return False, "没有可用的历史备份凭证"

        target_backup = backups[0]
        try:
            backup_data = json.loads(target_backup.read_text(encoding="utf-8"))
            if not isinstance(backup_data, dict) or not backup_data.get("refresh_token"):
                return False, f"备份凭证格式无效: {target_backup.name}"

            _bump_switch_generation()
            killed_count = 0
            if clean_old_proc:
                res = kill_old_acp_processes(kinds=("agy_acp_server",), force=True)
                killed_count = res.get("killed_count", 0)
                if killed_count > 0:
                    time.sleep(0.4)

            write_active_token(backup_data)
            _bump_switch_generation()
            append_history("rollback", target_backup.name, "success")
            return True, f"已成功回滚至备份凭证: {target_backup.name} (清理了 {killed_count} 个历史进程)"
        except Exception as e:
            return False, f"回滚失败: {e}"


def auto_switch_next(clean_old_proc: bool = True) -> Tuple[bool, str, Dict[str, Any]]:
    """Automatically switch to the healthiest available account in the pool."""
    meta = load_meta()
    accounts = meta.get("accounts", {})
    if not accounts:
        return False, "号池为空，请先录入账号", {}

    active_email = get_active_account_email()
    # Find enabled accounts with status VALID and lowest rate limit
    candidates = [
        email for email, info in accounts.items()
        if email != active_email and account_is_enabled(info) and info.get("status") == "VALID"
    ]
    if not candidates:
        candidates = [
            email for email, info in accounts.items()
            if email != active_email and account_is_enabled(info)
        ]

    if not candidates:
        return False, "没有可用的备用账号进行轮换", {}

    target = candidates[0]
    return switch_account(target, clean_old_proc=clean_old_proc)


def onboard_account(email: str, project_id: str) -> Dict[str, Any]:
    """Bind a user GCP project and onboard standard-tier for one pool account."""
    email = (email or "").strip()
    project_id = (project_id or "").strip()
    if not email:
        return {"ok": False, "message": "缺少邮箱"}
    acct_file = get_account_file(email)
    if not acct_file.is_file():
        return {"ok": False, "message": f"凭证文件不存在: {email}"}
    try:
        token_data = json.loads(acct_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "message": f"读取凭证失败: {exc}"}

    result = onboard_with_project(token_data, project_id)
    diag = result.get("diag") if isinstance(result.get("diag"), dict) else {}
    bound = result.get("project_id") or project_id
    if bound:
        token_data["project_id"] = bound
        try:
            atomic_write_json(acct_file, token_data, indent=2, mode=0o600)
        except OSError:
            pass
    if diag:
        update_meta(lambda fresh_meta: _apply_quota_diag(fresh_meta, email, diag))
    append_history(
        "onboard_project",
        email,
        "success" if result.get("ok") else "warning",
        result.get("message") or "",
    )
    result["email"] = email
    return result


def check_single_account(email: str) -> Dict[str, Any]:
    """Inspect and verify quota for a single account."""
    meta = load_meta()
    if not account_is_enabled(meta.get("accounts", {}).get(email)):
        return {"valid": False, "status_code": "DISABLED", "status_text": "账号已停用", "email": email}

    acct_file = get_account_file(email)
    if not acct_file.is_file():
        return {"valid": False, "status_code": "FILE_NOT_FOUND", "status_text": "凭证文件不存在", "email": email}

    try:
        tdata = json.loads(acct_file.read_text(encoding="utf-8"))
        diag = check_quota(tdata, timeout=8, detail=True)
        update_meta(lambda fresh_meta: _apply_quota_diag(fresh_meta, email, diag))
        append_history(
            "inspect_quota",
            email,
            "success" if diag.get("valid") else "failed",
            diag.get("status_text") or "",
        )
        return diag
    except Exception as e:
        return {"valid": False, "status_code": "ERROR", "status_text": str(e), "email": email}


def verify_all_accounts() -> List[Dict[str, Any]]:
    """Scan and verify all accounts in the pool."""
    return verify_accounts(None)


def auto_import_existing() -> int:
    """Auto scan and register un-indexed json accounts in ACCOUNTS_DIR."""
    count = 0

    # 1. Clean any garbage unknown_ accounts from meta and disk
    def _clean_unknown(fresh_meta: Dict[str, Any]) -> List[str]:
        removed = []
        reg = fresh_meta.get("accounts", {})
        for k in list(reg.keys()):
            if k.startswith("unknown_") and "@antigravity.local" in k:
                del reg[k]
                removed.append(k)
        return removed

    removed_unknown = update_meta(_clean_unknown)
    for k in removed_unknown:
        f = ACCOUNTS_DIR / f"{k}.json"
        if f.is_file():
            try:
                f.unlink()
            except OSError:
                pass
    if removed_unknown:
        _invalidate_rt_cache()

    registered = load_meta().get("accounts", {})

    # 2. Scan valid accounts
    for p in ACCOUNTS_DIR.glob("*.json"):
        if p.name in ("meta.json", "accounts_meta.json") or p.name.endswith("_meta.json"):
            continue
        if p.name.startswith("unknown_"):
            try:
                p.unlink()
            except OSError:
                pass
            continue
        try:
            tdata = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(tdata, dict):
                continue
            # Must look like a token dictionary
            if not (tdata.get("refresh_token") or tdata.get("token") or tdata.get("access_token")):
                continue
            email = tdata.get("email") or (p.stem if "@" in p.stem else None)
            if not email or "@" not in email or email.startswith("unknown_"):
                continue
            if email not in registered:
                valid, _e, _d = save_account_to_pool(tdata, email=email, alias=p.stem, verify=True)
                if valid or email:
                    count += 1
        except Exception:
            pass
    return count
