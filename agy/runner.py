"""Official Google Antigravity Binary Runner & Callback Relayer Engine."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .config import (
    ACTIVE_TOKEN_PATH,
    BACKUPS_DIR,
    SETTINGS_PATH,
    get_binary_path,
    get_builtin_token_mirror_dirs,
    get_proxy_opener,
    get_now_shanghai,
    ensure_env,
)
from .core.atomic_fs import atomic_write_json
from .core.events import publish
from .store import save_account_to_pool

logger = logging.getLogger("agy.runner")

_lock = threading.Lock()
_state: Dict[str, Any] = {
    "status": "idle",
    "authUrl": None,
    "redirectPort": None,
    "error": None,
    "proc": None,
    "log": "",
    "lastAction": None,
    "lastActionMsg": None,
    # login session guards (prevent old-token false success / pool resurrection)
    "loginId": 0,
    "stashedRefresh": None,
    "stashPath": None,
    "loginStartedAt": 0.0,
    "autoRestoreStash": False,
    "importedEmail": None,
    "isolatedDir": None,
    "snapshottedLoginId": 0,
    "readyEvent": None,
}

_harvest_lock = threading.Lock()


def _close_proc_pipes(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _cleanup_isolated_dir(path_str: Optional[str]) -> None:
    if not path_str:
        return
    try:
        shutil.rmtree(path_str, ignore_errors=True)
    except Exception:
        pass


def _create_isolated_home() -> Tuple[Path, Path]:
    """Create an isolated temporary HOME/GEMINI_HOME so live active tokens are never touched."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="agy_oauth_"))
    try:
        os.chmod(tmp_dir, 0o700)
    except OSError:
        pass
    gemini_home = tmp_dir / ".gemini"
    acp_dir = gemini_home / "antigravity-acp"
    acp_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(gemini_home, 0o700)
        os.chmod(acp_dir, 0o700)
    except OSError:
        pass
    target_settings = acp_dir / "settings.json"
    if SETTINGS_PATH.is_file():
        try:
            shutil.copy2(SETTINGS_PATH, target_settings)
        except OSError:
            atomic_write_json(target_settings, {"auth": {"type": "oauth-personal"}}, indent=2)
    else:
        atomic_write_json(target_settings, {"auth": {"type": "oauth-personal"}}, indent=2)
    return tmp_dir, gemini_home


def reset_login_ready_event() -> threading.Event:
    """Create and arm a fresh readiness event before spawning start_login()."""
    ev = threading.Event()
    with _lock:
        _state["readyEvent"] = ev
    return ev


