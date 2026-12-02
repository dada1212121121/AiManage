"""Generic Agent Platform Driver for Codex, Claude, Cursor, Grok, etc."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from ..agents import (
    PLATFORMS,
    add_platform_account,
    delete_platform_account,
    delete_platform_accounts,
    export_platform_accounts,
    get_platform_accounts,
    probe_local_platform_auth,
    rollback_platform_account,
    set_platform_accounts_enabled,
    switch_platform_account,
    update_platform_account,
)
from ..core.events import publish
from ..oauth_login import complete_platform_oauth, poll_platform_oauth, start_platform_oauth
from .base import BaseAgentDriver

logger = logging.getLogger("agy.driver.generic")


class GenericPlatformDriver(BaseAgentDriver):
    def __init__(self, platform_id: str):
        self.platform_id = platform_id.lower()
        cfg = PLATFORMS.get(self.platform_id) or {}
        self.display_name = cfg.get("title") or self.platform_id.capitalize()

    def get_status(self) -> Dict[str, Any]:
        return get_platform_accounts(self.platform_id)

    def list_accounts(self) -> Dict[str, Any]:
        return get_platform_accounts(self.platform_id)

    def _resolve_target(self, target: str) -> str:
        """Resolve a 1-based numeric index to its email/id if applicable."""
        cleaned = str(target).strip()
        if cleaned.isdigit():
            idx = int(cleaned) - 1
            accts = self.list_accounts().get("accounts", [])
            if 0 <= idx < len(accts):
                return str(accts[idx].get("email") or accts[idx].get("id") or cleaned)
        return cleaned

    def switch_account(self, target: str, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        resolved = self._resolve_target(target)
        res = switch_platform_account(self.platform_id, resolved, clean_old_proc=clean_old_proc)
        if len(res) == 3:
            ok, msg, detail = res
        else:
            ok, msg = res
            detail = {}
        if ok:
            publish("account_switched", {"platform": self.platform_id, "target": resolved, "detail": detail})
        return ok, msg, detail

    def rollback(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        res = rollback_platform_account(self.platform_id, clean_old_proc=clean_old_proc)
        if len(res) == 3:
            ok, msg, detail = res
        else:
            ok, msg = res
            detail = {}
        if ok:
            publish("account_switched", {"platform": self.platform_id, "action": "rollback", "detail": detail})
        return ok, msg, detail

    def auto_switch_next(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        data = self.list_accounts()
        accounts = data.get("accounts", []) if isinstance(data, dict) else (data or [])
        enabled = [a for a in accounts if a.get("enabled", True)]
        if not enabled:
            return False, "没有可用的启用账号", None
        current_active = next((a for a in enabled if a.get("is_active")), None)
        if not current_active:
            target = enabled[0]
        else:
            try:
                curr_idx = enabled.index(current_active)
                next_idx = (curr_idx + 1) % len(enabled)
                target = enabled[next_idx]
            except ValueError:
                target = enabled[0]
        target_id = target.get("email") or target.get("id")
        return self.switch_account(target_id, clean_old_proc=clean_old_proc)

    def check_quota(self, target: str, force_refresh: bool = False) -> Dict[str, Any]:
        from ..platform_quota import refresh_saved

        res = refresh_saved(self.platform_id, target)
        publish("account_updated", {"platform": self.platform_id, "target": target})
        return res

    def import_tokens(self, payload: str) -> Dict[str, Any]:
        from ..platform_quota import import_many

        items = [{"token": payload.strip()}] if isinstance(payload, str) else payload
        res = import_many(self.platform_id, items)
        if isinstance(res, dict) and (res.get("ok") or res.get("count", 0) > 0):
            publish("account_imported", {"platform": self.platform_id})
        return res

    def delete_accounts(self, ids: List[str]) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标邮箱或账号ID", "error": "请提供目标邮箱或账号ID", "count": 0}
        if len(ids) == 1:
            ok, msg = delete_platform_account(self.platform_id, ids[0])
            res = {"ok": ok, "message": msg, "count": 1 if ok else 0}
        else:
            count, msg = delete_platform_accounts(self.platform_id, ids)
            res = {"ok": count > 0, "count": count, "message": msg}
        publish("account_deleted", {"platform": self.platform_id, "targets": ids})
        return res

    def set_accounts_enabled(self, ids: List[str], enabled: bool) -> Dict[str, Any]:
        if not ids:
            return {"ok": False, "message": "请提供目标账号ID", "error": "请提供目标账号ID", "count": 0}
        if len(ids) == 1:
            ok, msg = update_platform_account(self.platform_id, ids[0], {"enabled": bool(enabled)})
            res = {"ok": ok, "message": msg, "enabled": bool(enabled), "updated": ok, "count": 1 if ok else 0}
        else:
            count, msg = set_platform_accounts_enabled(self.platform_id, ids, bool(enabled))
            res = {"ok": count > 0, "count": count, "message": msg, "enabled": bool(enabled), "updated": count > 0}
        publish("account_updated", {"platform": self.platform_id, "targets": ids})
        return res

    def update_account(self, account_id: str, updates: Dict[str, Any]) -> Tuple[bool, str]:
        ok, msg = update_platform_account(self.platform_id, account_id, updates)
        publish("account_updated", {"platform": self.platform_id, "target": account_id})
        return ok, msg

    def export_accounts(self, ids: Optional[List[str]] = None) -> Dict[str, Any]:
        return export_platform_accounts(self.platform_id, ids)

    def get_processes(self) -> List[Dict[str, Any]]:
        from ..process import list_agent_processes

        return list_agent_processes(self.platform_id)

    def kill_processes(self, force: bool = False) -> Dict[str, Any]:
        from ..process import kill_agent_processes

        return kill_agent_processes(self.platform_id, only_stuck=not force)

    def handle_custom_action(self, action: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        # Platform-specific features without leaking into API handlers
        if action == "add":
            if self.platform_id == "cursor":
                from ..cursor_login import import_submitted

                res = import_submitted(body)
                if isinstance(res, dict) and res.get("ok"):
                    publish("account_imported", {"platform": self.platform_id})
                return res
            ok, msg = add_platform_account(self.platform_id, body)
            if ok:
                publish("account_imported", {"platform": self.platform_id})
            return {"ok": ok, "message": msg}

        elif action == "batch-add":
            from ..platform_quota import import_many

            res = import_many(self.platform_id, body.get("items") or [])
            if isinstance(res, dict) and (res.get("ok") or res.get("count", 0) > 0):
                publish("account_imported", {"platform": self.platform_id})
            return res

        elif action == "probe":
            if self.platform_id == "cursor":
                from ..cursor_login import import_local

                res = import_local()
                if isinstance(res, dict) and res.get("ok"):
                    publish("account_imported", {"platform": self.platform_id})
                return res
            ok, msg = probe_local_platform_auth(self.platform_id)
            if ok:
                publish("account_imported", {"platform": self.platform_id})
            return {"ok": ok, "message": msg}

        elif action == "oauth-start":
            return start_platform_oauth(self.platform_id)

        elif action == "oauth-callback":
            raw = body.get("callback_url") or body.get("code") or ""
            res = complete_platform_oauth(self.platform_id, raw)
            if isinstance(res, dict) and res.get("ok"):
                publish("account_imported", {"platform": self.platform_id})
            return res

        elif action == "oauth-poll":
            res = poll_platform_oauth(self.platform_id)
            if isinstance(res, dict) and res.get("ok") and (res.get("completed") or res.get("email") or res.get("imported")):
                publish("account_imported", {"platform": self.platform_id})
            return res

        elif action == "refresh":
            from ..platform_quota import refresh_saved

            email = body.get("email") or body.get("id") or ""
            res = refresh_saved(self.platform_id, email)
            publish("account_updated", {"platform": self.platform_id, "target": email})
            return res

        return None
