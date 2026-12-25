"""Legacy repairs use synthetic logs. Never read or mutate a real history."""
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor_test_support import app, repair


class HistoryRepairTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.history = app.HistoryStore(os.devnull)
        self.rows = [(hour * 3600 + 10, 3, 2, 5, 11) for hour in range(1, 5)]
        self.history.sessions = {"agy:root": {"daily_usage": {"day": []}},
                                 "agy:fork": {"hourly": {str(i * 3600): [2, 8, 3, 0] for i in range(1, 4)},
                                              "tools": {"Read": 8}, "out": 6}}
        self.fork = self.history.sessions["agy:fork"]

    def test_cli_duration_and_year_boundary(self):
        sid = "12345678-1234-1234-1234-123456789abc"
        msg = (f"I0101 00:01:04.500000    12 btw_manager.go:729] btw side question {sid} "
               "ended after 1m1.5s and 2 tool calls\n")
        (self.home / "cli-20261231_235959.log").write_text(msg + "untrusted " + msg.replace("2 tool", "3 tool"))
        self.assertEqual(repair.side_questions(self.home), {sid: (datetime(2027, 1, 1, 0, 0, 3).timestamp(), 2)})

    def test_legacy_and_current_counters_disagree_on_cache_and_same_second(self):
        rows = self.rows[:1] * 2
        self.assertEqual(repair.vector(repair.replay(rows, True)["3600"]), (2, 8, 3, 0))
        self.assertEqual(repair.vector(repair.replay(rows, False)["3600"]), (4, 22, 6, 10))

    def test_timed_fork_keeps_boundary_steps_and_can_be_audited(self):
        self.fork["hourly"]["14400"] = [5, 17, 8, 0]
        before = copy.deepcopy(self.fork)
        self.rows.append((14419, 3, 2, 5, 11))
        params = (self.history, {"fork": (14420, 2)}, [("root", self.rows)])
        self.assertEqual(repair.reconcile_forks(*params), 1)
        proof = self.fork["reconciliation"]
        self.assertEqual(proof["original_hourly"], before["hourly"])
        self.assertEqual(proof["original_tools"], before["tools"])
        self.assertEqual(proof["parent"], "root")
        self.assertEqual(self.fork["hourly"], {"14400": [3, 9, 5, 0]})
        self.assertEqual(self.fork["out"], 3)
        self.assertEqual(sum(self.fork["tools"].values()), 2)
        self.assertNotIn("daily_usage", self.fork)
        fixed = copy.deepcopy(self.fork)
        self.assertEqual(repair.reconcile_forks(*params), 0)
        self.assertEqual(self.fork, fixed)

    def test_untimed_copy_requires_matching_sequence_and_preserves_tail(self):
        self.fork["hourly"]["14400"] = [1, 2, 3, 4]
        self.assertEqual(repair.reconcile_forks(self.history, {}, [("root", self.rows)]), 1)
        self.assertEqual(self.fork["hourly"], {"14400": [1, 2, 3, 4]})
        self.assertNotIn("started", self.fork["reconciliation"])

    def test_ambiguous_parent_missing_parent_and_scalar_buckets_are_untouched(self):
        self.history.sessions["agy:other"] = self.history.sessions["agy:root"]
        self.history.sessions["agy:scalar"] = {"hourly": {"3600": 2}}
        before = copy.deepcopy(self.history.sessions)
        sources = [("root", self.rows), ("other", self.rows)]
        self.assertEqual(repair.reconcile_forks(self.history, {"fork": (14420, 0)}, sources), 0)
        self.assertEqual(repair.reconcile_forks(self.history, {}, [("missing", self.rows)]), 0)
        self.assertEqual(self.history.sessions, before)

    def test_opclaude_replay_uses_tracked_roots_children_and_original_message_owner(self):
        row = {"timestamp": "2026-12-10T12:00:00Z", "type": "assistant",
               "message": {"id": "m1", "model": "claude-fable-5-2",
                           "usage": {"input_tokens": 5, "output_tokens": 2}}}
        def write(name, *rows):
            path = self.home / (name + ".jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return str(path)
        source = write("root", row)
        write("untracked", row)
        child = write("root/subagents/agent-123", dict(row, message=dict(row["message"], id="child")))
        fork = write("fork", dict(row, requestSessionId="root"), dict(row, message=dict(row["message"], id="m2")))
        self.history.sessions = {"opclaude:root": {}, "opclaude:fork": {}}
        with patch.object(app, "OPCLAUDE_PROJECTS", str(self.home)):
            paths = {path for _, path, _, _ in app.opclaude_archives(self.history)}
            self.assertEqual(paths, {source, fork, child})
        for order in ((fork, source), (source, fork)):
            owners = {}
            for path in order:
                s = app.ClaudeSession(path, "opclaude", owners=owners)
                self.assertEqual(s.out_cum, 2)
                self.assertAlmostEqual(app.session_cost(s), (5 * 8 + 2 * 40) / 1e6)

    def test_branch_fees_use_own_counts_and_parent_model_at_start(self):
        self.fork["hourly"]["14400"] = [5, 17, 8, 0]
        repair.reconcile_forks(self.history, {"fork": (14420, 2)}, [("root", self.rows)])
        timeline = [(9000, "Claude Opus 5.5"), (14410, "Gemini 4 Neon"), (14421, "Claude Opus 5.5")]
        with patch.object(app, "agy_model_history", return_value=timeline) as read:
            self.assertEqual(app.estimate_agy_branches(self.history), 1)
            self.assertEqual(app.estimate_agy_branches(self.history), 0)
            read.assert_called_once_with("root")
        self.assertEqual(self.fork["reconciliation"]["model_estimate"],
                         {"model": "Gemini 4 Neon", "request_at": 14410, "basis": "started"})
        self.assertEqual(self.fork["hourly"], {"14400": [3, 9, 5, 0]})
        from types import SimpleNamespace
        m = SimpleNamespace(sessions={}, history=self.history)
        day = app.daily_costs(m, 14400, 1)[0]
        self.assertEqual((day.tokens, day.requests, day.unpriced_tokens, day.partial), (17, 0, 0, False))
        self.assertAlmostEqual(day.usd, (3*15 + 9*.15 + 5*3) / 1e6)
        self.assertEqual(day.usd, day.parent_model_usd)
        self.assertEqual(day.usd, day.models["Gemini 4 Neon"].usd)
        self.assertIsNone(day.earliest_ts)

    def test_unknown_start_needs_unambiguous_hour_and_no_future_price_guess(self):
        timeline = [(9100, "Gemini 4 Neon"), (11300, "Claude Opus 5.5")]
        self.assertIsNone(app._parent_model_at(timeline, 9099))
        self.assertEqual(app._parent_model_at(timeline, 11300)["model"], "Claude Opus 5.5")
        self.assertIsNone(app._parent_model_at(timeline, None, 10800))
        self.assertEqual(app._parent_model_at(timeline, None, 14400)["basis"], "hour")
        self.assertIsNone(app._parent_model_at([], None, 14400))

    def test_hydrogen_and_zero_cost_reviewer(self):
        parts = app._priced_parts([("Gemini 4 Hydrogen", False, [130, 20, 10, 40], 0, None)])
        self.assertAlmostEqual(parts[0], (100 * 1.5 + 20 * .075 + 40 * 7.5) / 1e6)
        self.assertEqual(app._rates("codex-auto-review", None), (0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
