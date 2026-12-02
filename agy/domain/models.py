"""Domain Data Contracts and Typed Models for AiManage.

Provides standardized, IDE-friendly data shapes without third-party dependencies (Pydantic).
Aligned with actual driver status, account, process, and mutation envelopes.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, TypedDict


class AccountModel(TypedDict, total=False):
    id: str
    email: str
    alias: Optional[str]
    enabled: bool
    is_active: bool
    plan: Optional[str]
    tier: Optional[str]
    auth_mode: Optional[str]
    authMethod: Optional[str]
    provider: Optional[str]
    region: Optional[str]
    status: Optional[str]
    status_code: Optional[str]
    status_text: Optional[str]
    latency_ms: Optional[float]
    quota: Optional[Dict[str, Any]]
    subscription: Optional[Dict[str, Any]]
    usage: Optional[Dict[str, Any]]
    cursor_usage: Optional[Dict[str, Any]]
    ttl_seconds: Optional[int]
    ttl_desc: Optional[str]
    file_exists: Optional[bool]
    project_id: Optional[str]
    scopes: Optional[List[str]]
    has_aicode: Optional[bool]
    added_at: Optional[str]
    created_at: Optional[str]
    last_verified: Optional[str]
    last_checked: Optional[str]
    last_switched: Optional[str]
    updated_at: Optional[Any]
    extra: Optional[Dict[str, Any]]


class ProcessInfo(TypedDict, total=False):
    pid: int
    ppid: int
    user: str
    cpu: str
    mem: str
    etime: str
    type: str
    platform: str
    cmd: str
    command: str
    is_active: bool
    status_desc: str


class SwitchResult(TypedDict, total=False):
    ok: bool
    message: str
    active_email: Optional[str]
    backup_path: Optional[str]
    backup: Optional[str]
    cleanup: Optional[Dict[str, Any]]
    detail: Optional[Dict[str, Any]]
    accounts: Optional[List[Dict[str, Any]]]
    t3: Optional[bool]
    applied: Optional[bool]
    verified: Optional[bool]
    error: Optional[str]


class BatchActionResult(TypedDict, total=False):
    ok: bool
    message: str
    count: int
    enabled: Optional[bool]
    deleted: Optional[List[str]]
    updated: Optional[Any]
    errors: Optional[List[str]]
    error: Optional[str]


class PlatformStatus(TypedDict, total=False):
    ok: bool
    accounts: List[AccountModel]
    active_email: Optional[str]
    active_account: Optional[str]
    count: int
    total: int
    running_procs_count: int
    running_procs: List[ProcessInfo]
    history: List[Dict[str, Any]]
    keepalive: Dict[str, Any]
    updated_at: Optional[str]


class QuotaDiagnostics(TypedDict, total=False):
    ok: bool
    valid: bool
    email: str
    status: str
    status_code: str
    status_text: str
    tier: Optional[str]
    plan: Optional[str]
    project_id: Optional[str]
    scopes: Optional[List[str]]
    remaining: Optional[float]
    total: Optional[float]
    percent_used: Optional[float]
    usage: Optional[Dict[str, Any]]
    subscription: Optional[Dict[str, Any]]
    latency_ms: Optional[float]
    latency_total_ms: Optional[float]
    latency_refresh_ms: Optional[float]
    latency_userinfo_ms: Optional[float]
    expires_in: Optional[int]
    reset_time: Optional[str]
    last_checked: Optional[str]
    error: Optional[str]
