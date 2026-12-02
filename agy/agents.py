"""Multi-Agent Manager (Codex, Claude, Cursor, Grok, etc.)

Unified account pool management, hot credential injection, and ACP worker switching.
Interoperable with Cockpit Tools storage layouts and codeg-server ACP runtimes.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ACP_DIR, HOME_DIR
from .core.atomic_fs import atomic_write_json, atomic_write_text
from .domain.transaction import SwitchingTransaction

logger = logging.getLogger("agy.agents")


def _default_runtime_home() -> Path:
    if os.environ.get("AGY_RUNTIME_HOME"):
        return Path(os.environ["AGY_RUNTIME_HOME"])
    if os.environ.get("AGY_T3_MODE") == "1":
        return HOME_DIR
    codeg_home = Path("/var/lib/codeg")
    if codeg_home.is_dir():
        return codeg_home
    return HOME_DIR


def _default_data_dir() -> Path:
    if os.environ.get("AGY_DATA_DIR"):
        return Path(os.environ["AGY_DATA_DIR"])
    if os.environ.get("AGY_T3_MODE") == "1":
        return Path(os.environ.get("T3_ROOT", "/mnt/nvme-data/t3code")) / "services" / "agy" / "data"
    legacy = Path("/data/AiManage/data")
    if legacy.is_dir():
        return legacy
    return ACP_DIR / "agent_data"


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


def _atomic_write_text_secure(path: Path, content: str) -> None:
    """Atomically write text with 0o600 permissions, compatible before/after atomic_fs mode support."""
    try:
        atomic_write_text(path, content, mode=0o600)
    except TypeError:
        atomic_write_text(path, content)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


HOME = _default_runtime_home()
DATA_DIR = _default_data_dir()

SHANGHAI_TZ = timezone(timedelta(hours=8))


def format_added_at(value: Any) -> str:
    """Format a stored add-time (epoch seconds/ms, ISO string) as Shanghai time."""
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, str):
            text = value.strip()
            if text.isdigit():
                value = int(text)
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        ts = float(value)
        if ts > 1e11:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


PLATFORMS = {
    "codex": {
        "title": "OpenAI Codex",
        "auth_path": HOME / ".codex" / "auth.json",
        "pkill": [r"/var/lib/codeg/acp-binaries/.*codex", r"codex.*acp"],
        "pool_dir": DATA_DIR / "codex_accounts",
        "default_model": "gpt-5.3-codex",
    },
    "claude": {
        "title": "Claude Code",
        # Write OAuth credentials ONLY to ~/.claude/.credentials.json; NEVER clobber
        # ~/.claude.json project/app settings with raw OAuth credential blobs.
        "auth_path": HOME / ".claude" / ".credentials.json",
        "legacy_probe_path": HOME / ".claude.json",
        "pkill": [r"claude.*acp", r"/var/lib/codeg/acp-binaries/.*claude"],
        "pool_dir": DATA_DIR / "claude_accounts",
        "default_model": "claude-3-7-sonnet",
    },
    "cursor": {
        "title": "Cursor Agent",
        "auth_path": HOME / ".config" / "cursor" / "auth.json",
        "pkill": [r"/var/lib/codeg/acp-binaries/cursor/.*/cursor-agent"],
        "pool_dir": DATA_DIR / "cursor_accounts",
        "default_model": "cursor-auto",
    },
    "grok": {
        "title": "Grok Agent",
        "auth_path": HOME / ".grok" / "auth.json",
        "pkill": [r"grok.*acp", r"/var/lib/codeg/.grok/bin/grok", r"/var/lib/codeg/acp-binaries/.*grok"],
        "pool_dir": DATA_DIR / "grok_accounts",
        "default_model": "grok-code",
    },
}


def _find_active_account(
    loaded_records: List[Tuple[Path, Dict[str, Any], str]],
    active_content: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Match the currently active credential blob against pool records.

    Parses ``active_content`` as JSON once and breaks on the first exact match.
    Returns ``(matched_acc_id, active_display_id)``.
    """
    if not active_content:
        return None, None

    active_parsed: Any = None
    active_canonical: Optional[str] = None
    try:
        active_parsed = json.loads(active_content)
        if isinstance(active_parsed, dict):
            active_canonical = json.dumps(active_parsed, sort_keys=True)
    except Exception:
        active_parsed = None

    for _, data, acc_id in loaded_records:
        raw_a = data.get("raw_auth") if isinstance(data.get("raw_auth"), dict) else {}
        auth_obj = data.get("auth") if isinstance(data.get("auth"), dict) else None
        token = data.get("token") or data.get("OPENAI_API_KEY") or data.get("accessToken")
        api_key = raw_a.get("apiKey") or data.get("apiKey")
        auth_id = raw_a.get("authId") or data.get("authId")
        email_val = data.get("email")

        matched = False
        if api_key and str(api_key) in active_content:
            matched = True
        elif auth_id and str(auth_id) in active_content:
            matched = True
        elif token and str(token) in active_content:
            matched = True
        elif active_canonical is not None and raw_a and json.dumps(raw_a, sort_keys=True) == active_canonical:
            matched = True
        elif active_canonical is not None and auth_obj and json.dumps(auth_obj, sort_keys=True) == active_canonical:
            matched = True
        elif email_val and f'"{email_val}"' in active_content:
            matched = True

        if matched:
            return acc_id, str(email_val or acc_id)

    return None, None


