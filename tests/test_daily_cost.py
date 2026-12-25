"""Calendar attribution and price coverage using local synthetic transcripts."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from monitor_test_support import app
from pricing_cases import GPT_56_RATES


def request(stamp, model, inp, out, cached=0, write=0):
    return {
        "timestamp": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        "type": "token_usage_record",
        "payload": {"model": model, "usage": {
            "input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": write,
            "output_tokens": out,
        }},
    }


class DailyCostTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.now = datetime(2026, 12, 22, 12).timestamp()
        self.midnight = datetime(2026, 12, 22).timestamp()
        self.history = str(self.directory / "history.json")
        self.m = SimpleNamespace(sessions={}, history=app.HistoryStore(self.history))

    def codex(self, name, *events):
        path = self.directory / (name + ".jsonl")
        records = [{"type": "session_meta", "payload": {"id": name}}, *events]
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        session = app.Session(str(path))
        self.m.sessions[name] = session
        return session

    def test_local_midnight_and_per_request_prices(self):
        before = self.midnight - 1
        s = self.codex(
            "codex",
            request(before, "gpt-6.3-astra", 272_001, 50, 100_000, 30_000),
            request(self.midnight, "gpt-6.3-astra", 272_000, 50),
            request(self.now, "gpt-6.2-sol", 8, 4),
        )
        days = app.daily_costs(self.m, self.now, 3)
        self.assertEqual([d.date for d in days], [date(2026, 12, n) for n in (20, 21, 22)])
        empty, yesterday, today = days
        self.assertEqual((empty.tokens, empty.usd, empty.partial), (0, None, False))
        self.assertEqual(app.first_usage_ts(s), before)
        self.assertAlmostEqual(yesterday.usd, (142_001*16 + 100_000*.8 + 30_000*20 + 50*60) / 1e6)
        self.assertAlmostEqual(today.usd, (272_000*8 + 50*40 + 8*2 + 4*10) / 1e6)
        self.assertEqual((today.input, today.cached, today.output), (272008, 0, 54))
        self.assertEqual((yesterday.requests, today.requests), (1, 2))
        self.assertEqual(today.models["gpt-6.2-sol"].tokens, 12)
        self.assertEqual((today.earliest_ts, today.latest_ts), (self.midnight, self.now))
        self.assertEqual((yesterday.cached, yesterday.write), (100_000, 30_000))
        self.assertEqual(app.daily_costs(self.m, self.now, 1, offset=1)[0].usd, yesterday.usd)
        combined = app.sum_daily_costs(days)
        self.assertEqual((combined.agents, combined.requests, combined.partial), (1, 3, False))
        self.assertEqual(combined.providers["codex"].agents, 1)
        self.assertAlmostEqual(combined.usd, app.session_cost(s))
        self.assertAlmostEqual(sum(combined.parts), combined.usd)

    def test_saved_and_live_overlay_never_count_a_session_twice(self):
        s = self.codex("s1", request(self.now, "gpt-6.3-astra", 10, 10))
        store = self.m.history
        store.record_session(s)
        store.record_session(s)
        store.save(force=True)
        self.m.history = app.HistoryStore(self.history)
        self.assertEqual(self.m.history.hourly_series(self.now, 1), [[10, 0, 10, 0]])
        self.m.sessions.clear()
        archived = app.daily_costs(self.m, self.now, 1)[0]
        self.assertEqual((archived.tokens, archived.agents, archived.requests), (20, 1, 1))
        with open(s.path, "a") as fh:
            fh.write(json.dumps(request(self.now - 10, "unknown", 20, 10)) + "\n")
        s.poll()
        self.m.sessions[s.id] = s
        current = app.daily_costs(self.m, self.now, 1)[0]
        self.assertEqual((current.tokens, current.requests, current.partial), (50, 2, True))
        self.assertEqual(current.usd, archived.usd)
        self.assertIsNone(current.models["unknown"].usd)
        self.assertEqual(current.earliest_ts, self.now - 10)
        # A fresh source can correct a previously inflated history entry.
        self.codex("s1", request(self.now, "gpt-6.3-astra", 2, 1))
        self.assertEqual(app.daily_costs(self.m, self.now, 1)[0].tokens, 3)

    def test_review_is_priced_zero_for_live_and_archived_usage(self):
        review = self.codex("review", request(self.now, "codex-auto-review", 300_000, 42, 230_000, 1_000))
        self.assertFalse(app.cost_incomplete(review))
        self.assertEqual(app.session_cost(review), 0)
        self.assertEqual(app.TreeUsage(review, self.now).usd, 0)
        self.m.history.record_session(review)
        for live in (True, False):
            if not live:
                self.m.sessions.clear()
            day = app.daily_costs(self.m, self.now, 1)[0]
            self.assertEqual((day.requests, day.tokens, day.usd), (1, 300_042, 0))
            self.assertFalse(day.partial)
            self.assertEqual(day.unpriced_tokens, 0)
            self.assertEqual(app._cash(day.models["codex-auto-review"]), "$0.00")

    def test_56_prices_match_catalog_and_utc_boundaries(self):
        for model, starts_at, standard, long in GPT_56_RATES:
            effective = datetime.fromisoformat(starts_at).timestamp()
            for inp, rates in ((272_000, standard), (272_001, long)):
                with self.subTest(model=model, starts_at=starts_at, inp=inp):
                    s = self.codex("priced", request(effective, model, inp, 100, 120_000, 30_000))
                    fresh, read, write, output = rates
                    cost = ((inp - 150_000) * fresh + 120_000 * read + 30_000 * write + 100 * output) / 1e6
                    self.assertAlmostEqual(app.session_cost(s), cost)
                    self.assertFalse(app.cost_incomplete(s))
                    self.assertAlmostEqual(app.daily_costs(self.m, effective, 1)[0].usd, cost)
        s = self.codex("early", request(app._JUL_09 - 1, "gpt-5.6-sol", 1, 1))
        self.assertIsNone(app.session_cost(s))
        self.assertTrue(app.cost_incomplete(s))

    @unittest.skipUnless(hasattr(time, "tzset"), "requires local timezone switching")
    def test_utc_price_change_inside_a_local_day(self):
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, TZ="CST-8"):
            time.tzset()
            change = app._JUL_30
            s = self.codex("two-rates", request(change-1, "gpt-5.6-luna", 100_000, 8),
                           request(change, "gpt-5.6-luna", 100_000, 8))
            expected = (100_000 * (1 + .2) + 8 * (6 + 1.2)) / 1e6
            self.assertAlmostEqual(app.session_cost(s), expected)
            self.m.history.record_session(s)
            self.m.sessions.clear()
            day = app.daily_costs(self.m, change+1, 1)[0]
            self.assertAlmostEqual(day.usd, expected)
            self.assertEqual(day.requests, 2)
            self.assertEqual(list(day.models), ["gpt-5.6-luna"])

    def test_older_hourly_entries_are_unpriced_and_filterable(self):
        store = self.m.history
        store.record("agy:old", {self.now: [10, 50, 20, 5]}, {}, 1, 10)
        store.record("agy:older", {self.now: 6}, {}, 1, 6)
        old = app.daily_costs(self.m, self.now, 1)[0]
        self.assertEqual((old.input, old.output, old.requests, old.agents), (75, 16, 0, 2))
        self.assertTrue(old.partial)
        self.assertIsNone(old.usd)
        self.assertIsNone(old.earliest_ts)
        session = self.codex("current", request(self.now, "gpt-6.3-astra", 30, 20))
        mixed = app.daily_costs(self.m, self.now, 1)[0]
        self.assertTrue(mixed.partial)
        self.assertEqual(mixed.agents, 3)
        self.assertAlmostEqual(mixed.usd, app.session_cost(session))
        by_provider = app.daily_costs(self.m, self.now, 1, provider="codex")[0]
        self.assertFalse(by_provider.partial)
        self.assertEqual(by_provider.tokens, 50)
        self.assertEqual(app.daily_costs(self.m, self.now, 1, sessions=[])[0].tokens, 0)
        self.assertEqual(app.daily_costs(self.m, self.now, 1, sessions=[session])[0].tokens, 50)

    def test_reclaude_streaming_fragments_count_once_across_midnight(self):
        path = self.directory / "rc.jsonl"
        path.touch()
        s = app.ClaudeSession(str(path), "reclaude")
        self.m.sessions[s.id] = s
        model = "claude-opus-5-5"
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 20, "output_tokens": 1}
        s._accumulate("message", usage, model, self.midnight - 1)
        usage.update(output_tokens=10, cache_creation={"ephemeral_1h_input_tokens": 12})
        s._accumulate("message", usage, model, self.midnight + 1)
        s._accumulate("message", usage, model, self.midnight + 2)
        yesterday, today = app.daily_costs(self.m, self.now, 2)
        self.assertEqual((yesterday.tokens, yesterday.requests, today.tokens), (40, 1, 0))
        self.assertAlmostEqual(yesterday.usd, (10*4 + 8*5 + 12*8 + 10*20) / 1e6)
        self.assertAlmostEqual(yesterday.usd, app.session_cost(s))

    def test_agy_late_model_mapping_reprices_archived_day(self):
        path = str(self.directory / "test.db")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE steps (idx, step_type, metadata, step_payload, status, error_details)")
            db.execute("INSERT INTO steps VALUES (0, 15, NULL, NULL, 3, NULL)")
        db.close()
        s = app.AgySession(path, {})
        self.m.sessions[s.id] = s
        step = (self.now-1, self.now, {1: 321, 2: 5, 3: 40, 4: 10, 5: 20}, None)
        with patch.object(app, "agy_step_usage", return_value=step):
            s.poll()
        self.assertTrue(app.daily_costs(self.m, self.now, 1)[0].partial)
        s._model_names[321] = "Gemini 4 Neon"
        self.m.history.record_session(s)
        self.m.sessions.clear()
        day = app.daily_costs(self.m, self.now, 1)[0]
        self.assertFalse(day.partial)
        self.assertEqual((day.tokens, day.requests), (75, 1))
        self.assertAlmostEqual(day.usd, (5*3 + 40*15 + 20*.15) / 1e6)

    @unittest.skipUnless(hasattr(time, "tzset"), "requires local timezone switching")
    def test_calendar_dates_cover_both_sides_of_dst(self):
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, TZ="EST5EDT,M3.2.0,M11.1.0"):
            time.tzset()
            # The same local 01:30 occurs twice on the fall-back day.
            first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).timestamp()
            now = datetime(2026, 11, 2, 0, 15).timestamp()
            self.codex("dst", request(first, "gpt-6-astra", 10, 10),
                       request(first+3600, "gpt-6-astra", 11, 11))
            days = app.daily_costs(self.m, now, 3)
            self.assertEqual([d.tokens for d in days], [0, 42, 0])

    def test_undated_usage_is_not_charged_to_today(self):
        event = request(self.now, "gpt-6.3-astra", 40, 20)
        del event["timestamp"]
        s = self.codex("undated", event)
        self.assertGreater(app.session_cost(s), 0)
        self.assertIsNone(app.first_usage_ts(s))
        self.assertEqual(app.daily_costs(self.m, self.now, 1)[0].tokens, 0)


if __name__ == "__main__":
    unittest.main()
