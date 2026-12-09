#!/usr/bin/env python3
"""Executable wrapper for the t3maintenance package."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from t3maintenance.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
