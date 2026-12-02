"""AWS OIDC and Desktop Auth protocol for Kiro IDE / CLI."""
from __future__ import annotations

import hashlib
import logging
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ...config import get_proxy_opener
from ...kiro import (
    normalize_kiro_auth_identity,
    refresh_kiro_token as _refresh_kiro_token,
    resolve_kiro_auth_flow,
)

logger = logging.getLogger("kiro.auth")

KIRO_IDE_VERSION = "0.12.333"
AWS_SDK_VERSION = "1.0.39"
DEFAULT_REGION = "us-east-1"
KIRO_AUTH_BASE = "https://prod.us-east-1.auth.desktop.kiro.dev"
KIRO_START_URL = "https://view.awsapps.com/start"

KIRO_BUILDER_ID_PLACEHOLDER_ARN = (
    "arn:aws:codewhisperer:us-east-1:638616132270:profile/AAAACCCCXXXX"
)
KIRO_SOCIAL_PROFILE_ARN = (
    "arn:aws:codewhisperer:us-east-1:699475941385:profile/EHGA3GRVQMUK"
)
KIRO_OIDC_SCOPES = [
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
    "codewhisperer:transformations",
    "codewhisperer:taskassist",
]

_CACHED_MACHINE_ID: Optional[str] = None


def get_kiro_machine_id() -> str:
    """Derive stable 64-char hex machineId matching Kiro IDE format."""
    global _CACHED_MACHINE_ID
    if _CACHED_MACHINE_ID:
        return _CACHED_MACHINE_ID

    device_id = None
    for p in ("/var/lib/dbus/machine-id", "/etc/machine-id"):
        try:
            val = Path(p).read_text(encoding="utf-8").strip()
            if val:
                device_id = val
                break
        except Exception:
            continue

    if not device_id:
        try:
            device_id = f"kiro-ai-manage/{platform.node()}"
        except Exception:
            device_id = "kiro-ai-manage-default-id"

    _CACHED_MACHINE_ID = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return _CACHED_MACHINE_ID


def get_kiro_ua_os() -> str:
    s = os.name.lower()
    if "nt" in s:
        return "win32"
    if "darwin" in sys.platform.lower():
        return "macos"
    return "linux"


def kiro_user_agent() -> str:
    mid = get_kiro_machine_id()
    return (
        f"aws-sdk-js/{AWS_SDK_VERSION} ua/2.1 os/{get_kiro_ua_os()} lang/js "
        f"md/nodejs#22.23.2 api/codewhispererstreaming#{AWS_SDK_VERSION} "
        f"m/E KiroIDE-{KIRO_IDE_VERSION}-{mid}"
    )


def kiro_amz_user_agent() -> str:
    mid = get_kiro_machine_id()
    return f"aws-sdk-js/{AWS_SDK_VERSION} KiroIDE-{KIRO_IDE_VERSION}-{mid}"


def compute_client_id_hash(start_url: Optional[str] = None) -> str:
    url = (start_url or KIRO_START_URL).strip()
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def service_region(region: Optional[str] = None) -> str:
    if region and region.startswith("eu-"):
        return "eu-central-1"
    return "us-east-1"


def q_endpoint(region: Optional[str] = None) -> str:
    return f"https://q.{service_region(region)}.amazonaws.com"


def q_fallback_endpoint(region: Optional[str] = None) -> str:
    reg = "eu-central-1" if service_region(region) == "us-east-1" else "us-east-1"
    return f"https://q.{reg}.amazonaws.com"


def refresh_kiro_token(
    token_or_account: Dict[str, Any], force: bool = False
) -> Tuple[bool, Dict[str, Any], str]:
    """Refresh Kiro access token via Desktop Auth (Social) or AWS OIDC.

    Delegates to the canonical implementation in ``agy.kiro`` so the flow is always
    picked from the credential shape (Builder ID records are often mislabeled as
    authMethod="social", which used to send their token to the social endpoint and
    fail with HTTP 401 Unauthorized).
    """
    return _refresh_kiro_token(token_or_account, force=force)


def is_kiro_token_stale(token_dict: Dict[str, Any], margin_seconds: int = 600) -> bool:
    """Check if token is expired or within margin_seconds of expiry."""
    creds = token_dict.get("credentials") if isinstance(token_dict.get("credentials"), dict) else token_dict
    exp = creds.get("expiresAt")
    if not exp:
        return True
    try:
        if isinstance(exp, (int, float)):
            exp_dt = datetime.fromtimestamp(exp / 1000.0, tz=timezone.utc) if exp > 1e11 else datetime.fromtimestamp(exp, tz=timezone.utc)
        else:
            clean = str(exp).replace("Z", "+00:00")
            exp_dt = datetime.fromisoformat(clean)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        diff = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        return diff < margin_seconds
    except Exception:
        return True