def get_platform_accounts(platform: str) -> Dict[str, Any]:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return {"accounts": [], "active_email": None, "count": 0}

    accounts = []
    pool_dir: Path = cfg["pool_dir"]
    auth_path: Path = cfg["auth_path"]

    # Read current active credential file (for Claude, fallback read-only to legacy probe path if needed)
    active_content = None
    if auth_path.is_file():
        try:
            active_content = auth_path.read_text(encoding="utf-8")
        except OSError:
            pass
    elif cfg.get("legacy_probe_path") and Path(cfg["legacy_probe_path"]).is_file():
        try:
            active_content = Path(cfg["legacy_probe_path"]).read_text(encoding="utf-8")
        except OSError:
            pass

    loaded_records: List[Tuple[Path, Dict[str, Any], str]] = []
    if pool_dir.is_dir():
        for f in sorted(pool_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                acc_id = str(data.get("id") or f.stem)
                loaded_records.append((f, data, acc_id))
            except Exception as e:
                logger.warning("Error reading account file %s: %s", f, e)

    matched_acc_id, active_id = _find_active_account(loaded_records, active_content)

    for f, data, acc_id in loaded_records:
        try:
            is_active = matched_acc_id is not None and acc_id == matched_acc_id

            # "Added to the system" time: recorded on save, backfilled once for legacy
            # files (best available guess) so it stays stable afterwards.
            added_ts = data.get("added_at") or data.get("created_at")
            if not added_ts:
                added_ts = data.get("updated_at") or int(f.stat().st_mtime)
                try:
                    data["added_at"] = int(float(added_ts))
                    _atomic_write_json_secure(f, data)
                except Exception:
                    pass

            quota = dict(data.get("quota") or {})
            usage = data.get("cursor_usage") if isinstance(data.get("cursor_usage"), dict) else {}
            plan_usage = usage.get("planUsage") if isinstance(usage.get("planUsage"), dict) else None
            if plan_usage or usage.get("billingCycleEnd"):
                cursor = dict(quota.get("cursor") or {})
                if plan_usage:
                    for src, dst in (
                        ("totalSpend", "total_spend_cents"),
                        ("limit", "limit_cents"),
                        ("includedSpend", "included_spend_cents"),
                        ("bonusSpend", "bonus_spend_cents"),
                    ):
                        if plan_usage.get(src) is not None:
                            cursor[dst] = plan_usage[src]
                stored = data.get("quota") if isinstance(data.get("quota"), dict) else {}
                stored_cursor = stored.get("cursor") if isinstance(stored.get("cursor"), dict) else {}
                for key in ("auto_spend_cents", "api_spend_cents"):
                    if stored_cursor.get(key) is not None:
                        cursor[key] = stored_cursor[key]
                cycle_end = usage.get("billingCycleEnd")
                if cycle_end:
                    try:
                        ms = int(cycle_end)
                        if ms < 10_000_000_000:
                            ms *= 1000
                        cursor["reset_time"] = time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000)
                        )
                    except (TypeError, ValueError, OSError):
                        pass
                quota["cursor"] = cursor

            accounts.append({
                "id": acc_id,
                "email": data.get("email", acc_id),
                "alias": data.get("alias", ""),
                "enabled": data.get("enabled", True),
                "is_active": is_active,
                "plan": data.get("plan") or "",
                "tier": data.get("tier") or data.get("plan") or "",
                "auth_mode": data.get("auth_mode") or "",
                "quota": quota,
                "added_at": format_added_at(added_ts),
                "updated_at": data.get("updated_at") or int(f.stat().st_mtime),
            })
        except Exception as e:
            logger.warning("Error processing account file %s: %s", f, e)

    from .process import list_agent_processes

    procs = list_agent_processes(platform)
    return {
        "accounts": accounts,
        "active_email": active_id,
        "count": len(accounts),
        "running_procs_count": len(procs),
        "running_procs": procs,
    }


