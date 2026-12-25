"""Load the local monitor once with updates disabled and state outside the user's home."""

import atexit
import os
from pathlib import Path
import sys
import tempfile


_home = tempfile.TemporaryDirectory()
atexit.register(_home.cleanup)
os.environ.update(AGENT_MONITOR_NO_UPDATE="1", HOME=_home.name,
                  CODEX_HOME=str(Path(_home.name) / ".codex"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import reconcile_agent_history as repair

app = repair.monitor
# Pin the language of the layout fixtures independently of the host locale.
app.UI_LANG = "zh"
