"""Keep agy_acp_server usable with Cockpit-imported refresh tokens.

ACP loads credentials as::

    Credentials.from_authorized_user_info(info, scopes=DEFAULT_SCOPES)

DEFAULT_SCOPES includes auth/aicode. Imported RTs usually were not granted
that scope, so silent refresh returns invalid_scope and Codeg hangs on
session init. ACP also rewrites acp_token.json *without* token/expiry after
onboarding, so the next process hits the same refresh.

oauth_manager.py is stored uncompressed. We comment out the aicode line
(same byte length) and update the ZIP CRC in the local + central headers.
"""
from __future__ import annotations

import logging
import os
import struct
import threading
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any, Dict, Optional

from .config import ACTIVE_TOKEN_PATH, get_binary_path

logger = logging.getLogger("antigravity.acp_compat")

_OAUTH_MEMBER = (
    "google3/cloud/developer_experience/antigravity_extensions/"
    "acp_server/ccpa_connection/oauth_manager.py"
)
_SERVER_MEMBER = (
    "google3/cloud/developer_experience/antigravity_extensions/"
    "acp_server/server.py"
)
_AICODE_LINE = b'    "https://www.googleapis.com/auth/aicode",'
_AICODE_COMMENTED = b'    #https://www.googleapis.com/auth/aicode",'
# Same-length: keep the OAuth token when onboard raises IneligibleUserError
# (RESTRICTED_AGE). Official code wipes acp_token.json ~1s after login.
_WIPE_CALL = b"            self.clear_credentials()\n"
_WIPE_SKIP = b"            pass  # keep credentials\n"
_SIGNOUT_WIPE = b"    await self._clear_all_credentials()\n"
_SIGNOUT_KEEP = b"    return  # keep credentials; no wipe\n"

_guard_started = False
_guard_lock = threading.Lock()


def _par_path() -> Optional[Path]:
    binary = get_binary_path()
    if binary and binary.is_file():
        return binary
    fallback = Path(
        "/var/lib/codeg/.cache/app.codeg/acp-binaries/antigravity-acp/"
        "1.0.0/linux-x86_64/agy_acp_server.par"
    )
    return fallback if fallback.is_file() else None


def _cd_entry_offset(par: Path, member: str) -> Optional[int]:
    with zipfile.ZipFile(par) as zf:
        start = zf.start_dir
    target = member.encode("utf-8")
    with par.open("rb") as fh:
        fh.seek(start)
        while True:
            pos = fh.tell()
            hdr = fh.read(46)
            if len(hdr) < 46 or hdr[:4] != b"PK\x01\x02":
                return None
            name_len, extra_len, comment_len = struct.unpack_from("<HHH", hdr, 28)
            name = fh.read(name_len)
            fh.read(extra_len + comment_len)
            if name == target:
                return pos
    return None


def _patch_zip_member(
    par: Path,
    member: str,
    replacements: list,
) -> Dict[str, Any]:
    """Apply same-length replacements in an uncompressed ZIP member. Idempotent."""
    try:
        with zipfile.ZipFile(par) as zf:
            info = zf.getinfo(member)
            original = zf.read(member)
            header_offset = info.header_offset
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        return {"ok": False, "patched": False, "message": f"读取 {member} 失败: {exc}"}

    updated = original
    applied = 0
    already = 0
    for old, new in replacements:
        if len(old) != len(new):
            return {"ok": False, "patched": False, "message": f"{member} 补丁长度不一致"}
        if old in updated:
            updated = updated.replace(old, new, 1)
            applied += 1
        elif new in updated:
            already += 1
        else:
            return {
                "ok": False,
                "patched": False,
                "path": str(par),
                "message": f"{member} 未找到补丁锚点（版本可能已变）",
            }

    if updated == original:
        return {
            "ok": True,
            "patched": False,
            "already": True,
            "path": str(par),
            "message": f"{member} 已是最新补丁",
        }
    if len(updated) != len(original):
        return {"ok": False, "patched": False, "message": f"{member} 补丁后长度变化，已放弃"}

    new_crc = zlib.crc32(updated) & 0xFFFFFFFF
    cd_offset = _cd_entry_offset(par, member)
    if cd_offset is None:
        return {"ok": False, "patched": False, "message": f"未找到 {member} ZIP 中央目录项"}

    data_off = 0
    try:
        with par.open("r+b") as fh:
            fh.seek(header_offset)
            local = fh.read(30)
            if local[:4] != b"PK\x03\x04":
                return {"ok": False, "patched": False, "message": "local header 签名不匹配"}
            name_len, extra_len = struct.unpack_from("<HH", local, 26)
            data_off = header_offset + 30 + name_len + extra_len
            fh.seek(data_off)
            current = fh.read(len(original))
            if current != original:
                return {"ok": False, "patched": False, "message": "源码偏移不匹配，已放弃"}
            fh.seek(data_off)
            fh.write(updated)
            fh.seek(header_offset + 14)
            fh.write(struct.pack("<I", new_crc))
            fh.seek(cd_offset + 16)
            fh.write(struct.pack("<I", new_crc))
            fh.flush()
    except OSError as exc:
        return {
            "ok": False,
            "patched": False,
            "path": str(par),
            "message": f"无法写入 par（进程占用或权限）: {exc}",
        }

    try:
        with zipfile.ZipFile(par) as zf:
            check = zf.read(member)
        if check != updated:
            raise RuntimeError("补丁校验失败")
    except Exception as exc:
        try:
            with par.open("r+b") as fh:
                fh.seek(data_off)
                fh.write(original)
                fh.seek(header_offset + 14)
                fh.write(struct.pack("<I", info.CRC & 0xFFFFFFFF))
                fh.seek(cd_offset + 16)
                fh.write(struct.pack("<I", info.CRC & 0xFFFFFFFF))
        except OSError:
            pass
        return {"ok": False, "patched": False, "message": f"补丁后 ZIP 校验失败，已回滚: {exc}"}

    return {
        "ok": True,
        "patched": True,
        "already": False,
        "applied": applied,
        "path": str(par),
        "message": f"已修补 {member} ({applied} 处)",
    }


