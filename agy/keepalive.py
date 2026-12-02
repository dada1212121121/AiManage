"""Background quota + refresh-token keep-alive (Cockpit-style auto refresh)."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

from .config import get_now_str

# Cockpit Antigravity default is 5–10 minutes. 0 disables.
DEFAULT_INTERVAL_MIN = 8
STARTUP_DELAY_SEC = 45

_lock = threading.Lock()
_run_lock = threading.Lock()
_state: Dict[str, Any] = {
    "enabled": False,
    "interval_min": DEFAULT_INTERVAL_MIN,
    "running": False,
    "last_run_at": None,
    "last_ok": None,
    "last_message": None,
    "last_count": 0,
}
_started = False


def keepalive_interval_min() -> int:
    raw = os.environ.get("AGY_KEEPALIVE_MINUTES", str(DEFAULT_INTERVAL_MIN))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = DEFAULT_INTERVAL_MIN
    return value


def keepalive_status() -> Dict[str, Any]:
    with _lock:
        return dict(_state)


def _set(**kwargs: Any) -> None:
    with _lock:
        _state.update(kwargs)


def run_keepalive_once() -> Dict[str, Any]:
    """Refresh official quota for the whole pool; exercises refresh_token."""
    if not _run_lock.acquire(blocking=False):
        return {
            "ok": True,
            "already_running": True,
            "running": True,
            "message": "保活正在进行中",
            "last_message": "保活正在进行中",
        }

    from .acp_compat import ensure_acp_scope_patch, restore_active_access_token
    from .core.events import publish
    from .store import verify_accounts

    _set(running=True)
    started = time.time()
    try:
        ensure_acp_scope_patch()
        results = verify_accounts(None, reason="keep_alive")
        restore_active_access_token(force=True)
        ok_n = sum(1 for item in results if item.get("valid"))
        fail_n = len(results) - ok_n

        # Kiro keepalive
        kiro_results = []
        kiro_error: Optional[str] = None
        try:
            from .kiro import restore_active_kiro_token, verify_all_kiro_accounts
            restore_active_kiro_token(force=False)
            kiro_results = verify_all_kiro_accounts(reason="keep_alive")
        except Exception as ke:
            kiro_error = str(ke)
            print(f"[keepalive] kiro keepalive error: {ke}", flush=True)

        k_ok = sum(1 for item in kiro_results if item.get("valid"))
        k_fail = len(kiro_results) - k_ok

        msg = f"保活刷新 AGY {ok_n}/{len(results)}"
        if kiro_error:
            msg += f"，Kiro 异常: {kiro_error}"
        elif kiro_results:
            msg += f"，Kiro {k_ok}/{len(kiro_results)}"
        msg += f"，用时 {int(time.time() - started)}s"

        all_ok = (fail_n == 0) and (k_fail == 0) and (kiro_error is None)
        payload = {
            "ok": all_ok,
            "message": msg,
            "last_run_at": get_now_str(),
            "last_ok": all_ok,
            "last_message": msg,
            "last_count": len(results) + len(kiro_results),
            "running": False,
        }
        _set(
            last_run_at=payload["last_run_at"],
            last_ok=payload["last_ok"],
            last_message=payload["last_message"],
            last_count=payload["last_count"],
            running=False,
        )
        publish("account_updated", {"platform": "antigravity", "source": "keepalive"})
        publish("account_updated", {"platform": "kiro", "source": "keepalive"})
        print(f"[keepalive] {msg}", flush=True)
        return payload
    except Exception as exc:
        msg = f"保活失败: {exc}"
        payload = {
            "ok": False,
            "message": msg,
            "last_run_at": get_now_str(),
            "last_ok": False,
            "last_message": msg,
            "running": False,
        }
        _set(
            last_run_at=payload["last_run_at"],
            last_ok=False,
            last_message=msg,
            running=False,
        )
        print(f"[keepalive] failed: {exc}", flush=True)
        return payload
    finally:
        _run_lock.release()


def trigger_keepalive_async() -> Dict[str, Any]:
    """Start a background keepalive pass immediately without blocking the caller."""
    if _run_lock.locked():
        st = keepalive_status()
        return {
            **st,
            "ok": True,
            "already_running": True,
            "running": True,
            "message": "保活正在进行中",
        }
    t = threading.Thread(target=run_keepalive_once, name="agy-keepalive-manual", daemon=True)
    t.start()
    st = keepalive_status()
    return {
        **st,
        "ok": True,
        "started": True,
        "running": True,
        "message": "已启动后台保活刷新",
    }


def _loop(interval_min: int) -> None:
    time.sleep(STARTUP_DELAY_SEC)
    while True:
        if not _run_lock.locked():
            run_keepalive_once()
        time.sleep(max(60, interval_min * 60))


def start_keepalive(interval_min: Optional[int] = None) -> Dict[str, Any]:
    """Start the daemon once. interval_min<=0 disables."""
    global _started
    minutes = keepalive_interval_min() if interval_min is None else int(interval_min)
    if minutes <= 0:
        _set(enabled=False, interval_min=0, last_message="已关闭（AGY_KEEPALIVE_MINUTES=0）")
        print("[keepalive] disabled", flush=True)
        return keepalive_status()

    with _lock:
        if _started:
            _state["enabled"] = True
            _state["interval_min"] = minutes
            return dict(_state)
        _started = True
        _state["enabled"] = True
        _state["interval_min"] = minutes

    thread = threading.Thread(
        target=_loop,
        args=(minutes,),
        name="agy-keepalive",
        daemon=True,
    )
    thread.start()
    print(f"[keepalive] started, every {minutes} min (first run in {STARTUP_DELAY_SEC}s)", flush=True)
    return keepalive_status()
