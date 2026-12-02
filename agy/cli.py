"""Rich Terminal CLI for AiManage Studio (Antigravity, Kiro, Codex, Claude, Cursor, Grok)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .config import DEFAULT_PORT
from .drivers import DriverRegistry
from .kiro import init_kiro_store
from .runner import relay_callback_url
from .store import get_active_token_info

GENERIC_PLATFORMS = ("codex", "claude", "cursor", "grok")


def _get_driver(platform: str):
    drv = DriverRegistry.get(platform)
    if drv is None:
        print(f"\n[ERROR] Unsupported platform: {platform}\n", file=sys.stderr)
        sys.exit(1)
    return drv


def _resolve_index_target(platform: str, target: str) -> str:
    """Resolve 1-based '#' index against driver's account list before invoking switch."""
    cleaned = str(target).strip()
    if not cleaned.isdigit():
        return cleaned
    idx = int(cleaned) - 1
    drv = _get_driver(platform)
    accts = drv.list_accounts().get("accounts", [])
    if 0 <= idx < len(accts):
        return str(accts[idx].get("email") or accts[idx].get("id") or cleaned)
    return cleaned


def _extract_backup_and_cleanup(detail: Any) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    if not isinstance(detail, dict):
        return None, None
    backup = detail.get("backup") or detail.get("backup_file") or detail.get("backup_path")
    cleanup = detail.get("cleanup")
    if cleanup is None and "killed_count" in detail:
        cleanup = {"killed_count": detail.get("killed_count", 0)}
    return (str(backup) if backup else None), (cleanup if isinstance(cleanup, dict) else None)


