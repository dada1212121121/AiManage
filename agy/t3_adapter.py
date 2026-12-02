"""T3 account bridge: actual profile paths, no signals to active providers or hosts."""
from __future__ import annotations

import asyncio
import copy
import functools
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("agy.t3_adapter")

ROOT = Path(os.environ.get("T3_ROOT", "/mnt/nvme-data/t3code"))
HOME = Path(os.environ.get("AGY_RUNTIME_HOME", str(ROOT / "agent-home")))
INSTANCES = {
    "codex": "codex",
    "claude": "claudeAgent",
    "cursor": "cursor",
    "grok": "grok-build",
    "kiro": "kiro",
    "antigravity": "antigravity",
}
TERMINAL = ("completed", "failed", "cancelled", "interrupted", "rolled_back")


def enabled() -> bool:
    return os.environ.get("AGY_T3_MODE") == "1"


def busy(platform: str) -> bool:
    instance = INSTANCES.get(platform, platform)
    db_uri = f"file:{ROOT / 'home/userdata/statev2.sqlite'}?mode=ro"
    connection = sqlite3.connect(db_uri, uri=True, timeout=10)
    try:
        placeholders = ",".join("?" for _ in TERMINAL)
        row = connection.execute(
            f"select count(*) from orchestration_v2_projection_runs "
            f"where provider_instance_id=? and status not in ({placeholders})",
            (instance, *TERMINAL),
        ).fetchone()
        return bool(row and row[0] > 0)
    finally:
        connection.close()


def settings() -> Dict[str, Any]:
    return json.loads((ROOT / "home/userdata/settings.json").read_text(encoding="utf-8"))


