"""Print only the DPAPI-protected local Vintired API token for the Electron main process."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vintired_api.config import load_settings

print(load_settings().api_token)
