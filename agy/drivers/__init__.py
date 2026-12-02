"""Driver Initialization & Registration."""
from __future__ import annotations

from .antigravity_driver import AntigravityDriver
from .base import BaseAgentDriver
from .generic_driver import GenericPlatformDriver
from .kiro_driver import KiroDriver
from .registry import DriverRegistry


def init_drivers():
    """Register all available Agent Drivers."""
    DriverRegistry.register(AntigravityDriver())
    DriverRegistry.register(KiroDriver())
    for plat in ("codex", "claude", "cursor", "grok"):
        DriverRegistry.register(GenericPlatformDriver(plat))


# Auto-initialize drivers on package import
init_drivers()

__all__ = [
    "BaseAgentDriver",
    "DriverRegistry",
    "AntigravityDriver",
    "KiroDriver",
    "GenericPlatformDriver",
    "init_drivers",
]
