"""The TUI must remain usable while network storage is slow."""

import os
import tempfile
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_test_support import app

NOW = 1_800_000_000


class MonitorFeedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        history = app.HistoryStore(str(Path(tmp.name) / "history.json"))
        with patch.object(app, "HistoryStore", return_value=history), patch.object(app, "resolve_bin"):
            self.m = app.Monitor(720, interactive=True)
        self.m.processes.refresh = Mock()
        s = self.session = app.Session(os.devnull, read_initial=False)
        s.id = s.path = "main"
        s.model = "gpt-6.3-astra"
        s.history_complete = s.running = True
        s.last_event = NOW
        s._record_usage(NOW, None, {"output_tokens": 25_000}, authoritative=True)
        self.m.sessions[s.path] = self.m.by_id[s.id] = s
        self.feed = app.MonitorFeed(self.m, 30)
        self.addCleanup(self.feed.close)

    def test_unfinished_scan_keeps_keyboard_and_old_snapshot_live(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def block(now):
            self.session.samples.clear()
            self.session._record_usage(NOW + 2, None, {"output_tokens": 50_000}, authoritative=True)
            self.m._record_history()
            entered.set()
            self.assertTrue(release.wait(5))

        self.m.poll = Mock(side_effect=block)
        frame = self.feed.tick()
        self.assertTrue(entered.wait(3))
        self.assertIs(frame, self.feed.tick())
        self.assertFalse(frame.history.sessions)
        self.assertEqual(app.session_cost(frame.by_id["main"]), 1)
        self.assertEqual(app.daily_costs(frame, NOW, 1)[0].usd, 1)
        self.assertEqual(sum(cell[0] for cell in frame.by_id["main"].buckets.values()), 25_000)
        screen = Mock()
        screen.get_wch.return_value = "s"
        self.assertEqual(app._read_key(screen, self.feed, 1.5), "s")
        self.assertFalse(self.feed.job.done())
        self.m.poll.assert_called_once()
        release.set()
        self.feed.job.result(timeout=3)
        updated = self.feed.tick()
        self.assertEqual(app.daily_costs(updated, NOW, 1)[0].usd, 3)
        self.assertEqual(updated.history.sessions["codex:main"]["out"], 75_000)
        self.assertEqual(app.daily_costs(frame, NOW, 1)[0].usd, 1)

    def test_failed_poll_does_not_clear_a_valid_view_and_refresh_retries(self):
        self.m.poll = Mock(side_effect=[OSError("storage busy"), None])
        with patch.dict(app._LIST_CACHE, {"at": 1}):
            initial = self.feed.tick()
            with self.assertRaises(OSError):
                self.feed.job.result(timeout=3)
            self.assertIs(self.feed.tick(), initial)
            self.assertIn("storage busy", initial.scan_error)
            self.feed.request(force=True)
            self.feed.tick()
            self.feed.job.result(timeout=3)
            self.assertFalse(self.feed.tick().scan_error)
            self.assertEqual(self.m.poll.call_count, 2)

    def test_daily_cache_follows_snapshot_day_and_scope(self):
        frame = self.feed.current
        original = app.daily_costs(frame, NOW, 1)
        self.assertIs(original, app.daily_costs(frame, NOW + 1, 1))
        self.assertEqual(original[0].usd, 1)
        self.assertEqual(app.daily_costs(frame, NOW, 1, sessions=[])[0].tokens, 0)
        self.assertEqual(app.daily_costs(frame, NOW, 1, provider="agy")[0].tokens, 0)
        self.assertEqual(app.daily_costs(frame, NOW + 86400, 1)[0].tokens, 0)

    def test_archive_walk_is_deferred_and_uses_current_live_paths(self):
        idx, job = self.m.archives, Future()
        with patch.object(self.m.loader, "submit", return_value=job) as submit:
            idx.tick(self.m, NOW, [], set())
            submit.assert_not_called()
            self.m.catalog_ready = True
            idx.tick(self.m, NOW, [], set())
            idx.tick(self.m, NOW + 1, [], set())
            submit.assert_called_once()
            job.set_result(([], [(NOW, "old.zst", "main", None)], []))
            idx.tick(self.m, NOW + 2, [("codex", [(NOW, "main.jsonl", "main", None)])], {"main.jsonl"})
            self.assertEqual(idx.total, 0)
            submit.assert_called_once()

    def test_quota_does_not_launch_a_second_recursive_walk(self):
        with patch.dict(app._LIST_CACHE, {"codex": []}), patch.object(app, "rollout_files") as walk:
            self.m._scan_quota()
            walk.assert_not_called()


if __name__ == "__main__":
    unittest.main()