def check_switch(platform: str, target: Optional[str] = None) -> Optional[str]:
    if not enabled():
        return None
    try:
        if busy(platform):
            return "该智能体仍有正在运行的 T3 任务，完成后再切换；本次未改凭据。"
        instance = settings().get("providerInstances", {}).get(INSTANCES.get(platform, ""))
        if not instance or not instance.get("enabled", False):
            return "此智能体在 T3 尚未启用，不能执行切号。"
        if platform in ("codex", "claude"):
            # Current instances use API gateways. OAuth files must not silently override them.
            name = "OPENAI_API_KEY" if platform == "codex" else "ANTHROPIC_AUTH_TOKEN"
            if any(v.get("name") == name for v in instance.get("environment", [])):
                return "T3 当前实例使用 API 网关密钥；OAuth 号池不控制该密钥。请在 T3 服务提供方中管理 API 凭据。"
        if platform == "cursor" and target is not None:
            from .agents import PLATFORMS

            record = None
            pool_dir = PLATFORMS["cursor"]["pool_dir"]
            if pool_dir.is_dir():
                for path in pool_dir.glob("*.json"):
                    try:
                        row = json.loads(path.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if target in (row.get("email"), row.get("id"), path.stem):
                        record = row
                        break
            raw = (record or {}).get("raw_auth") or {}
            key = raw.get("apiKey") or (record or {}).get("apiKey")
            if not key:
                return "此账号没有 T3 Cursor SDK 所需的 API key；保留账号记录，请先完成 Cursor 登录或导入带 API key 的账号。"
        return None
    except Exception as exc:
        logger.warning("T3 check_switch failed for %s (target=%s): %s", platform, target, exc, exc_info=True)
        return "无法核实 T3 运行状态，未执行切号；请稍后重试。"


async def _refresh(platform: str, key: Optional[str] = None) -> None:
    import aiohttp

    scripts_dir = str(ROOT / "migration" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from integration_rpc import Rpc

    instance_id = INSTANCES[platform]
    async with aiohttp.ClientSession(trust_env=False) as session:
        rpc = await Rpc.connect(session)
        try:
            if key:
                config = await rpc.send("server.getConfig", {}, 15)
                instance = copy.deepcopy(config["settings"]["providerInstances"][instance_id])
                variables = [v for v in instance.get("environment", []) if v.get("name") != "CURSOR_API_KEY"]
                variables.append({"name": "CURSOR_API_KEY", "value": key, "sensitive": True})
                instance["environment"] = variables
                response = await rpc.send(
                    "server.updateSettings",
                    {
                        "patch": {},
                        "providerInstanceMutation": {
                            "operation": "upsert",
                            "instanceId": instance_id,
                            "instance": instance,
                        },
                    },
                    15,
                )
                if isinstance(response, dict) and "error" in response:
                    raise RuntimeError(f"T3 rejected the credential update: {response.get('error')}")
            await rpc.send(
                "server.refreshProviders",
                {
                    "instanceId": instance_id,
                    "fresh": True,
                    "refreshModels": platform in ("cursor", "antigravity"),
                },
                35,
            )
        finally:
            await rpc.close()


def refresh(platform: str, target: Optional[str] = None) -> None:
    key = None
    if platform == "cursor":
        from .agents import PLATFORMS

        pool_dir = PLATFORMS["cursor"]["pool_dir"]
        if pool_dir.is_dir():
            for path in pool_dir.glob("*.json"):
                try:
                    row = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if target in (row.get("email"), row.get("id"), path.stem):
                    key = (row.get("raw_auth") or {}).get("apiKey") or row.get("apiKey")
                    break
        if not key:
            raise RuntimeError("selected account does not include the required API key")
    asyncio.run(_refresh(platform, key))


def _extract_switched_label(response_msg: str, detail: Any, target: Optional[str]) -> Optional[str]:
    if isinstance(detail, dict):
        for key in ("active_email", "email", "target"):
            val = detail.get(key)
            if val:
                return str(val)
    if target:
        return str(target)
    return None


def protect_driver(driver):
    if not enabled():
        return driver
    for method in ("switch_account", "rollback", "auto_switch_next"):
        original = getattr(driver, method)

        @functools.wraps(original)
        def guarded(*args, __method=method, __original=original, **kwargs):
            target = (args[0] if args else kwargs.get("target")) if __method == "switch_account" else None
            refusal = check_switch(driver.platform_id, target)
            if refusal:
                return False, refusal, {"t3": True, "applied": False}
            if driver.platform_id == "cursor" and __method != "switch_account":
                return False, "请选择明确的 Cursor 账号，以便验证并同步 API key。", {"t3": True, "applied": False}
            response = __original(*args, **kwargs)
            if response[0]:
                detail = response[2] if len(response) > 2 else None
                switched_label = _extract_switched_label(response[1], detail, target)
                try:
                    refresh(driver.platform_id, switched_label or target)
                except Exception as exc:
                    logger.warning(
                        "T3 provider refresh failed after %s on %s (target=%s): %s",
                        __method,
                        driver.platform_id,
                        switched_label or target,
                        exc,
                        exc_info=True,
                    )
                    label_desc = f"（{switched_label}）" if switched_label else ""
                    fail_detail = dict(detail) if isinstance(detail, dict) else {}
                    fail_detail.update({
                        "t3": True,
                        "applied": True,
                        "verified": False,
                        "error": str(exc),
                    })
                    if switched_label:
                        fail_detail.setdefault("active_email", switched_label)
                    return (
                        False,
                        f"本地凭据已写入{label_desc}，但 T3 服务提供方刷新未通过（{exc}）；当前处于部分同步状态，请在 T3 检查提供方状态或点击回滚恢复原账号。",
                        fail_detail,
                    )
                if switched_label:
                    msg = f"已切换到 {switched_label} 并同步到 T3。请确认服务提供方状态；正在运行的任务未受影响。"
                elif response[1]:
                    msg = f"{response[1]} 已同步到 T3；正在运行的任务未受影响。"
                else:
                    msg = "已同步到 T3。请确认服务提供方状态；正在运行的任务未受影响。"
                return True, msg, detail
            return response

        setattr(driver, method, guarded)
    return driver


def _classify_proc_for_t3(cgroup: str, exe: str, cmdline_bytes: bytes) -> Optional[str]:
    """Classify a /proc process for T3 protection (pure helper for testability)."""
    if "/t3code.service" not in cgroup:
        return None
    parts = [seg.decode("utf-8", errors="replace") for seg in cmdline_bytes.split(b"\0") if seg]
    command = " ".join(parts).strip()
    eff_exe = exe or (parts[0] if parts else "")
    from .process import _classify_process

    return _classify_process(eff_exe, command)


def protected_pid(pid: int) -> bool:
    """Only a recognized idle T3 child is eligible for explicit cleanup."""
    if not enabled():
        return False
    try:
        cgroup = Path("/proc", str(pid), "cgroup").read_text(encoding="utf-8", errors="replace")
        cmdline_bytes = Path("/proc", str(pid), "cmdline").read_bytes()
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""
        # The main T3/Bun/Node host must never be treated as an account worker.
        platform = _classify_proc_for_t3(cgroup, exe, cmdline_bytes)
        if not platform:
            return True
        return busy(platform)
    except Exception as exc:
        logger.debug("protected_pid(%s) defaulted to protected: %s", pid, exc)
        return True
