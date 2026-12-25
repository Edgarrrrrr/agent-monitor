"""Time scopes and day selection in the terminal dashboard."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitor_test_support import app


class SpendViewTest(unittest.TestCase):
    def setUp(self):
        self.date = datetime(2026, 12, 23, 12, 0)
        self.now = self.date.timestamp()
        self.m = m = app.Monitor.__new__(app.Monitor)
        m.sessions = {}
        m.history = app.HistoryStore(os.devnull)
        m.archive = None
        m.scan_error = ""
        m.pending = 0
        m.processes = app.ProcessMap()
        m.processes.refresh = Mock()
        m.poll = Mock()
        m.probe = m.rec_probe = SimpleNamespace(value=None, checked=False)
        m.quota = {}
        m.seed_rl = None
        m.window = 7 * 86400
        for name, provider, items in [
            ("first", "codex", [(31, 5), (6, 3), (1, 2), (0, 1)]),
            ("other", "agy", [(1, 8)]),
        ]:
            s = app.Session(os.devnull)
            s.provider = provider
            s.id = s.path = s.nickname = name
            s.model = "gpt-6.3-astra"
            s.history_complete = True
            for age, dollars in items:
                stamp = (self.date - timedelta(days=age)).timestamp()
                s._record_usage(stamp, None, {"output_tokens": 25000 * dollars}, authoritative=True)
            s.last_event = self.now
            m.sessions[name] = s
        m.by_id = m.sessions
        self.rows = m.roots_and_rows(self.now)

    def screen(self, w=187, h=53, rows=None, **kwargs):
        lines, _, _ = app.render(self.m, self.now, w, h, 0, self.rows if rows is None else rows, False, **kwargs)
        self.assertLess(len(lines), h)
        self.assertTrue(all(line.width() < w for line in lines))
        return "\n".join(line.text() for line in lines)

    def test_header_distinguishes_today_week_and_lifetime(self):
        screen = self.screen()
        self.assertIn("今日 $1.00  00:00 起", screen)
        self.assertIn("近7天 $14.00  12/17–12/23", screen)
        self.assertIn("会话累计 $19.00  2026/11/22 起", screen)
        filtered = self.screen(rows=app.apply_view(self.rows, "first"), filter_text="first")
        self.assertIn("近7天 $6.00", filtered)
        self.assertIn("会话累计 $11.00", filtered)

    def test_day_amounts_and_cost_mix_share_the_selected_scope(self):
        weekly = self.screen(stats=True)
        self.assertIn("[7D]", weekly)
        self.assertIn("2026/12/17 00:00", weekly)
        self.assertIn("近 7 天  $14.00", weekly)
        self.assertIn("▸ 12/23", weekly)
        previous = self.screen(stats=True, day_cursor=1, day_drill=True)
        self.assertIn("▸ 12/22", previous)
        self.assertIn("2026-12-22  $10.00", previous)
        self.assertIn("2026-12-22  $2.00", self.screen(stats=True, day_cursor=1, day_drill=True, prov_filter="codex"))
        self.assertIn("▸ 12/16", self.screen(stats=True, stats_span=720, day_cursor=7))
        self.assertIn("12/23", self.screen(stats=True, stats_span=24))
        self.assertIn("Lifetime USD", self.screen(stats=True, activity=True))

    def test_missing_history_is_visible_without_requiring_an_active_session(self):
        self.m.sessions.clear()
        self.m.history.record("agy:archive", {self.now: [100, 10, 10, 5]}, {}, 0, 0)
        screen = self.screen(stats=True, rows=[])
        self.assertIn("125 tokens 缺少报价或明细", screen)
        self.assertIn("未计价", screen)
        for w in (40, 45, 64, 86, 110, 111, 116, 150, 187):
            for span in (24, 168, 720, 2160):
                self.screen(w, 18, stats=True, stats_span=span)
                self.screen(w, 38, stats=True, stats_span=span, day_drill=True)

    def test_spend_includes_estimate_once_and_free_reviews_need_no_warning(self):
        day = (self.date - timedelta(days=1)).date().isoformat()
        self.m.history.sessions["agy:side"] = {
            "hourly": {str(int(self.now-86400)): [0, 0, 1_000_000, 0]},
            "reconciliation": {"parent": "other", "model_estimate": {"model": "Gemini 4 Neon"}},
        }
        self.m.history.sessions["codex:review"] = {
            "daily_usage": {day: [["codex-auto-review", False, 200, 100, 0, 5, 0, 1,
                                   self.now-86400, self.now-86400]]}}
        screen = self.screen(stats=True)
        self.assertIn("近 7 天  $17.00", screen)
        self.assertIn("含分支估算 $3.00", screen)
        self.assertNotIn("未计价", screen)
        self.assertNotIn("+?", screen)
        self.assertIn("$0.00", next(row for row in screen.splitlines() if "codex-auto-review" in row))
        self.assertNotIn("含分支估算", self.screen(stats=True, day_drill=True))
        self.assertIn("含分支估算 $3.00", self.screen(stats=True, day_drill=True, day_cursor=1))
        self.assertNotIn("含分支估算", self.screen(stats=True, prov_filter="codex"))

    @patch.object(app, "init_attrs", return_value={"sel": 1})
    @patch.object(app.curses, "set_escdelay")
    @patch.object(app.curses, "curs_set")
    @patch.object(app, "load_ui_state", return_value={})
    def test_stat_keys_do_not_jump_to_or_resume_a_session(self, *_):
        screen = Mock()
        screen.getmaxyx.return_value = (53, 187)
        screen.get_wch.side_effect = ["s", app.curses.KEY_DOWN, "\n", "h", "[", "]", "\t", "\t", "s", "q"]
        with (patch.object(app.time, "time", return_value=self.now),
              patch.object(app, "save_ui_state"),
              patch.object(app, "spawn_resume") as resume,
              patch.object(app, "render", wraps=app.render) as render):
            app.curses_main(screen, self.m, 1.5)
        resume.assert_not_called()
        frames = [call.args for call in render.call_args_list]
        self.assertEqual([f[-3] for f in frames[1:7]], [0, 1, 1, 0, 7, 0])
        self.assertTrue(frames[3][-2])
        self.assertTrue(frames[7][-1])
        self.assertFalse(frames[-1][14])

    def test_archive_revision_skips_live_and_unchanged_sources(self):
        idx = app.ArchiveIndex()
        src = [("codex", [(self.now, "first", "first", None), (self.now, "older", "older", None),
                          (self.now - 92 * 86400, "old", "old", None)]),
               ("codex", [(self.now, "first.zst", "first", None)])]
        idx.prepare(self.now, src, {"first"}, self.m.history)
        self.assertEqual(idx.total, 1)
        _, key, _, _, rev = idx.queue[0]
        self.assertEqual(key, "codex:older")
        self.m.history.sessions[key] = {"archive_revision": rev}
        idx.prepare(self.now, src, {"first"}, self.m.history)
        self.assertEqual(idx.total, 0)
        with tempfile.TemporaryDirectory() as root:
            # Empty Antigravity databases contain no activity to replay.
            filename = os.path.join(root, "empty.db")
            app.sqlite3.connect(filename).close()
            records, errors = idx.replay([(0, "agy:empty", filename, None, [])], self.m._load_session)
            self.assertEqual((records, errors), ({}, []))


if __name__ == "__main__":
    unittest.main()
