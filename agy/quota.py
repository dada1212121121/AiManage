"""Online Google Cloud Quota, Token Health Diagnostics & Latency Benchmarks."""
from __future__ import annotations

import datetime
import json
import platform
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .config import (
    SHANGHAI_TZ,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    get_antigravity_proxy_opener,
    get_now_shanghai,
    get_now_str,
)

# Match cockpit-tools / official Antigravity IDE Cloud Code client.
_IDE_VERSION = "1.20.5"
_os = {"linux": "linux", "darwin": "darwin", "windows": "windows"}.get(
    platform.system().lower(), "linux"
)
_arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
    platform.machine().lower(), "amd64"
)
_PLATFORM = {
    ("linux", "amd64"): "LINUX_AMD64",
    ("linux", "arm64"): "LINUX_ARM64",
    ("darwin", "amd64"): "DARWIN_AMD64",
    ("darwin", "arm64"): "DARWIN_ARM64",
    ("windows", "amd64"): "WINDOWS_AMD64",
}.get((_os, _arch), "LINUX_AMD64")
USER_AGENT = f"antigravity/{_IDE_VERSION} {_os}/{_arch}"
LCA_USER_AGENT = f"{USER_AGENT} google-api-nodejs-client/10.3.0"
LCA_EXTRA_HEADERS = {"x-goog-api-client": "gl-node/22.21.1", "Accept": "*/*"}
CLOUD_CODE_DAILY = "https://daily-cloudcode-pa.googleapis.com"
CLOUD_CODE_PROD = "https://cloudcode-pa.googleapis.com"
CLOUD_CODE_BASES = (CLOUD_CODE_DAILY, CLOUD_CODE_PROD)

# rt -> {access_token, expiry_ts, scopes}
_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
_TOKEN_LOCK = threading.Lock()
AICODE_SCOPE = "https://www.googleapis.com/auth/aicode"

# Official retrieveUserQuotaSummary bucket ids → (family, window)
BUCKET_FAMILY = {
    "gemini-5h": ("gemini", "5h"),
    "gemini:5h": ("gemini", "5h"),
    "gemini-weekly": ("gemini", "weekly"),
    "gemini:weekly": ("gemini", "weekly"),
    "3p-5h": ("claude", "5h"),
    "claude:5h": ("claude", "5h"),
    "3p-weekly": ("claude", "weekly"),
    "claude:weekly": ("claude", "weekly"),
}


def format_countdown(diff_sec: int, dt: datetime.datetime) -> str:
    """Format seconds difference into '4h 54m (08/23 02:42)' or '6d 23h 54m (08/29 21:42)'."""
    if diff_sec <= 0:
        return f"已重置 ({dt.strftime('%m/%d %H:%M')})"

    days = diff_sec // 86400
    hours = (diff_sec % 86400) // 3600
    minutes = (diff_sec % 3600) // 60
    seconds = diff_sec % 60

    if days > 0:
        cd = f"{days}d {hours}h {minutes}m"
    elif hours > 0:
        cd = f"{hours}h {minutes}m"
    elif minutes > 0:
        cd = f"{minutes}m"
    else:
        cd = f"{seconds}s"

    time_tag = dt.strftime("%m/%d %H:%M")
    return f"{cd} ({time_tag})"


def parse_utc_dt(reset_str: Optional[str]) -> Optional[datetime.datetime]:
    if not reset_str or not isinstance(reset_str, str):
        return None
    try:
        return datetime.datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
    except Exception:
        return None


def shanghai_str(reset_str: Optional[str]) -> Optional[str]:
    utc_dt = parse_utc_dt(reset_str)
    if not utc_dt:
        return None
    return utc_dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def format_reset_desc(reset_str: Optional[str]) -> Optional[str]:
    """Format a live Shanghai countdown from an official UTC resetTime. Never invents a time."""
    utc_dt = parse_utc_dt(reset_str)
    if not utc_dt:
        return None
    shanghai = utc_dt.astimezone(SHANGHAI_TZ)
    diff_sec = int((shanghai - get_now_shanghai()).total_seconds())
    return format_countdown(diff_sec, shanghai)


def remaining_fraction_to_pct(frac: Any) -> Optional[int]:
    """Convert official remainingFraction (0..1) to an integer percent. None stays None."""
    if frac is None:
        return None
    try:
        value = float(frac)
    except (TypeError, ValueError):
        return None
    if value >= 1:
        return 100
    if value <= 0:
        return 0
    pct = int(round(value * 100))
    if pct >= 100:
        return 99
    if pct <= 0:
        return 1
    return pct


def extract_remaining_fraction(bucket: Dict[str, Any]) -> Optional[float]:
    if not isinstance(bucket, dict):
        return None
    frac = bucket.get("remainingFraction")
    if frac is None and isinstance(bucket.get("remaining"), dict):
        frac = bucket["remaining"].get("remainingFraction")
    if frac is None:
        return None
    try:
        return float(frac)
    except (TypeError, ValueError):
        return None


def window_from_reset(reset_str: Optional[str], frac: Optional[float]) -> Dict[str, Any]:
    """Build a single display window from official remainingFraction + resetTime."""
    return {
        "pct": remaining_fraction_to_pct(frac),
        "remaining_fraction": frac,
        "desc": format_reset_desc(reset_str) or "",
        "reset_time": reset_str,
        "reset_time_shanghai": shanghai_str(reset_str),
    }