def switch_platform_account(
    platform: str,
    email_or_id: str,
    clean_old_proc: bool = True,
) -> tuple[bool, str, Dict[str, Any]]:
    """Switch the active credentials for a given platform (cursor, codex, claude, grok).

    Uses ``SwitchingTransaction`` for atomic 0o600 writes with backup and automatic
    compensating rollback on failure. For Claude, credentials are written strictly to
    ``~/.claude/.credentials.json`` without touching ``~/.claude.json`` app settings.
    """
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}", {}

    pool_dir: Path = cfg["pool_dir"]
    auth_path: Path = cfg["auth_path"]

    target_file = None
    target_data = None
    if pool_dir.is_dir():
        for f in sorted(pool_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("email") == email_or_id or data.get("id") == email_or_id or f.stem == email_or_id:
                    target_file = f
                    target_data = data
                    break
            except Exception:
                continue

    if not target_file or not target_data:
        return False, f"未找到平台 {platform} 的账号: {email_or_id}", {}

    target_email = target_data.get("email") or email_or_id
    detail: Dict[str, Any] = {"active_email": target_email, "platform": platform}

    # If cursor with crsr_ key, exchange for fresh token if possible
    if platform == "cursor":
        try:
            raw_a = target_data.get("raw_auth") if isinstance(target_data.get("raw_auth"), dict) else {}
            api_key = str(raw_a.get("apiKey") or target_data.get("apiKey") or "")
            if api_key.startswith("crsr_"):
                from .cursor_login import exchange_api_key

                fresh_access, fresh_refresh, _err = exchange_api_key(api_key)
                if fresh_access:
                    raw_a["accessToken"] = fresh_access
                    if fresh_refresh:
                        raw_a["refreshToken"] = fresh_refresh
                    target_data["raw_auth"] = raw_a
                    target_data["token"] = fresh_access
                    _atomic_write_json_secure(target_file, target_data)
        except Exception as exc:
            logger.warning("Cursor token exchange on switch failed: %s", exc)

    # Prepare payload content
    raw = target_data.get("raw_auth") or target_data.get("auth") or target_data.get("token")
    if isinstance(raw, dict):
        content = json.dumps(raw, indent=2, ensure_ascii=False) + "\n"
    elif isinstance(raw, str):
        content = raw if raw.endswith("\n") else raw + "\n"
    else:
        content = json.dumps(target_data, indent=2, ensure_ascii=False) + "\n"

    def _clean_proc_hook() -> Dict[str, Any]:
        from .process import kill_agent_processes

        kres = kill_agent_processes(platform, only_stuck=False)
        if kres.get("killed_count", 0) > 0:
            # Grace period for file handles to be released only when processes were killed
            time.sleep(0.4)
        return kres

    backup_dir = DATA_DIR / f"{platform}_backups"
    txn = SwitchingTransaction(
        platform_id=platform,
        target_path=target_file,
        active_token_path=auth_path,
        backup_dir=backup_dir,
        backup_prefix=f"{platform}_auth_backup",
    )
    ok, txn_msg, backup_path, cleanup_info = txn.execute(
        content,
        clean_proc_fn=_clean_proc_hook if clean_old_proc else None,
        clean_before_write=True,
        publish_event=False,  # Driver publishes account_switched cleanly
        mode=0o600,
    )

    killed_count = (cleanup_info or {}).get("killed_count", 0)
    detail["killed_count"] = killed_count
    if backup_path:
        detail["backup_file"] = str(backup_path)

    if not ok:
        return False, f"切换 {platform} 失败: {txn_msg}", detail

    # Update metadata
    target_data["last_switched"] = datetime.now(timezone.utc).isoformat()
    try:
        _atomic_write_json_secure(target_file, target_data)
    except OSError:
        pass

    try:
        from .store import append_history

        append_history(
            "switch_account",
            target_email,
            "success",
            f"Switched {platform} (Killed {killed_count} {platform} ACP workers)",
        )
    except Exception:
        pass

    msg = f"已切换到 {target_email}。请在 T3 继续或新建会话（已清理 {killed_count} 个旧 ACP）。"
    return True, msg, detail


def rollback_platform_account(
    platform: str,
    clean_old_proc: bool = True,
) -> tuple[bool, str, Dict[str, Any]]:
    """Roll back active credentials for a platform to the latest backup."""
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}", {}

    backup_dir = DATA_DIR / f"{platform}_backups"
    backups = sorted(backup_dir.glob(f"{platform}_auth_backup_*.json"), reverse=True) if backup_dir.is_dir() else []
    if not backups:
        return False, f"没有可用的 {cfg.get('title', platform)} 历史备份凭证", {}

    target_backup = backups[0]
    auth_path: Path = cfg["auth_path"]

    killed_count = 0
    if clean_old_proc:
        from .process import kill_agent_processes

        kres = kill_agent_processes(platform, only_stuck=False)
        killed_count = kres.get("killed_count", 0)
        if killed_count > 0:
            time.sleep(0.4)

    try:
        backup_content = target_backup.read_text(encoding="utf-8")
        _atomic_write_text_secure(auth_path, backup_content)

        # Detect active email from restored backup
        accounts_data = get_platform_accounts(platform)
        active_email = accounts_data.get("active_email") or ""

        try:
            from .store import append_history

            append_history(
                "rollback_account",
                active_email or platform,
                "success",
                f"Rolled back {platform} to {target_backup.name}",
            )
        except Exception:
            pass

        msg = f"已成功回滚至备份凭证: {target_backup.name} (清理了 {killed_count} 个旧 ACP)"
        return True, msg, {"active_email": active_email, "killed_count": killed_count}
    except Exception as e:
        return False, f"回滚凭证失败: {e}", {}


