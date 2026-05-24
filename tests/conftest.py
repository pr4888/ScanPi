"""Pytest config — adds ``src/`` to sys.path so ``from scanpi import ...``
works without needing an editable install."""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
