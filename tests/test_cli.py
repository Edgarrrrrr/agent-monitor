"""The single-file installation, language selection and update lifecycle."""

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from monitor_test_support import app


class StandaloneTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.script = home / "agent-monitor"
        shutil.copy(app.__file__, self.script)
        self.env = dict(HOME=str(home), CODEX_HOME=str(home / ".codex"),
                        LC_ALL="C", LANG="zh_CN.UTF-8", PYTHONUTF8="1",
                        PATH=str(home), AGENT_MONITOR_NO_UPDATE="1")
        sessions = home / ".codex" / "sessions"
        sessions.mkdir(parents=True)
        stamp = datetime.now(timezone.utc).isoformat()
        for sid, model in (("root", "gpt-6.3-astra"), ("child", "gpt-6.3-astra"),
                           ("guardian", "codex-auto-review")):
            events = [
                ("session_meta", dict(id=sid, parent_thread_id=None if sid == "root" else "root")),
                ("turn_context", dict(model=model)),
                ("response_item", dict(type="reasoning")),
                ("token_usage_record", dict(thread_id=sid, usage=dict(input_tokens=0, output_tokens=25000))),
            ]
            with (sessions / f"rollout-{sid}.jsonl").open("w") as stream:
                for kind, payload in events:
                    print(json.dumps(dict(timestamp=stamp, type=kind, payload=payload)), file=stream)

    def snapshot(self, *args):
        return subprocess.check_output([sys.executable, "-B", str(self.script), *args],
                                       env=self.env, cwd=self.script.parent, encoding="utf-8", timeout=15)

    def test_snapshot_languages_and_activity(self):
        english = self.snapshot("--once")
        self.assertIn("◈ Agents  /  Spend  /  Activity", english)
        self.assertIn("history", english)
        self.assertIn("subagent", english)
        self.assertIn("$2.00", english)
        del self.env["LC_ALL"]
        chinese = self.snapshot("--once")
        self.assertIn("◈ 会话", chinese)
        self.assertIn("轨迹", chinese)
        self.assertIn("◈ Agents", self.snapshot("--once", "--lang", "en"))
        ascii_view = self.snapshot("--once", "--lang", "zh", "--ascii")
        self.assertIn("* Agents", ascii_view)
        self.assertTrue(ascii_view.isascii())

    def test_json_preserves_own_usage_and_exposes_tree_separately(self):
        agents = {s["id"]: s for s in json.loads(self.snapshot("--json"))}
        self.assertEqual(set(agents), {"root", "child"})
        self.assertEqual(agents["root"]["cost_usd"], 1.0)
        self.assertEqual(agents["root"]["tree_cost_usd"], 2.0)
        self.assertEqual(agents["root"]["tree_agents"], 2)
        self.assertFalse(agents["root"]["tree_cost_partial"])
        self.assertIn("tree_tok_per_s", agents["root"])


class UpdateTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, AGENT_MONITOR_NO_UPDATE="1"))
        stack.enter_context(patch.object(sys, "argv", ["agent-monitor.py", "--lang", "en"]))
        stack.enter_context(patch.multiple(app, HISTORY_PATH=str(self.home / "history.json"),
                                           G=app.G, UI_LANG=app.UI_LANG, _UPDATE_READY=""))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.monitor = stack.enter_context(patch.object(app, "Monitor"))
        self.feed = stack.enter_context(patch.object(app, "MonitorFeed"))
        self.thread = stack.enter_context(patch.object(app.threading, "Thread"))
        self.wrapper = stack.enter_context(patch.object(app.curses, "wrapper", return_value=False))
        self.execv = stack.enter_context(patch.object(os, "execv"))

    def test_manual_update_has_no_filename_restriction(self):
        sys.argv.append("--update")
        with patch.object(app, "update_once", return_value=("updated", "updated successfully")) as update:
            self.assertEqual(app.main(), 0)
            update.assert_called_once_with()
        self.assertIn("updated successfully", self.output.getvalue())
        self.monitor.assert_not_called()
        self.thread.assert_not_called()

    def test_disable_update_keeps_monitor_interactive(self):
        self.assertEqual(app.main(), 0)
        self.wrapper.assert_called_once()
        self.feed.return_value.close.assert_called_once_with()
        self.thread.assert_not_called()
        self.execv.assert_not_called()

    def test_restart_drains_collector_after_leaving_curses(self):
        del os.environ["AGENT_MONITOR_NO_UPDATE"]
        app._UPDATE_READY = "newbuild"
        self.wrapper.return_value = True
        order = []
        self.feed.return_value.close.side_effect = lambda: order.append("closed")
        self.execv.side_effect = lambda *_: order.append("exec")
        self.assertEqual(app.main(), 0)
        self.thread.assert_called_once_with(target=app.update_worker, name="update", daemon=True)
        self.thread.return_value.start.assert_called_once_with()
        self.assertEqual(order, ["closed", "exec"])
        self.assertIn("newbuild", (self.home / "update.log").read_text())
        self.execv.assert_called_once_with(sys.executable, [sys.executable] + sys.argv)

    def test_snapshot_never_starts_updater(self):
        del os.environ["AGENT_MONITOR_NO_UPDATE"]
        sys.argv.append("--once")
        with patch.object(app, "text_snapshot", return_value="snapshot"):
            self.assertEqual(app.main(), 0)
        self.feed.assert_not_called()
        self.thread.assert_not_called()
