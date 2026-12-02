"""Lightweight Event Bus and Cache Synchronization.

Coordinates in-memory cache invalidation, SQLite snapshot updates,
and operation history recording across drivers without tight coupling.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

logger = logging.getLogger("agy.events")

# Global Event Bus
_SUBSCRIBERS: Dict[str, List[Callable[[str, Any], None]]] = {}
_BUS_LOCK = threading.Lock()

# Fast In-Memory API Cache with generation guard & per-key singleflight
_API_CACHE: Dict[str, Dict[str, Any]] = {}
_API_CACHE_TTL = 3.0  # seconds
_CACHE_LOCK = threading.Lock()
_CACHE_GEN = 0
_KEY_LOCKS: Dict[str, threading.Lock] = {}

# SSE Pub/Sub Registry
_SSE_LOCK = threading.Lock()
_SSE_QUEUES: Set[queue.Queue] = set()
_SSE_SEQ = 0
_SSE_QUEUE_MAXSIZE = 64

# Debounced async SQLite projection refresher
_PROJ_LOCK = threading.Lock()
_PROJ_PENDING: Set[str] = set()
_PROJ_ALL = False
_PROJ_TIMER: Optional[threading.Timer] = None
_PROJ_DEBOUNCE_SEC = 0.25
_ALL_PLATFORMS = ("antigravity", "kiro", "codex", "claude", "cursor", "grok")


def get_cached(key: str, generator_fn: Callable[[], Any], ttl: Optional[float] = None) -> Any:
    """Retrieve response from fast memory cache or compute once via per-key singleflight.

    A monotonic generation counter ensures that a slow in-flight read started
    before an invalidation can never overwrite a fresher invalidation.
    """
    effective_ttl = _API_CACHE_TTL if ttl is None else float(ttl)
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _API_CACHE.get(key)
        if entry is not None and (now - entry["time"]) < effective_ttl:
            return entry["data"]
        klock = _KEY_LOCKS.get(key)
        if klock is None:
            klock = threading.Lock()
            _KEY_LOCKS[key] = klock

    with klock:
        now = time.monotonic()
        with _CACHE_LOCK:
            entry = _API_CACHE.get(key)
            if entry is not None and (now - entry["time"]) < effective_ttl:
                return entry["data"]
            gen_before = _CACHE_GEN

        data = generator_fn()

        with _CACHE_LOCK:
            if _CACHE_GEN == gen_before:
                _API_CACHE[key] = {"time": time.monotonic(), "data": data, "gen": _CACHE_GEN}
        return data


def invalidate_cache(key: Optional[str] = None) -> None:
    """Evict a specific cache key or flush entire memory cache and bump generation."""
    global _CACHE_GEN
    with _CACHE_LOCK:
        _CACHE_GEN += 1
        if key:
            _API_CACHE.pop(key, None)
        else:
            _API_CACHE.clear()


def subscribe_sse() -> queue.Queue:
    """Register a new SSE subscriber queue."""
    q: queue.Queue = queue.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
    with _SSE_LOCK:
        _SSE_QUEUES.add(q)
    return q


def unsubscribe_sse(q: queue.Queue) -> None:
    """Remove an SSE subscriber queue."""
    with _SSE_LOCK:
        _SSE_QUEUES.discard(q)


def _broadcast_sse(event_name: str, payload: Any) -> None:
    global _SSE_SEQ
    platform = payload.get("platform") if isinstance(payload, dict) else None
    with _SSE_LOCK:
        _SSE_SEQ += 1
        msg = {
            "seq": _SSE_SEQ,
            "event": event_name,
            "platform": platform,
            "ts": int(time.time()),
        }
        queues = list(_SSE_QUEUES)

    for q in queues:
        try:
            q.put_nowait(msg)
        except queue.Full:
            # Drop oldest item so a slow client never stalls publish()
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


def subscribe(event_name: str, handler: Callable[[str, Any], None]) -> None:
    """Subscribe a callback to an internal event."""
    with _BUS_LOCK:
        if event_name not in _SUBSCRIBERS:
            _SUBSCRIBERS[event_name] = []
        _SUBSCRIBERS[event_name].append(handler)


def publish(event_name: str, payload: Any = None) -> None:
    """Publish an event across kernel, drivers, and SSE clients."""
    with _BUS_LOCK:
        handlers = list(_SUBSCRIBERS.get(event_name, []))

    for h in handlers:
        try:
            h(event_name, payload)
        except Exception as e:
            logger.error("Event handler error for %s: %s", event_name, e)

    try:
        _broadcast_sse(event_name, payload)
    except Exception as e:
        logger.debug("SSE broadcast error for %s: %s", event_name, e)


def refresh_platform_projection(platform: str) -> None:
    """Refresh SQLite overview/account projection for a single platform."""
    try:
        from ..db import db_save_platform_payload
        from ..drivers import DriverRegistry

        drv = DriverRegistry.get(platform)
        if not drv:
            return
        data = drv.list_accounts()
        if isinstance(data, dict):
            db_save_platform_payload(platform, data)
    except Exception as exc:
        logger.debug("Projection refresh failed for %s: %s", platform, exc)


def refresh_all_projections() -> None:
    """Warm/refresh SQLite projections for all registered platforms."""
    for plat in _ALL_PLATFORMS:
        refresh_platform_projection(plat)


def _flush_projections() -> None:
    global _PROJ_ALL, _PROJ_TIMER
    with _PROJ_LOCK:
        refresh_all = _PROJ_ALL
        targets = list(_ALL_PLATFORMS if refresh_all else _PROJ_PENDING)
        _PROJ_PENDING.clear()
        _PROJ_ALL = False
        _PROJ_TIMER = None

    for plat in targets:
        refresh_platform_projection(plat)


def schedule_projection_refresh(platform: Optional[str] = None) -> None:
    """Schedule a debounced background SQLite projection refresh."""
    global _PROJ_ALL, _PROJ_TIMER
    with _PROJ_LOCK:
        if platform and platform in _ALL_PLATFORMS:
            _PROJ_PENDING.add(platform)
        else:
            _PROJ_ALL = True
        if _PROJ_TIMER is not None:
            _PROJ_TIMER.cancel()
        timer = threading.Timer(_PROJ_DEBOUNCE_SEC, _flush_projections)
        timer.daemon = True
        timer.name = "agy-proj-refresh"
        _PROJ_TIMER = timer
        timer.start()


# Built-in hook: Any account change automatically evicts relevant caches
# and triggers debounced SQLite overview projection refresh.
def _on_account_mutated(event_name: str, payload: Any) -> None:
    invalidate_cache()
    platform = payload.get("platform") if isinstance(payload, dict) else None
    schedule_projection_refresh(platform)


subscribe("account_switched", _on_account_mutated)
subscribe("account_imported", _on_account_mutated)
subscribe("account_deleted", _on_account_mutated)
subscribe("account_updated", _on_account_mutated)
