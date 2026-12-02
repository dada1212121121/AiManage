#!/usr/bin/env python3
"""Unified entry point for Google Antigravity OAuth Manager."""
import sys
from pathlib import Path

# Add current directory to path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy.cli import main

if __name__ == "__main__":
    main()
