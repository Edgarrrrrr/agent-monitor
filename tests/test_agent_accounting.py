"""Codex monitor regressions using only synthetic, temporary rollouts."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from monitor_test_support import app


NOW = 1_800_000_000


def record(kind, seconds=0, **payload):
    stamp = datetime.fromtimestamp(NOW + seconds, timezone.utc).isoformat()
    return {"timestamp": stamp, "type": kind, "payload": payload}


def usage(inp, cached, write, out):
    return dict(input_tokens=inp, cached_input_tokens=cached, cache_write_input_tokens=write,
                output_tokens=out, total_tokens=inp + out)


def line(rec):
    return (json.dumps(rec) + "\n").encode()


class AgentAccountingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "rollout.jsonl"

    def load(self, *events, seed=0):
        self.path.write_bytes(b"".join(map(line, events)))
        session = app.Session(str(self.path), seed)
        session.poll()
        return session

    def test_placeholder_timestamp_does_not_mask_later_event(self):
        meta = record("session_meta", id="worker")
        meta["timestamp"] = "0001-01-01T00:00:00Z"
        task = record("event_msg", type="task_started", started_at=-62135596800)
        s = self.load(meta, task)
        self.assertEqual((s.id, s.first_ts, s.turn_start), ("worker", NOW, NOW))
        self.assertIsNone(app.rec_ts(meta))
        self.assertIsNone(app.iso_epoch("0001-01-01 00:00:00"))

    def test_fractional_second_precision_on_legacy_python(self):
        with patch.object(app.sys, "version_info", (3, 9)):
            self.assertEqual(app.iso_epoch("2026-12-24T16:00:00.1Z"),
                             app.iso_epoch("2026-12-24T16:00:00.100000Z"))
            self.assertEqual(app.iso_epoch("2026-12-24T16:00:00.123456789Z"),
                             app.iso_epoch("2026-12-25T00:00:00.123456+08:00"))
            self.assertIsNone(app.iso_epoch("2026-12-24T16:00:00.invalidZ"))

    def test_guardian_is_hidden_even_before_model_is_known(self):
        session = self.load(record("session_meta", id="guardian", parent_thread_id="main",
                                   source={"subagent": {"other": "guardian"}}))
        self.assertEqual(session.parent, "main")
        self.assertTrue(app.is_auto_review(session))
        real = self.load(record("session_meta", id="worker", parent_thread_id="main",
                                source={"subagent": {"thread_spawn": {"agent_nickname": "review"}}}))
        self.assertFalse(app.is_auto_review(real))

    def test_window_rate_interpolates_the_cutoff_and_ignores_future_samples(self):
        samples = [(0, 0), (40, 400), (80, 800)]
        self.assertAlmostEqual(app.output_rate(samples, 90), 500 / 60)
        self.assertAlmostEqual(app.output_rate(samples, 100), 400 / 60)
        self.assertAlmostEqual(app.output_rate(samples, 50), 400 / 50)
        self.assertIsNone(app.output_rate(samples, 32))
        self.assertIsNone(app.output_rate(samples, 140))
        app.record_output(samples, 80, 900)
        self.assertEqual(samples, [(0, 0), (40, 400), (80, 900)])

    def test_new_child_rollout_is_detected_between_full_scans(self):
        home = self.path.parent
        day = home / "sessions" / datetime.fromtimestamp(NOW).strftime("%Y/%m/%d")
        day.mkdir(parents=True)
        with patch.object(app, "CODEX_HOME", str(home)), patch.object(app, "claude_files", return_value=[]), \
                patch.dict(app._LIST_CACHE, {"at": 0}, clear=True):
            self.assertEqual(app.cached_lists(NOW), ([], []))
            path = day / "rollout-child.jsonl"
            path.write_bytes(line(record("session_meta", id="child", parent_thread_id="main")))
            files, _ = app.cached_lists(NOW + 1.5)
            self.assertEqual(files[0][1:], (str(path), "child", "main"))
            self.assertEqual(app._LIST_CACHE["at"], NOW)

    def test_tail_rate_uses_elapsed_seconds_and_does_not_recount_partial_lines(self):
        self.path.write_bytes(b"")
        with patch.object(app.time, "monotonic", side_effect=[1, 3, 7, 10]):
            tail = app.Tail(str(self.path))
            self.path.write_bytes(b"abc\ndd")
            self.assertEqual(tail.poll(), ([b"abc"], 3.0))
            with self.path.open("ab") as fh:
                fh.write(b"ddd\n")
            self.assertEqual(tail.poll(), ([b"ddddd"], 1.0))
            self.assertEqual(tail.poll(), ([], 0.0))

    def test_request_pricing_uses_each_model_and_individual_context_size(self):
        session = self.load(
            record("turn_context", model="gpt-6-astra"),
            record("token_usage_record", 1, usage=usage(272_000, 100_000, 20_000, 100)),
            record("token_usage_record", 2, usage=usage(2_000, 0, 0, 0)),
            record("turn_context", 3, model="gpt-6.2-astra"),
            record("token_usage_record", 4, usage={**usage(272_001, 0, 0, 40), "reasoning_output_tokens": 30}),
        )
        self.assertEqual(session.usage_by_model, {
            ("gpt-6-astra", False): [274_000, 100_000, 20_000, 100],
            ("gpt-6.2-astra", True): [272_001, 0, 0, 40],
        })
        expected = (154_000 * 10 + 100_000 + 20_000 * 12.5 + 100 * 50 + 272_001 * 16 + 40 * 60) / 1e6
        self.assertAlmostEqual(app.session_cost(session), expected)
        self.assertEqual(list(session.buckets.values()), [[140, 100_000, 426_001, 20_000]])
        session.apply(record("turn_context", 5, model="unknown"))
        session.apply(record("token_usage_record", 6, usage=usage(1, 0, 0, 2)))
        self.assertTrue(app.cost_incomplete(session))
        self.assertAlmostEqual(app.session_cost(session), expected)

    def test_fork_and_stale_snapshots_do_not_change_own_usage(self):
        request = record("token_usage_record", 2, thread_id="child", response_id="a",
                         usage=usage(100, 80, 0, 20), thread_token_usage=usage(100, 80, 0, 20))
        snapshot = record("event_msg", type="token_count", info={"total_token_usage": usage(30, 10, 0, 5)})
        for seed in (0, 12, 100_000):
            with self.subTest(seed=seed):
                session = self.load(
                    record("session_meta", id="child",
                           source={"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}),
                    record("session_meta", id="parent"), snapshot,
                    record("event_msg", type="turn_aborted"),
                    record("token_usage_record", 1, thread_id="parent", usage=usage(900, 0, 0, 500)),
                    request, request, snapshot, seed=seed,
                )
                self.assertEqual((session.id, session.parent, session.records), ("child", "parent", 1))
                self.assertEqual((session.prompt_tokens, session.cached_tokens, session.out_cum), (100, 80, 20))
                self.assertEqual(list(session.buckets.values()), [[20, 80, 20, 0]])

    def test_legacy_snapshots_and_split_append_are_counted_once(self):
        first = record("event_msg", type="token_count", info={"total_token_usage": usage(100, 50, 20, 0)})
        session = self.load(first, first)
        second = line(record("event_msg", 1, type="token_count", info={"total_token_usage": usage(130, 65, 25, 30)}))
        with self.path.open("ab", buffering=0) as stream:
            stream.write(second[:24])
            session.poll()
            self.assertEqual(session.records, 1)
            stream.write(second[24:] + second)
            session.poll()
        session.poll()
        self.assertEqual(session.records, 2)
        self.assertEqual(list(session.buckets.values()), [[30, 65, 40, 25]])
        self.path.write_bytes(line(first))
        session.poll()
        self.assertEqual((session.records, session.out_cum), (1, 0))

    @patch.object(app.time, "time", return_value=NOW + 10)
    def test_new_turn_resets_speed_and_abort_stops_it(self, _clock):
        session = self.load(record("event_msg", type="task_started"),
                            record("token_usage_record", 5, usage=usage(50, 0, 0, 100)))
        self.assertAlmostEqual(app.safe_tps(session, NOW + 5), 20)
        # No new output during the next five seconds. The wall-clock average
        # must decay rather than freezing at the rate of the first request.
        self.assertAlmostEqual(app.safe_tps(session), 10)
        session.apply(record("event_msg", 6, type="task_complete", duration_ms=6000))
        session.apply(record("event_msg", 7, type="task_started"))
        self.assertIsNone(app.safe_tps(session))
        self.assertFalse(session.turn_usage)
        session.apply(record("event_msg", 8, type="turn_aborted"))
        self.assertFalse(session.running)

    def test_complete_replay_corrects_old_cache_but_partial_replay_preserves_it(self):
        path = str(self.path.with_name("history.json"))
        history = app.HistoryStore(path)
        history.record("codex:x", {0: [10, 3, 2, 0]}, {"exec": 5}, 100, 10)
        history.record("codex:x", {0: [2, 1, 0, 0]}, {"exec": 1}, 50, 2)
        self.assertEqual(history.hourly_series(0, 1), [[10, 3, 2, 0]])
        history.record("codex:x", {0: [2, 1, 0, 0]}, {"exec": 1}, 100, 2, complete=True)
        history.save(force=True)
        reloaded = app.HistoryStore(path)
        self.assertEqual(reloaded.hourly_series(0, 1), [[2, 1, 0, 0]])
        self.assertEqual(reloaded.tool_totals(), {"exec": 1})


if __name__ == "__main__":
    unittest.main()
