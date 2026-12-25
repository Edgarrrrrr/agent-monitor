"""Shared dashboard chrome, time scopes and narrow tmux splits."""

import os
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from monitor_test_support import app


class ScreenStyleTest(unittest.TestCase):
    def setUp(self):
        self.now = now = 1_800_000_000
        session = app.Session(os.devnull)
        session.id = session.nickname = "agent"
        session.model = "gpt-6.3-astra"
        session.last_event, session.running = now, True
        session.samples.extend([(now - 5, 0), (now, 150)])
        self.rows = [(0, session, "")]
        reset = now + 3600
        groups = [dict(short=label, weekly=100, resets={"weekly": reset, "5h": reset}, **{"5h": 76})
                  for label in ("Gemini", "Claude/GPT")]
        self.m = SimpleNamespace(
            sessions={"agent": session}, history=app.HistoryStore(os.devnull),
            scan_error="", pending=0, processes=app.ProcessMap(), pane_for=lambda _: None,
            usage=lambda: {"primary": dict(used_percent=85, window_minutes=10080, resets_at=reset),
                           "credits": {"balance": 0}, "plan_type": "pro"},
            usage_ts=now, burn=lambda _: None,
            probe=SimpleNamespace(value={"groups": groups}, checked=True),
            rec_probe=SimpleNamespace(value=dict(used=14, plan="personal", resets_at=reset)),
        )

    def frame(self, w=200, h=45, **options):
        lines, _, _ = app.render(self.m, self.now, w, h, 0, self.rows, False, **options)
        self.assertLess(len(lines), h)
        self.assertTrue(all(line.width() < w for line in lines))
        return lines

    def test_page_navigation_highlights_the_current_view_only(self):
        for options, label, color in [({}, "会话", "ice"), ({"stats": True}, "费用", "ice"),
                                      ({"stats": True, "activity": True}, "活动", "iris")]:
            lines = self.frame(**options)
            self.assertIn("◈ 会话  /  费用  /  活动", lines[0].text())
            self.assertIn((label, color), lines[0].spans)
            self.assertIn(("s", "ice"), lines[-1].spans)
            self.assertTrue(any(style.startswith("tile_") for line in lines for _, style in line.spans))

    def test_quota_columns_preserve_all_four_limits_and_zero_credits(self):
        lines = self.frame()
        rows = [line.text() for line in lines if "%/wk" in line.text()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(app.dwidth(rows[0].split("● Agy")[0]), app.dwidth(rows[1].split("● Agy")[0]))
        self.assertIn("0 cr", rows[0])
        self.assertIn("ReClaude", rows[1])
        for width in (40, 60, 80, 100, 115, 187):
            text = "\n".join(line.text() for line in self.frame(width, 30))
            self.assertEqual(text.count("76%/5h"), 2)
            self.assertIn("30.0 tok/s", text)

    def test_cards_and_metrics_share_stable_columns_as_amounts_change(self):
        self.rows[0][1].prompt_tokens = 1_000
        for width in (120, 187, 214):
            columns = [2 + i * (width - 3) // 3 for i in range(3)]
            for amount in (0, 1, 123_456):
                self.rows[0][1].totals = {"output_tokens": amount * 25_000}
                lines = self.frame(width)
                cards, summary = lines[1].text(), lines[2].text()
                actual = [app.dwidth(cards[:i]) for i, ch in enumerate(cards) if ch == "▌"]
                self.assertEqual(actual, columns)
                fields = ("1 运行中", "1 个会话", "缓存命中")
                self.assertEqual([app.dwidth(summary.split(tag)[0]) for tag in fields], [x + 1 for x in columns])

    def test_forecasts_keep_each_window_and_the_table_in_place(self):
        agy = self.m.probe.value
        agy["observed"] = self.now
        rec = self.m.rec_probe.value
        rec.update(observed=self.now - 10 * 3600, resets_at=self.now + 80 * 3600, used=4)
        for group in agy["groups"]:
            group.update(weekly=62, resets={"weekly": self.now + 72000, "5h": self.now + 3600})
        for width in (80, 110, 168, 187, 214):
            positions = []
            for rate in (0, 5.0, 250.0):
                for group in agy["groups"]:
                    group["rates"] = {"weekly": rate, "5h": rate}
                self.m.burn = lambda _, r=rate: (r, 85, self.now)
                frame = self.frame(width, 53)
                positions.append(next(i for i, line in enumerate(frame) if "agent" in line.text()))
                text = "\n".join(line.text() for line in frame if "%/wk" in line.text())
                self.assertEqual(text.count("76%/5h"), 2)
                self.assertEqual(text.count("62%/wk"), 2)
                if width >= 187:
                    self.assertIn("avg", text)
                    self.assertIn(app.clock(rec["observed"], "%H:%M"), text)
                    if rate == 5:
                        self.assertEqual(text.count("81%"), 2)
                        self.assertEqual(text.count("7.6h"), 2)
            self.assertEqual(len(set(positions)), 1)

    def test_quota_bars_align_for_short_labels_different_percentages_and_missing_resets(self):
        first, second = self.m.probe.value["groups"]
        first.update(weekly=3, resets={"5h": self.now + 3600})
        second["5h"] = 0
        self.m.burn = lambda _: (1.1, 26, 0)
        for unicode_ok in (True, False):
            with patch.object(app, "G", app.Glyphs(unicode_ok)):
                for width in (40, 60, 80, 110, 187, 214):
                    lines = [line.text() for line in self.frame(width) if "%/wk" in line.text()]
                    self.assertIn("personal", " ".join(lines))
                    self.assertEqual(len(lines), 2 if width >= 187 else 4)
                    agy = [line for line in lines if "Agy" in line]
                    self.assertEqual(len(agy), 2)
                    # Percent signs mark fixed-width columns, including the
                    # second window when one weekly reset timestamp is absent.
                    for tag in ("%/wk", "%/5h"):
                        self.assertEqual(len({app.dwidth(line.rsplit(tag, 1)[0]) for line in agy}), 1)
                    self.assertEqual(len({app.dwidth(line.split("%/wk")[0]) for line in lines}), 1)
                    if width >= 110:
                        reset = app.clock(self.now + 3600, "%m-%d %H:%M")
                        self.assertTrue(all(reset in line for line in agy))
                        self.assertEqual(len({app.dwidth(line.rsplit(reset, 1)[0]) for line in agy}), 1)

    def test_long_quota_tracks_keep_all_six_windows_aligned(self):
        for w, cells in ((187, 10), (214, 16)):
            rows = [line.text() for line in self.frame(w, 53) if "%/wk" in line.text()]
            self.assertEqual(len(rows), 2)
            tracks = re.findall(r"[█▏▎▍▌▋▊▉─]+(?= +[0-9]+%/)", "\n".join(rows))
            self.assertEqual([app.dwidth(t) for t in tracks], [cells] * 6)
        meter = app.Line()
        app._quota_meter(meter, 4, "wk", None, 10, False)
        self.assertEqual(meter.text(), "▍─────────   4%/wk")

    def test_compact_title_selection_and_rate_survive_resize(self):
        for unicode_ok in (True, False):
            with patch.object(app, "G", app.Glyphs(unicode_ok)):
                for w in (40, 59, 62, 80, 122, 214):
                    for h in (10, 12, 20, 46):
                        lines = self.frame(w, h)
                        self.assertIn("1/1", lines[0].text())
                        self.assertTrue(any("30.0 tok/s" in line.text() for line in lines))
                        self.assertTrue(any(style == "sel" for line in lines for _, style in line.spans))


if __name__ == "__main__":
    unittest.main()