def _write_or_print_export(payload: Dict[str, Any], output_path: Optional[str]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(f"\n[SUCCESS] Exported {payload.get('count', 0)} account(s) to {out}\n")
    else:
        print(text)


# ============ Antigravity CLI Handlers ============


def cli_list(args):
    drv = _get_driver("antigravity")
    data = drv.list_accounts()
    accounts = data.get("accounts", [])
    procs = drv.get_processes()
    print(
        f"\n[AiManage Antigravity Pool] Accounts: {len(accounts)} | Running ACP Procs: {len(procs)} | Active: {data.get('active_email') or 'None'}"
    )
    print("=" * 88)
    print(f" {'#':<3} {'Active':<11} {'Email':<32} {'Status':<12} {'Latency':<10} {'Last Check'}")
    print("-" * 88)
    for i, a in enumerate(accounts, 1):
        active_mark = "[*] ACTIVE" if a.get("is_active") else ""
        status_mark = "DISABLED" if not a.get("enabled", True) else (a.get("status") or "unknown")
        latency_str = f"{a.get('latency_ms')}ms" if a.get("latency_ms") else "-"
        verified = a.get("last_verified") or a.get("added_at") or "-"
        print(f" {i:<3} {active_mark:<11} {a['email']:<32} {status_mark:<12} {latency_str:<10} {verified}")
    print("=" * 88)
    print("Commands:")
    print("  agy switch <#|email>   - Switch active account & cleanup old ACP procs")
    print("  agy clean-proc         - Terminate old orphan ACP processes to prevent hanging")
    print("  agy quota [email]      - Online Google Cloud quota & latency diagnostics")
    print("  agy rollback           - Revert to previous token")
    print("  agy auto-switch        - Rotate to next healthy account")
    print("  agy <kiro|codex|claude|cursor|grok> list - Manage other agent platforms\n")


def cli_switch(args):
    drv = _get_driver("antigravity")
    target = _resolve_index_target("antigravity", args.target)
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.switch_account(target, clean_old_proc=clean)
    bak, pinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if bak:
            print(f"[BACKUP]  Previous token stored in: {bak}")
        if pinfo and pinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {pinfo['killed_count']} old ACP child processes (Anti-Hang active).")
        print("\n>>> IMPORTANT: In AiManage Web UI / T3, please start a NEW session or reconnect")
        print("    to 'Google Antigravity' to apply the switched account!\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_clean_proc(args):
    drv = _get_driver("antigravity")
    force = bool(getattr(args, "force", False))
    res = drv.kill_processes(force=force)
    print(f"\n[ACP CLEANUP] {res.get('message', '')}")
    if res.get("pids"):
        print(f"  Processed PIDs: {', '.join(map(str, res['pids']))}\n")
    else:
        print("")


def cli_ps(args):
    drv = _get_driver("antigravity")
    procs = drv.get_processes()
    print(f"\n[Running ACP Child Processes] Count: {len(procs)}")
    print("=" * 82)
    print(f" {'PID':<8} {'PPID':<8} {'Type':<22} {'CPU':<8} {'MEM':<8} {'Uptime'}")
    print("-" * 82)
    for p in procs:
        print(f" {p['pid']:<8} {p['ppid']:<8} {p['type']:<22} {p['cpu']:<8} {p['mem']:<8} {p['etime']}")
    print("=" * 82)
    print("Tip: Use 'agy clean-proc' to terminate old ACP processes.\n")


def cli_rollback(args):
    drv = _get_driver("antigravity")
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.rollback(clean_old_proc=clean)
    _, pinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if pinfo and pinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {pinfo['killed_count']} old ACP child processes.")
        print("\n>>> IMPORTANT: In AiManage Web UI / T3, please start a NEW session or reconnect!\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_auto_switch(args):
    drv = _get_driver("antigravity")
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.auto_switch_next(clean_old_proc=clean)
    bak, _ = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[AUTO-SWITCH] {msg}")
        if bak:
            print(f"[BACKUP]     {bak}")
        print("\n>>> IMPORTANT: Start a new AiManage / T3 session to load switched credentials.\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_quota(args):
    email = args.email
    if not email:
        _, active_email = get_active_token_info()
        if not active_email:
            print("[ERROR] No active account to check. Specify email: agy quota <email>", file=sys.stderr)
            sys.exit(1)
        email = active_email

    drv = _get_driver("antigravity")
    print(f"\n[ONLINE QUOTA CHECK] Probing Google Cloud OAuth for: {email} ...")
    diag = drv.check_quota(email)
    if not diag.get("ok", False) and not diag.get("valid", False):
        print(f"\n[FAIL] {diag.get('error') or diag.get('status_text')}\n", file=sys.stderr)
        sys.exit(1)

    print("-" * 65)
    print(f" Account       : {diag.get('email')}")
    print(f" Status        : {diag.get('status_text')} ({diag.get('status_code')})")
    print(f" Tier          : {diag.get('tier')}")
    print(f" Cloud Project : {diag.get('project_id')}")
    print(
        f" Total Latency : {diag.get('latency_total_ms')} ms "
        f"(Refresh: {diag.get('latency_refresh_ms')}ms, UserInfo: {diag.get('latency_userinfo_ms')}ms)"
    )
    print(f" Token Expiry  : {diag.get('expires_in')} seconds remaining")
    print(f" Scopes ({len(diag.get('scopes', []))})   : {', '.join(diag.get('scopes', []))}")
    print("-" * 65)
    print("Diagnostics complete.\n")


def cli_verify(args):
    drv = _get_driver("antigravity")
    print("\n[VERIFYING] Testing all accounts against Google OAuth endpoints...")
    res = drv.handle_custom_action("verify", {}) or {}
    items = res.get("results") or []
    if isinstance(items, dict):
        items = [{"email": k, **(v if isinstance(v, dict) else {})} for k, v in items.items()]

    passed = 0
    for r in items:
        email = r.get("email") or "unknown"
        if r.get("valid") or r.get("ok"):
            passed += 1
            print(f"  [OK] {email} | Latency: {r.get('latency_total_ms')}ms | Tier: {r.get('tier')}")
        else:
            print(f"  [FAIL] {email}: {r.get('error') or r.get('status_text')}")
    print(f"\nVerification complete ({passed}/{len(items)} valid).\n")
    if items and passed == 0:
        sys.exit(1)


def cli_callback(args):
    cb_url = args.url
    port = args.port
    ok, msg = relay_callback_url(cb_url, port)
    if ok:
        print(f"\n[SUCCESS] {msg}\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_delete(args):
    drv = _get_driver("antigravity")
    res = drv.delete_accounts([args.email])
    if res.get("ok"):
        print(f"\n[SUCCESS] {res.get('message', '')}\n")
    else:
        print(f"\n[ERROR] {res.get('message') or res.get('error') or 'Delete failed'}\n", file=sys.stderr)
        sys.exit(1)


def cli_enable(args):
    drv = _get_driver("antigravity")
    res = drv.set_accounts_enabled([args.email], True)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_disable(args):
    drv = _get_driver("antigravity")
    res = drv.set_accounts_enabled([args.email], False)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_server(args):
    from .api import run_app

    run_app(port=args.port, host=args.host)


# ============ Kiro CLI Handlers ============


def cli_kiro_list(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    data = drv.list_accounts()
    accounts = data.get("accounts", [])
    procs = drv.get_processes()
    print(
        f"\n[AiManage Kiro Account Pool] Accounts: {len(accounts)} | Kiro ACP Procs: {len(procs)} | Active: {data.get('active_account') or 'None'}"
    )
    print("=" * 94)
    print(f" {'#':<3} {'Active':<11} {'Email':<32} {'Plan':<14} {'Credits':<16} {'Token TTL'}")
    print("-" * 94)
    for i, a in enumerate(accounts, 1):
        active_mark = "[*] ACTIVE" if a.get("is_active") else ""
        plan_str = a.get("subscription", {}).get("title") or "Free"
        usage = a.get("usage", {})
        credits_str = f"{usage.get('current', 0):.1f}/{usage.get('limit', 0):.0f}" if "current" in usage else "-"
        ttl_str = a.get("ttl_desc") or "-"
        print(f" {i:<3} {active_mark:<11} {a['email']:<32} {plan_str:<14} {credits_str:<16} {ttl_str}")
    print("=" * 94)
    print("Commands:")
    print("  agy kiro switch <#|email>  - Switch active Kiro account and signal Kiro ACP")
    print("  agy kiro quota [email]     - Check online Kiro usage & limits")
    print("  agy kiro auto-switch       - Rotate to next healthy Kiro account")
    print("  agy kiro sync-local        - Auto-sync from local Kiro Manager Lite & active token")
    print("  agy kiro rollback          - Rollback to previous Kiro token")
    print("  agy kiro enable|disable|delete|export - Manage Kiro pool accounts\n")


def cli_kiro_switch(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    target = _resolve_index_target("kiro", args.target)
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.switch_account(target, clean_old_proc=clean)
    bak, cinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if bak:
            print(f"[BACKUP]  Previous token stored in: {bak}")
        if cinfo and cinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {cinfo['killed_count']} old Kiro ACP child processes.")
        print("\n>>> Kiro ACP will automatically reload credentials on next prompt!\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_kiro_quota(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    email = args.email
    if not email:
        data = drv.list_accounts()
        email = data.get("active_account")
        if not email:
            print("[ERROR] No active Kiro account found. Specify email: agy kiro quota <email>", file=sys.stderr)
            sys.exit(1)

    print(f"\n[ONLINE KIRO QUOTA CHECK] Probing Kiro Q Service for: {email} ...")
    diag = drv.check_quota(email, force_refresh=True)
    if not diag.get("ok", False):
        print(f"\n[FAIL] {diag.get('error') or diag.get('status_text')}\n", file=sys.stderr)
        sys.exit(1)

    usage = diag.get("usage", {})
    sub = diag.get("subscription", {})
    print("-" * 65)
    print(f" Account       : {diag.get('email')}")
    print(f" Status        : {diag.get('status_text')} ({diag.get('status_code')})")
    print(f" Plan          : {sub.get('title')}")
    print(f" Credits Used  : {usage.get('current', 0)} / {usage.get('limit', 0)} ({usage.get('percent_used', 0)*100:.1f}%)")
    print(f" Reset Date    : {usage.get('reset_desc') or '—'}")
    print(f" Network RTT   : {diag.get('latency_ms')} ms")
    print("-" * 65)
    print("Diagnostics complete.\n")


def cli_kiro_verify(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    print("\n[VERIFYING] Testing all Kiro accounts against Kiro service endpoints (parallel)...")
    res = drv.handle_custom_action("verify", {}) or {}
    items = res.get("results") or []
    passed = 0
    for diag in items:
        e = diag.get("email") or "unknown"
        if diag.get("ok") or diag.get("valid"):
            passed += 1
            u = diag.get("usage", {})
            print(
                f"  [OK] {e} | Plan: {diag.get('subscription', {}).get('title')} | "
                f"Credits: {u.get('current')}/{u.get('limit')} | RTT: {diag.get('latency_ms')}ms"
            )
        else:
            print(f"  [FAIL] {e}: {diag.get('error') or diag.get('status_text')}")
    print(f"\nKiro verification complete ({passed}/{len(items)} valid).\n")
    if items and passed == 0:
        sys.exit(1)


def cli_kiro_auto_switch(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.auto_switch_next(clean_old_proc=clean)
    bak, _ = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[AUTO-SWITCH] {msg}")
        if bak:
            print(f"[BACKUP]     {bak}")
        print("\n>>> Kiro ACP will automatically reload credentials on next prompt!\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_kiro_rollback(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.rollback(clean_old_proc=clean)
    _, cinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if cinfo and cinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {cinfo['killed_count']} old Kiro ACP child processes.")
        print("\n>>> Kiro ACP will automatically reload credentials on next prompt!\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_kiro_sync_local(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    res = drv.handle_custom_action("sync-local", {}) or {}
    count = res.get("count", 0)
    print(f"\n[SYNC LOCAL] Successfully synchronized {count} unique accounts from local Kiro Manager & active token.\n")


def cli_kiro_clean_proc(args):
    drv = _get_driver("kiro")
    force = bool(getattr(args, "force", False))
    res = drv.kill_processes(force=force)
    print(f"\n[KIRO CLEANUP] {res.get('message', '')}")
    if res.get("pids"):
        print(f"  Processed PIDs: {', '.join(map(str, res['pids']))}\n")
    else:
        print("")


def cli_kiro_ps(args):
    drv = _get_driver("kiro")
    procs = drv.get_processes()
    print(f"\n[Running Kiro ACP Child Processes] Count: {len(procs)}")
    print("=" * 102)
    print(f" {'PID':<8} {'PPID':<8} {'CPU':<8} {'MEM':<8} {'Uptime':<10} {'Command'}")
    print("-" * 102)
    for p in procs:
        cmd_text = str(p.get("command") or p.get("cmd") or "")
        if len(cmd_text) > 56:
            cmd_text = cmd_text[:53] + "..."
        print(f" {p['pid']:<8} {p['ppid']:<8} {p['cpu']:<8} {p['mem']:<8} {p['etime']:<10} {cmd_text}")
    print("=" * 102)
    print("Tip: Use 'agy kiro clean-proc' to terminate old Kiro ACP processes.\n")


def cli_kiro_delete(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    res = drv.delete_accounts([args.email])
    if res.get("ok"):
        print(f"\n[SUCCESS] {res.get('message', '')}\n")
    else:
        print(f"\n[ERROR] {res.get('message') or res.get('error') or 'Delete failed'}\n", file=sys.stderr)
        sys.exit(1)


def cli_kiro_enable(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    res = drv.set_accounts_enabled([args.email], True)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_kiro_disable(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    res = drv.set_accounts_enabled([args.email], False)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_kiro_export(args):
    init_kiro_store()
    drv = _get_driver("kiro")
    emails = args.emails if getattr(args, "emails", None) else None
    payload = drv.export_accounts(emails)
    _write_or_print_export(payload, getattr(args, "output", None))


# ============ Generic Multi-Agent CLI Handlers (codex, claude, cursor, grok) ============


def cli_agent_list(args):
    plat = args.platform
    drv = _get_driver(plat)
    data = drv.list_accounts()
    accounts = data.get("accounts", [])
    procs = data.get("running_procs") if isinstance(data.get("running_procs"), list) else drv.get_processes()
    print(
        f"\n[AiManage {drv.display_name} Pool] Accounts: {len(accounts)} | Running Procs: {len(procs)} | Active: {data.get('active_email') or 'None'}"
    )
    print("=" * 94)
    print(f" {'#':<3} {'Active':<11} {'Email / ID':<32} {'Plan':<14} {'Enabled':<10} {'Added'}")
    print("-" * 94)
    for i, a in enumerate(accounts, 1):
        active_mark = "[*] ACTIVE" if a.get("is_active") else ""
        ident = str(a.get("email") or a.get("id") or "-")
        plan_str = str(a.get("plan") or a.get("tier") or "-")
        enabled_str = "ENABLED" if a.get("enabled", True) else "DISABLED"
        added = str(a.get("added_at") or "-")
        print(f" {i:<3} {active_mark:<11} {ident:<32} {plan_str:<14} {enabled_str:<10} {added}")
    print("=" * 94)
    print("Commands:")
    print(f"  agy {plat} switch <#|email>  - Switch active {drv.display_name} account")
    print(f"  agy {plat} rollback          - Roll back to previous backup")
    print(f"  agy {plat} auto-switch       - Rotate to next enabled account")
    print(f"  agy {plat} ps / clean-proc   - Inspect or clean worker processes")
    print(f"  agy {plat} enable|disable|delete <email>\n")


def cli_agent_switch(args):
    plat = args.platform
    drv = _get_driver(plat)
    target = _resolve_index_target(plat, args.target)
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.switch_account(target, clean_old_proc=clean)
    bak, pinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if bak:
            print(f"[BACKUP]  Previous credentials stored in: {bak}")
        if pinfo and pinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {pinfo['killed_count']} old {plat} processes.")
        print(f"\n>>> IMPORTANT: Start a new AiManage / T3 session for '{drv.display_name}' to apply credentials.\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_agent_rollback(args):
    plat = args.platform
    drv = _get_driver(plat)
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.rollback(clean_old_proc=clean)
    _, pinfo = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[SUCCESS] {msg}")
        if pinfo and pinfo.get("killed_count", 0) > 0:
            print(f"[CLEANUP] Terminated {pinfo['killed_count']} old {plat} processes.")
        print("\n>>> IMPORTANT: Start a new AiManage / T3 session to load restored credentials.\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_agent_auto_switch(args):
    plat = args.platform
    drv = _get_driver(plat)
    clean = not getattr(args, "no_clean", False)
    ok, msg, detail = drv.auto_switch_next(clean_old_proc=clean)
    bak, _ = _extract_backup_and_cleanup(detail)
    if ok:
        print(f"\n[AUTO-SWITCH] {msg}")
        if bak:
            print(f"[BACKUP]     {bak}")
        print("\n>>> IMPORTANT: Start a new AiManage / T3 session to load switched credentials.\n")
    else:
        print(f"\n[ERROR] {msg}\n", file=sys.stderr)
        sys.exit(1)


def cli_agent_ps(args):
    plat = args.platform
    drv = _get_driver(plat)
    procs = drv.get_processes()
    print(f"\n[Running {drv.display_name} Processes] Count: {len(procs)}")
    print("=" * 102)
    print(f" {'PID':<8} {'PPID':<8} {'CPU':<8} {'MEM':<8} {'Uptime':<10} {'Command'}")
    print("-" * 102)
    for p in procs:
        cmd_text = str(p.get("command") or p.get("cmd") or "")
        if len(cmd_text) > 56:
            cmd_text = cmd_text[:53] + "..."
        print(f" {p['pid']:<8} {p['ppid']:<8} {p['cpu']:<8} {p['mem']:<8} {p['etime']:<10} {cmd_text}")
    print("=" * 102)
    print(f"Tip: Use 'agy {plat} clean-proc' to terminate stuck {plat} processes.\n")


def cli_agent_clean_proc(args):
    plat = args.platform
    drv = _get_driver(plat)
    force = bool(getattr(args, "force", False))
    res = drv.kill_processes(force=force)
    print(f"\n[{plat.upper()} CLEANUP] {res.get('message', '')}")
    if res.get("pids"):
        print(f"  Processed PIDs: {', '.join(map(str, res['pids']))}\n")
    else:
        print("")


def cli_agent_enable(args):
    plat = args.platform
    drv = _get_driver(plat)
    res = drv.set_accounts_enabled([args.email], True)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_agent_disable(args):
    plat = args.platform
    drv = _get_driver(plat)
    res = drv.set_accounts_enabled([args.email], False)
    ok = bool(res.get("ok"))
    print(f"\n[{'OK' if ok else 'ERROR'}] {res.get('message') or res.get('error') or ''}\n")
    if not ok:
        sys.exit(1)


def cli_agent_delete(args):
    plat = args.platform
    drv = _get_driver(plat)
    res = drv.delete_accounts([args.email])
    if res.get("ok"):
        print(f"\n[SUCCESS] {res.get('message', '')}\n")
    else:
        print(f"\n[ERROR] {res.get('message') or res.get('error') or 'Delete failed'}\n", file=sys.stderr)
        sys.exit(1)


def cli_agent_quota(args):
    plat = args.platform
    drv = _get_driver(plat)
    target = args.email
    if not target:
        data = drv.list_accounts()
        target = data.get("active_email")
        if not target:
            print(f"[ERROR] No active {plat} account. Specify target: agy {plat} quota <email|id>", file=sys.stderr)
            sys.exit(1)
    res = drv.check_quota(target)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok", True):
        sys.exit(1)


def cli_agent_export(args):
    plat = args.platform
    drv = _get_driver(plat)
    emails = args.emails if getattr(args, "emails", None) else None
    payload = drv.export_accounts(emails)
    _write_or_print_export(payload, getattr(args, "output", None))


def _register_generic_platform_parser(subparsers, platform: str) -> None:
    p_plat = subparsers.add_parser(platform, help=f"{platform.capitalize()} account pool management")
    p_plat.set_defaults(platform=platform)
    subs = p_plat.add_subparsers(dest=f"{platform}_command", help=f"{platform.capitalize()} subcommands")

    p_ls = subs.add_parser("list", aliases=["ls", "status"], help=f"List {platform} accounts")
    p_ls.set_defaults(func=cli_agent_list, platform=platform)

    p_sw = subs.add_parser("switch", aliases=["use"], help=f"Switch active {platform} account")
    p_sw.add_argument("target", help="Account index (#), email, or ID")
    p_sw.add_argument("--no-clean", action="store_true", help=f"Do not terminate old {platform} processes")
    p_sw.set_defaults(func=cli_agent_switch, platform=platform)

    p_rb = subs.add_parser("rollback", aliases=["restore"], help=f"Rollback {platform} credentials to latest backup")
    p_rb.add_argument("--no-clean", action="store_true", help=f"Do not terminate old {platform} processes")
    p_rb.set_defaults(func=cli_agent_rollback, platform=platform)

    p_as = subs.add_parser("auto-switch", aliases=["next"], help=f"Rotate to next enabled {platform} account")
    p_as.add_argument("--no-clean", action="store_true", help=f"Do not terminate old {platform} processes")
    p_as.set_defaults(func=cli_agent_auto_switch, platform=platform)

    p_ps = subs.add_parser("ps", help=f"Show running {platform} processes")
    p_ps.set_defaults(func=cli_agent_ps, platform=platform)

    p_cl = subs.add_parser("clean-proc", aliases=["kill-old", "clean"], help=f"Terminate old/stuck {platform} processes")
    p_cl.add_argument("--force", action="store_true", help=f"Also terminate active {platform} processes")
    p_cl.set_defaults(func=cli_agent_clean_proc, platform=platform)

    p_en = subs.add_parser("enable", help=f"Enable a {platform} account")
    p_en.add_argument("email", help="Account email or ID to enable")
    p_en.set_defaults(func=cli_agent_enable, platform=platform)

    p_dis = subs.add_parser("disable", help=f"Disable a {platform} account")
    p_dis.add_argument("email", help="Account email or ID to disable")
    p_dis.set_defaults(func=cli_agent_disable, platform=platform)

    p_del = subs.add_parser("delete", aliases=["rm"], help=f"Remove a {platform} account from pool")
    p_del.add_argument("email", help="Account email or ID to delete")
    p_del.set_defaults(func=cli_agent_delete, platform=platform)

    p_q = subs.add_parser("quota", aliases=["check"], help=f"Refresh quota diagnostics for a {platform} account")
    p_q.add_argument("email", nargs="?", default=None, help="Account email or ID")
    p_q.set_defaults(func=cli_agent_quota, platform=platform)

    p_ex = subs.add_parser("export", help=f"Export {platform} accounts as JSON")
    p_ex.add_argument("emails", nargs="*", help="Optional specific account emails/IDs to export")
    p_ex.add_argument("-o", "--output", default=None, help="Write JSON export to file path")
    p_ex.set_defaults(func=cli_agent_export, platform=platform)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy",
        description="AiManage Studio Multi-Account CLI (Antigravity, Kiro, Codex, Claude, Cursor, Grok)",
    )
    parser.add_argument("-V", "--version", action="version", version=f"agy {__version__}")
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    # Antigravity commands
    p_list = subparsers.add_parser("list", aliases=["ls", "status"], help="List Antigravity accounts and status")
    p_list.set_defaults(func=cli_list)

    p_switch = subparsers.add_parser("switch", aliases=["use"], help="Switch active Antigravity account")
    p_switch.add_argument("target", help="Account index (#) or email")
    p_switch.add_argument("--no-clean", action="store_true", help="Do not terminate old ACP processes")
    p_switch.set_defaults(func=cli_switch)

    p_clean = subparsers.add_parser(
        "clean-proc", aliases=["kill-old", "clean"], help="Terminate old Antigravity ACP child processes"
    )
    p_clean.add_argument("--force", action="store_true", help="Also terminate active Antigravity ACP processes")
    p_clean.set_defaults(func=cli_clean_proc)

    p_ps = subparsers.add_parser("ps", help="Show active Antigravity ACP processes")
    p_ps.set_defaults(func=cli_ps)

    p_roll = subparsers.add_parser("rollback", aliases=["restore"], help="Rollback to previous Antigravity account")
    p_roll.add_argument("--no-clean", action="store_true", help="Do not terminate old ACP processes")
    p_roll.set_defaults(func=cli_rollback)

    p_auto = subparsers.add_parser("auto-switch", aliases=["next"], help="Auto switch to next Antigravity account")
    p_auto.add_argument("--no-clean", action="store_true", help="Do not terminate old ACP processes")
    p_auto.set_defaults(func=cli_auto_switch)

    p_quota = subparsers.add_parser("quota", aliases=["check"], help="Check online Google Cloud quota & latency")
    p_quota.add_argument("email", nargs="?", default=None, help="Email to check")
    p_quota.set_defaults(func=cli_quota)

    p_verify = subparsers.add_parser("verify", help="Verify all Antigravity accounts with Google")
    p_verify.set_defaults(func=cli_verify)

    p_cb = subparsers.add_parser("callback", aliases=["relay"], help="Relay callback URL/code")
    p_cb.add_argument("url", help="Redirect URL or code")
    p_cb.add_argument("--port", type=int, default=None, help="Target local port")
    p_cb.set_defaults(func=cli_callback)

    p_del = subparsers.add_parser("delete", aliases=["rm"], help="Remove an Antigravity account from pool")
    p_del.add_argument("email", help="Account email to remove")
    p_del.set_defaults(func=cli_delete)

    p_en = subparsers.add_parser("enable", help="Enable an Antigravity account")
    p_en.add_argument("email", help="Account email to enable")
    p_en.set_defaults(func=cli_enable)

    p_dis = subparsers.add_parser("disable", help="Disable an Antigravity account")
    p_dis.add_argument("email", help="Account email to disable")
    p_dis.set_defaults(func=cli_disable)

    p_srv = subparsers.add_parser("server", help="Start AiManage Web UI server")
    p_srv.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    p_srv.add_argument("--host", default="0.0.0.0", help="Host to bind")
    p_srv.set_defaults(func=cli_server)

    # ============ Kiro subcommand group ============
    p_kiro = subparsers.add_parser("kiro", help="Kiro account pool management")
    kiro_subs = p_kiro.add_subparsers(dest="kiro_command", help="Kiro subcommands")

    pk_list = kiro_subs.add_parser("list", aliases=["ls", "status"], help="List Kiro accounts and quota")
    pk_list.set_defaults(func=cli_kiro_list)

    pk_switch = kiro_subs.add_parser("switch", aliases=["use"], help="Switch active Kiro account")
    pk_switch.add_argument("target", help="Account index (#) or email")
    pk_switch.add_argument("--no-clean", action="store_true", help="Do not terminate old Kiro ACP processes")
    pk_switch.set_defaults(func=cli_kiro_switch)

    pk_quota = kiro_subs.add_parser("quota", aliases=["check"], help="Check online Kiro usage & quota")
    pk_quota.add_argument("email", nargs="?", default=None, help="Kiro email to check")
    pk_quota.set_defaults(func=cli_kiro_quota)

    pk_verify = kiro_subs.add_parser("verify", help="Verify all Kiro accounts online")
    pk_verify.set_defaults(func=cli_kiro_verify)

    pk_auto = kiro_subs.add_parser("auto-switch", aliases=["next"], help="Auto switch to next Kiro account")
    pk_auto.add_argument("--no-clean", action="store_true", help="Do not terminate old Kiro ACP processes")
    pk_auto.set_defaults(func=cli_kiro_auto_switch)

    pk_roll = kiro_subs.add_parser("rollback", aliases=["restore"], help="Rollback to previous Kiro token")
    pk_roll.add_argument("--no-clean", action="store_true", help="Do not terminate old Kiro ACP processes")
    pk_roll.set_defaults(func=cli_kiro_rollback)

    pk_sync = kiro_subs.add_parser(
        "sync-local", aliases=["sync"], help="Auto-sync from local Kiro Manager Lite & active token"
    )
    pk_sync.set_defaults(func=cli_kiro_sync_local)

    pk_clean = kiro_subs.add_parser(
        "clean-proc", aliases=["kill-old", "clean"], help="Terminate old Kiro ACP child processes"
    )
    pk_clean.add_argument("--force", action="store_true", help="Also terminate active Kiro ACP processes")
    pk_clean.set_defaults(func=cli_kiro_clean_proc)

    pk_ps = kiro_subs.add_parser("ps", help="Show active Kiro ACP processes")
    pk_ps.set_defaults(func=cli_kiro_ps)

    pk_del = kiro_subs.add_parser("delete", aliases=["rm"], help="Remove a Kiro account from pool")
    pk_del.add_argument("email", help="Kiro account email to remove")
    pk_del.set_defaults(func=cli_kiro_delete)

    pk_en = kiro_subs.add_parser("enable", help="Enable a Kiro account")
    pk_en.add_argument("email", help="Kiro account email to enable")
    pk_en.set_defaults(func=cli_kiro_enable)

    pk_dis = kiro_subs.add_parser("disable", help="Disable a Kiro account")
    pk_dis.add_argument("email", help="Kiro account email to disable")
    pk_dis.set_defaults(func=cli_kiro_disable)

    pk_exp = kiro_subs.add_parser("export", help="Export Kiro accounts as JSON")
    pk_exp.add_argument("emails", nargs="*", help="Optional specific Kiro emails to export")
    pk_exp.add_argument("-o", "--output", default=None, help="Write JSON export to file path")
    pk_exp.set_defaults(func=cli_kiro_export)

    # ============ Generic multi-agent subcommand groups ============
    for plat in GENERIC_PLATFORMS:
        _register_generic_platform_parser(subparsers, plat)

    return parser


def main(argv: Optional[List[str]] = None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        cmd = getattr(args, "command", None)
        if cmd == "kiro":
            cli_kiro_list(args)
        elif cmd in GENERIC_PLATFORMS:
            args.platform = cmd
            cli_agent_list(args)
        else:
            cli_list(args)
    else:
        args.func(args)


if __name__ == "__main__":
    main()
