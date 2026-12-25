"""Order and selection across live refreshes, including paged subtrees."""

import os
import unittest
from unittest.mock import Mock, patch

from monitor_test_support import app

NOW = 1_800_000_000


class ListStabilityTest(unittest.TestCase):
    def setUp(self):
        self.m = app.Monitor.__new__(app.Monitor)
        self.m.sessions = {}
        self.m.window = 3600
        self.live_order = {}

    def add(self, sid, age, parent=None, running=True):
        s = app.Session(os.devnull, read_initial=False)
        s.id = s.path = s.nickname = sid
        s.last_event, s.parent, s.running = NOW - age, parent, running
        self.m.sessions[sid] = s
        return s

    def ids(self, limit=None):
        rows = self.m.roots_and_rows(NOW, live_order=self.live_order)
        return [s.id for _, s, _ in app.limit_roots(rows, limit, self.live_order)]

    def test_live_trees_and_siblings_hold_their_order_until_state_changes(self):
        self.add("parent", 90, running=False)
        self.add("first", 30, "parent", running=False)
        leaf = self.add("leaf", 5, "first")
        sibling = self.add("sibling", 8, "parent")
        other = self.add("other", 7)
        expected = ["parent", "first", "leaf", "sibling", "other"]
        self.assertEqual(self.ids(), expected)
        for t in range(10):
            (other, sibling)[t % 2].last_event = NOW + t
            self.assertEqual(self.ids(), expected)
            self.assertEqual(self.ids(1), expected[:-1])
        self.assertEqual(self.m.roots_and_rows(NOW)[1][1], sibling)
        self.add("new", -12, "parent")
        self.assertEqual(self.ids(), ["parent", "new", "first", "leaf", "sibling", "other"])
        leaf.running = False
        self.assertEqual(self.ids(), ["parent", "new", "sibling", "first", "leaf", "other"])
        self.assertNotIn("first", self.live_order)
        leaf.running, leaf.last_event = True, NOW + 16
        self.assertEqual(self.ids(), ["parent", "first", "leaf", "new", "sibling", "other"])
        self.add("fresh", -20)
        self.assertEqual(self.ids(1), ["fresh"])
        del self.m.sessions["fresh"]
        self.assertEqual(self.ids(1)[0], "parent")
        self.assertNotIn("fresh", self.live_order)

    def test_keyboard_anchor_refresh_and_detail_beyond_root_limit(self):
        self.add("a", 2)
        b = self.add("b", 3)
        frames = []

        def keys():
            yield "j"
            b.last_event = NOW + 1
            yield None
            yield "r"
            yield "d"
            self.add("c", -2)
            self.add("d", -3)
            yield None
            yield "q"

        def draw(*args, **kwargs):
            shown = [s.id for _, s, _ in kwargs["shown"]]
            frames.append((shown, shown[args[4]], args[12]))
            return [], len(shown), 0

        self.navigate(keys(), draw, 2)
        self.assertEqual(frames[1:3], [(["a", "b"], "b", False)] * 2)
        self.assertEqual(frames[3], (["b", "a"], "b", False))
        self.assertEqual(frames[-1][1:], ("b", True))

    def test_scrolled_view_follows_insertion_above_the_selected_agent(self):
        for i in range(30):
            self.add(str(i), i)
        frames = []

        def keys():
            yield "J"
            self.add("new", -2)
            yield None
            yield "q"

        def draw(*args, **kwargs):
            shown = [s.id for _, s, _ in kwargs["shown"]]
            pos = args[4]
            top = app.list_view_top(pos, 6, len(shown), kwargs["list_scroll"])
            frames.append((shown[pos], shown[top:top + 6]))
            return [], len(shown), top

        self.navigate(keys(), draw, 40)
        self.assertEqual(frames[1][0], "10")
        self.assertEqual(frames[1], frames[2])

    def navigate(self, keys, draw, limit):
        screen = Mock()
        screen.getmaxyx.return_value = (30, 120)
        with (patch.object(app, "init_attrs", return_value={}),
              patch.object(app, "_read_key", side_effect=keys),
              patch.object(app.curses, "set_escdelay"), patch.object(app.curses, "curs_set"),
              patch.object(app, "load_ui_state", return_value={"row_limit": limit}),
              patch.object(app.time, "time", return_value=NOW),
              patch.object(app, "render", side_effect=draw)):
            app.curses_main(screen, self.m, 1.5)

    def test_viewport_only_moves_at_edges_and_clamps_on_resize(self):
        self.assertEqual([app.list_view_top(i, 12, 50, 0) for i in range(11)], [0] * 11)
        self.assertEqual(app.list_view_top(11, 12, 50, 0), 1)
        self.assertEqual(app.list_view_top(10, 12, 50, 1), 1)
        self.assertEqual(app.list_view_top(12, 12, 15, 18), 3)
        for height in range(1, 20):
            for pos in range(16):
                for prior in (None, 0, 7, 50):
                    top = app.list_view_top(pos, height, 16, prior)
                    self.assertLessEqual(top, pos)
                    self.assertLess(pos, top + height)
                    self.assertTrue(0 <= top <= max(0, 16 - height))


if __name__ == "__main__":
    unittest.main()
