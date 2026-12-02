"""Process monitor for each agent runtime.

Detection is by the executable (including python/node/bun/env wrappers), not by a
name mentioned somewhere in the command line. Serena started with ``--context
codex`` and the grok2api service are not Codex or Grok workers.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger("agy.process")

AGENT_ORDER = ("antigravity", "kiro", "codex", "claude", "cursor", "grok")
_WRAPPER_NAMES = frozenset({"env", "node", "nodejs", "bun"})
_EVAL_FLAGS = frozenset({"-c", "-e", "-m", "--eval", "-p", "--print"})


def _is_wrapper_name(name: str) -> bool:
    low = name.lower()
    return low in _WRAPPER_NAMES or low.startswith("python")


def _resolve_effective_basename(exe: str, cmd: str) -> str:
    """Resolve the true target executable basename, unwrapping python*/node/bun/env."""
    exe_base = Path(exe).name if exe else ""
    tokens = cmd.split() if cmd else []

    if exe_base and not _is_wrapper_name(exe_base):
        return exe_base

    if not tokens:
        return exe_base

    # Shebang script case: /proc/<pid>/exe is /usr/bin/python3 while argv[0] is the script.
    first_base = Path(tokens[0]).name
    if first_base and not _is_wrapper_name(first_base) and not first_base.startswith("-"):
        return first_base

    # Walk past wrapper executables, env VAR=VAL assignments, and wrapper flags.
    idx = 0
    in_env = False
    while idx < len(tokens):
        tok = tokens[idx]
        base = Path(tok).name
        low = base.lower()
        if _is_wrapper_name(low):
            in_env = low == "env"
            idx += 1
            continue
        if in_env and "=" in tok and not tok.startswith("-"):
            idx += 1
            continue
        if tok in _EVAL_FLAGS:
            # Inline code/module execution (e.g. `python3 -m agy.cli`, `node -e ...`)
            return exe_base or first_base
        if tok.startswith("-"):
            # Skip short/long wrapper flags (e.g. `-u`, `-S`, `--max-old-space-size=...`)
            idx += 1
            continue
        return base

    return exe_base or first_base


def _get_protected_pids() -> Set[int]:
    """Collect PIDs of PID 0, 1, the current process, and all its ancestors.
    Ensures that active session/host workers and their parent managers are never killed.
    """
    protected: Set[int] = {0, 1}
    try:
        p = os.getpid()
        while p > 0:
            protected.add(p)
            try:
                with open(f"/proc/{p}/status", "r") as f:
                    ppid = None
                    for line in f:
                        if line.startswith("PPid:"):
                            ppid = int(line.split()[1])
                            break
                    if ppid and ppid > 0 and ppid not in protected:
                        p = ppid
                    else:
                        break
            except Exception:
                break
    except Exception:
        pass
    return protected


def _classify_acp_subtype(exe: str, cmd: str) -> Optional[str]:
    """Return Antigravity ACP subtype ('agy_acp_server' or 'localharness_external')."""
    base = _resolve_effective_basename(exe, cmd)
    if base in ("agy_acp_server.par", "agy_acp_server"):
        return "agy_acp_server"
    if base == "localharness_external":
        return "localharness_external"
    return None


def _classify_process(exe: str, cmd: str) -> Optional[str]:
    if not cmd or "<defunct>" in cmd or cmd.startswith("["):
        return None
    low = cmd.lower()
    if "grok2api" in low or "serena" in low:
        return None
    base = _resolve_effective_basename(exe, cmd)
    if not base:
        return None
    if os.environ.get("AGY_T3_MODE") == "1" and base == "codex" and "app-server" in cmd:
        return "codex"
    if base in ("agy_acp_server.par", "agy_acp_server", "localharness_external"):
        return "antigravity"
    if base == "cursor-agent":
        return "cursor"
    if base in ("kiro-cli", "kiro-cli-chat") and re.search(r"(^|\s)acp(\s|$)", cmd):
        return "kiro"
    if base == "codex" and ("acp" in low or "acp-binaries" in cmd):
        return "codex"
    if base == "claude" and ("acp" in low or "acp-binaries" in cmd):
        return "claude"
    if base == "grok" and (
        ".grok/bin/grok" in cmd or "acp-binaries" in cmd or re.search(r"(^|\s)acp(\s|$)", cmd)
    ):
        return "grok"
    return None


def is_process_active(pid: int, cpu: Optional[float] = None) -> Tuple[bool, str]:
    """Check whether an agent process is actively running a turn or performing work.

    When ``cpu`` is already parsed from a single ``ps`` scan, pass it in to avoid
    forking a per-PID ``ps -p`` subprocess.
    """
    try:
        os.kill(pid, 0)
    except OSError:
        return False, "已退出"

    # Check open file descriptors for recent log file writes (within 60s)
    now = time.time()
    min_delta = 999999.0
    try:
        fd_dir = f"/proc/{pid}/fd"
        for link in os.listdir(fd_dir):
            try:
                target = os.readlink(os.path.join(fd_dir, link))
                if any(x in target for x in (".log", "INFO", "WARNING", "ERROR")):
                    mtime = os.path.getmtime(target)
                    delta = now - mtime
                    if delta < min_delta:
                        min_delta = delta
            except OSError:
                pass
    except OSError:
        pass

    if min_delta < 60:
        return True, f"活跃交互中 ({int(min_delta)}s 前写入)"

    # Check CPU usage (prefer pre-parsed cpu float to avoid extra subprocesses)
    cpu_val: Optional[float] = cpu
    if cpu_val is None:
        try:
            out = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "%cpu="],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            cpu_val = float(out) if out else 0.0
        except Exception:
            cpu_val = 0.0

    if cpu_val > 1.0:
        return True, f"CPU活跃中 ({cpu_val}%)"

    status_desc = f"空闲/疑似挂起 ({int(min_delta)}s 前日志)" if min_delta < 99999 else "空闲/挂起"
    return False, status_desc


def _scan_processes_grouped() -> Dict[str, List[Dict[str, Any]]]:
    """Perform a single ``ps`` scan and partition recognized agent processes by platform."""
    grouped: Dict[str, List[Dict[str, Any]]] = {k: [] for k in AGENT_ORDER}
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid,ppid,user,pcpu,pmem,etime,args"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.warning("Error scanning agent processes: %s", exc)
        return grouped

    my_pid = os.getpid()
    my_ppid = os.getppid()

    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"\s+", line, maxsplit=6)
        if len(parts) < 7:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        if pid == my_pid or pid == my_ppid:
            continue

        cmd = parts[6]
        exe = cmd.split()[0] if cmd else ""
        kind = _classify_process(exe, cmd)
        if not kind:
            continue

        try:
            cpu_float = float(parts[3])
        except ValueError:
            cpu_float = 0.0

        active, status_desc = is_process_active(pid, cpu=cpu_float)
        acp_subtype = _classify_acp_subtype(exe, cmd) if kind == "antigravity" else None

        grouped[kind].append({
            "pid": pid,
            "ppid": ppid,
            "user": parts[2],
            "cpu": f"{parts[3]}%",
            "mem": f"{parts[4]}%",
            "etime": parts[5],
            "type": acp_subtype or kind,
            "platform": kind,
            "cmd": cmd,
            "command": cmd,
            "is_active": active,
            "status_desc": status_desc,
        })

    for key in AGENT_ORDER:
        grouped[key].sort(key=lambda item: item["pid"])
    return grouped


def list_all_agent_processes() -> Dict[str, List[Dict[str, Any]]]:
    """Single-scan process listing grouped by platform key."""
    return _scan_processes_grouped()


def list_agent_processes(platform: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return running worker processes, optionally filtered to one agent platform."""
    grouped = _scan_processes_grouped()
    if platform:
        return list(grouped.get(platform.lower(), []))
    results: List[Dict[str, Any]] = []
    for key in AGENT_ORDER:
        results.extend(grouped[key])
    return results


