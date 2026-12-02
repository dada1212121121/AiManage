"""Base Agent Driver Interface (SPI).

Defines the contract for all AI Agent management drivers.
Every supported platform implements this standard lifecycle.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple


class BaseAgentDriver(ABC):
    """Abstract Base Class for Agent Platform Drivers."""

    platform_id: str = ""
    display_name: str = ""

    @abstractmethod
    def get_status(self) -> Dict[str, Any]:
        """Return complete runtime status including accounts, active account, and metrics."""
        pass

    @abstractmethod
    def list_accounts(self) -> Dict[str, Any]:
        """Return account list and summary."""
        pass

    @abstractmethod
    def switch_account(self, target: str, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        """Switch active account to target ID or email."""
        pass

    @abstractmethod
    def rollback(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        """Roll back to previously active account."""
        pass

    @abstractmethod
    def auto_switch_next(self, clean_old_proc: bool = True) -> Tuple[bool, str, Any]:
        """Auto switch to next available healthy account."""
        pass

    @abstractmethod
    def check_quota(self, target: str, force_refresh: bool = False) -> Dict[str, Any]:
        """Perform quota and health diagnostics for specified account."""
        pass

    @abstractmethod
    def import_tokens(self, payload: str) -> Dict[str, Any]:
        """Parse, validate, and import credentials into pool."""
        pass

    @abstractmethod
    def delete_accounts(self, ids: List[str]) -> Dict[str, Any]:
        """Delete one or more accounts from pool."""
        pass

    @abstractmethod
    def set_accounts_enabled(self, ids: List[str], enabled: bool) -> Dict[str, Any]:
        """Enable or disable one or more accounts."""
        pass

    @abstractmethod
    def update_account(self, account_id: str, updates: Dict[str, Any]) -> Tuple[bool, str]:
        """Update account metadata e.g. alias."""
        pass

    @abstractmethod
    def export_accounts(self, ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Export accounts as JSON payload."""
        pass

    @abstractmethod
    def get_processes(self) -> List[Dict[str, Any]]:
        """Return running ACP/agent processes."""
        pass

    @abstractmethod
    def kill_processes(self, force: bool = False) -> Dict[str, Any]:
        """Terminate orphaned or stale agent processes."""
        pass

    def handle_custom_action(self, action: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Optional hook for platform-specific capabilities (e.g. Cursor probe, OAuth relay)."""
        return None
