"""Per-window usage histories and reset-aware forecasts for the monitor header."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_test_support import app

NOW = 1800000000
WEEK = 168 * 3600


def forecast(used, rate, *, observed=NOW, reset=NOW + 10 * 3600, hours=168, width=90):
    line = app.Line()
    app._quota_forecast(line, width, used, reset, hours, observed, rate, NOW)
    return line.text().strip()


class QuotaForecastTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "quotas.json")
        self.history = app.QuotaHistory(self.path)

    def test_agy_windows_and_families_are_independent_across_restart(self):
        def observe(now, a, b, c, d):
            report = {"groups": [
                {"name": name, "weekly": week, "5h": five,
                 "resets": {"weekly": NOW + 86400, "5h": NOW + 7200}}
                for name, week, five in (("Gemini", a, b), ("Claude", c, d))
            ]}
            self.history.observe("agy", report, now)
            self.assertEqual(report["observed"], now)
            return [row["rates"] for row in report["groups"]]

        self.assertEqual(observe(NOW - 900, 10, 40, 30, 2), [{}, {}])
        self.history = app.QuotaHistory(self.path)
        self.assertEqual(observe(NOW, 12, 50, 30, 6),
                         [{"weekly": 8, "5h": 40}, {"weekly": 0, "5h": 16}])
        self.assertEqual(os.stat(self.path).st_mode & 0o077, 0)

    def test_reclaude_reads_the_active_week_and_original_sample_time(self):
        root = Path(self.path).parent
        (root / "current").write_text("local")
        directory = root / "accounts/local"
        directory.mkdir(parents=True)
        (directory / "usage.json").write_text(json.dumps({
            "usage_updated_at_ms": (NOW - 900) * 1000,
            "fetched_at_ms": NOW * 1000,
            "usage": {"limits": [{"kind": "weekly_all", "percent": 4,
                                  "resets_at": "2027-01-18T00:00:00Z"}]},
        }))
        text = ("Org2  b@example.org  team  owner  7d 80%  bound\n"
                "* Org1  a@example.org  personal  owner  7d 4%  bound")
        with patch.object(app.os.path, "expanduser", side_effect=lambda p: p.replace("~/.rec/claude", str(root))):
            rec = app.parse_reclaude(text)
        self.assertEqual((rec["used"], rec["plan"], rec["observed"]), (4, "personal", NOW - 900))
        self.assertEqual(rec["resets_at"], app.iso_epoch("2027-01-18T00:00:00Z"))
        self.history.observe("reclaude", rec, NOW - 900)
        self.history.observe("reclaude", rec, NOW)
        self.assertEqual(rec["rates"], {})
        self.assertEqual(len(next(iter(self.history.samples.values()))[1]), 1)
        self.assertNotIn("example.org", Path(self.path).read_text())
        rec.update(observed=NOW, used=5)
        self.history.observe("reclaude", rec, NOW)
        self.assertEqual(rec["rates"]["used"], 4)

    def test_new_account_window_or_falling_usage_discards_previous_trend(self):
        for changes in (dict(scope="new"), dict(resets_at=NOW + WEEK), dict(used=2)):
            with self.subTest(changes=changes):
                self.history.samples.clear()
                rec = dict(scope="active", used=10, observed=NOW - 900, resets_at=NOW + 86400)
                self.history.observe("reclaude", rec, NOW - 900)
                rec.update({"used": 11, "observed": NOW, **changes})
                self.history.observe("reclaude", rec, NOW)
                self.assertEqual(rec["rates"], {})
        self.assertIsNone(app._quota_burn([(NOW - 7200, 70), (NOW - 600, 90), (NOW, 3)], NOW))

    def test_current_period_average_uses_the_cache_timestamp(self):
        # The reading at hour 48 is ten hours old. Using hour 58 would understate use.
        stamp = NOW - 10 * 3600
        text = forecast(12, None, observed=stamp, reset=stamp + WEEK - 48 * 3600)
        self.assertIn(app.clock(stamp, "%H:%M"), text)
        self.assertIn("avg", text)
        self.assertIn("42%", text)
        self.assertNotIn("flat", text)
        self.assertIn("sampling", forecast(32, None, reset=NOW + WEEK - 120))
        self.assertIn("pending", forecast(32, None, observed=None))
        self.assertIn("expired", forecast(99, 8, reset=NOW - 1))
        self.assertNotIn("→", forecast(80, 10, observed=NOW - 36 * 3600))

    def test_usage_at_reset_or_time_to_cap(self):
        self.assertIn("+10.0%/h → 2h", forecast(80, 10))
        self.assertIn("→ 1.5h", forecast(80, 10, observed=NOW - 1800))
        self.assertIn("90%", forecast(80, 10, reset=NOW + 3600, hours=5))
        self.assertIn("flat", forecast(80, 0))
        self.assertIn("capped", forecast(100, 0))
        self.assertIn("unused", forecast(0, None, reset=None))
        self.assertIsNone(app._quota_burn([(NOW - 530, 8), (NOW, 9)], NOW))

    def test_compact_english_estimates_preserve_result_and_separate_fields(self):
        # 61% used over 72h leaves about 46 hours before the cap.
        self.assertEqual(forecast(61, None, reset=NOW + 96 * 3600, width=21), "avg 0.8%/h → 46h")
        self.assertEqual(forecast(45, None, reset=NOW + 84 * 3600, width=10), "avg → 90%")
        self.assertEqual(forecast(80, 10, width=10), "→ 2h")
        self.assertEqual(forecast(99, 4, width=10), "→ 15m")
        with patch.object(app, "G", app.Glyphs(False)):
            self.assertEqual(forecast(61, None, reset=NOW + 96 * 3600), "avg 0.8%/h -> 46h")

    def test_failed_probes_do_not_turn_cached_readings_into_fresh_samples(self):
        probe = app.Probe(["probe"], lambda output: json.loads(output))
        probe.value = {"old": True}
        for status, result in [(0, "bad"), (1, '{"used": 4}')]:
            probe.proc = Mock()
            probe.proc.poll.return_value = status
            probe.proc.stdout.read.return_value = result
            self.assertFalse(probe.tick(NOW))
            self.assertEqual(probe.value, {"old": True})

    def test_bad_bucket_does_not_displace_a_known_limit(self):
        report = app.parse_agy_usage(json.dumps({"command": {"data": {"groups": [{
            "name": "Gemini Models", "buckets": [
                {"window": "weekly", "remaining_fraction": 0.75},
                {"window": "5h", "remaining_fraction": 0.5},
                {"window": "5h", "remaining_fraction": "bad"},
                {"window": "other", "remaining_fraction": 1},
            ],
        }]}}}))
        group = report["groups"][0]
        self.assertEqual((group["weekly"], group["5h"]), (25, 50))


if __name__ == "__main__":
    unittest.main()
