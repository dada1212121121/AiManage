"""Kiro Agent Platform Driver Implementation."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from ...core.events import publish
from ...keepalive import keepalive_status
from ...kiro import (
    auto_switch_next_kiro,
    auto_sync_local_kiro,
    check_kiro_quota,
    delete_kiro_account,
    delete_kiro_accounts,
    export_kiro_accounts,
    get_active_kiro_account_email,
    import_kiro_accounts,
    list_kiro_accounts,
    load_kiro_history,
    restore_active_kiro_token,
    rollback_kiro_token,
    set_kiro_account_alias,
    set_kiro_account_enabled,
    set_kiro_accounts_enabled,
    switch_kiro_account,
    verify_all_kiro_accounts,
)
from ..base import BaseAgentDriver
from .supervisor import get_kiro_processes, kill_old_kiro_processes

logger = logging.getLogger("agy.driver.kiro")


class KiroDriver(BaseAgentDriver):
    platform_id = "kiro"
    display_name = "Kiro IDE / CLI"

    def get_status(self) -> Dict[str, Any]:
        res = list_kiro_accounts()
        procs = get_kiro_processes()
        res["running_procs_count"] = len(procs)
        res["running_procs"] = procs
        res["history"] = load_kiro_history(30)
        res["keepalive"] = keepalive_status()
        return res

    def list_accounts(self) -> Dict[str, Any]:
        return list_kiro_accounts()

    def switch_account(self, target: str, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        ok, msg, bak, pinfo = switch_kiro_account(target, clean_old_proc=clean_old_proc)
        active_email = get_active_kiro_account_email() if ok else None
        if ok:
            publish(
                "account_switched",
                {"platform": self.platform_id, "target": active_email or target},
            )
        detail: Dict[str, Any] = {"backup": bak, "cleanup": pinfo}
        if active_email:
            detail["active_email"] = active_email
        return ok, msg, detail

    def rollback(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        ok, msg, pinfo = rollback_kiro_token(clean_old_proc=clean_old_proc)
        active_email = get_active_kiro_account_email() if ok else None
        if ok:
            publish(
                "account_switched",
                {"platform": self.platform_id, "action": "rollback", "target": active_email},
            )
        detail: Dict[str, Any] = {"cleanup": pinfo}
        if active_email:
            detail["active_email"] = active_email
        return ok, msg, detail

    def auto_switch_next(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        ok, msg, bak, pinfo = auto_switch_next_kiro(clean_old_proc=clean_old_proc)
        active_email = get_active_kiro_account_email() if ok else None
        if ok:
            publish(
                "account_switched",
                {"platform": self.platform_id, "action": "auto_switch", "target": active_email},
            )
        detail: Dict[str, Any] = {"backup": bak, "cleanup": pinfo}
        if active_email:
            detail["active_email"] = active_email
        return ok, msg, detail

    def check_quota(self, target: str, force_refresh: bool = False) -> Dict[str, Any]:
        diag = check_kiro_quota(target, force_refresh=force_refresh)
        publish("account_updated", {"platform": self.platform_id, "target": target})
        return diag

    def import_tokens(self, payload: str) -> Dict[str, Any]:
        count, errors = import_kiro_accounts(payload)
        ok = count > 0 or not errors
        msg = f"成功导入 {count} 个 Kiro 账号" if ok else ("; ".join(errors) if errors else "未导入任何账号")
        if count > 0:
            publish("account_imported", {"platform": self.platform_id})
        return {"ok": ok, "count": count, "message": msg, "errors": errors}

    def delete_accounts(self, ids: List[str]) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标邮箱", "error": "请提供目标邮箱", "count": 0}
        if len(ids) == 1:
            ok, msg = delete_kiro_account(ids[0])
            res: Dict[str, Any] = {
                "ok": ok,
                "message": msg,
                "count": 1 if ok else 0,
                "deleted": [ids[0]] if ok else [],
                "errors": [] if ok else [msg],
            }
        else:
            raw = delete_kiro_accounts(ids)
            count = int(raw.get("count", 0))
            errors = raw.get("errors") or []
            msg = raw.get("message") or (
                f"已删除 {count} 个 Kiro 账号" + (f"（失败 {len(errors)} 个）" if errors else "")
            )
            res = {
                **raw,
                "ok": bool(raw.get("ok", count > 0)),
                "message": msg,
                "count": count,
            }
        publish("account_deleted", {"platform": self.platform_id, "targets": ids})
        return res

    def set_accounts_enabled(self, ids: List[str], enabled: bool) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标邮箱", "error": "请提供目标邮箱", "count": 0}
        if len(ids) == 1:
            ok, msg = set_kiro_account_enabled(ids[0], enabled)
            res: Dict[str, Any] = {
                "ok": ok,
                "message": msg,
                "enabled": bool(enabled),
                "count": 1 if ok else 0,
                "updated": [ids[0]] if ok else [],
            }
        else:
            raw = set_kiro_accounts_enabled(ids, enabled)
            count = int(raw.get("count", 0))
            action = "启用" if enabled else "停用"
            msg = raw.get("message") or f"已{action} {count} 个 Kiro 账号"
            res = {
                **raw,
                "ok": bool(raw.get("ok", count > 0)),
                "message": msg,
                "enabled": bool(enabled),
                "count": count,
            }
        publish("account_updated", {"platform": self.platform_id, "targets": ids})
        return res

    def update_account(self, account_id: str, updates: Dict[str, Any]) -> Tuple[bool, str]:
        alias = updates.get("alias") or updates.get("note") or ""
        ok, msg = set_kiro_account_alias(account_id, alias)
        publish("account_updated", {"platform": self.platform_id, "target": account_id})
        return ok, msg

    def export_accounts(self, ids: Optional[List[str]] = None) -> Dict[str, Any]:
        return export_kiro_accounts(ids)

    def get_processes(self) -> List[Dict[str, Any]]:
        return get_kiro_processes()

    def kill_processes(self, force: bool = False) -> Dict[str, Any]:
        return kill_old_kiro_processes(force=force)

    def handle_custom_action(self, action: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if action == "sync-local":
            count = auto_sync_local_kiro()
            publish("account_imported", {"platform": self.platform_id})
            return {"ok": True, "count": count, "message": f"已从本地同步/更新 {count} 个 Kiro 账号"}
        elif action == "restore-token":
            force = bool(body.get("force", False))
            res = restore_active_kiro_token(force=force)
            if res.get("ok") and res.get("refreshed"):
                publish("account_updated", {"platform": self.platform_id})
            return res
        elif action == "verify":
            emails = body.get("emails") or body.get("email")
            if isinstance(emails, str):
                emails = [emails]
            results = verify_all_kiro_accounts(
                reason="manual_verify",
                emails=emails if emails else None,
                force_refresh=True,
            )
            publish("account_updated", {"platform": self.platform_id})
            return {"ok": True, "results": results, "message": f"已刷新 {len(results)} 个 Kiro 账号额度"}
        return None
