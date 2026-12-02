"""Kiro Process Supervisor and Management."""
from __future__ import annotations

from typing import Any, Dict, List

from ...process import kill_agent_processes, list_agent_processes


def kill_old_kiro_processes(force: bool = False) -> Dict[str, Any]:
    """Clean up Kiro ACP workers via unified process policy (protects active sessions unless force=True)."""
    return kill_agent_processes("kiro", only_stuck=not force)


def get_kiro_processes() -> List[Dict[str, Any]]:
    """List running kiro-cli ACP workers."""
    return list_agent_processes("kiro")
