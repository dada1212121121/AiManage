"""Declarative REST Route Definitions for AiManage.

Unified, high-speed routes dispatching to Driver SPI or core system handlers.
100% backward compatible with all legacy cockpit endpoints.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

from . import process as process_mod
from .core.events import get_cached, invalidate_cache, publish
from .core.router import Request, Response, Router
from .db import db_get_all_overview
from .drivers import DriverRegistry
from .keepalive import run_keepalive_once, trigger_keepalive_async
from .process import get_acp_processes, kill_old_acp_processes, kill_agent_processes, kill_process_by_pid
from .runner import (
    cancel_login,
    get_runner_state,
    relay_callback_url,
    reset_login_ready_event,
    start_login,
    stop_login,
    wait_for_login_import,
    wait_for_login_ready,
)
from .store import append_history, load_history

logger = logging.getLogger("agy.routes")

router = Router()

_ALL_KILL_PLATFORMS = ("antigravity", "kiro", "codex", "claude", "cursor", "grok")


# =====================================================================
# SYSTEM & OVERVIEW ROUTES
# =====================================================================

@router.get("/api/overview")
def handle_overview(req: Request) -> Response:
    return Response.json(db_get_all_overview())


@router.get("/api/processes")
def handle_processes(req: Request) -> Response:
    list_all_fn = getattr(process_mod, "list_all_agent_processes", None)
    if callable(list_all_fn):
        grouped = list_all_fn() or {}
        procs_agy = list(grouped.get("antigravity") or [])
        procs_kiro = list(grouped.get("kiro") or [])
        generic_procs = {
            pid: list(grouped.get(pid) or [])
            for pid in ("codex", "claude", "cursor", "grok")
        }
    else:
        procs_agy = get_acp_processes()
        kiro_drv = DriverRegistry.get("kiro")
        procs_kiro = kiro_drv.get_processes() if kiro_drv else []
        generic_procs = {}
        for pid in ("codex", "claude", "cursor", "grok"):
            d = DriverRegistry.get(pid)
            if d:
                generic_procs[pid] = d.get_processes()

    res = {
        "antigravity": procs_agy,
        "kiro": procs_kiro,
        "antigravity_count": len(procs_agy),
        "kiro_count": len(procs_kiro),
        "processes": procs_agy,
        "count": len(procs_agy),
        "total": len(procs_agy) + len(procs_kiro) + sum(len(p) for p in generic_procs.values()),
    }
    res.update(generic_procs)
    return Response.json(res)


@router.get("/api/history")
def handle_history(req: Request) -> Response:
    return Response.json({"history": load_history()})


@router.post("/api/keepalive/run")
def handle_keepalive_run(req: Request) -> Response:
    body = req.body or {}
    if body.get("sync") is True or body.get("async") is False:
        return Response.json(run_keepalive_once())
    return Response.json(trigger_keepalive_async())


# =====================================================================
# UNIFIED MULTI-AGENT PLATFORM ROUTES (/api/platform/{platform}/{action})
# =====================================================================

@router.get("/api/platform/{platform}/status")
def handle_platform_status(req: Request) -> Response:
    plat = req.params.get("platform", "").lower()
    driver = DriverRegistry.get(plat)
    if not driver:
        return Response.error(f"Platform not supported: {plat}", status=404)
    return Response.json(get_cached(f"platform_status:{plat}", driver.get_status))


@router.post("/api/platform/{platform}/{action}")
def handle_platform_action(req: Request) -> Response:
    plat = req.params.get("platform", "").lower()
    action = req.params.get("action", "").lower()
    driver = DriverRegistry.get(plat)
    if not driver:
        return Response.error(f"Platform not supported: {plat}", status=404)

    body = req.body

    # Check for platform-specific custom capability first
    custom_res = driver.handle_custom_action(action, body)
    if custom_res is not None:
        return Response.json(custom_res)

    # Standard lifecycle dispatch
    if action == "switch":
        target = body.get("email") or body.get("id") or body.get("target")
        clean = body.get("clean_old_proc", True)
        if not target:
            return Response.error("请指定目标邮箱或ID", status=400)
        ok, msg, detail = driver.switch_account(target, clean_old_proc=clean)
        res = {"ok": ok, "message": msg}
        if detail:
            res.update(detail)
        return Response.json(res)

    elif action == "delete":
        emails = body.get("emails") or body.get("email") or body.get("id")
        if isinstance(emails, str):
            emails = [emails]
        res = driver.delete_accounts(emails or [])
        return Response.json(res)

    elif action == "enable":
        enabled = body.get("enabled", True)
        emails = body.get("emails") or body.get("email") or body.get("id")
        if isinstance(emails, str):
            emails = [emails]
        res = driver.set_accounts_enabled(emails or [], bool(enabled))
        return Response.json(res)

    elif action == "alias":
        target = body.get("email") or body.get("id")
        alias = body.get("alias") or body.get("note") or ""
        if not target:
            return Response.error("请提供目标账号ID", status=400)
        ok, msg = driver.update_account(target, {"alias": alias})
        return Response.json({"ok": ok, "message": msg})

    elif action == "export":
        emails = body.get("emails")
        if isinstance(emails, str):
            emails = [emails]
        return Response.json(driver.export_accounts(emails))

    elif action == "batch-add":
        items = body.get("items") or []
        res = driver.import_tokens(items)
        return Response.json(res)

    elif action == "auto-switch":
        clean = body.get("clean_old_proc", True)
        ok, msg, detail = driver.auto_switch_next(clean_old_proc=clean)
        res = {"ok": ok, "message": msg}
        if detail:
            res.update(detail)
        return Response.json(res)

    elif action == "rollback":
        clean = body.get("clean_old_proc", True)
        ok, msg, detail = driver.rollback(clean_old_proc=clean)
        res = {"ok": ok, "message": msg}
        if detail:
            res.update(detail)
        return Response.json(res)

    return Response.error(f"Action '{action}' not recognized for {plat}", status=404)


# =====================================================================
# ANTIGRAVITY (LEGACY & PRIMARY) ROUTES
# =====================================================================

@router.get("/api/status")
def handle_antigravity_status(req: Request) -> Response:
    drv = DriverRegistry.get("antigravity")
    data = get_cached("agy_status", drv.get_status)
    return Response.json(data)


@router.get("/api/accounts")
def handle_antigravity_accounts(req: Request) -> Response:
    drv = DriverRegistry.get("antigravity")
    return Response.json(drv.list_accounts())


@router.post("/api/token/import")
@router.post("/api/import")
def handle_token_import(req: Request) -> Response:
    content = req.body.get("content") or req.body.get("json") or req.body.get("tokens") or ""
    drv = DriverRegistry.get("antigravity")
    return Response.json(drv.import_tokens(content))


@router.post("/api/switch")
def handle_switch(req: Request) -> Response:
    email = req.body.get("email") or req.body.get("target")
    clean_old = req.body.get("clean_old_proc", True)
    if not email:
        return Response.error("请指定目标邮箱或序号", status=400)
    drv = DriverRegistry.get("antigravity")
    ok, msg, detail = drv.switch_account(email, clean_old_proc=clean_old)
    fresh = drv.list_accounts()
    return Response.json({
        "ok": ok,
        "message": msg,
        "detail": detail,
        "active_email": fresh.get("active_email"),
        "accounts": fresh.get("accounts"),
    })


@router.post("/api/rollback")
def handle_rollback(req: Request) -> Response:
    clean_old = req.body.get("clean_old_proc", True)
    drv = DriverRegistry.get("antigravity")
    ok, msg, _ = drv.rollback(clean_old_proc=clean_old)
    return Response.json({"ok": ok, "message": msg})


@router.post("/api/auto-switch")
def handle_auto_switch(req: Request) -> Response:
    clean_old = req.body.get("clean_old_proc", True)
    drv = DriverRegistry.get("antigravity")
    ok, msg, detail = drv.auto_switch_next(clean_old_proc=clean_old)
    return Response.json({"ok": ok, "message": msg, "detail": detail})


@router.post("/api/quota")
def handle_quota(req: Request) -> Response:
    email = req.body.get("email")
    if not email:
        return Response.error("请提供目标邮箱", status=400)
    drv = DriverRegistry.get("antigravity")
    diag = drv.check_quota(email)
    return Response.json(diag)


@router.post("/api/verify")
def handle_verify(req: Request) -> Response:
    drv = DriverRegistry.get("antigravity")
    return Response.json(drv.handle_custom_action("verify", req.body))


@router.post("/api/onboard")
def handle_onboard(req: Request) -> Response:
    drv = DriverRegistry.get("antigravity")
    return Response.json(drv.handle_custom_action("onboard", req.body))


@router.post("/api/delete")
def handle_delete(req: Request) -> Response:
    emails = req.body.get("emails")
    email = req.body.get("email")
    targets = emails or ([email] if email else [])
    if isinstance(targets, str):
        targets = [targets]
    if not targets:
        return Response.error("请提供目标邮箱", status=400)
    drv = DriverRegistry.get("antigravity")
    res = drv.delete_accounts(targets)
    return Response.json(res)


@router.post("/api/alias")
def handle_alias(req: Request) -> Response:
    email = req.body.get("email")
    alias = req.body.get("alias") or req.body.get("note") or ""
    drv = DriverRegistry.get("antigravity")
    ok, msg = drv.update_account(email, {"alias": alias})
    return Response.json({"ok": ok, "message": msg})


@router.post("/api/enable")
def handle_enable(req: Request) -> Response:
    raw_enabled = req.body.get("enabled", True)
    if isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() not in ("0", "false", "off", "no")
    else:
        enabled = bool(raw_enabled)
    emails = req.body.get("emails")
    email = req.body.get("email")
    targets = emails or ([email] if email else [])
    if isinstance(targets, str):
        targets = [targets]
    if not targets:
        return Response.error("请提供目标邮箱", status=400)
    drv = DriverRegistry.get("antigravity")
    res = drv.set_accounts_enabled(targets, enabled)
    return Response.json(res)


@router.post("/api/export")
def handle_export(req: Request) -> Response:
    emails = req.body.get("emails") or req.body.get("email")
    if isinstance(emails, str):
        emails = [emails]
    drv = DriverRegistry.get("antigravity")
    return Response.json(drv.export_accounts(emails))


@router.post("/api/processes/kill")
def handle_processes_kill(req: Request) -> Response:
    body = req.body or {}
    category = (body.get("category") or "antigravity").strip().lower()
    pid = body.get("pid")
    force = bool(body.get("force", False))

    if pid is not None and str(pid).strip() != "":
        try:
            pid_int = int(pid)
            if pid_int <= 0:
                raise ValueError("non-positive pid")
        except (TypeError, ValueError):
            return Response.error("无效的 PID", status=400)
        pinfo = kill_process_by_pid(pid_int)
        append_history("kill_single_proc", None, "success" if pinfo.get("ok") else "warning", pinfo.get("message") or "")
        return Response.json(pinfo)

    if category == "all":
        per_plat: Dict[str, Any] = {}
        total_k = 0
        all_ok = True
        summary_parts: List[str] = []
        for plat in _ALL_KILL_PLATFORMS:
            res_p = kill_agent_processes(plat, only_stuck=not force)
            per_plat[plat] = res_p
            k_cnt = int(res_p.get("killed_count", 0) or 0)
            p_cnt = int(res_p.get("protected_count", 0) or 0)
            total_k += k_cnt
            if not res_p.get("ok", True):
                all_ok = False
            if k_cnt > 0 or p_cnt > 0 or plat in ("antigravity", "kiro"):
                label = plat.capitalize()
                if p_cnt > 0:
                    summary_parts.append(f"{label} 清理 {k_cnt} 个 (保护 {p_cnt} 个活跃进程)")
                else:
                    summary_parts.append(f"{label} 清理 {k_cnt} 个")
        pinfo: Dict[str, Any] = {
            "ok": all_ok,
            "killed_count": total_k,
            "message": "智能清理完成：" + "；".join(summary_parts),
        }
        pinfo.update(per_plat)
        act = "clean_all_acp"
    else:
        pinfo = kill_agent_processes(category, only_stuck=not force)
        act = f"clean_{category}_acp"

    append_history(
        act,
        None,
        "success" if pinfo.get("ok") else "warning",
        pinfo.get("message") or "",
    )
    return Response.json(pinfo)


@router.post("/api/callback")
def handle_oauth_callback(req: Request) -> Response:
    cb_url = req.body.get("callback_url") or req.body.get("url")
    curr_port = get_runner_state().get("redirectPort")
    ok, msg = relay_callback_url(cb_url, curr_port)
    email = None
    if ok:
        imported, email = wait_for_login_import(timeout=15.0)
        if imported and email:
            msg = f"{msg} | 新账号已入池: {email}"
        else:
            ok = False
            runner_err = get_runner_state().get("error")
            if runner_err:
                msg = f"{msg} | {runner_err}"
            else:
                msg = f"{msg} | OAuth 回调已送达，但凭据没有进入号池。"
    append_history("login_callback", None, "success" if ok else "failed", msg)
    return Response.json({"ok": ok, "message": msg, "email": email if ok else None})


@router.post("/api/login/start")
def handle_login_start(req: Request) -> Response:
    force = req.body.get("force", True)
    restore_on_fail = bool(req.body.get("restore_on_fail", False))
    ready_ev = reset_login_ready_event()
    threading.Thread(
        target=start_login,
        kwargs={"force": force, "restore_on_fail": restore_on_fail, "ready_event": ready_ev},
        daemon=True,
        name="agy-login-start",
    ).start()
    st = wait_for_login_ready(timeout=8.0, event=ready_ev)
    append_history(
        "login_start",
        req.body.get("email"),
        "success" if st.get("authUrl") else "warning",
        st.get("authUrl") or st.get("error") or st.get("lastActionMsg") or "",
    )
    return Response.json({"ok": st.get("status") != "error", **st})


@router.post("/api/login/cancel")
def handle_login_cancel(req: Request) -> Response:
    restore = bool(req.body.get("restore", False))
    res = cancel_login(restore=restore)
    if not res.get("ok"):
        return Response.error(res.get("error") or res.get("message") or "取消失败")
    append_history("login_cancel", None, "success", res.get("message") or "")
    return Response.json(res)


# =====================================================================
# KIRO (LEGACY & COMPAT) ROUTES
# =====================================================================

@router.get("/api/kiro/status")
def handle_kiro_status(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    data = get_cached("kiro_status", drv.get_status)
    return Response.json(data)


@router.get("/api/kiro/accounts")
def handle_kiro_accounts(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.list_accounts())


@router.get("/api/kiro/processes")
def handle_kiro_processes(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    procs = drv.get_processes()
    return Response.json({"processes": procs, "count": len(procs)})


@router.get("/api/kiro/history")
def handle_kiro_history(req: Request) -> Response:
    from .kiro import load_kiro_history
    return Response.json({"history": load_kiro_history()})


@router.post("/api/kiro/switch")
def handle_kiro_switch(req: Request) -> Response:
    email = req.body.get("email") or req.body.get("target")
    clean_old = req.body.get("clean_old_proc", True)
    if not email:
        return Response.error("请指定目标邮箱或序号", status=400)
    drv = DriverRegistry.get("kiro")
    ok, msg, detail = drv.switch_account(email, clean_old_proc=clean_old)
    res = {"ok": ok, "message": msg}
    if detail:
        res.update(detail)
    return Response.json(res)


@router.post("/api/kiro/rollback")
def handle_kiro_rollback(req: Request) -> Response:
    clean_old = req.body.get("clean_old_proc", True)
    drv = DriverRegistry.get("kiro")
    ok, msg, detail = drv.rollback(clean_old_proc=clean_old)
    res = {"ok": ok, "message": msg}
    if detail:
        res.update(detail)
    return Response.json(res)


@router.post("/api/kiro/auto-switch")
def handle_kiro_auto_switch(req: Request) -> Response:
    clean_old = req.body.get("clean_old_proc", True)
    drv = DriverRegistry.get("kiro")
    ok, msg, detail = drv.auto_switch_next(clean_old_proc=clean_old)
    res = {"ok": ok, "message": msg}
    if detail:
        res.update(detail)
    return Response.json(res)


@router.post("/api/kiro/quota")
def handle_kiro_quota(req: Request) -> Response:
    email = req.body.get("email")
    if not email:
        return Response.error("请提供目标邮箱", status=400)
    force = bool(req.body.get("force", False))
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.check_quota(email, force_refresh=force))


@router.post("/api/kiro/verify")
def handle_kiro_verify(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.handle_custom_action("verify", req.body))


@router.post("/api/kiro/import")
def handle_kiro_import(req: Request) -> Response:
    content = req.body.get("content") or req.body.get("json") or req.body.get("tokens") or ""
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.import_tokens(content))


@router.post("/api/kiro/sync-local")
def handle_kiro_sync_local(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.handle_custom_action("sync-local", req.body))


@router.post("/api/kiro/export")
def handle_kiro_export(req: Request) -> Response:
    emails = req.body.get("emails") or req.body.get("email")
    if isinstance(emails, str):
        emails = [emails]
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.export_accounts(emails))


@router.post("/api/kiro/delete")
def handle_kiro_delete(req: Request) -> Response:
    emails = req.body.get("emails")
    email = req.body.get("email")
    targets = emails or ([email] if email else [])
    if isinstance(targets, str):
        targets = [targets]
    if not targets:
        return Response.error("请提供目标邮箱", status=400)
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.delete_accounts(targets))


@router.post("/api/kiro/alias")
def handle_kiro_alias(req: Request) -> Response:
    email = req.body.get("email")
    alias = req.body.get("alias") or req.body.get("note") or ""
    drv = DriverRegistry.get("kiro")
    ok, msg = drv.update_account(email, {"alias": alias})
    return Response.json({"ok": ok, "message": msg})


@router.post("/api/kiro/enable")
def handle_kiro_enable(req: Request) -> Response:
    raw_enabled = req.body.get("enabled", True)
    if isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() not in ("0", "false", "off", "no")
    else:
        enabled = bool(raw_enabled)
    emails = req.body.get("emails")
    email = req.body.get("email")
    targets = emails or ([email] if email else [])
    if isinstance(targets, str):
        targets = [targets]
    if not targets:
        return Response.error("请提供目标邮箱", status=400)
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.set_accounts_enabled(targets, enabled))


@router.post("/api/kiro/processes/kill")
def handle_kiro_processes_kill(req: Request) -> Response:
    body = req.body or {}
    pid = body.get("pid")
    force = bool(body.get("force", False))
    if pid is not None and str(pid).strip() != "":
        try:
            pid_int = int(pid)
            if pid_int <= 0:
                raise ValueError("non-positive pid")
        except (TypeError, ValueError):
            return Response.error("无效的 PID", status=400)
        return Response.json(kill_process_by_pid(pid_int))
    return Response.json(kill_agent_processes("kiro", only_stuck=not force))


@router.post("/api/kiro/restore-token")
def handle_kiro_restore_token(req: Request) -> Response:
    drv = DriverRegistry.get("kiro")
    return Response.json(drv.handle_custom_action("restore-token", req.body))