def compute_quota_windows(reset_str: Optional[str], frac: Optional[float]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Backward-compatible helper: format ONE official window.

    Weekly remaining is NOT derived from the 5h reset. Callers that need weekly
    must pass the official weekly resetTime / remainingFraction separately.
    """
    win = window_from_reset(reset_str, frac)
    return win, {
        "pct": None,
        "remaining_fraction": None,
        "desc": "",
        "reset_time": None,
        "reset_time_shanghai": None,
    }


def _empty_family() -> Dict[str, Any]:
    return {
        "pct": None,
        "reset_desc": None,
        "reset_time": None,
        "reset_time_shanghai": None,
        "five_hour_pct": None,
        "five_hour_desc": None,
        "five_hour_remaining_fraction": None,
        "weekly_pct": None,
        "weekly_desc": None,
        "weekly_reset_time": None,
        "weekly_reset_time_shanghai": None,
        "weekly_remaining_fraction": None,
        "models": [],
        "source": None,
    }


def _apply_window(family: Dict[str, Any], which: str, win: Dict[str, Any], source: str) -> None:
    if which == "5h":
        family.update({
            "pct": win.get("pct"),
            "reset_desc": win.get("desc") or None,
            "reset_time": win.get("reset_time"),
            "reset_time_shanghai": win.get("reset_time_shanghai"),
            "five_hour_pct": win.get("pct"),
            "five_hour_desc": win.get("desc") or None,
            "five_hour_remaining_fraction": win.get("remaining_fraction"),
        })
    elif which == "weekly":
        family.update({
            "weekly_pct": win.get("pct"),
            "weekly_desc": win.get("desc") or None,
            "weekly_reset_time": win.get("reset_time"),
            "weekly_reset_time_shanghai": win.get("reset_time_shanghai"),
            "weekly_remaining_fraction": win.get("remaining_fraction"),
        })
    if which == "5h" or family.get("source") != "retrieveUserQuota":
        family["source"] = source


def _http_json(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    token: Optional[str] = None,
    body: Any = None,
    form: bool = False,
    timeout: int = 12,
    user_agent: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[int], Any, Optional[str]]:
    headers = {"User-Agent": user_agent or USER_AGENT}
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
    elif body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed: Any = json.loads(raw) if raw else {}
            return getattr(resp, "status", 200), parsed, None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {}
        return exc.code, parsed, raw
    except Exception as exc:
        return None, {}, str(exc)


def _cloud_metadata(project_id: Optional[str] = None) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "ideName": "antigravity",
        "ideType": "ANTIGRAVITY",
        "ideVersion": _IDE_VERSION,
        "pluginVersion": "3.0",
        "platform": _PLATFORM,
        "updateChannel": "stable",
        "pluginType": "GEMINI",
    }
    if project_id:
        meta["duetProject"] = project_id
    return meta


def _lca_body(project_id: Optional[str] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "metadata": _cloud_metadata(project_id),
        "mode": "FULL_ELIGIBILITY_CHECK",
    }
    if project_id:
        body["cloudaicompanionProject"] = project_id
    return body


def _extract_project_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("id", "name", "projectId"):
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _uses_gcp_tos(lca: Dict[str, Any]) -> bool:
    for key in ("paidTier", "currentTier"):
        tier = lca.get(key) if isinstance(lca.get(key), dict) else {}
        if tier.get("usesGcpTos"):
            return True
    for tier in lca.get("allowedTiers") or []:
        if isinstance(tier, dict) and tier.get("isDefault") and tier.get("usesGcpTos"):
            return True
    return False


def _pick_onboard_tier(lca: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    allowed = [t for t in (lca.get("allowedTiers") or []) if isinstance(t, dict) and t.get("id")]
    for tier in allowed:
        if tier.get("isDefault"):
            return tier
    return allowed[0] if allowed else None


def _is_transient_http_failure(code: Optional[int]) -> bool:
    return code is None or (isinstance(code, int) and code >= 500)


def _http_json_with_retry(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    token: Optional[str] = None,
    body: Any = None,
    form: bool = False,
    timeout: int = 12,
    user_agent: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    retries: int = 1,
) -> Tuple[Optional[int], Any, Optional[str]]:
    code, payload, err = _http_json(
        opener,
        url,
        token=token,
        body=body,
        form=form,
        timeout=timeout,
        user_agent=user_agent,
        extra_headers=extra_headers,
    )
    if retries > 0 and _is_transient_http_failure(code):
        time.sleep(0.25)
        code, payload, err = _http_json(
            opener,
            url,
            token=token,
            body=body,
            form=form,
            timeout=timeout,
            user_agent=user_agent,
            extra_headers=extra_headers,
        )
    return code, payload, err


def _first_ok_cloudcode(
    opener: urllib.request.OpenerDirector,
    path: str,
    token: str,
    body: Any,
    timeout: int,
    *,
    bases: Optional[Tuple[str, ...]] = None,
    user_agent: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[int], Any, Optional[str], Optional[str]]:
    last_code: Optional[int] = None
    last_payload: Any = {}
    last_err: Optional[str] = None
    last_url: Optional[str] = None
    for base in bases or CLOUD_CODE_BASES:
        url = f"{base}/{path}"
        code, payload, err = _http_json_with_retry(
            opener, url, token=token, body=body, timeout=timeout,
            user_agent=user_agent, extra_headers=extra_headers, retries=1,
        )
        last_code, last_payload, last_err, last_url = code, payload, err, url
        if code == 200 and isinstance(payload, dict):
            return code, payload, None, url
    return last_code, last_payload, last_err, last_url

def _model_family(model_id: str) -> Optional[str]:
    low = (model_id or "").lower()
    if "gemini" in low:
        return "gemini"
    if "claude" in low:
        return "claude"
    if "gpt" in low:
        return "gpt"
    return None


def _model_usage_score(payload: Any) -> Tuple[int, float]:
    """Rank a retrieveUserQuota payload. Higher means real per-model consumption."""
    if not isinstance(payload, dict):
        return (-1, 0.0)
    used = 0
    known = 0
    min_frac = 1.0
    for bucket in payload.get("buckets") or []:
        if not isinstance(bucket, dict) or not _model_family(bucket.get("modelId") or ""):
            continue
        known += 1
        frac = extract_remaining_fraction(bucket)
        if frac is None:
            continue
        min_frac = min(min_frac, float(frac))
        if float(frac) < 0.999:
            used += 1
    if known == 0:
        return (-1, 0.0)
    return (used * 10, 1.0 - min_frac)


def _tightest_model_windows(buckets: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Lowest remaining 5h window per model family.

    Summary gemini-5h / 3p-5h on the prod host is often a fresh stub
    (remainingFraction=1, resetTime=now+5h). The daily per-model buckets
    keep the real countdown and the real remaining fraction.
    """
    found: Dict[str, Dict[str, Any]] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        fam = _model_family(bucket.get("modelId") or "")
        if not fam:
            continue
        frac = extract_remaining_fraction(bucket)
        if frac is None:
            continue
        prev = found.get(fam)
        if prev is not None and prev.get("remaining_fraction") is not None:
            if float(frac) >= float(prev["remaining_fraction"]):
                continue
        found[fam] = window_from_reset(bucket.get("resetTime"), frac)
    return found


def _prefer_tighter_5h(
    summary_win: Optional[Dict[str, Any]],
    model_win: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Use per-model remaining when it is actually lower than the summary stub."""
    if model_win and model_win.get("remaining_fraction") is not None:
        summary_frac = None if not summary_win else summary_win.get("remaining_fraction")
        if summary_frac is None or float(model_win["remaining_fraction"]) < float(summary_frac) - 1e-6:
            return model_win, "retrieveUserQuota"
    if summary_win:
        return summary_win, "retrieveUserQuotaSummary"
    return None, "retrieveUserQuotaSummary"


def _quota_usage_score(summary: Any) -> Tuple[int, float]:
    """Rank a retrieveUserQuotaSummary payload. Higher means real consumption."""
    if not isinstance(summary, dict) or not summary.get("groups"):
        return (-1, 0.0)
    used = 0
    described = 0
    min_frac = 1.0
    known = 0
    for group in summary.get("groups") or []:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bucket_id = (bucket.get("bucketId") or "").strip()
            if bucket_id not in BUCKET_FAMILY:
                continue
            known += 1
            frac = extract_remaining_fraction(bucket)
            if frac is None:
                continue
            min_frac = min(min_frac, float(frac))
            if float(frac) < 0.999:
                used += 1
            if bucket.get("description"):
                described += 1
    if known == 0:
        return (-1, 0.0)
    return (used * 10 + described, 1.0 - min_frac)


def _merge_summary_responses(
    responses: List[Tuple[Optional[int], Any, Optional[str], Optional[str]]],
) -> Tuple[Optional[int], Any, Optional[str], Optional[str]]:
    last: Tuple[Optional[int], Any, Optional[str], Optional[str]] = (None, {}, None, None)
    merged_groups: Dict[str, Dict[str, Any]] = {}
    merged_desc = ""
    success_code = None
    success_url = None
    for code, payload, err, url in responses:
        last = (code, payload, err, url)
        if code == 200 and isinstance(payload, dict) and payload.get("groups"):
            success_code = code
            success_url = url
            if not merged_desc and payload.get("description"):
                merged_desc = payload["description"]
            for g in payload.get("groups") or []:
                g_name = g.get("displayName") or ""
                if g_name not in merged_groups:
                    merged_groups[g_name] = dict(g)
                    merged_groups[g_name]["buckets"] = list(g.get("buckets") or [])
                else:
                    existing_buckets = {b.get("bucketId"): b for b in merged_groups[g_name]["buckets"]}
                    for b in g.get("buckets") or []:
                        bid = b.get("bucketId")
                        if bid not in existing_buckets:
                            existing_buckets[bid] = b
                        else:
                            cur = existing_buckets[bid]
                            f_cur = extract_remaining_fraction(cur)
                            f_new = extract_remaining_fraction(b)
                            if f_new is not None and (f_cur is None or float(f_new) < float(f_cur) - 1e-6):
                                existing_buckets[bid] = b
                            elif b.get("description") and not cur.get("description"):
                                cur["description"] = b["description"]
                    merged_groups[g_name]["buckets"] = list(existing_buckets.values())

    if success_code == 200 and merged_groups:
        merged_payload = {
            "groups": list(merged_groups.values()),
            "description": merged_desc,
        }
        return success_code, merged_payload, None, success_url
    return last


def _merge_models_responses(
    responses: List[Tuple[Optional[int], Any, Optional[str], Optional[str]]],
) -> Tuple[Optional[int], Any, Optional[str], Optional[str]]:
    last: Tuple[Optional[int], Any, Optional[str], Optional[str]] = (None, {}, None, None)
    merged_buckets: Dict[str, Dict[str, Any]] = {}
    success_code = None
    success_url = None
    for code, payload, err, url in responses:
        last = (code, payload, err, url)
        if code == 200 and isinstance(payload, dict) and payload.get("buckets"):
            success_code = code
            success_url = url
            for b in payload.get("buckets") or []:
                mid = b.get("modelId")
                if not mid:
                    continue
                if mid not in merged_buckets:
                    merged_buckets[mid] = b
                else:
                    cur = merged_buckets[mid]
                    f_cur = extract_remaining_fraction(cur)
                    f_new = extract_remaining_fraction(b)
                    if f_new is not None and (f_cur is None or float(f_new) < float(f_cur) - 1e-6):
                        merged_buckets[mid] = b
    if success_code == 200 and merged_buckets:
        return success_code, {"buckets": list(merged_buckets.values())}, None, success_url
    return last


def _retrieve_quota_payload(
    opener: urllib.request.OpenerDirector,
    path: str,
    token: str,
    body: Any,
    timeout: int,
) -> Tuple[Optional[int], Any, Optional[str], Optional[str]]:
    """Query daily and prod concurrently; merge all groups/buckets so neither Claude nor Gemini is dropped."""
    is_summary = path.endswith("retrieveUserQuotaSummary")
    is_models = path.endswith("retrieveUserQuota")

    if is_summary or is_models:
        bases = (CLOUD_CODE_PROD, CLOUD_CODE_DAILY)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_first_ok_cloudcode, opener, path, token, body, timeout, bases=(base,))
                for base in bases
            ]
            responses = [f.result() for f in futs]
        if is_summary:
            return _merge_summary_responses(responses)
        return _merge_models_responses(responses)

    # Other paths
    return _first_ok_cloudcode(opener, path, token, body, timeout)


def _retrieve_quota_pair(
    opener: urllib.request.OpenerDirector,
    token: str,
    body: Any,
    timeout: int,
) -> Tuple[
    Tuple[Optional[int], Any, Optional[str], Optional[str]],
    Tuple[Optional[int], Any, Optional[str], Optional[str]],
]:
    """Execute prod/daily x summary/models concurrently in one 4-worker pool."""
    bases = (CLOUD_CODE_PROD, CLOUD_CODE_DAILY)
    sum_path = "v1internal:retrieveUserQuotaSummary"
    mod_path = "v1internal:retrieveUserQuota"
    with ThreadPoolExecutor(max_workers=4) as pool:
        sum_futs = [
            pool.submit(_first_ok_cloudcode, opener, sum_path, token, body, timeout, bases=(base,))
            for base in bases
        ]
        mod_futs = [
            pool.submit(_first_ok_cloudcode, opener, mod_path, token, body, timeout, bases=(base,))
            for base in bases
        ]
        sum_resps = [f.result() for f in sum_futs]
        mod_resps = [f.result() for f in mod_futs]
    return _merge_summary_responses(sum_resps), _merge_models_responses(mod_resps)


def _try_onboard_user(
    opener: urllib.request.OpenerDirector,
    base: str,
    token: str,
    timeout: int,
    tier_id: str,
    project_id: Optional[str],
    max_total_sec: float = 15.0,
) -> Tuple[Optional[str], Optional[str]]:
    """Onboard like cockpit-tools with bounded wall-clock timeout (15s). Returns (project_id, error)."""
    deadline = time.monotonic() + max(1.0, float(max_total_sec))
    body: Dict[str, Any] = {
        "tierId": tier_id,
        "metadata": _cloud_metadata(project_id),
    }
    if project_id:
        body["cloudaicompanionProject"] = project_id
    req_timeout = min(timeout, max(1, int(deadline - time.monotonic())))
    code, payload, err = _http_json(
        opener,
        f"{base}/v1internal:onboardUser",
        token=token,
        body=body,
        timeout=req_timeout,
        user_agent=LCA_USER_AGENT,
        extra_headers=LCA_EXTRA_HEADERS,
    )
    if code != 200 or not isinstance(payload, dict):
        return None, f"onboardUser HTTP {code}: {err or payload}"

    for _ in range(30):
        if payload.get("done") is False and payload.get("name"):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                return None, "onboardUser 轮询超时 (15s)"
            op_name = str(payload["name"]).lstrip("/")
            time.sleep(min(0.5, remaining - 0.1))
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                return None, "onboardUser 轮询超时 (15s)"
            code, payload, err = _http_json(
                opener,
                f"{base}/v1internal/{op_name}",
                token=token,
                timeout=min(timeout, max(1, int(remaining))),
                user_agent=LCA_USER_AGENT,
                extra_headers=LCA_EXTRA_HEADERS,
            )
            if code != 200 or not isinstance(payload, dict):
                return None, f"onboardUser 轮询 HTTP {code}: {err or payload}"
            continue
        break

    if isinstance(payload.get("error"), dict):
        return None, str(payload["error"].get("message") or payload["error"])
    resp = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    got = _extract_project_id((resp or {}).get("cloudaicompanionProject"))
    return got or project_id, None


def _classify_no_summary(lca: Dict[str, Any], sum_code: Optional[int], sum_err: Optional[str]) -> Tuple[str, str]:
    """Human status when retrieveUserQuotaSummary did not return groups."""
    blob = f"{sum_err or ''}".lower()
    ineligible = [t for t in (lca.get("ineligibleTiers") or []) if isinstance(t, dict)]
    age_blocked = any(t.get("reasonCode") == "RESTRICTED_AGE" for t in ineligible)
    project = _extract_project_id(lca.get("cloudaicompanionProject"))
    allowed = [t for t in (lca.get("allowedTiers") or []) if isinstance(t, dict)]
    needs_gcp = any(t.get("userDefinedCloudaicompanionProject") for t in allowed) and not project
    if "terms of service" in blob or "violation of" in blob:
        return "TOS_DISABLED", "账号因违反服务条款被停用"
    if needs_gcp:
        if age_blocked:
            return "NEED_GCP_PROJECT", "免费档未满 18 岁不可用，可绑定自有 GCP 项目"
        return "NEED_GCP_PROJECT", "需绑定自有 GCP 项目后才能取额度"
    if age_blocked and not (lca.get("currentTier") or project):
        return "RESTRICTED_AGE", "官方判定未满 18 岁，免费档不可用"
    if "18 years" in blob or "restricted_age" in blob:
        return "RESTRICTED_AGE", "官方判定未满 18 岁，无法取额度"
    if sum_code in (402, 403) and ("license" in blob or "subscription" in blob or "not eligible" in blob):
        return "NO_LICENSE", "官方未开通该产品许可"
    if sum_code == 429:
        return "RATE_LIMITED", "额度接口限流"
    return "VALID_NO_SUMMARY", "账号有效，但未取到官方额度汇总"


def _parse_summary_buckets(summary: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Parse retrieveUserQuotaSummary groups[].buckets[] into official windows."""
    found: Dict[str, Dict[str, Any]] = {}
    for group in summary.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group_name = group.get("displayName") or ""
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bucket_id = (bucket.get("bucketId") or "").strip()
            if not bucket_id:
                continue
            frac = extract_remaining_fraction(bucket)
            reset = bucket.get("resetTime")
            win = window_from_reset(reset, frac)
            win.update({
                "bucket_id": bucket_id,
                "display_name": bucket.get("displayName") or bucket_id,
                "window": bucket.get("window"),
                "description": bucket.get("description"),
                "group": group_name,
            })
            found[bucket_id] = win
            alias = BUCKET_FAMILY.get(bucket_id)
            if alias:
                found[f"{alias[0]}:{alias[1]}"] = win
    return found


def _cached_access_token(refresh_token: str) -> Optional[Tuple[str, int, List[str]]]:
    with _TOKEN_LOCK:
        hit = _TOKEN_CACHE.get(refresh_token)
    if not hit:
        return None
    expiry_ts = float(hit.get("expiry_ts") or 0)
    remaining = int(expiry_ts - time.time())
    if remaining <= 90 or not hit.get("access_token"):
        return None
    return str(hit["access_token"]), remaining, list(hit.get("scopes") or [])


def _store_access_token(
    refresh_token: str,
    access_token: str,
    expires_in: Optional[int],
    scopes: Optional[List[str]] = None,
) -> None:
    ttl = int(expires_in) if expires_in else 3500
    with _TOKEN_LOCK:
        _TOKEN_CACHE[refresh_token] = {
            "access_token": access_token,
            "expiry_ts": time.time() + max(120, ttl),
            "scopes": list(scopes or []),
        }


def access_token_expiry_iso(remaining_sec: int) -> str:
    """Naive UTC timestamp google.oauth2.credentials.from_authorized_user_info accepts."""
    safe = max(120, int(remaining_sec))
    expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=safe)
    return expiry.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")


def mint_access_token(
    token_data: Dict[str, Any],
    timeout: int = 8,
    force: bool = False,
) -> Dict[str, Any]:
    """Refresh without sending scope. ACP's aicode default must not be forwarded."""
    client_id = token_data.get("client_id") or DEFAULT_CLIENT_ID
    client_secret = token_data.get("client_secret") or DEFAULT_CLIENT_SECRET
    refresh_token = token_data.get("refresh_token")
    token_uri = token_data.get("token_uri") or "https://oauth2.googleapis.com/token"
    empty: Dict[str, Any] = {
        "ok": False,
        "access_token": None,
        "expires_in": None,
        "expiry": None,
        "scopes": [],
        "has_aicode": False,
        "error": None,
    }
    if not refresh_token:
        empty["error"] = "缺少 refresh_token"
        return empty

    if not force:
        cached = _cached_access_token(refresh_token)
        if cached:
            access, remaining, scopes = cached
            return {
                "ok": True,
                "access_token": access,
                "expires_in": remaining,
                "expiry": access_token_expiry_iso(remaining),
                "scopes": scopes,
                "has_aicode": any("aicode" in s for s in scopes),
                "error": None,
            }

    opener = get_antigravity_proxy_opener()
    post_data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    code, token_resp, err = _http_json(
        opener, token_uri, body=post_data, form=True, timeout=timeout,
    )
    if code != 200 or not isinstance(token_resp, dict) or not token_resp.get("access_token"):
        empty["error"] = err or json.dumps(token_resp, ensure_ascii=False)
        return empty

    access = token_resp["access_token"]
    expires_in = int(token_resp.get("expires_in") or 3500)
    scopes = [s.strip() for s in str(token_resp.get("scope") or "").split() if s.strip()]
    _store_access_token(refresh_token, access, expires_in, scopes)
    return {
        "ok": True,
        "access_token": access,
        "expires_in": expires_in,
        "expiry": access_token_expiry_iso(expires_in),
        "scopes": scopes,
        "has_aicode": any("aicode" in s for s in scopes),
        "error": None,
    }


def resolve_subscription(lca: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Match cockpit-tools: prefer paidTier.id, then currentTier.id → PRO/ULTRA/FREE."""
    empty = {
        "tier": None,
        "tier_id": None,
        "tier_badge": None,
        "paid_tier_id": None,
        "current_tier_id": None,
        "credits": [],
    }
    if not isinstance(lca, dict):
        return empty
    paid = lca.get("paidTier") if isinstance(lca.get("paidTier"), dict) else {}
    current = lca.get("currentTier") if isinstance(lca.get("currentTier"), dict) else {}
    paid_id = (paid.get("id") or "").strip()
    current_id = (current.get("id") or "").strip()
    paid_name = (paid.get("name") or "").strip()
    current_name = (current.get("name") or "").strip()
    raw_id = paid_id or current_id
    raw_name = paid_name or current_name
    blob = f"{raw_id} {raw_name}".lower()
    if "ultra" in blob:
        badge = "ULTRA"
    elif "pro" in blob:
        badge = "PRO"
    elif raw_id:
        badge = "FREE"
    else:
        badge = None
    credits = []
    for item in paid.get("availableCredits") or current.get("availableCredits") or []:
        if isinstance(item, dict) and item.get("creditAmount"):
            credits.append({
                "type": item.get("creditType"),
                "amount": item.get("creditAmount"),
            })
    return {
        "tier": badge or raw_name or None,
        "tier_id": raw_id or None,
        "tier_badge": badge,
        "paid_tier_id": paid_id or None,
        "current_tier_id": current_id or None,
        "credits": credits,
    }


def _parallel_cloudcode(
    opener: urllib.request.OpenerDirector,
    token: str,
    timeout: int,
    paths: List[str],
) -> Dict[str, Tuple[Optional[int], Any, Optional[str], Optional[str]]]:
    out: Dict[str, Tuple[Optional[int], Any, Optional[str], Optional[str]]] = {}

    def _run(path: str) -> None:
        out[path] = _first_ok_cloudcode(opener, path, token, {}, timeout)

    threads = [threading.Thread(target=_run, args=(path,)) for path in paths]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return out


def check_quota(token_data: Dict[str, Any], timeout: int = 8, detail: bool = False) -> Dict[str, Any]:
    """Query official quota. Summary supplies weekly; per-model buckets correct stub 5h windows."""
    client_id = token_data.get("client_id") or DEFAULT_CLIENT_ID
    client_secret = token_data.get("client_secret") or DEFAULT_CLIENT_SECRET
    refresh_token = token_data.get("refresh_token")
    token_uri = token_data.get("token_uri", "https://oauth2.googleapis.com/token")
    project_id = token_data.get("project_id")

    result: Dict[str, Any] = {
        "email": token_data.get("email"),
        "valid": False,
        "status_code": "UNKNOWN",
        "status_text": "未检测",
        "tier": None,
        "tier_id": None,
        "tier_badge": None,
        "paid_tier_id": None,
        "current_tier_id": None,
        "credits": [],
        "project_id": project_id,
        "latency_refresh_ms": None,
        "latency_userinfo_ms": None,
        "latency_total_ms": None,
        "expires_in": None,
        "scopes": [],
        "has_aicode": False,
        "userinfo": {},
        "tokeninfo": {},
        "quota": {
            "claude": _empty_family(),
            "gemini": _empty_family(),
            "gpt": _empty_family(),
            "rate_limited": False,
            "exhausted": False,
            "source": None,
            "models_summary": [],
            "buckets": [],
        },
        "error": None,
        "eligibility_code": None,
        "ineligible": [],
        "allowed_tiers": [],
        "checked_at": get_now_str(),
    }

    if not refresh_token:
        result.update({
            "status_code": "MISSING_TOKEN",
            "status_text": "缺少 refresh_token",
            "error": "凭证中缺少 refresh_token",
        })
        return result

    opener = get_antigravity_proxy_opener()
    t0 = time.time()

    cached = _cached_access_token(refresh_token)
    if cached:
        access_token, expires_in, cached_scopes = cached
        result["expires_in"] = expires_in
        result["latency_refresh_ms"] = 0
        if cached_scopes:
            result["scopes"] = cached_scopes
            result["has_aicode"] = any("aicode" in s for s in cached_scopes)
    else:
        post_data = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        code, token_resp, err = _http_json(
            opener, token_uri, body=post_data, form=True, timeout=timeout,
        )
        result["latency_refresh_ms"] = int((time.time() - t0) * 1000)
        if code != 200 or not isinstance(token_resp, dict):
            err_body = err or json.dumps(token_resp, ensure_ascii=False)
            code_str = "INVALID_GRANT" if "invalid_grant" in str(err_body) else (
                f"HTTP_{code}" if code else "NETWORK_ERROR"
            )
            result.update({
                "valid": False,
                "status_code": code_str,
                "status_text": f"Google 认证失败 (HTTP {code})" if code else "网络连接异常",
                "error": err_body,
            })
            return result
        access_token = token_resp.get("access_token")
        expires_in = token_resp.get("expires_in")
        result["expires_in"] = expires_in
        scope_str = token_resp.get("scope") or ""
        if scope_str:
            result["scopes"] = [s.strip() for s in str(scope_str).split() if s.strip()]
            result["has_aicode"] = any("aicode" in s for s in result["scopes"])
        if not access_token:
            result.update({
                "valid": False,
                "status_code": "NO_ACCESS_TOKEN",
                "status_text": "获取 access_token 失败",
            })
            return result
        _store_access_token(refresh_token, access_token, expires_in, result.get("scopes") or [])

    # Identity / scopes / tier only when importing or opening the detail modal.
    if detail or not result.get("email"):
        t1 = time.time()
        _, uinfo, _ = _http_json(
            opener,
            "https://www.googleapis.com/oauth2/v2/userinfo",
            token=access_token,
            timeout=timeout,
        )
        result["latency_userinfo_ms"] = int((time.time() - t1) * 1000)
        if isinstance(uinfo, dict) and uinfo.get("email"):
            result["userinfo"] = uinfo
            result["email"] = uinfo["email"]

    if detail:
        _, tinfo, _ = _http_json(
            opener,
            f"https://oauth2.googleapis.com/tokeninfo?access_token={urllib.parse.quote(access_token)}",
            timeout=timeout,
        )
        if isinstance(tinfo, dict) and tinfo.get("scope"):
            result["tokeninfo"] = tinfo
            result["scopes"] = [s.strip() for s in str(tinfo.get("scope", "")).split() if s.strip()]
            if not result.get("email") and tinfo.get("email"):
                result["email"] = tinfo["email"]

    # cockpit-tools: loadCodeAssist first (metadata + FULL_ELIGIBILITY_CHECK),
    # then retrieveUserQuotaSummary with required `project`.
    lca_code, lca, lca_err, lca_url = _first_ok_cloudcode(
        opener,
        "v1internal:loadCodeAssist",
        access_token,
        _lca_body(project_id),
        timeout,
        user_agent=LCA_USER_AGENT,
        extra_headers=LCA_EXTRA_HEADERS,
    )
    if not isinstance(lca, dict):
        lca = {}
    result["allowed_tiers"] = [
        {
            "id": t.get("id"),
            "name": t.get("name"),
            "is_default": bool(t.get("isDefault")),
            "uses_gcp_tos": bool(t.get("usesGcpTos")),
            "user_defined_project": bool(t.get("userDefinedCloudaicompanionProject")),
        }
        for t in (lca.get("allowedTiers") or [])
        if isinstance(t, dict) and t.get("id")
    ]
    result["ineligible"] = [
        {
            "tier_id": t.get("tierId") or t.get("id"),
            "reason_code": t.get("reasonCode"),
            "reason": t.get("reasonMessage"),
        }
        for t in (lca.get("ineligibleTiers") or [])
        if isinstance(t, dict)
    ]
    if lca_code == 200:
        sub = resolve_subscription(lca)
        result.update({
            "tier": sub["tier"],
            "tier_id": sub["tier_id"],
            "tier_badge": sub["tier_badge"],
            "paid_tier_id": sub["paid_tier_id"],
            "current_tier_id": sub["current_tier_id"],
            "credits": sub["credits"],
        })
        resolved = _extract_project_id(lca.get("cloudaicompanionProject")) or project_id
        if resolved:
            result["project_id"] = resolved
            project_id = resolved

        # Same as cockpit: onboard default allowed tier when not yet bound.
        onboard_tier = _pick_onboard_tier(lca)
        need_onboard = onboard_tier and not lca.get("currentTier") and (
            project_id or not onboard_tier.get("userDefinedCloudaicompanionProject")
        )
        if need_onboard:
            base = (lca_url or CLOUD_CODE_DAILY).rsplit("/", 1)[0] if lca_url else CLOUD_CODE_DAILY
            if _uses_gcp_tos(lca):
                base = CLOUD_CODE_PROD
            got, _onboard_err = _try_onboard_user(
                opener, base, access_token, timeout, str(onboard_tier["id"]), project_id,
            )
            if got:
                project_id = got
                result["project_id"] = got
            # refresh LCA after onboard
            _, lca2, _, _ = _first_ok_cloudcode(
                opener,
                "v1internal:loadCodeAssist",
                access_token,
                _lca_body(project_id),
                timeout,
                bases=(base, CLOUD_CODE_DAILY, CLOUD_CODE_PROD),
                user_agent=LCA_USER_AGENT,
                extra_headers=LCA_EXTRA_HEADERS,
            )
            if isinstance(lca2, dict) and lca2:
                lca = lca2
                sub = resolve_subscription(lca)
                result.update({
                    "tier": sub["tier"] or result.get("tier"),
                    "tier_id": sub["tier_id"] or result.get("tier_id"),
                    "tier_badge": sub["tier_badge"] or result.get("tier_badge"),
                    "paid_tier_id": sub["paid_tier_id"] or result.get("paid_tier_id"),
                    "current_tier_id": sub["current_tier_id"] or result.get("current_tier_id"),
                    "credits": sub["credits"] or result.get("credits"),
                })
                resolved = _extract_project_id(lca.get("cloudaicompanionProject")) or project_id
                if resolved:
                    result["project_id"] = resolved
                    project_id = resolved

    summary_body: Dict[str, Any] = {"project": project_id} if project_id else {}
    (sum_code, summary, sum_err, _), (q_code, per_model, q_err, _) = _retrieve_quota_pair(
        opener,
        access_token,
        summary_body,
        timeout,
    )
    parsed_windows: Dict[str, Dict[str, Any]] = {}
    if sum_code == 429:
        result["quota"]["rate_limited"] = True
        result["error"] = f"retrieveUserQuotaSummary: HTTP 429: {sum_err}"
    elif sum_code in (402, 403):
        # License / age / TOS 403 is not "quota exhausted".
        err_blob = f"{sum_err or ''}".lower()
        if "resource_exhausted" in err_blob or "quota" in err_blob and "exceed" in err_blob:
            result["quota"]["exhausted"] = True
        result["error"] = f"retrieveUserQuotaSummary: HTTP {sum_code}: {sum_err}"
    elif sum_code == 200 and isinstance(summary, dict) and summary.get("groups"):
        parsed_windows = _parse_summary_buckets(summary)
        result["quota"]["source"] = "retrieveUserQuotaSummary"
        result["quota"]["buckets"] = []
        for group in summary.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if isinstance(bucket, dict):
                    result["quota"]["buckets"].append({
                        "bucket_id": bucket.get("bucketId"),
                        "display_name": bucket.get("displayName"),
                        "group": group.get("displayName"),
                        "window": bucket.get("window"),
                        "remaining_fraction": extract_remaining_fraction(bucket),
                        "reset_time": bucket.get("resetTime"),
                        "description": bucket.get("description"),
                    })
    else:
        result["error"] = f"retrieveUserQuotaSummary: HTTP {sum_code}: {sum_err or summary}"

    gemini = result["quota"]["gemini"]
    claude = result["quota"]["claude"]
    gpt = result["quota"]["gpt"]

    gemini_summary_5h = parsed_windows.get("gemini:5h") or parsed_windows.get("gemini-5h")
    gemini_weekly = parsed_windows.get("gemini:weekly") or parsed_windows.get("gemini-weekly")
    shared_5h = parsed_windows.get("claude:5h") or parsed_windows.get("3p-5h")
    claude_weekly = parsed_windows.get("claude:weekly") or parsed_windows.get("3p-weekly")
    model_windows = _tightest_model_windows(
        (per_model.get("buckets") or []) if isinstance(per_model, dict) else []
    )
    gemini_5h, gemini_5h_src = _prefer_tighter_5h(gemini_summary_5h, model_windows.get("gemini"))
    claude_5h, claude_5h_src = _prefer_tighter_5h(shared_5h, model_windows.get("claude"))
    gpt_5h, gpt_5h_src = _prefer_tighter_5h(shared_5h, model_windows.get("gpt"))

    if gemini_5h:
        _apply_window(gemini, "5h", gemini_5h, gemini_5h_src)
    if gemini_weekly:
        _apply_window(gemini, "weekly", gemini_weekly, "retrieveUserQuotaSummary")
    if claude_5h:
        _apply_window(claude, "5h", claude_5h, claude_5h_src)
    if gpt_5h:
        _apply_window(gpt, "5h", gpt_5h, gpt_5h_src)
    if claude_weekly:
        _apply_window(claude, "weekly", claude_weekly, "retrieveUserQuotaSummary")
        _apply_window(gpt, "weekly", claude_weekly, "retrieveUserQuotaSummary")

    official_rows: List[Dict[str, Any]] = []
    for key, label in (
        ("3p-5h", "Claude / GPT 5h（官方汇总）"),
        ("3p-weekly", "Claude / GPT Weekly（官方汇总）"),
        ("gemini-5h", "Gemini 5h（官方汇总）"),
        ("gemini-weekly", "Gemini Weekly（官方汇总）"),
    ):
        win = parsed_windows.get(key)
        if not win:
            continue
        official_rows.append({
            "id": key,
            "name": label,
            "provider": "QUOTA_SUMMARY",
            "pct": win.get("pct"),
            "remaining_fraction": win.get("remaining_fraction"),
            "reset_desc": win.get("desc"),
            "reset_time": win.get("reset_time"),
            "reset_time_shanghai": win.get("reset_time_shanghai"),
        })

    model_rows: List[Dict[str, Any]] = []
    if detail:
        if q_code == 200 and isinstance(per_model, dict):
            for bucket in per_model.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                mid = bucket.get("modelId") or ""
                if not mid:
                    continue
                low = mid.lower()
                if not any(tag in low for tag in ("gemini", "claude", "gpt")):
                    continue
                frac = extract_remaining_fraction(bucket)
                reset = bucket.get("resetTime")
                if "gemini" in low:
                    provider = "GEMINI"
                elif "claude" in low:
                    provider = "ANTHROPIC"
                else:
                    provider = "OPENAI"
                model_rows.append({
                    "id": mid,
                    "name": mid,
                    "provider": provider,
                    "pct": remaining_fraction_to_pct(frac),
                    "remaining_fraction": frac,
                    "reset_desc": format_reset_desc(reset),
                    "reset_time": reset,
                    "reset_time_shanghai": shanghai_str(reset),
                })
        elif q_err and not result.get("error"):
            result["error"] = f"retrieveUserQuota: HTTP {q_code}: {q_err}"

    result["quota"]["models_summary"] = official_rows + model_rows

    fracs = [
        gemini.get("five_hour_remaining_fraction"),
        gemini.get("weekly_remaining_fraction"),
        claude.get("five_hour_remaining_fraction"),
        claude.get("weekly_remaining_fraction"),
    ]
    if any(f == 0 for f in fracs):
        result["quota"]["exhausted"] = True

    result["valid"] = True
    if result["quota"]["source"] == "retrieveUserQuotaSummary":
        result["status_code"] = "VALID"
        result["status_text"] = "官方直连，额度正常"
        result["eligibility_code"] = "OK"
    elif result["quota"].get("rate_limited"):
        result["status_code"] = "RATE_LIMITED"
        result["status_text"] = "额度接口限流"
        result["eligibility_code"] = "RATE_LIMITED"
    else:
        elig_code, elig_text = _classify_no_summary(lca, sum_code, sum_err)
        result["status_code"] = elig_code
        result["status_text"] = elig_text
        result["eligibility_code"] = elig_code
        if lca_err and not result.get("error"):
            result["error"] = f"loadCodeAssist: HTTP {lca_code}: {lca_err}"
    result["latency_total_ms"] = int((time.time() - t0) * 1000)
    return result


def onboard_with_project(
    token_data: Dict[str, Any],
    project_id: str,
    timeout: int = 20,
) -> Dict[str, Any]:
    """Bind a user-owned GCP project and onboard standard-tier (cockpit-tools path)."""
    project_id = (project_id or "").strip()
    if not project_id:
        return {"ok": False, "message": "请填写 GCP 项目 ID"}
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project_id):
        return {"ok": False, "message": f"项目 ID 格式不对: {project_id}"}

    minted = mint_access_token(token_data, timeout=timeout, force=True)
    if not minted.get("ok") or not minted.get("access_token"):
        return {"ok": False, "message": f"换取 access_token 失败: {minted.get('error')}"}
    access_token = minted["access_token"]
    opener = get_antigravity_proxy_opener()

    lca_code, lca, lca_err, _ = _first_ok_cloudcode(
        opener,
        "v1internal:loadCodeAssist",
        access_token,
        _lca_body(project_id),
        timeout,
        user_agent=LCA_USER_AGENT,
        extra_headers=LCA_EXTRA_HEADERS,
    )
    if lca_code != 200 or not isinstance(lca, dict):
        return {"ok": False, "message": f"loadCodeAssist 失败 HTTP {lca_code}: {lca_err}"}

    allowed = [t for t in (lca.get("allowedTiers") or []) if isinstance(t, dict) and t.get("id")]
    tier = next((t for t in allowed if t.get("id") == "standard-tier"), None) or _pick_onboard_tier(lca)
    if not tier:
        return {"ok": False, "message": "官方没有返回可入驻档位"}

    base = CLOUD_CODE_PROD if _uses_gcp_tos(lca) or tier.get("usesGcpTos") else CLOUD_CODE_DAILY
    got, onboard_err = _try_onboard_user(
        opener, base, access_token, timeout, str(tier["id"]), project_id,
    )
    if onboard_err and not got:
        return {
            "ok": False,
            "message": f"入驻 {tier.get('id')} / {project_id} 失败: {onboard_err}",
            "tier_id": tier.get("id"),
            "project_id": project_id,
        }

    token_data = dict(token_data)
    token_data["project_id"] = got or project_id
    diag = check_quota(token_data, timeout=timeout, detail=True)
    ok = diag.get("quota", {}).get("source") == "retrieveUserQuotaSummary"
    return {
        "ok": ok,
        "message": (
            f"已绑定 {token_data['project_id']}，额度汇总已取到"
            if ok
            else f"已提交入驻 {token_data['project_id']}（{tier.get('id')}），但官方仍未给出额度：{diag.get('status_text')}"
        ),
        "project_id": token_data["project_id"],
        "tier_id": tier.get("id"),
        "diag": diag,
    }