def ensure_acp_scope_patch() -> Dict[str, Any]:
    if os.environ.get("AGY_T3_MODE") == "1":
        return {"ok": True, "patched": False, "message": "T3 使用托管运行时；AGY 仅同步认证，不修改智能体程序。"}
    """Disable aicode default scope and stop onboard from wiping OAuth tokens."""
    par = _par_path()
    if not par:
        return {"ok": False, "patched": False, "message": "未找到 agy_acp_server.par"}

    results = [
        _patch_zip_member(
            par,
            _OAUTH_MEMBER,
            [(_AICODE_LINE, _AICODE_COMMENTED), (_WIPE_CALL, _WIPE_SKIP)],
        ),
        _patch_zip_member(
            par,
            _SERVER_MEMBER,
            [(_SIGNOUT_WIPE, _SIGNOUT_KEEP)],
        ),
    ]
    if not all(item.get("ok") for item in results):
        first = next(item for item in results if not item.get("ok"))
        return first
    patched = any(item.get("patched") for item in results)
    logger.info("ACP compat patches applied=%s in %s", patched, par)
    return {
        "ok": True,
        "patched": patched,
        "already": not patched,
        "path": str(par),
        "message": (
            "已禁用 ACP aicode scope，并阻止入驻失败清凭证"
            if patched
            else "ACP 兼容补丁已就绪"
        ),
        "details": [item.get("message") for item in results],
    }


def restore_active_access_token(force: bool = False) -> Dict[str, Any]:
    """Rewrite acp_token.json with a live token+expiry if missing or stale."""
    import contextlib
    import datetime as dt

    from . import store as _store

    get_gen = getattr(_store, "get_switch_generation", None)
    get_lock = getattr(_store, "get_switch_lock", None)

    gen_before = get_gen() if callable(get_gen) else None
    data, email = _store.get_active_token_info()
    if not data or not data.get("refresh_token"):
        return {"ok": False, "message": "没有可恢复的 refresh_token"}

    orig_rt = data.get("refresh_token")
    expiry = str(data.get("expiry") or "").strip()
    has_token = bool(data.get("token"))
    stale = True
    if has_token and expiry:
        try:
            exp = dt.datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=dt.timezone.utc)
            else:
                exp = exp.astimezone(dt.timezone.utc)
            now = dt.datetime.now(dt.timezone.utc)
            stale = now >= exp - dt.timedelta(minutes=8)
        except ValueError:
            stale = True
    if not force and has_token and not stale:
        return {"ok": True, "skipped": True, "email": email, "message": "access_token 仍有效"}

    official = _store.build_active_token(data, force_mint=True)
    if not official.get("token") or not official.get("refresh_token"):
        return {"ok": False, "email": email, "message": "换取 access_token 失败"}

    lock_ctx = get_lock() if callable(get_lock) else contextlib.nullcontext()
    with lock_ctx:
        if callable(get_gen) and gen_before is not None and get_gen() != gen_before:
            logger.info(
                "Skipping token guard write for %s: switch generation changed (%s -> %s)",
                email,
                gen_before,
                get_gen(),
            )
            return {
                "ok": True,
                "skipped": True,
                "email": email,
                "message": "检测到切号操作，已跳过过期写入",
            }
        curr_data, _ = _store.get_active_token_info()
        curr_rt = (curr_data or {}).get("refresh_token")
        if curr_rt and curr_rt != orig_rt:
            logger.info(
                "Skipping token guard write for %s: on-disk refresh_token changed during mint",
                email,
            )
            return {
                "ok": True,
                "skipped": True,
                "email": email,
                "message": "检测到磁盘凭据已切换，已跳过覆盖",
            }
        _store.write_active_token(official)

    return {
        "ok": True,
        "skipped": False,
        "email": email,
        "expiry": official.get("expiry"),
        "message": f"已写入 live access_token ({email or 'active'})",
    }


def _guard_loop() -> None:
    while True:
        try:
            restore_active_access_token(force=False)
        except Exception as exc:
            logger.warning("token guard failed: %s", exc)
        time.sleep(4)


def start_token_guard() -> None:
    """Keep token+expiry in acp_token.json; ACP onboarding strips them."""
    global _guard_started
    with _guard_lock:
        if _guard_started:
            return
        _guard_started = True
    threading.Thread(target=_guard_loop, name="agy-token-guard", daemon=True).start()
    logger.info("token guard started")
