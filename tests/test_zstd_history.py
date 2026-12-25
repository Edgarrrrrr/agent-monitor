"""The monitor can recover archived rollouts without making them live agents."""

from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from monitor_test_support import app


SID = "00000000-1111-2222-3333-444444444444"
PART = "11111111-2222-3333-4444-555555555555"


def event(kind, when, **payload):
    return {"type": kind, "timestamp": when.isoformat(), "payload": payload}


def request(when, response, tokens, total, thread_id=SID):
    return event("token_usage_record", when, thread_id=thread_id, response_id=response,
                 usage={"input_tokens": tokens, "output_tokens": 100},
                 thread_token_usage={"input_tokens": total, "output_tokens": total // 10})


class ArchiveHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.day1 = datetime(2026, 12, 16, 23, 59, 30).astimezone()
        self.day2 = datetime(2026, 12, 17, 0, 0, 30).astimezone()
        self.first = self.root / "archived_sessions" / f"rollout-2026-12-16T23-59-00-{SID}.jsonl.zst"
        self.last = self.root / "sessions" / "2026" / "12" / f"rollout-2026-12-17T00-00-00-{SID}_{PART}.jsonl.zst"
        for path in (self.first, self.last):
            path.parent.mkdir(parents=True, exist_ok=True)
        config = patch.multiple(app, CODEX_HOME=str(self.root), _ARCHIVED_PARTS={})
        config.start()
        self.addCleanup(config.stop)

    def compress(self, path, *records):
        contents = b"\n".join(json.dumps(e).encode() for e in records)
        path.write_bytes(subprocess.check_output(["zstd", "-qc"], input=contents))

    def test_discovery_groups_segments_and_keeps_them_out_of_live_rollouts(self):
        self.first.touch()
        self.last.touch()
        [(stamp, path, sid)] = app.archived_rollouts()
        self.assertEqual(sid, SID)
        self.assertEqual(stamp, max(p.stat().st_mtime for p in (self.first, self.last)))
        self.assertEqual(app._ARCHIVED_PARTS[path], (str(self.first), str(self.last)))
        self.assertEqual(app.rollout_files(), [])

    @patch.object(shutil, "which", return_value=None)
    def test_missing_decoder_is_not_mistaken_for_zero_usage(self, _):
        with self.assertRaisesRegex(RuntimeError, "zstd"):
            app.load_archived_rollout(self.first)

    @unittest.skipUnless(shutil.which("zstd"), "zstd command required for round trip")
    def test_compressed_parts_use_original_request_dates_models_and_fork_dedup(self):
        first, second = self.day1, self.day2
        start = event("session_meta", first, id=SID)
        first_req = request(first, "a", 1000, 1000)
        self.compress(self.first, start, event("session_meta", first, id="parent"),
                      request(first, "copied", 9000, 9000, thread_id="parent"),
                      event("event_msg", first, type="turn_aborted"),
                      event("turn_context", first, model="gpt-6.3-astra"),
                      event("response_item", first, type="function_call_output", output="x" * 300_000),
                      first_req, event("event_msg", first, type="token_count", info={
                          "last_token_usage": first_req["payload"]["usage"],
                          "total_token_usage": first_req["payload"]["thread_token_usage"],
                      }))
        self.compress(self.last, start, first_req,
                      event("turn_context", second, model="gpt-6.2-sol"),
                      request(second, "b", 2000, 3000))
        [(_, path, sid)] = app.archived_rollouts()
        snapshot = app.load_archived_rollout(path)
        self.assertEqual((sid, snapshot.id, snapshot.records), (SID, SID, 2))
        self.assertEqual(snapshot.tail.offset, sum(p.stat().st_size for p in (self.first, self.last)))
        self.assertTrue(snapshot.history_complete)
        history = app.HistoryStore(str(self.root / "history.json"))
        history.record_session(snapshot)
        history.record_session(snapshot)
        mon = SimpleNamespace(history=history, sessions={})
        yesterday, today = app.daily_costs(mon, second.timestamp() + 120, days=2)
        self.assertEqual((yesterday.tokens, today.tokens), (1100, 2100))
        self.assertEqual((yesterday.requests, today.requests), (1, 1))
        self.assertAlmostEqual(yesterday.usd, .012)
        self.assertAlmostEqual(today.usd, .005)
        self.assertEqual(list(self.root.rglob("*.jsonl")), [])

    @unittest.skipUnless(shutil.which("zstd"), "zstd command required for round trip")
    def test_corrupt_file_raises_before_any_partial_history_can_be_published(self):
        self.compress(self.first, event("session_meta", self.day1, id=SID),
                      request(self.day1, "a", 1000, 1000))
        self.first.write_bytes(self.first.read_bytes()[:-2])
        with self.assertRaisesRegex(OSError, "decompress"):
            app.load_archived_rollout(self.first)


if __name__ == "__main__":
    unittest.main()
