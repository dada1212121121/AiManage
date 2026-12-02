"""Driver Registry and Discovery Engine.

Manages active platform drivers and coordinates unified dispatching.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

from .base import BaseAgentDriver

logger = logging.getLogger("agy.drivers")


class DriverRegistry:
    """Singleton Driver Registry."""

    _drivers: Dict[str, BaseAgentDriver] = {}

    @classmethod
    def register(cls, driver: BaseAgentDriver):
        pid = driver.platform_id.lower()
        from ..t3_adapter import protect_driver
        cls._drivers[pid] = protect_driver(driver)
        logger.info("Registered Agent Driver: %s (%s)", pid, driver.display_name)

    @classmethod
    def get(cls, platform_id: str) -> Optional[BaseAgentDriver]:
        return cls._drivers.get(platform_id.lower())

    @classmethod
    def list_drivers(cls) -> Dict[str, BaseAgentDriver]:
        return dict(cls._drivers)

    @classmethod
    def supported_platforms(cls) -> List[str]:
        return list(cls._drivers.keys())
