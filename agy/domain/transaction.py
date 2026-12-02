"""Switching Transaction State Machine (Two-Phase Commit).

Ensures atomic credential replacements with pre-flight checks,
timestamped backups, atomic file writes (0o600), process reconciliation,
and automated compensating rollbacks on failure.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..core.atomic_fs import atomic_write_json, atomic_write_text
from ..core.events import publish

logger = logging.getLogger("agy.domain.transaction")


def _write_atomic_secure(path: Path, payload_data: Any, mode: int = 0o600) -> None:
    """Atomically write JSON or text with restrictive permissions."""
    if isinstance(payload_data, (dict, list)):
        try:
            atomic_write_json(path, payload_data, indent=2, mode=mode)
        except TypeError:
            atomic_write_json(path, payload_data, indent=2)
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    else:
        text = str(payload_data)
        try:
            atomic_write_text(path, text, mode=mode)
        except TypeError:
            atomic_write_text(path, text)
            try:
                os.chmod(path, mode)
            except OSError:
                pass


class SwitchingTransaction:
    """Two-Phase Transaction Manager for credential switching."""

    def __init__(
        self,
        platform_id: str,
        target_path: Path,
        active_token_path: Path,
        backup_dir: Path,
        backup_prefix: Optional[str] = None,
    ):
        self.platform_id = platform_id
        self.target_path = Path(target_path)
        self.active_token_path = Path(active_token_path)
        self.backup_dir = Path(backup_dir)
        self.backup_prefix = backup_prefix
        self._created_backup: Optional[Path] = None

    def execute(
        self,
        payload_data: Any,
        clean_proc_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        mirror_paths: Optional[List[Path]] = None,
        clean_before_write: bool = False,
        publish_event: bool = True,
        mode: int = 0o600,
    ) -> Tuple[bool, str, Optional[Path], Optional[Dict[str, Any]]]:
        """Execute atomic switch transaction.

        Returns ``(success, message, backup_path, cleanup_info)``.
        """
        # Phase 1: Pre-flight & Backup
        if self.active_token_path.is_file():
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            if self.backup_prefix:
                ts = int(time.time())
                backup_file = self.backup_dir / f"{self.backup_prefix}_{ts}.json"
            else:
                ts_str = time.strftime("%Y%m%d_%H%M%S")
                backup_file = self.backup_dir / f"{self.active_token_path.name}.{ts_str}.bak"
            try:
                shutil.copy2(self.active_token_path, backup_file)
                try:
                    os.chmod(backup_file, mode)
                except OSError:
                    pass
                self._created_backup = backup_file
            except OSError as e:
                logger.warning("Failed to create timestamped backup: %s", e)

        cleanup_info: Optional[Dict[str, Any]] = None
        if clean_before_write and clean_proc_fn:
            try:
                cleanup_info = clean_proc_fn()
            except Exception as e:
                logger.warning("Pre-write process cleanup hook failed: %s", e)

        # Phase 2: Atomic Swap
        try:
            _write_atomic_secure(self.active_token_path, payload_data, mode=mode)

            # Sync mirrors if any
            if mirror_paths:
                for mirror in mirror_paths:
                    try:
                        mirror_file = mirror / self.active_token_path.name
                        _write_atomic_secure(mirror_file, payload_data, mode=mode)
                    except Exception as e:
                        logger.warning("Failed to mirror token to %s: %s", mirror, e)

        except Exception as exc:
            # Compensating rollback
            logger.error("Transaction swap failed for %s: %s. Rolling back...", self.platform_id, exc)
            self._compensate_rollback(mode=mode)
            return False, f"切号写盘失败，已自动回滚: {exc}", self._created_backup, cleanup_info

        # Phase 3: Process Reconcile (if not already run pre-write)
        if not clean_before_write and clean_proc_fn:
            try:
                cleanup_info = clean_proc_fn()
            except Exception as e:
                logger.warning("Process cleanup hook failed: %s", e)

        # Phase 4: Event Notification
        if publish_event:
            publish(
                "account_switched",
                {
                    "platform": self.platform_id,
                    "target": str(self.target_path),
                    "backup": str(self._created_backup) if self._created_backup else None,
                },
            )

        return True, "切号成功", self._created_backup, cleanup_info

    def _compensate_rollback(self, mode: int = 0o600) -> None:
        """Atomically restore active token from created backup if possible."""
        if self._created_backup and self._created_backup.is_file():
            try:
                prev_text = self._created_backup.read_text(encoding="utf-8")
                _write_atomic_secure(self.active_token_path, prev_text, mode=mode)
                logger.info(
                    "Successfully restored %s from backup %s",
                    self.active_token_path,
                    self._created_backup,
                )
            except OSError as e:
                logger.critical("Failed to restore from backup during rollback: %s", e)
