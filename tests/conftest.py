"""pytest 引导：确保项目根在 sys.path（未做 pip install -e . 时也能跑）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
