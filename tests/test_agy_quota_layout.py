"""Hourly rates must stay with their own Antigravity quota windows."""

import re
import unittest

if __package__:
    from . import test_screen_style as screen
else:
    import test_screen_style as screen


class AgyQuotaLayoutTest(unittest.TestCase):
    def setUp(self):
        self.ui = screen.ScreenStyleTest()
        self.ui.setUp()
        self.usage = self.ui.m.probe.value
        self.usage["observed"] = self.ui.now

    def group(self, name, weekly, five, week_left, five_left, rates=None):
        return {
            "short": name, "weekly": weekly, "5h": five,
            "resets": {"weekly": self.ui.now + week_left * 3600,
                       "5h": self.ui.now + five_left * 3600},
            "rates": rates or {},
        }

    def check_forecasts(self, expected, average=False):
        for width, cells in ((187, 10), (214, 16)):
            rows = [line.text() for line in self.ui.frame(width, 53) if "%/wk" in line.text()]
            self.assertEqual(len(rows), 2)
            for name, predictions in expected.items():
                row = next(line for line in rows if "Agy " + name in line)
                tracks = list(re.finditer(r"[█▏▎▍▌▋▊▉─]+(?= +[0-9]+%/)", row))
                self.assertEqual([len(track[0]) for track in tracks], [cells] * 3)
                windows = (row[tracks[1].end():tracks[2].start()], row[tracks[2].end():])
                for label, window, (speed, target) in zip(("wk", "5h"), windows, predictions):
                    with self.subTest(width=width, family=name, window=label):
                        self.assertIn("%/" + label, window)
                        self.assertIn(speed + "%/h", window)
                        self.assertIn("→", window)
                        self.assertIn(target, window.split("→")[-1])
                        if average:
                            self.assertRegex(window, "avg|≈|~")

    def test_recent_rates_and_targets_survive_two_column_layout(self):
        self.usage["groups"] = [
            self.group("Gemini", 80, 17, 20, 2, {"weekly": 1.5, "5h": 20.2}),
            self.group("Claude/GPT", 25, 70, 20, 3, {"weekly": 0.5, "5h": 12.5}),
        ]
        self.check_forecasts({
            "Gemini": (("1.5", "13.3h"), ("20.2", "57%")),
            "Claude/GPT": (("0.5", "35%"), ("12.5", "2.4h")),
        })

    def test_period_averages_show_speed_and_target_during_warmup(self):
        self.usage["groups"] = [
            self.group("Gemini", 70, 25.2, 28, 2),
            self.group("Claude/GPT", 72, 63, 108, 2.5),
        ]
        self.check_forecasts({
            "Gemini": (("0.5", "84%"), ("8.4", "42%")),
            "Claude/GPT": (("1.2", "23.3h"), ("25.2", "1.5h")),
        }, average=True)

    def test_reset_time_yields_to_rates_in_shared_columns(self):
        self.usage["groups"] = [
            self.group("Gemini", 50, 12, 53, 1, {"weekly": 0, "5h": 11.2}),
            self.group("Claude/GPT", 0, 0, 53, 1),
        ]
        for width in (80, 110, 166, 168, 187, 214):
            row = next(line.text().split("Agy Gemini")[1] for line in self.ui.frame(width, 47)
                       if "Agy Gemini" in line.text())
            self.assertIn("+0.0%/h", row)
            self.assertIn("+11.2%/h", row)
            if width == 187:
                self.assertIn("↻2d05h", row)
                self.assertIn("↻" + screen.app.clock(self.ui.now + 3600, "%H:%M"), row)
            if width == 166:
                self.assertIn(screen.app.clock(self.ui.now + 53 * 3600, "%m-%d %H:%M"), row)


if __name__ == "__main__":
    unittest.main()
