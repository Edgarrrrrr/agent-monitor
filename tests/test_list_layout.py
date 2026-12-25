"""Keep the session list prominent while moving between previews."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from monitor_test_support import app


class ListLayoutTest(unittest.TestCase):
    def setUp(self):
        self.now = now = 1_800_000_000
        self.rows = []
        for i in range(91):
            s = app.Session(os.devnull)
            s.id = s.nickname = f"worker{i:02}" if i else "parent"
            s.parent = "parent" if i else None
            s.model = "gpt-6.3-astra"
            s.last_event = now
            s.running = bool(i)
            s.totals = {"output_tokens": 25000}
            self.rows.append((int(bool(i)), s, ""))
        self.root = self.rows[0][1]
        self.root.last_prompt = "Review\nthese changes"
        self.root.events.extend((now, ">", f"event-{i}") for i in range(20))
        groups = [dict(short=name, weekly=60, **{"5h": 32}) for name in ("Gemini", "Claude/GPT")]
        self.m = SimpleNamespace(
            sessions={s.id: s for _, s, _ in self.rows}, history=app.HistoryStore(os.devnull),
            scan_error="", pending=0, processes=app.ProcessMap(), pane_for=lambda _: None,
            usage=lambda: {"primary": {"used_percent": 10, "window_minutes": 10080}},
            usage_ts=now, burn=lambda _: None,
            probe=SimpleNamespace(value={"groups": groups}, checked=True),
            rec_probe=SimpleNamespace(value=dict(used=14, plan="personal")),
        )

    def frame(self, width, height, selected=0, **options):
        lines, _, _ = app.render(self.m, self.now, width, height, selected, self.rows,
                                 False, expand_ids={"parent"}, **options)
        self.assertLess(len(lines), height)
        self.assertTrue(all(line.width() < width for line in lines))
        return [line.text() for line in lines]

    def test_large_lists_gain_room_even_with_all_quota_meters(self):
        for w, h, visible in ((187, 53, 31), (214, 53, 31), (120, 35, 13)):
            with self.subTest(width=w):
                lines = self.frame(w, h, expand_all=False, child_limits={"parent": 90})
                self.assertGreaterEqual(sum("worker" in line for line in lines), visible)
                self.assertIn("树合计", "\n".join(lines))
                self.assertIn("$91.00", "\n".join(lines))
                self.assertIn("d 详情", lines[-1])

    def test_preview_and_footer_do_not_shift_with_selection_or_activity(self):
        for w, h in ((187, 53), (120, 35), (40, 35)):
            frames = [self.frame(w, h, selected=i) for i in (0, 1, 6)]
            self.root.events.clear()
            self.root.last_prompt = None
            frames.append(self.frame(w, h))
            self.assertEqual(len({len(lines) for lines in frames}), 1)
            self.assertEqual(len({next(i for i, line in enumerate(lines) if "╭─ ▌" in line)
                                  for lines in frames}), 1)
            self.assertIn("5/90", "\n".join(frames[2]))

    def test_recent_history_is_kept_in_detail_only(self):
        preview = "\n".join(self.frame(187, 53))
        self.assertNotIn("event-0", preview)
        self.assertIn("Review these changes", preview)
        self.assertIn("event-0", "\n".join(self.frame(187, 53, detail=True)))

    def test_activity_row_uses_the_previous_gap_even_when_idle(self):
        for width, height in ((187, 50), (120, 35), (80, 24), (40, 35)):
            idle = self.frame(width, height)
            index = next(i for i, line in enumerate(idle) if "轨迹" in line)
            self.root.timeline.append((self.now - 50, self.now - 1, "tool"))
            active = self.frame(width, height)
            self.assertEqual(len(idle), len(active))
            self.assertIn("轨迹", active[index])
            self.assertIn(app.clock(self.now - 600, "%H:%M"), active[index])
            self.assertIn(app.clock(self.now, "%H:%M"), active[index])
            self.assertIn(app.G.t_exec, active[index].split(app.clock(self.now, "%H:%M"))[0])
            self.root.timeline.clear()

    def test_collapsed_tree_includes_hidden_descendants_and_prioritizes_own_events(self):
        self.rows[-1][1].timeline.append((self.now - 500, self.now - 300, "tool"))
        self.root.timeline.append((self.now - 440, self.now - 380, "think"))
        def track(expand):
            lines, _, _ = app.render(self.m, self.now, 187, 50, 0, self.rows, False,
                                     expand_ids={"parent"} if expand else set())
            strip = next(line.text() for line in lines if "轨迹" in line.text())
            return strip.split(app.clock(self.now, "%H:%M"))[0]
        self.assertIn(app.G.t_agent, track(False))
        self.assertIn(app.G.t_think, track(False))
        self.assertNotIn(app.G.t_agent, track(True))
        self.assertIn("子代理", next(line for line in self.frame(187, 53) if "轨迹" in line))

    def test_activity_filters_future_and_invalid_times_and_matches_details(self):
        self.root.timeline.extend([(self.now - 701, self.now - 601, "tool"),
                                   (self.now + 1, self.now + 100, "tool"),
                                   (float("nan"), self.now, "msg"), (None, self.now, "tool"),
                                   (self.now - 1, self.now - 2, "tool"),
                                   (self.now - 900, self.now - 550, "think"),
                                   (self.now, self.now, "msg")])
        with patch.object(app, "G", app.Glyphs(False)):
            strip = next(line for line in self.frame(80, 50) if "history" in line)
            detail = next(line for line in self.frame(80, 50, detail=True) if "history" in line)
            self.assertEqual(strip, detail)
            cells = strip.split(app.clock(self.now - 600, "%H:%M"))[1].split(app.clock(self.now, "%H:%M"))[0].strip()
            self.assertTrue(cells.startswith(".") and cells.endswith("%"))
            self.assertNotIn("#", cells)

    def test_codex_point_records_dont_fill_idle_gaps(self):
        for kind, role in (("reasoning", None), ("function_call", None),
                           ("message", "assistant"), ("message", "user")):
            self.root.apply({"type": "response_item", "timestamp": "2026-12-24T18:00:00Z",
                             "payload": {"type": kind, "role": role}})
        self.assertEqual([kind for _, _, kind in self.root.timeline], ["think", "tool", "msg"])
        self.assertTrue(all(a == b for a, b, _ in self.root.timeline))

    def test_short_panes_keep_a_visible_detail_shortcut(self):
        for unicode_ok in (True, False):
            with patch.object(app, "G", app.Glyphs(unicode_ok)):
                lines = self.frame(40, 16)
                self.assertIn("d 详情" if unicode_ok else "d detail", lines[-1])
                self.assertIn("parent", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
