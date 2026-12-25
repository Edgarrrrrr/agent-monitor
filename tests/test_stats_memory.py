"""Exercise stats navigation and the saved preference across monitor runs."""

import inspect
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_test_support import app


class StatsMemoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ui.json"

    def navigate(self, *keys):
        screen = Mock()
        screen.getmaxyx.return_value = (30, 120)
        screen.get_wch.side_effect = [*keys, "q"]
        monitor = Mock(sessions={}, by_id={})
        monitor.roots_and_rows.return_value = []
        frames = []
        signature = inspect.signature(app.render)

        def draw(*args, **kwargs):
            frame = signature.bind(*args, **kwargs).arguments
            if frame["stats"]:
                frames.append((frame["activity"], frame["stats_scroll"], frame["stats_span"],
                               frame["day_cursor"], frame["day_drill"]))
            return [], 0, min(15, frame["stats_scroll"])

        with (patch.object(app, "UI_STATE_PATH", str(self.path)),
              patch.object(app, "init_attrs", return_value={}),
              patch.object(app.curses, "set_escdelay"),
              patch.object(app.curses, "curs_set"),
              patch.object(app, "render", side_effect=draw)):
            app.curses_main(screen, monitor, 1.5)
        return frames

    def test_toggle_and_restart_remember_tab_without_overwriting_preferences(self):
        self.path.write_text(json.dumps({"row_limit": 8, "stats_span": 720}))
        frames = self.navigate("s", "\t", "s", "s")
        self.assertEqual([f[0] for f in frames], [False, True, True])
        self.assertEqual(json.loads(self.path.read_text()),
                         {"row_limit": 8, "stats_span": 720, "stats_tab": "activity"})
        self.assertEqual(self.navigate("s", "\t")[0], (True, 0, 720, 0, False))
        self.assertEqual(self.navigate("s")[0], (False, 0, 720, 0, False))

    def test_each_tab_restores_its_scroll_and_spend_keeps_its_day(self):
        frames = self.navigate("s", app.curses.KEY_DOWN, "\n", "j", "\t", "G",
                               "\x1b", "s", "\t", "s", "s", "\t")
        self.assertEqual(frames[-4:], [(True, 15, 168, 1, True),
                                       (False, 1, 168, 1, True),
                                       (False, 1, 168, 1, True),
                                       (True, 15, 168, 1, True)])
        self.assertEqual(self.navigate("s")[0], (True, 0, 168, 0, False))

    def test_changing_shared_range_restarts_both_tabs_at_the_top(self):
        frames = self.navigate("s", app.curses.KEY_DOWN, "\n", "j", "\t", "j", "h", "\t")
        self.assertEqual(frames[-2:], [(True, 0, 720, 0, False), (False, 0, 720, 0, False)])

    def test_unknown_tab_or_invalid_state_defaults_to_spend(self):
        for data in ('{"stats_tab":"legacy"}', '["activity"]', '{'):
            with self.subTest(data=data):
                self.path.write_text(data)
                self.assertEqual(self.navigate("s")[0], (False, 0, 168, 0, False))


if __name__ == "__main__":
    unittest.main()
