"""ReClaude transcript accounting with synthetic messages and no live services."""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from monitor_test_support import app


def assistant(mid="m1", rid="r1", model="claude-opus-5-5", out=10, hour=4, tool=None):
    usage = {
        "input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
        "cache_creation": {"ephemeral_1h_input_tokens": hour}, "output_tokens": out,
    }
    content = [{"type": "tool_use", "id": tool, "name": "Read"}] if tool else []
    return {
        "timestamp": "2026-12-10T12:00:00Z", "type": "assistant", "requestId": rid,
        "message": {"id": mid, "model": model, "usage": usage, "content": content},
    }


class ReClaudeAccountingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def write(self, name, *events):
        path = self.folder / (name + ".jsonl")
        path.write_text("".join(json.dumps(event) + "\n" for event in events))
        return str(path)

    def test_streaming_usage_and_distinct_tool_blocks_survive_restart(self):
        path = self.write("root", assistant(), assistant(tool="first"),
                          assistant(out=15, tool="second"), assistant(out=15, tool="second"))
        for seed in (1, 217, 1_000_000):
            with self.subTest(seed=seed):
                session = app.ClaudeSession(path, "reclaude", seed=seed)
                session.poll()
                self.assertTrue(session.history_complete and session.backfill_done)
                self.assertEqual((session.records, session.tools, session.out_cum), (1, 2, 15))
                self.assertEqual(session.tool_counts, {"Read": 2})
                self.assertEqual(list(session.buckets.values()), [[15, 100, 2, 10]])
                self.assertEqual(session.hour_writes, {("claude-opus-5-5", False): 4})
                self.assertAlmostEqual(app.session_cost(session), (2 * 4 + 100 * .2 + 6 * 5 + 4 * 8 + 15 * 20) / 1e6)

    def test_model_change_and_split_append_with_equal_timestamps(self):
        path = self.write("root", assistant())
        session = app.ClaudeSession(path, "reclaude")
        event = assistant("m2", "r2", model="another-model", out=30, hour=7)
        raw = (json.dumps(event) + "\n").encode()
        with open(path, "ab", buffering=0) as stream:
            stream.write(raw[:100])
            session.poll()
            self.assertEqual(session.out_cum, 10)
            stream.write(raw[100:])
            session.poll()
        self.assertEqual(session.usage_by_model, {
            ("claude-opus-5-5", False): [112, 100, 10, 10],
            ("another-model", False): [112, 100, 10, 30],
        })
        self.assertEqual(session.hour_writes, {("claude-opus-5-5", False): 4, ("another-model", False): 7})
        self.assertEqual(list(session.buckets.values()), [[40, 200, 4, 20]])
        self.assertTrue(app.cost_incomplete(session))

    def test_haiku_tier_is_per_request_including_both_cache_classes(self):
        model = "claude-haiku-5-5"
        short = assistant(model=model, hour=2)
        short["message"]["usage"]["cache_read_input_tokens"] = 99_988
        long = assistant("m2", "r2", model=model, hour=7, out=30)
        long["message"]["usage"]["cache_read_input_tokens"] = 99_989
        path = self.write("agent-haiku", short, long, long)
        s = app.ClaudeSession(path, "reclaude", "root")
        self.assertEqual(s.usage_by_model, {(model, False): [100_000, 99_988, 10, 10],
                                            (model, True): [100_001, 99_989, 10, 30]})
        self.assertEqual(s.hour_writes, {(model, False): 2, (model, True): 7})
        standard = 2*.10 + 99_988*.01 + 8*.125 + 2*.20 + 10*.50
        premium = 2*.50 + 99_989*.05 + 3*.625 + 7*1 + 30*2.50
        self.assertAlmostEqual(app.session_cost(s), (standard + premium) / 1e6, places=12)
        self.assertFalse(app.cost_incomplete(s))
        history = app.HistoryStore(str(self.folder / "history.json"))
        history.record_session(s)
        for sessions in ({s.id: s}, {}):
            m = SimpleNamespace(sessions=sessions, history=history)
            day = app.daily_costs(m, s.last_event, 1)[0]
            self.assertEqual((day.requests, day.input, day.output, day.unpriced_tokens), (2, 200_001, 40, 0))
            self.assertAlmostEqual(day.usd, app.session_cost(s), places=12)

    def test_haiku_late_cache_fragment_reprices_whole_request_once(self):
        model = "claude-haiku-5-5"
        s = app.ClaudeSession(self.write("haiku"), "reclaude")
        midnight = datetime(2026, 12, 11).timestamp()
        partial = {"input_tokens": 2, "cache_read_input_tokens": 99_989, "output_tokens": 1}
        s._accumulate("message", partial, model, midnight - 1)
        self.assertIn((model, False), s.usage_by_model)
        final = dict(partial, cache_creation_input_tokens=10, cache_creation={"ephemeral_1h_input_tokens": 3})
        s._accumulate("message", final, model, midnight + 1)
        # Output-only snapshots may omit the entire input breakdown.
        s._accumulate("message", {"output_tokens": 10}, model, midnight + 2)
        s._accumulate("message", final, model, midnight + 3)
        self.assertEqual(s.usage_by_model, {(model, True): [100_001, 99_989, 10, 10]})
        self.assertEqual(s.hour_writes, {(model, True): 3})
        self.assertEqual(len(s.daily_usage), 1)
        expected = (2*.50 + 99_989*.05 + 7*.625 + 3*1 + 10*2.50) / 1e6
        self.assertAlmostEqual(app.session_cost(s), expected, places=12)
        m = SimpleNamespace(sessions={s.id: s}, history=app.HistoryStore(str(self.folder / "history.json")))
        yesterday, today = app.daily_costs(m, midnight + 5, 2)
        self.assertEqual((yesterday.requests, yesterday.tokens, today.tokens), (1, 100_011, 0))
        self.assertAlmostEqual(yesterday.usd, expected, places=12)

    def test_source_owns_only_matching_requests_in_either_load_order(self):
        for subagent in (False, True):
            original = "agent-parent" if subagent else "root"
            child = "agent-fork" if subagent else "copy"
            duplicate = assistant(tool="copied")
            if subagent:
                (self.folder / "agent-fork.meta.json").write_text(json.dumps({"parentAgentId": "parent"}))
            else:
                duplicate["requestSessionId"] = original
            source_path = self.write(original, assistant(tool="copied"))
            copy_path = self.write(child, duplicate, assistant(rid="new", out=20, tool="own"))
            for order in ((original, child), (child, original)):
                owners, sessions = {}, {}
                for name in order:
                    path = source_path if name == original else copy_path
                    sessions[name] = app.ClaudeSession(path, "reclaude", "root" if subagent else None,
                                                       owners=owners)
                self.assertEqual((sessions[original].out_cum, sessions[child].out_cum), (10, 20))
                self.assertEqual((sessions[original].tools, sessions[child].tools), (1, 1))

    def test_missing_source_keeps_the_available_message(self):
        event = dict(assistant(), requestSessionId="archived")
        session = app.ClaudeSession(self.write("copy", event), "reclaude", owners={})
        self.assertEqual(session.out_cum, 10)


if __name__ == "__main__":
    unittest.main()
