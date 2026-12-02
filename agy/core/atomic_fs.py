"""Cross-Platform Atomic File I/O Engine.

Ensures zero-corruption file replacements using temp files, fsync,
and atomic rename/replace semantics across Linux, macOS, and Windows.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional


def atomic_write_text(
    filepath: Path,
    content: str,
    encoding: str = "utf-8",
    mode: Optional[int] = None,
) -> None:
    """Atomically write text content to filepath.

    When ``mode`` is given on POSIX systems, permissions are restricted via
    ``os.fchmod`` *before* writing content so sensitive files are never exposed
    with overly broad permissions.
    """
    target = Path(filepath).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    # Create temporary file in the same directory to guarantee same filesystem partition
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding=encoding,
        dir=str(target.parent),
        prefix=f".tmp_{target.name}_",
        delete=False,
    ) as tf:
        tmp_name = tf.name
        try:
            if mode is not None and hasattr(os, "fchmod"):
                try:
                    os.fchmod(tf.fileno(), mode)
                except OSError:
                    pass
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        except Exception:
            try:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
            except OSError:
                pass
            raise

    # Atomically replace target with temp file
    try:
        os.replace(tmp_name, target)
    except OSError:
        try:
            # Fallback for Windows edge cases
            if os.name == "nt" and target.exists():
                target.unlink(missing_ok=True)
            shutil.move(tmp_name, target)
        except Exception:
            try:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
            except OSError:
                pass
            raise

    if mode is not None and not hasattr(os, "fchmod"):
        try:
            os.chmod(target, mode)
        except OSError:
            pass


def atomic_write_json(
    filepath: Path,
    data: Any,
    indent: int = 2,
    mode: Optional[int] = None,
) -> None:
    """Atomically write Python data structure as JSON."""
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(filepath, text, mode=mode)