def get_acp_processes(kinds: Optional[tuple] = None) -> List[Dict[str, Any]]:
    """Scan Antigravity ACP-related processes (servers and harness) via shared parser."""
    allowed = tuple(kinds) if kinds else ("agy_acp_server", "localharness_external")
    procs = _scan_processes_grouped().get("antigravity", [])
    results = [p for p in procs if p.get("type") in allowed]
    return sorted(results, key=lambda x: (x["type"] != "agy_acp_server", x["pid"]))


def _collect_direct_children(pid: int, protected_set: Set[int]) -> List[int]:
    children: List[int] = []
    try:
        out = subprocess.check_output(["pgrep", "-P", str(pid)], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                cpid = int(line)
                if cpid not in protected_set:
                    children.append(cpid)
    except Exception:
        pass
    return children


def _terminate_pids_batch(
    root_pids: Iterable[int],
    timeout: float = 2.0,
    protected_set: Optional[Set[int]] = None,
) -> Tuple[List[int], List[int]]:
    """Batch SIGTERM all targets + children, wait once, SIGKILL survivors, verify exit.

    Returns ``(exited_pids, still_alive_pids)``.
    """
    prot = protected_set if protected_set is not None else _get_protected_pids()
    from .t3_adapter import protected_pid

    targets: List[int] = []
    seen: Set[int] = set()
    for rpid in root_pids:
        if rpid <= 1 or rpid in prot or rpid in seen:
            continue
        seen.add(rpid)
        targets.append(rpid)
        for cpid in _collect_direct_children(rpid, prot):
            if cpid not in seen and not protected_pid(cpid):
                seen.add(cpid)
                targets.append(cpid)

    if not targets:
        return [], []

    # 1. Batch SIGTERM
    for p in targets:
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass

    # 2. Single shared wait loop for graceful exit
    deadline = time.monotonic() + max(0.0, float(timeout))
    alive = list(targets)
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        still_alive: List[int] = []
        for p in alive:
            try:
                os.kill(p, 0)
                still_alive.append(p)
            except OSError:
                pass
        alive = still_alive

    # 3. SIGKILL any remaining survivors
    if alive:
        for p in alive:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass

        # 4. Verify process exit after SIGKILL
        kill_deadline = time.monotonic() + 0.5
        while alive and time.monotonic() < kill_deadline:
            time.sleep(0.05)
            still_alive = []
            for p in alive:
                try:
                    os.kill(p, 0)
                    still_alive.append(p)
                except OSError:
                    pass
            alive = still_alive

    alive_set = set(alive)
    exited = [p for p in targets if p not in alive_set]
    return exited, alive


def _read_proc_exe_and_cmd(pid: int) -> Tuple[str, str]:
    """Read (exe, cmd) for a PID from /proc safely."""
    with open(f"/proc/{pid}/cmdline", "rb") as f:
        raw = f.read()
    parts = [seg.decode("utf-8", errors="ignore") for seg in raw.split(b"\0") if seg]
    cmd = " ".join(parts).strip()
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        exe = parts[0] if parts else ""
    return exe, cmd


def kill_process_by_pid(pid: int, timeout: float = 2.0) -> Dict[str, Any]:
    """Safely terminate a single managed agent process and its direct children."""
    from .t3_adapter import protected_pid

    if protected_pid(pid):
        return {
            "ok": False,
            "killed_count": 0,
            "message": "保护 T3 宿主、运行中的任务及其他服务进程，未执行终止。",
            "protected_count": 1,
        }

    protected_set = _get_protected_pids()
    if pid <= 1 or pid in protected_set:
        return {"ok": False, "killed_count": 0, "message": "无法终止系统、宿主或当前会话进程"}

    try:
        exe, cmd = _read_proc_exe_and_cmd(pid)
    except OSError:
        return {"ok": False, "killed_count": 0, "message": f"进程 PID {pid} 不存在或已退出"}

    kind = _classify_process(exe, cmd)
    if not kind:
        return {"ok": False, "killed_count": 0, "message": f"PID {pid} 不是受管理的智能体工作进程"}

    exited, still_alive = _terminate_pids_batch([pid], timeout=timeout, protected_set=protected_set)
    if pid in still_alive:
        return {
            "ok": False,
            "pid": pid,
            "killed_pids": exited,
            "killed_count": len(exited),
            "still_alive": still_alive,
            "message": f"进程 PID {pid} 在 SIGKILL 后仍未退出",
        }

    return {
        "ok": True,
        "pid": pid,
        "killed_pids": exited,
        "killed_count": len(exited),
        "message": f"已成功终止进程 PID {pid} 及关联子进程",
    }


def _kill_process_list(
    platform: str,
    procs: List[Dict[str, Any]],
    only_stuck: bool = True,
    timeout: float = 2.0,
) -> Dict[str, Any]:
    if not procs:
        return {
            "ok": True,
            "killed_count": 0,
            "protected_count": 0,
            "message": f"当前无运行中的 {platform} 进程",
            "pids": [],
        }

    from .t3_adapter import protected_pid

    protected_pids = _get_protected_pids()
    to_kill: List[int] = []
    protected: List[Tuple[int, str]] = []

    for p in procs:
        pid = p["pid"]
        if pid in protected_pids or protected_pid(pid):
            protected.append((pid, "宿主/会话进程保护"))
            continue
        active = bool(p.get("is_active"))
        reason = str(p.get("status_desc") or "活跃中")
        if only_stuck and active:
            protected.append((pid, reason))
        else:
            to_kill.append(pid)

    if not to_kill:
        msg = f"已保护 {len(protected)} 个正在活跃执行或宿主会话的 {platform} 进程，未发现需清理的进程。"
        return {
            "ok": True,
            "killed_count": 0,
            "protected_count": len(protected),
            "message": msg,
            "pids": [],
        }

    killed, still_alive = _terminate_pids_batch(to_kill, timeout=timeout, protected_set=protected_pids)

    if still_alive:
        msg = f"已清理 {len(killed)} 个进程，但 {len(still_alive)} 个进程未退出 (PID: {', '.join(map(str, still_alive))})"
    else:
        msg = f"已清理 {len(killed)} 个{'卡死/挂起' if only_stuck else ''}进程"
    if protected:
        msg += f"，并安全保护了 {len(protected)} 个正在执行的活跃进程"

    return {
        "ok": len(still_alive) == 0,
        "killed_count": len(killed),
        "protected_count": len(protected),
        "still_alive": still_alive,
        "message": msg,
        "pids": killed,
    }


def kill_old_acp_processes(
    timeout: float = 3.0,
    force: bool = False,
    kinds: Optional[tuple] = None,
    **_kwargs,
) -> Dict[str, Any]:
    """Smart cleanup of Antigravity ACP processes, honoring ``kinds`` and ``force``."""
    if kinds:
        procs = get_acp_processes(kinds=kinds)
        return _kill_process_list("antigravity", procs, only_stuck=not force, timeout=timeout)
    return kill_agent_processes("antigravity", only_stuck=not force, timeout=timeout)


def kill_agent_processes(
    platform: str,
    only_stuck: bool = True,
    timeout: float = 2.0,
    target_pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Smart cleanup of agent processes.
    - If target_pid is specified: kills only that PID.
    - If only_stuck is True (default): protects active running processes and only terminates idle/stuck ones.
    - If only_stuck is False: terminates all processes for that platform (except protected hosts/ancestors).
    """
    if target_pid:
        return kill_process_by_pid(target_pid, timeout=timeout)

    procs = list_agent_processes(platform)
    return _kill_process_list(platform, procs, only_stuck=only_stuck, timeout=timeout)
