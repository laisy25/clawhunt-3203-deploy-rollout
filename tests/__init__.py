"""Test package bootstrap: make ``deploylib``, ``lab`` and the fakes importable."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "ops" / "deploy" / "lib", ROOT / "lab", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))
