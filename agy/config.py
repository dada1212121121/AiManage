"""Cross-platform configuration, environment detection, and path resolver."""
from __future__ import annotations

import os
import platform
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, List, Optional

SYSTEM = platform.system().lower()  # 'linux', 'darwin', 'windows'

# Explicit Shanghai Timezone (UTC+8)
SHANGHAI_TZ = timezone(timedelta(hours=8))

# Official Google Antigravity OAuth Client Credentials
DEFAULT_CLIENT_ID = os.environ.get("AGY_OAUTH_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = os.environ.get("AGY_OAUTH_CLIENT_SECRET", "")

def get_now_shanghai() -> datetime:
    """Return current datetime in Asia/Shanghai timezone (UTC+8)."""
    return datetime.now(SHANGHAI_TZ)

def get_now_str() -> str:
    """Return current timestamp string in Asia/Shanghai timezone (YYYY-MM-DD HH:MM:SS)."""
    return get_now_shanghai().strftime("%Y-%m-%d %H:%M:%S")

def format_shanghai_time(dt_or_str: Any) -> str:
    """Format any datetime or ISO string into Asia/Shanghai standard string."""
    if not dt_or_str:
        return ""
    if isinstance(dt_or_str, datetime):
        if dt_or_str.tzinfo is None:
            return dt_or_str.replace(tzinfo=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return dt_or_str.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(dt_or_str, str):
        try:
            clean = dt_or_str.replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean)
            return dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return dt_or_str
    return str(dt_or_str)

def get_home_dir() -> Path:
    """Resolve home directory across platforms."""
    if os.environ.get("CODEG_HOME"):
        return Path(os.environ["CODEG_HOME"])
    if os.environ.get("HOME"):
        return Path(os.environ["HOME"])
    if os.environ.get("USERPROFILE"):
        return Path(os.environ["USERPROFILE"])
    return Path.home()

HOME_DIR = get_home_dir()

def get_gemini_home() -> Path:
    """Resolve GEMINI_HOME directory."""
    if os.environ.get("GEMINI_HOME"):
        return Path(os.environ["GEMINI_HOME"])

    if os.environ.get("AGY_T3_MODE") == "1":
        return HOME_DIR / ".gemini"

    # Priority for Codeg server environment
    codeg_gemini = Path("/var/lib/codeg/.gemini")
    if codeg_gemini.is_dir():
        return codeg_gemini

    return HOME_DIR / ".gemini"

GEMINI_HOME = get_gemini_home()
ACP_DIR = GEMINI_HOME / "antigravity-acp"
ACCOUNTS_DIR = ACP_DIR / "accounts"
BACKUPS_DIR = ACP_DIR / "backups"
ACTIVE_TOKEN_PATH = ACP_DIR / "acp_token.json"
SETTINGS_PATH = ACP_DIR / "settings.json"
META_PATH = ACCOUNTS_DIR / "meta.json"
HISTORY_PATH = BACKUPS_DIR / "history.json"

# ============ Kiro IDE / CLI configurations ============
def get_kiro_sso_cache_dir() -> Path:
    """Resolve Kiro AWS SSO cache dir, preferring /var/lib/codeg/.aws/sso/cache."""
    if os.environ.get("AGY_T3_MODE") == "1":
        return HOME_DIR / ".aws" / "sso" / "cache"
    codeg_sso = Path("/var/lib/codeg/.aws/sso/cache")
    if codeg_sso.is_dir():
        return codeg_sso
    return HOME_DIR / ".aws" / "sso" / "cache"

KIRO_SSO_CACHE_DIR = get_kiro_sso_cache_dir()
KIRO_ACTIVE_TOKEN_PATH = KIRO_SSO_CACHE_DIR / "kiro-auth-token.json"
KIRO_DIR = ACP_DIR / "kiro"
KIRO_ACCOUNTS_DIR = KIRO_DIR / "accounts"
KIRO_BACKUPS_DIR = KIRO_DIR / "backups"
KIRO_META_PATH = KIRO_ACCOUNTS_DIR / "meta.json"
KIRO_HISTORY_PATH = KIRO_BACKUPS_DIR / "history.json"
KIRO_LOCAL_MANAGER_DIR = Path("/opt/web-desktop/apps/kiro-manager-lite")


def get_kiro_cli_data_dir() -> Path:
    """Resolve kiro-cli's own data dir (holds its secret store), preferring /var/lib/codeg."""
    if os.environ.get("AGY_T3_MODE") == "1":
        return HOME_DIR / ".local" / "share" / "kiro-cli"
    codeg_dir = Path("/var/lib/codeg/.local/share/kiro-cli")
    if codeg_dir.is_dir():
        return codeg_dir
    return HOME_DIR / ".local" / "share" / "kiro-cli"


# kiro-cli no longer reads ~/.aws/sso/cache/kiro-auth-token.json: it keeps the login in
# its own SQLite secret store, so switching the file alone never changes the CLI account.
KIRO_CLI_DATA_DIR = get_kiro_cli_data_dir()
KIRO_CLI_DB_PATH = KIRO_CLI_DATA_DIR / "data.sqlite3"

# Codeg built-in Antigravity (registry_id=antigravity-acp) may resolve credentials via:
#   GEMINI_HOME/antigravity-acp  (preferred; matches custom agent GEMINI_HOME)
#   AGY_HOME/antigravity-acp or $HOME/antigravity-acp
# Keep these mirrors in sync on every write so account manager stays compatible.
def get_builtin_token_mirror_dirs() -> List[Path]:
    """Dirs that receive the same official acp_token.json for Codeg built-in Antigravity.

    Only Codeg service paths — never the operator shell HOME (e.g. /root).
    """
    dirs: List[Path] = []
    seen = set()

    def _add_unique(p: Path) -> None:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    if os.environ.get("AGY_T3_MODE") == "1":
        root = Path(os.environ.get("T3_ROOT", "/mnt/nvme-data/t3code"))
        profiles = root / "home" / "userdata" / "providers" / "antigravity"
        _add_unique(ACP_DIR)
        if profiles.is_dir():
            try:
                profiles_resolved = profiles.resolve()
            except OSError:
                profiles_resolved = profiles
            for p in sorted(profiles.glob("*/antigravity-acp/settings.json")):
                try:
                    if p.resolve().is_relative_to(profiles_resolved):
                        _add_unique(p.parent)
                except OSError:
                    continue
        return dirs

    def add(p: Path) -> None:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen:
            return
        # refuse non-codeg homes
        acp_key = str(ACP_DIR.resolve() if ACP_DIR.exists() else ACP_DIR)
        if not (key.startswith("/var/lib/codeg") or key == acp_key):
            try:
                if "/var/lib/codeg" not in key:
                    return
            except Exception:
                return
        seen.add(key)
        dirs.append(p)

    add(ACP_DIR)
    add(Path("/var/lib/codeg/.gemini/antigravity-acp"))
    add(Path("/var/lib/codeg/antigravity-acp"))
    # optional AGY_HOME only when under codeg
    agy = os.environ.get("AGY_HOME")
    if agy and str(agy).startswith("/var/lib/codeg"):
        add(Path(agy) / "antigravity-acp")
    return dirs


BUILTIN_TOKEN_MIRROR_DIRS = get_builtin_token_mirror_dirs()

DEFAULT_PORT = int(os.environ.get("AGY_PORT", os.environ.get("AGY_OFFICIAL_OAUTH_PORT", "18902")))

_PROXY_DISABLE_VALUES = {"none", "direct", "off", "0", "false"}


def get_proxy_url() -> Optional[str]:
    """Auto-detect proxy from environment variables.

    Supports explicit opt-out via ``AGY_NO_PROXY=1`` or ``AGY_PROXY=none|direct|off``.
    Fallback is metacubexd mixed port 7890 (HTTP/SOCKS). Old 17890 is gone.
    """
    if os.environ.get("AGY_NO_PROXY", "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    agy_proxy = os.environ.get("AGY_PROXY", "").strip()
    if agy_proxy:
        if agy_proxy.lower() in _PROXY_DISABLE_VALUES:
            return None
        return agy_proxy
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = (os.environ.get(key) or "").strip()
        if val:
            if val.lower() in _PROXY_DISABLE_VALUES:
                return None
            return val
    return "http://127.0.0.1:7890"

DEFAULT_PROXY = get_proxy_url()

def get_antigravity_proxy_url() -> Optional[str]:
    """Return the dedicated Antigravity proxy, falling back to the shared one."""
    dedicated = os.environ.get("AGY_ANTIGRAVITY_PROXY", "").strip()
    if dedicated:
        if dedicated.lower() in _PROXY_DISABLE_VALUES:
            return None
        return dedicated
    return get_proxy_url()

def get_binary_search_paths() -> List[Path]:
    """Find candidate search locations for agy_acp_server across platforms."""
    if os.environ.get("AGY_T3_MODE") == "1":
        managed = Path(os.environ.get("T3_ROOT", "/mnt/nvme-data/t3code")) / "home" / "tools" / "antigravity-acp"
        return [p for p in managed.glob("**/agy_acp_server.par") if p.is_file()]
    candidates = []
    
    cache_dirs = [
        HOME_DIR / ".cache/app.codeg/acp-binaries/antigravity-acp",
        Path("/var/lib/codeg/.cache/app.codeg/acp-binaries/antigravity-acp"),
        HOME_DIR / "Library/Caches/app.codeg/acp-binaries/antigravity-acp",
    ]
    
    if os.environ.get("LOCALAPPDATA"):
        cache_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "app.codeg/acp-binaries/antigravity-acp")
    if os.environ.get("APPDATA"):
        cache_dirs.append(Path(os.environ["APPDATA"]) / "app.codeg/acp-binaries/antigravity-acp")

    for base in cache_dirs:
        if base.is_dir():
            for p in base.glob("**/agy_acp_server*"):
                if p.is_file() and not p.name.endswith(".tmp"):
                    candidates.append(p)
                    
    return candidates

def get_binary_path() -> Optional[Path]:
    """Get the official agy_acp_server binary."""
    cands = get_binary_search_paths()
    if cands:
        return sorted(cands, key=lambda x: str(x), reverse=True)[0]
    return None

def get_proxy_opener(use_proxy: bool = True) -> urllib.request.OpenerDirector:
    """Build a urllib opener with proxy support if available."""
    proxy_url = get_proxy_url() if use_proxy else None
    handlers: List[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    return urllib.request.build_opener(*handlers)

def get_antigravity_proxy_opener() -> urllib.request.OpenerDirector:
    """Build an opener that keeps Antigravity traffic on its own proxy."""
    proxy_url = get_antigravity_proxy_url()
    handlers: List[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    return urllib.request.build_opener(*handlers)

def ensure_env():
    """Ensure essential directories exist."""
    for d in (ACP_DIR, ACCOUNTS_DIR, BACKUPS_DIR, KIRO_DIR, KIRO_ACCOUNTS_DIR, KIRO_BACKUPS_DIR):
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)
        except OSError:
            pass
    try:
        KIRO_SSO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
