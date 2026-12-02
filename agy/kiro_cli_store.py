"""Bridge active Kiro credentials into kiro-cli's own secret store.

`kiro-cli` (and therefore the ACP worker) no longer reads
``~/.aws/sso/cache/kiro-auth-token.json``; it keeps its login in
``~/.local/share/kiro-cli/data.sqlite3`` (table ``auth_kv``). Writing only the
JSON token file leaves the CLI on the previous account, so a switch looks
successful in the UI while ``kiro-cli whoami`` still reports the old user.

This module mirrors the active credentials into that store using the exact
shape kiro-cli deserializes:

  social     -> kirocli:social:token        {access_token, expires_at, refresh_token,
                                             profile_arn, provider}
  builder id -> kirocli:odic:token          {access_token, expires_at, refresh_token,
                                             region, start_url, oauth_flow, scopes}
                kirocli:odic:device-registration {client_id, client_secret,
                                             client_secret_expires_at, region,
                                             oauth_flow, scopes}
  external   -> kirocli:external-idp:token

Only one login kind may be present: peers are removed so `whoami` and the ACP
worker do not stick to the previous auth.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from .config import KIRO_CLI_DB_PATH

logger = logging.getLogger("kiro.cli_store")

SOCIAL_KEY = "kirocli:social:token"
ODIC_KEY = "kirocli:odic:token"
DEVICE_REGISTRATION_KEY = "kirocli:odic:device-registration"
EXTERNAL_KEY = "kirocli:external-idp:token"

PEER_KEYS = {
    "social": (ODIC_KEY, EXTERNAL_KEY, DEVICE_REGISTRATION_KEY),
    "odic": (SOCIAL_KEY, EXTERNAL_KEY),
    "external": (SOCIAL_KEY, ODIC_KEY, DEVICE_REGISTRATION_KEY),
}

DEFAULT_START_URL = "https://view.awsapps.com/start"
DEFAULT_OAUTH_FLOW = "DeviceCode"
KIRO_OIDC_SCOPES = [
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
    "codewhisperer:transformations",
    "codewhisperer:taskassist",
]


def kiro_cli_store_available(db_path: Optional[Path] = None) -> bool:
    """True when kiro-cli is installed (its data dir exists)."""
    path = Path(db_path) if db_path else KIRO_CLI_DB_PATH
    return path.parent.is_dir()


def _is_external(creds: Dict[str, Any]) -> bool:
    method = str(creds.get("authMethod") or "").strip().lower()
    return (
        method in ("external", "external-idp", "externalidp")
        or bool(creds.get("issuerUrl") or creds.get("issuer_url"))
    )


def _social_provider(creds: Dict[str, Any]) -> str:
    # kiro-cli deserializes this as a lowercase enum: "Github" is accepted by
    # `whoami` but breaks chat with an opaque NoToken error.
    provider = str(creds.get("provider") or "github").strip().lower()
    return provider if provider in ("github", "google") else "github"


def sync_active_token_to_cli_store(
    creds: Dict[str, Any],
    flow: str,
    db_path: Optional[Path] = None,
    registration_path: Optional[Path] = None,
) -> bool:
    """Mirror `creds` (already written to the IDE token file) into kiro-cli's store.

    `flow` is the resolved auth flow: "social" or "builder-id".
    Always builds fresh entry dicts from scratch so fields like `start_url`,
    `profile_arn`, or stale device registrations never leak across accounts.
    Returns True when the store was updated.
    """
    path = Path(db_path) if db_path else KIRO_CLI_DB_PATH
    if not path.parent.is_dir():
        return False

    refresh_token = creds.get("refreshToken") or ""
    if not refresh_token:
        return False

    kind = "external" if _is_external(creds) else ("social" if flow == "social" else "odic")
    access_token = creds.get("accessToken") or ""
    expires_at = creds.get("expiresAt") or ""
    region = creds.get("region") or "us-east-1"
    profile_arn = creds.get("profileArn") or ""

    try:
        conn = sqlite3.connect(str(path), timeout=10.0)
        try:
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS auth_kv (key TEXT PRIMARY KEY, value TEXT)")

            for key in PEER_KEYS[kind]:
                cur.execute("DELETE FROM auth_kv WHERE key = ?", (key,))

            if kind == "social":
                entry: Dict[str, Any] = {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": expires_at,
                    "provider": _social_provider(creds),
                }
                if profile_arn:
                    entry["profile_arn"] = profile_arn
                cur.execute(
                    "INSERT OR REPLACE INTO auth_kv (key, value) VALUES (?, ?)",
                    (SOCIAL_KEY, json.dumps(entry)),
                )
                store_key = SOCIAL_KEY

            elif kind == "external":
                entry = {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": expires_at,
                }
                if profile_arn:
                    entry["profile_arn"] = profile_arn
                if creds.get("provider"):
                    entry["provider"] = creds["provider"]
                cur.execute(
                    "INSERT OR REPLACE INTO auth_kv (key, value) VALUES (?, ?)",
                    (EXTERNAL_KEY, json.dumps(entry)),
                )
                store_key = EXTERNAL_KEY

            else:
                entry = {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": expires_at,
                    "region": region,
                    "start_url": creds.get("startUrl") or DEFAULT_START_URL,
                    "oauth_flow": creds.get("oauthFlow") or DEFAULT_OAUTH_FLOW,
                    "scopes": list(creds.get("scopes") or KIRO_OIDC_SCOPES),
                }
                if profile_arn:
                    entry["profile_arn"] = profile_arn
                cur.execute(
                    "INSERT OR REPLACE INTO auth_kv (key, value) VALUES (?, ?)",
                    (ODIC_KEY, json.dumps(entry)),
                )
                store_key = ODIC_KEY

                client_id = creds.get("clientId") or ""
                client_secret = creds.get("clientSecret") or ""
                if client_id and client_secret:
                    reg: Dict[str, Any] = {}
                    if registration_path:
                        try:
                            reg = json.loads(Path(registration_path).read_text(encoding="utf-8"))
                        except Exception:
                            reg = {}
                    cur.execute(
                        "INSERT OR REPLACE INTO auth_kv (key, value) VALUES (?, ?)",
                        (
                            DEVICE_REGISTRATION_KEY,
                            json.dumps(
                                {
                                    "client_id": client_id,
                                    "client_secret": client_secret,
                                    "client_secret_expires_at": reg.get("expiresAt", ""),
                                    "region": region,
                                    "oauth_flow": DEFAULT_OAUTH_FLOW,
                                    "scopes": reg.get("scopes") or list(KIRO_OIDC_SCOPES),
                                }
                            ),
                        ),
                    )
                else:
                    cur.execute("DELETE FROM auth_kv WHERE key = ?", (DEVICE_REGISTRATION_KEY,))

            conn.commit()
        finally:
            conn.close()
        logger.info("Kiro CLI store synced (%s) -> %s", kind, store_key)
        return True
    except Exception as exc:
        logger.warning("Failed to sync Kiro CLI store: %s", exc)
        return False
