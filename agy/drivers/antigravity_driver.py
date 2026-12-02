"""Google Antigravity Driver Implementation."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from ..config import ACTIVE_TOKEN_PATH
from ..core.events import publish
from ..keepalive import keepalive_status
from ..process import get_acp_processes, kill_old_acp_processes
from ..runner import get_runner_state
from ..store import (
    auto_switch_next,
    check_single_account,
    delete_account,
    delete_accounts,
    export_accounts,
    get_active_account_email,
    list_accounts,
    load_history,
    onboard_account,
    rollback_token,
    set_account_alias,
    set_account_enabled,
    set_accounts_enabled,
    switch_account,
    verify_accounts,
    verify_all_accounts,
)
from .base import BaseAgentDriver

logger = logging.getLogger("agy.driver.antigravity")


class AntigravityDriver(BaseAgentDriver):
    platform_id = "antigravity"
    display_name = "Google Antigravity"

    def get_status(self) -> Dict[str, Any]:
        st = get_runner_state()
        st.update(list_accounts())
        st["hasToken"] = ACTIVE_TOKEN_PATH.is_file()
        procs = get_acp_processes()
        st["running_procs_count"] = len(procs)
        st["running_procs"] = procs
        st["history"] = load_history(30)
        st["keepalive"] = keepalive_status()

        # Optional kiro summary
        from ..kiro import list_kiro_accounts

        kiro_meta = list_kiro_accounts()
        st["kiro_summary"] = {
            "count": kiro_meta.get("total", 0),
            "active": kiro_meta.get("active_account"),
        }
        return st

    def list_accounts(self) -> Dict[str, Any]:
        return list_accounts()

    def _resolve_target_email(self, target: str) -> str:
        """Resolve a 1-based numeric index to its email (matching Kiro UX)."""
        cleaned = str(target).strip()
        if cleaned.isdigit():
            idx = int(cleaned) - 1
            accts = list_accounts().get("accounts", [])
            if 0 <= idx < len(accts):
                return str(accts[idx].get("email") or cleaned)
        return cleaned

    def switch_account(self, target: str, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        resolved = self._resolve_target_email(target)
        ok, msg, detail = switch_account(resolved, clean_old_proc=clean_old_proc, verify_first=False)
        out_detail = dict(detail) if isinstance(detail, dict) else {}
        if ok:
            out_detail.setdefault("active_email", resolved)
            publish("account_switched", {"platform": self.platform_id, "target": resolved})
        return ok, msg, out_detail

    def rollback(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        ok, msg = rollback_token(clean_old_proc=clean_old_proc)
        active_email = get_active_account_email() if ok else None
        detail: Dict[str, Any] = {}
        if active_email:
            detail["active_email"] = active_email
        if ok:
            publish("account_switched", {"platform": self.platform_id, "action": "rollback", "target": active_email})
        return ok, msg, detail or None

    def auto_switch_next(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        ok, msg, detail = auto_switch_next(clean_old_proc=clean_old_proc)
        out_detail = dict(detail) if isinstance(detail, dict) else {}
        if ok:
            active_email = get_active_account_email()
            if active_email:
                out_detail.setdefault("active_email", active_email)
            publish("account_switched", {"platform": self.platform_id, "action": "auto_switch", "target": active_email})
        return ok, msg, out_detail

    def check_quota(self, target: str, force_refresh: bool = False) -> Dict[str, Any]:
        diag = check_single_account(target)
        publish("account_updated", {"platform": self.platform_id, "target": target})
        return diag

    def import_tokens(self, payload: str) -> Dict[str, Any]:
        from ..api import import_tokens_payload

        res = import_tokens_payload(payload)
        if res.get("ok"):
            publish("account_imported", {"platform": self.platform_id})
        return res

    def delete_accounts(self, ids: List[str]) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标邮箱", "error": "请提供目标邮箱", "count": 0}
        if len(ids) == 1:
            ok, msg = delete_account(ids[0])
            res: Dict[str, Any] = {"ok": ok, "message": msg, "count": 1 if ok else 0}
        else:
            raw = delete_accounts(ids)
            count = int(raw.get("count", len(raw.get("deleted", []))))
            res = {
                **raw,
                "ok": bool(raw.get("ok", count > 0)),
                "message": raw.get("message") or f"已删除 {count} 个账号",
                "count": count,
            }
        publish("account_deleted", {"platform": self.platform_id, "targets": ids})
        return res

    def set_accounts_enabled(self, ids: List[str], enabled: bool) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标邮箱", "error": "请提供目标邮箱", "count": 0}
        if len(ids) == 1:
            ok, msg = set_account_enabled(ids[0], enabled)
            res: Dict[str, Any] = {"ok": ok, "message": msg, "enabled": bool(enabled), "count": 1 if ok else 0}
        else:
            raw = set_accounts_enabled(ids, enabled)
            count = int(raw.get("count", len(raw.get("updated", []))))
            action = "启用" if enabled else "停用"
            res = {
                **raw,
                "ok": bool(raw.get("ok", count > 0)),
                "message": raw.get("message") or f"已{action} {count} 个账号",
                "enabled": bool(enabled),
                "count": count,
            }
        publish("account_updated", {"platform": self.platform_id, "targets": ids})
        return res

    def update_account(self, account_id: str, updates: Dict[str, Any]) -> Tuple[bool, str]:
        alias = updates.get("alias") or updates.get("note") or ""
        ok, msg = set_account_alias(account_id, alias)
        publish("account_updated", {"platform": self.platform_id, "target": account_id})
        return ok, msg

    def export_accounts(self, ids: Optional[List[str]] = None) -> Dict[str, Any]:
        return export_accounts(ids)

    def get_processes(self) -> List[Dict[str, Any]]:
        return get_acp_processes()

    def kill_processes(self, force: bool = False) -> Dict[str, Any]:
        return kill_old_acp_processes(force=force)

    def handle_custom_action(self, action: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if action == "verify":
            emails = body.get("emails") or body.get("email")
            if isinstance(emails, str):
                emails = [emails]
            if emails:
                res = verify_accounts(emails)
            else:
                res = verify_all_accounts()
            publish("account_updated", {"platform": self.platform_id})
            fresh = self.get_status()
            return {
                "ok": True,
                "results": res,
                "message": f"已刷新 {len(res)} 个账号额度",
                "accounts": fresh.get("accounts"),
            }
        elif action == "onboard":
            email = body.get("email")
            project_id = body.get("project_id") or body.get("project") or ""
            res = onboard_account(email, str(project_id))
            if isinstance(res, dict) and res.get("ok"):
                publish("account_updated", {"platform": self.platform_id, "target": email})
            return res
        return None