def wait_for_login_ready(timeout: float = 8.0, event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """Wait until authUrl is captured, an error occurs, or the helper exits."""
    ev = event
    if ev is None:
        with _lock:
            ev = _state.get("readyEvent")
    if isinstance(ev, threading.Event):
        ev.wait(timeout=max(0.1, float(timeout)))
    return get_runner_state()


def _signal_ready(ev: Optional[threading.Event] = None) -> None:
    target = ev
    if target is None:
        with _lock:
            target = _state.get("readyEvent")
    if isinstance(target, threading.Event):
        target.set()


def get_runner_state() -> Dict[str, Any]:
    with _lock:
        return {
            "status": _state["status"],
            "authUrl": _state["authUrl"],
            "redirectPort": _state["redirectPort"],
            "error": _state["error"],
            "lastAction": _state["lastAction"],
            "lastActionMsg": _state["lastActionMsg"],
            "loginId": _state.get("loginId") or 0,
            "importedEmail": _state.get("importedEmail"),
            "hasStash": bool(_state.get("stashPath") and Path(str(_state["stashPath"])).is_file())
            or ACTIVE_TOKEN_PATH.with_suffix(".login-bak").is_file(),
        }


def _token_refresh(path: Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        rt = data.get("refresh_token")
        return str(rt) if rt else None
    except Exception:
        return None


def _iter_token_paths(isolated_dir: Optional[str] = None):
    """Yield token paths for the current login session (isolated temp dir when active)."""
    seen = set()
    if isolated_dir:
        base = Path(isolated_dir)
        for path in (
            base / ".gemini" / "antigravity-acp" / "acp_token.json",
            base / "antigravity-acp" / "acp_token.json",
        ):
            key = str(path)
            if key not in seen:
                seen.add(key)
                yield path
        return

    for folder in get_builtin_token_mirror_dirs():
        path = folder / "acp_token.json"
        key = str(path)
        if key not in seen:
            seen.add(key)
            yield path
    key = str(ACTIVE_TOKEN_PATH)
    if key not in seen:
        yield ACTIVE_TOKEN_PATH


def _read_fresh_oauth_token(started_at: float, isolated_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Newest token written after this login began."""
    if not started_at:
        return None
    best: Optional[Dict[str, Any]] = None
    best_mtime = -1.0
    for path in _iter_token_paths(isolated_dir):
        if not path.is_file():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if started_at and mtime + 1.0 < started_at:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or not data.get("refresh_token"):
            continue
        if mtime >= best_mtime:
            best = data
            best_mtime = mtime
    return best


def _is_fresh_login_token(stashed_rt: Optional[str], started_at: float) -> bool:
    """True when a token file was written after this login session began."""
    del stashed_rt  # same refresh_token is valid when re-authing a deleted account
    with _lock:
        isolated_dir = _state.get("isolatedDir")
    return _read_fresh_oauth_token(started_at, isolated_dir) is not None


def _snapshot_oauth_token(data: Dict[str, Any]) -> Path:
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = get_now_shanghai().strftime("%Y%m%d%H%M%S")
    snap = BACKUPS_DIR / f"acp_token.json.bak-oauth-{ts}"
    atomic_write_json(snap, data, indent=2, mode=0o600)
    return snap


def try_import_fresh_login_token() -> Tuple[bool, str]:
    """Snapshot + import a freshly written OAuth token into the pool.

    Must run as soon as the file appears: official ACP wipes acp_token.json
    if onboard fails (e.g. RESTRICTED_AGE) about 1–2s after Authentication complete.
    """
    with _lock:
        if _state.get("status") == "ok" and _state.get("importedEmail"):
            return True, str(_state["importedEmail"])
        started_at = float(_state.get("loginStartedAt") or 0)
        login_id = _state.get("loginId")
        isolated_dir = _state.get("isolatedDir")

    data = _read_fresh_oauth_token(started_at, isolated_dir)
    if not data:
        return False, ""

    with _harvest_lock:
        with _lock:
            if _state.get("status") == "ok" and _state.get("importedEmail"):
                return True, str(_state["importedEmail"])
            if _state.get("loginId") != login_id:
                return False, ""
            need_snapshot = _state.get("snapshottedLoginId") != login_id
            if need_snapshot:
                _state["snapshottedLoginId"] = login_id

        if need_snapshot:
            try:
                _snapshot_oauth_token(data)
            except OSError as exc:
                logger.warning("oauth token snapshot failed: %s", exc)

        try:
            _valid, email, diag = save_account_to_pool(data)
        except Exception as exc:
            err_msg = f"写入号池失败: {exc}"
            logger.exception("save_account_to_pool failed during OAuth harvest")
            with _lock:
                if _state.get("loginId") == login_id:
                    _state["error"] = err_msg
                    _state["lastActionMsg"] = err_msg
            return False, ""

        if not email:
            detail = ""
            if isinstance(diag, dict):
                detail = str(diag.get("error") or diag.get("status_text") or "").strip()
            err_msg = f"写入号池失败: {detail or '未能获取账号邮箱'}"
            with _lock:
                if _state.get("loginId") == login_id:
                    _state["error"] = err_msg
                    _state["lastActionMsg"] = err_msg
            return False, ""

        cleanup_dir: Optional[str] = None
        ev: Optional[threading.Event] = None
        with _lock:
            if _state.get("loginId") == login_id:
                _state["status"] = "ok"
                _state["error"] = None
                _state["importedEmail"] = email
                _state["lastActionMsg"] = f"Google OAuth 授权完成，{email} 已写入号池"
                cleanup_dir = _state.get("isolatedDir")
                _state["isolatedDir"] = None
                ev = _state.get("readyEvent")

        publish("account_imported", {"platform": "antigravity", "email": email})
        _signal_ready(ev)
        stop_login(cleanup_dir_override=cleanup_dir)
        return True, email


def wait_for_login_import(timeout: float = 15.0) -> Tuple[bool, str]:
    """Poll until the new OAuth token is imported, or timeout."""
    deadline = time.time() + max(0.5, float(timeout))
    last_email = ""
    while time.time() < deadline:
        ok, email = try_import_fresh_login_token()
        if ok and email:
            return True, email
        last_email = email or last_email
        time.sleep(0.08)
    with _harvest_lock:
        with _lock:
            if _state.get("importedEmail"):
                return True, str(_state["importedEmail"])
    return False, last_email


def stop_login(cleanup_dir_override: Optional[str] = None) -> None:
    with _lock:
        p = _state.get("proc")
        _state["proc"] = None
        iso_dir = _state.get("isolatedDir")
        _state["isolatedDir"] = None
    if p is not None:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGTERM)
            except OSError:
                pass
            try:
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except OSError:
                    pass
                try:
                    p.wait(timeout=1)
                except Exception:
                    pass
        _close_proc_pipes(p)
    _cleanup_isolated_dir(iso_dir)
    if cleanup_dir_override and cleanup_dir_override != iso_dir:
        _cleanup_isolated_dir(cleanup_dir_override)


def cancel_login(restore: bool = False) -> Dict[str, Any]:
    """Cancel an in-progress OAuth login, stop helper, clean up temp dir."""
    stop_login()
    bak = ACTIVE_TOKEN_PATH.with_suffix(".login-bak")
    restored = False
    if restore and bak.is_file() and not ACTIVE_TOKEN_PATH.is_file():
        try:
            bak.rename(ACTIVE_TOKEN_PATH)
            restored = True
        except OSError as exc:
            return {"ok": False, "restored": False, "error": f"还原失败: {exc}", "message": f"还原失败: {exc}"}
    with _lock:
        _state["loginId"] = int(_state.get("loginId") or 0) + 1
        _state["status"] = "idle"
        _state["authUrl"] = None
        _state["redirectPort"] = None
        _state["error"] = None
        _state["lastAction"] = "login_cancel"
        _state["lastActionMsg"] = (
            "已取消添加账号" + ("，并还原了之前的 active 凭证" if restored else "（未影响当前在线账号）")
        )
        msg = _state["lastActionMsg"]
        ev = _state.get("readyEvent")
    _signal_ready(ev)
    return {"ok": True, "restored": restored, "message": msg}


def start_login(
    force: bool = True,
    restore_on_fail: bool = False,
    ready_event: Optional[threading.Event] = None,
):
    """Launch official agy_acp_server in an isolated temp GEMINI_HOME and capture OAuth authUrl.

    Running in an isolated temporary directory guarantees live active tokens and
    mirrors are never moved, deleted, or disturbed while adding a new account.
    """
    del force  # isolated temp dir always starts clean without touching live tokens
    stop_login()

    ev = ready_event if isinstance(ready_event, threading.Event) else reset_login_ready_event()
    bin_path = get_binary_path()
    if not bin_path or not bin_path.is_file():
        with _lock:
            _state.update(
                status="error",
                error=f"未找到 agy_acp_server 官方二进制程序 ({bin_path})",
                authUrl=None,
                redirectPort=None,
                readyEvent=ev,
            )
        _signal_ready(ev)
        return

    ensure_env()
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    started_at = time.time()

    try:
        tmp_dir, gemini_home = _create_isolated_home()
    except OSError as exc:
        with _lock:
            _state.update(
                status="error",
                error=f"无法创建隔离登录目录: {exc}",
                authUrl=None,
                redirectPort=None,
                readyEvent=ev,
            )
        _signal_ready(ev)
        return

    with _lock:
        login_id = int(_state.get("loginId") or 0) + 1
        _state.update(
            status="starting",
            authUrl=None,
            redirectPort=None,
            error=None,
            log="",
            lastAction="login_start",
            lastActionMsg="已在隔离临时环境启动 OAuth 登录助手（不会影响当前活跃账号）...",
            loginId=login_id,
            stashedRefresh=None,
            stashPath=None,
            loginStartedAt=started_at,
            autoRestoreStash=bool(restore_on_fail),
            importedEmail=None,
            isolatedDir=str(tmp_dir),
            snapshottedLoginId=0,
            readyEvent=ev,
        )

    env = os.environ.copy()
    env["HOME"] = str(tmp_dir)
    env["GEMINI_HOME"] = str(gemini_home)
    env["AGY_HOME"] = str(gemini_home)
    env["PYTHONUNBUFFERED"] = "1"
    env["TZ"] = "Asia/Shanghai"
    # Official OAuth binary must always hit Google via local mixed proxy.
    from .config import get_antigravity_proxy_url
    proxy_url = get_antigravity_proxy_url() or "http://127.0.0.1:7890"
    env["HTTPS_PROXY"] = proxy_url
    env["HTTP_PROXY"] = proxy_url
    env.setdefault("NO_PROXY", "127.0.0.1,localhost")
    env.setdefault("no_proxy", "127.0.0.1,localhost")

    try:
        proc = subprocess.Popen(
            [str(bin_path), "--uid="],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            bufsize=1,
        )
    except Exception as exc:
        _cleanup_isolated_dir(str(tmp_dir))
        with _lock:
            _state.update(status="error", error=str(exc), isolatedDir=None)
        _signal_ready(ev)
        return

    with _lock:
        _state["proc"] = proc
        my_login_id = _state["loginId"]

    init_done = threading.Event()

    def reader():
        assert proc.stdout is not None
        buf = []
        try:
            for line in proc.stdout:
                with _lock:
                    if _state.get("loginId") != my_login_id:
                        return
                buf.append(line)
                with _lock:
                    _state["log"] = "".join(buf)[-4000:]
                if not init_done.is_set() and ('"id":1' in line or '"id": 1' in line):
                    init_done.set()
                m = re.search(
                    r"Open the following link to authenticate the ACP server:\s*(https://\S+)",
                    line,
                )
                if m:
                    url = m.group(1).rstrip(".,)\"'")
                    port = None
                    try:
                        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                        redir = (q.get("redirect_uri") or [""])[0]
                        hostport = urllib.parse.urlparse(redir).netloc
                        if ":" in hostport:
                            port = int(hostport.rsplit(":", 1)[-1])
                    except Exception:
                        pass
                    with _lock:
                        if _state.get("loginId") == my_login_id:
                            _state["authUrl"] = url
                            _state["redirectPort"] = port
                            _state["status"] = "waiting_browser"
                            _state["lastActionMsg"] = (
                                f"授权链接已生成，回调端口 {port}。"
                                "请用新号登录；粘贴完整回调 URL 后点完成交换。"
                            )
                    _signal_ready(ev)

                # Import as soon as a post-login token appears (don't wait for more stdout).
                with _lock:
                    cur_status = _state.get("status")
                if cur_status in ("waiting_browser", "starting"):
                    imported, _email = try_import_fresh_login_token()
                    if imported:
                        return
        finally:
            _close_proc_pipes(proc)
            cleanup_dir: Optional[str] = None
            with _lock:
                if _state.get("loginId") != my_login_id:
                    return
                if _state.get("status") == "ok":
                    _signal_ready(ev)
                    return
                if _state.get("authUrl") and _state.get("status") != "error":
                    _state["status"] = "waiting_browser"
                    _state["lastActionMsg"] = (
                        (_state.get("lastActionMsg") or "")
                        + " （登录助手进程已结束；若完成交换失败请重新点添加账号）"
                    )
                elif _state.get("status") not in ("error", "ok"):
                    _state["status"] = "exited"
                    _state["lastActionMsg"] = "登录进程已退出且未完成新授权"
                    cleanup_dir = _state.get("isolatedDir")
                    _state["isolatedDir"] = None
            if cleanup_dir:
                _cleanup_isolated_dir(cleanup_dir)
            _signal_ready(ev)

    def harvester():
        """Poll isolated token paths so we copy the RT before ACP onboard wipes it."""
        deadline = time.time() + 180
        while time.time() < deadline:
            with _lock:
                if _state.get("loginId") != my_login_id:
                    return
                if _state.get("status") in ("ok", "error", "idle"):
                    return
            imported, _email = try_import_fresh_login_token()
            if imported:
                return
            time.sleep(0.08)

    threading.Thread(target=reader, daemon=True, name="agy-oauth-reader").start()
    threading.Thread(target=harvester, daemon=True, name="agy-oauth-harvester").start()

    def send(obj):
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "agy-manager", "version": "3.0"},
                },
            }
        )
        init_done.wait(timeout=1.5)
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        time.sleep(0.2)
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": "/tmp", "mcpServers": []},
            }
        )
    except Exception as exc:
        with _lock:
            if _state.get("loginId") == my_login_id:
                _state.update(status="error", error=str(exc))
        _signal_ready(ev)
        return


def relay_callback_url(callback_input: str, target_port: Optional[int] = None) -> Tuple[bool, str]:
    """Relay redirect callback URL/code directly to server localhost port."""
    callback_input = (callback_input or "").strip()
    if not callback_input:
        return False, "回调 URL/Code 不能为空"

    # Accept full URL, bare query, or code=... only
    if "?" in callback_input:
        query_str = callback_input.split("?", 1)[1]
    elif callback_input.startswith("code=") or "code=" in callback_input:
        query_str = callback_input.lstrip("?")
    else:
        query_str = callback_input

    # Drop fragment if any
    query_str = query_str.split("#", 1)[0]

    port = target_port
    path_hint = "/"
    if "://" in callback_input:
        parsed = urllib.parse.urlparse(callback_input)
        if parsed.port:
            port = parsed.port
        if parsed.path and parsed.path not in ("", "/"):
            path_hint = parsed.path if parsed.path.startswith("/") else f"/{parsed.path}"

    if not port:
        # last resort: discover a listening oauth port owned by agy
        try:
            out = subprocess.check_output(
                ["ss", "-lntp"], text=True, stderr=subprocess.DEVNULL, timeout=3
            )
            for line in out.splitlines():
                if "agy_acp" not in line and "agy_acp_server" not in line:
                    continue
                m = re.search(r"127\.0\.0\.1:(\d+)", line)
                if m:
                    port = int(m.group(1))
                    break
        except Exception:
            pass

    if not port:
        return False, "无法获取重定向端口，请提供目标端口或包含端口的完整 URL（监听可能已关闭，需重新「启动官方 OAuth」）。"

    # Prefer exact path from pasted URL; Antigravity official is "/"
    candidates = []
    for pth in (path_hint, "/", "/oauth2callback"):
        if pth not in candidates:
            candidates.append(pth)

    opener = get_proxy_opener(use_proxy=False)
    errors = []
    for pth in candidates:
        local_url = f"http://127.0.0.1:{port}{pth}?{query_str}"
        req = urllib.request.Request(
            local_url, headers={"User-Agent": "agy-callback-relay/3.1"}
        )
        try:
            with opener.open(req, timeout=8) as resp:
                code = getattr(resp, "status", 200)
                resp_text = resp.read().decode("utf-8", errors="replace")
                if code >= 500:
                    errors.append(f"{pth} HTTP {code} {resp_text[:120]}")
                    continue
                return (
                    True,
                    f"回调已成功发送至 127.0.0.1:{port}{pth}！响应: {resp_text[:120]}",
                )
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:120]
            except Exception:
                pass
            if exc.code >= 500 or exc.code in (400, 401, 403, 404):
                errors.append(f"{pth} HTTP {exc.code} {body}")
                continue
            return True, f"回调已发送至 127.0.0.1:{port}{pth} (HTTP {exc.code})"
        except Exception as exc:
            errors.append(f"{pth}: {exc}")
            continue

    return (
        False,
        f"连接本地监听 127.0.0.1:{port} 失败（已试 {', '.join(candidates)}）。"
        f"常见原因：登录进程已结束/端口已关，请重新点「启动官方 OAuth」再授权。"
        f" 细节: {'; '.join(errors)[:300]}",
    )
