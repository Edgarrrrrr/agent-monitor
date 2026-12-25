"""A slow directory scan must not freeze or overwrite the live session list."""

import json
import os
import tempfile
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitor_test_support import app


class LiveDiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = datetime(2026, 12, 23, 12).timestamp()
        self.monitor = SimpleNamespace(catalog_loader=Mock(), catalog_ready=False, catalog_job=None)
        self.job = Future()
        self.monitor.catalog_loader.submit.return_value = self.job
        for context in (patch.object(app, "CODEX_HOME", str(self.home)),
                        patch.dict(app._LIST_CACHE, {"at": 0, "codex": [], "claude": []}, clear=True)):
            context.start()
            self.addCleanup(context.stop)

    def rollout(self, name, age=0, parent=None):
        day = datetime.fromtimestamp(self.now) - timedelta(days=age)
        path = self.home / "sessions" / day.strftime("%Y/%m/%d") / f"rollout-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": name, "parent_thread_id": parent}}))
        os.utime(path, (self.now, self.now))
        return str(path)

    def test_one_pending_scan_keeps_live_additions_updates_and_deletions(self):
        older = self.rollout("older", age=3)
        root = self.rollout("root", age=1)
        with patch.object(app, "rollout_files", side_effect=AssertionError("recursive scan on UI thread")):
            files, _ = app.cached_lists(self.now, self.monitor)
            self.assertEqual([f[2] for f in files], ["root"])
            child = self.rollout("child", parent="root")
            files, _ = app.cached_lists(self.now + 20, self.monitor)
            self.assertIn((self.now, child, "child", "root"), files)
            self.assertFalse(self.monitor.catalog_ready)
            self.monitor.catalog_loader.submit.assert_called_once()
            # The slow scan predates the child's header and the root's removal.
            os.unlink(root)
            os.utime(child, (self.now + 21, self.now + 21))
            self.job.set_result(({root: ("root", None), older: ("older", None), child: (child, None)}, []))
            files, _ = app.cached_lists(self.now + 21, self.monitor)
            self.assertEqual(files, [(self.now + 21, child, "child", "root"), (self.now, older, "older", None)])
            self.assertTrue(self.monitor.catalog_ready)
            app.cached_lists(self.now + 22, self.monitor)
            self.monitor.catalog_loader.submit.assert_called_once()

    def test_cold_start_defers_old_headers_then_merges_claude_and_parent_data(self):
        sid = "11111111-2222-3333-4444-555555555555"
        child = self.rollout(sid, age=1, parent="parent")
        os.utime(child, (self.now - 600, self.now - 600))
        claude = self.home / "agent.jsonl"
        claude.touch()
        with patch.object(app, "rollout_identity", side_effect=AssertionError("opened cold file on UI thread")):
            files, _ = app.cached_lists(self.now, self.monitor)
            self.assertEqual(files[0][2:], (sid, None))
            self.job.set_result(({child: (sid, "parent")}, [("reclaude", str(claude), "source")]))
            files, others = app.cached_lists(self.now + 0.1, self.monitor)
            self.assertEqual(files[0][2:], (sid, "parent"))
            self.assertEqual(others[0][2:], ("agent", "source", "reclaude"))
            app._LIST_CACHE["at"] = 0
            self.monitor.catalog_loader.submit.return_value = Future()
            app.cached_lists(self.now + 0.2, self.monitor)
            self.assertEqual(self.monitor.catalog_loader.submit.call_count, 2)

    def test_failed_scan_retains_live_list_and_retries_after_interval(self):
        self.rollout("root")
        initial = app.cached_lists(self.now, self.monitor)
        self.job.set_exception(OSError("unavailable"))
        self.assertEqual(app.cached_lists(self.now + 2, self.monitor), initial)
        self.assertIn("unavailable", self.monitor.scan_error)
        self.assertFalse(self.monitor.catalog_ready)
        self.monitor.catalog_loader.submit.return_value = Future()
        app.cached_lists(self.now + 18, self.monitor)
        self.assertEqual(self.monitor.catalog_loader.submit.call_count, 2)

    def test_noninteractive_walk_includes_archives_and_nested_children(self):
        old = self.rollout("old", age=60)
        archive = self.home / "archived_sessions" / "rollout-other.jsonl"
        archive.parent.mkdir()
        archive.write_text(json.dumps({"type": "session_meta", "payload": {"id": "other"}}))
        for subpath in (".hidden/rollout-x.jsonl", "rollout-x.jsonl.zst", "unrelated.jsonl"):
            path = archive.parent / subpath
            path.parent.mkdir(exist_ok=True)
            path.touch()
        agents = self.home / "projects" / "owner" / "subagents"
        agents.mkdir(parents=True)
        (agents / "agent-1.jsonl").touch()
        (agents / "agent-2.jsonl").touch()
        (agents / "agent-2.meta.json").write_text('{"parentAgentId":"1"}')
        with patch.object(app, "claude_roots", return_value=[("reclaude", str(self.home))]):
            files, others = app.cached_lists(self.now)
        self.assertEqual({row[1] for row in files}, {old, str(archive)})
        self.assertEqual({row[2]: row[3] for row in others}, {"agent-1": "owner", "agent-2": "agent-1"})


if __name__ == "__main__":
    unittest.main()