def extract_identity(data_obj: Any, platform: str) -> tuple[str, str]:
    """Pull a display id and optional name out of a token, JWT, or JSON credential."""
    email = None
    alias = ""
    raw = data_obj

    if isinstance(raw, str):
        raw_str = raw.strip()
        if raw_str.startswith("{") and raw_str.endswith("}"):
            try:
                return extract_identity(json.loads(raw_str), platform)
            except Exception:
                pass
        parts = raw_str.split(".")
        if len(parts) >= 2:
            try:
                padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8", errors="ignore"))
                email = (
                    payload.get("email")
                    or payload.get("preferred_username")
                    or payload.get("sub")
                    or payload.get("user_id")
                )
                name = payload.get("name") or payload.get("nickname") or ""
                if name:
                    alias = name
            except Exception:
                pass
        if not email:
            if len(raw_str) > 20:
                email = f"{platform}_{raw_str[:8]}...{raw_str[-4:]}"
            else:
                email = f"{platform}_{raw_str}"
    elif isinstance(raw, dict):
        email = raw.get("email") or raw.get("sub") or raw.get("user_id") or raw.get("username")
        alias = raw.get("alias") or raw.get("name") or ""
        token = raw.get("token") or raw.get("accessToken") or raw.get("OPENAI_API_KEY")
        if not email and isinstance(token, str):
            email, nested_alias = extract_identity(token, platform)
            if not alias:
                alias = nested_alias

    if not email:
        email = f"{platform}-{int(time.time())}"
    return str(email), str(alias)


def _credential_fingerprint(data: dict) -> str:
    raw = data.get("raw_auth")
    if isinstance(raw, dict):
        raw = raw.get("accessToken") or raw.get("token") or raw.get("apiKey") or raw.get("refreshToken") or ""
    if not isinstance(raw, str) or not raw.strip():
        raw = data.get("token") or ""
    return raw.strip()


def add_platform_account(platform: str, data: dict) -> tuple[bool, str]:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}"

    pool_dir: Path = cfg["pool_dir"]
    pool_dir.mkdir(parents=True, exist_ok=True)
    raw = data.get("raw_auth") or data.get("token") or data
    auto_email, auto_alias = extract_identity(raw, platform)

    email = data.get("email") or auto_email
    alias = data.get("alias") or auto_alias
    fingerprint = _credential_fingerprint(data)
    if fingerprint:
        for existing in pool_dir.glob("*.json"):
            try:
                old = json.loads(existing.read_text(encoding="utf-8"))
            except Exception:
                continue
            if _credential_fingerprint(old) == fingerprint:
                shown = old.get("email") or email
                return True, f"账号已在号池中：{shown}"

    acc_id = f"{time.time_ns()}_{secrets.token_hex(3)}"
    data["id"] = acc_id
    data["email"] = email
    if alias:
        data["alias"] = alias
    now_ts = int(time.time())
    data["updated_at"] = now_ts
    data.setdefault("added_at", now_ts)

    fpath = pool_dir / f"{acc_id}.json"
    try:
        _atomic_write_json_secure(fpath, data)
        return True, f"已录入 {email}"
    except Exception as e:
        return False, str(e)


def update_platform_account(platform: str, email_or_id: str, updates: dict) -> tuple[bool, str]:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}"
    pool_dir: Path = cfg["pool_dir"]
    if not pool_dir.is_dir():
        return False, "Account not found"
    for f in pool_dir.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("email") == email_or_id or data.get("id") == email_or_id or f.stem == email_or_id:
                data.update(updates)
                data["updated_at"] = int(time.time())
                _atomic_write_json_secure(f, data)
                return True, "Account updated successfully"
        except Exception:
            continue
    return False, "Account not found"


def delete_platform_account(platform: str, email_or_id: str) -> tuple[bool, str]:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}"
    pool_dir: Path = cfg["pool_dir"]
    if not pool_dir.is_dir():
        return False, "Account not found"
    for f in pool_dir.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("email") == email_or_id or data.get("id") == email_or_id or f.stem == email_or_id:
                f.unlink(missing_ok=True)
                return True, "Account deleted successfully"
        except Exception:
            continue
    return False, "Account not found"


def delete_platform_accounts(platform: str, emails: list) -> tuple[int, str]:
    count = 0
    for email in emails or []:
        ok, _ = delete_platform_account(platform, str(email))
        if ok:
            count += 1
    return count, f"已删除 {count} 个账号"


def set_platform_accounts_enabled(platform: str, emails: list, enabled: bool) -> tuple[int, str]:
    count = 0
    for email in emails or []:
        ok, _ = update_platform_account(platform, str(email), {"enabled": bool(enabled)})
        if ok:
            count += 1
    action = "启用" if enabled else "停用"
    return count, f"已{action} {count} 个账号"


def export_platform_accounts(platform: str, emails: list | None = None) -> dict:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return {"ok": False, "error": f"未知智能体 {platform}", "accounts": [], "count": 0}
    pool_dir: Path = cfg["pool_dir"]
    if not pool_dir.is_dir():
        return {"ok": True, "count": 0, "accounts": []}
    wanted = {str(item) for item in emails} if emails else None
    accounts = []
    for path in sorted(pool_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        identity = {str(data.get("email") or ""), str(data.get("id") or ""), path.stem}
        if wanted is not None and not (identity & wanted):
            continue
        accounts.append(data)
    return {"ok": True, "count": len(accounts), "accounts": accounts}


def probe_local_platform_auth(platform: str) -> tuple[bool, str]:
    cfg = PLATFORMS.get(platform)
    if not cfg:
        return False, f"Unknown platform: {platform}"
    auth_path: Path = cfg["auth_path"]
    probe_path = auth_path
    if not probe_path.is_file() and cfg.get("legacy_probe_path"):
        legacy = Path(cfg["legacy_probe_path"])
        if legacy.is_file():
            probe_path = legacy
    if not probe_path.is_file():
        return False, f"本地未检测到 {cfg['title']} 活跃认证文件 ({auth_path})"
    try:
        content = probe_path.read_text(encoding="utf-8")
        parsed = json.loads(content)
        # For legacy ~/.claude.json, extract only auth section instead of full app config
        if platform == "claude" and probe_path != auth_path and isinstance(parsed, dict):
            auth_only: Dict[str, Any] = {}
            for key in ("claudeAiOauth", "oauthAccount", "primaryApiKey", "accessToken", "token"):
                if key in parsed:
                    auth_only[key] = parsed[key]
            if not auth_only:
                return False, f"本地 {probe_path} 中未检测到 Claude OAuth 认证字段"
            parsed = auth_only

        token = ""
        if isinstance(parsed, dict):
            nested_oauth = parsed.get("claudeAiOauth") if isinstance(parsed.get("claudeAiOauth"), dict) else {}
            token = (
                parsed.get("accessToken")
                or nested_oauth.get("accessToken")
                or parsed.get("token")
                or parsed.get("OPENAI_API_KEY")
                or parsed.get("apiKey")
                or ""
            )
        ok, msg = add_platform_account(
            platform,
            {
                "alias": f"本机当前会话 ({cfg['title']})",
                "raw_auth": parsed,
                "token": token or content[:80],
            },
        )
        return ok, msg
    except Exception as e:
        return False, f"解析本地凭据失败: {e}"
