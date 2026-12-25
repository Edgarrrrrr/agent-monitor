"""Verify that an archive uses exactly one Antigravity usage source."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor_test_support import app


class AntigravityTranscriptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.db = self.home / "conversations"
        self.db.mkdir()
        for key, path in (("AGY_ROOT", self.home), ("AGY_CONVERSATIONS", self.db)):
            override = patch.object(app, key, str(path))
            override.start()
            self.addCleanup(override.stop)

    def transcript(self, sid, *rows):
        folder = self.home / "brain" / sid / ".system_generated" / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "transcript_full.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return str(path)

    def test_only_missing_or_uninitialized_databases_use_full_transcripts(self):
        for sid in ("missing", "uninitialized", "authoritative", "unreadable"):
            self.transcript(sid, {"step_index": 0})
        (self.db / "uninitialized.db").touch()
        (self.db / "unreadable.db").write_bytes(b"not a database" * 10)
        db = sqlite3.connect(self.db / "authoritative.db")
        db.execute("CREATE TABLE steps(idx INTEGER)")
        db.close()
        source = Path(self.transcript("mirror", {"step_index": 0}))
        source.rename(source.with_name("transcript.jsonl"))
        found = app.discover_agy_transcripts()
        self.assertEqual({sid for _, _, sid, _ in found}, {"missing", "uninitialized"})
        for mtime, path, _, parent in found:
            self.assertEqual(mtime, Path(path).stat().st_mtime)
            self.assertIsNone(parent)

    def test_metadata_matches_sqlite_token_classes_and_replaces_old_step(self):
        row = {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
               "created_at": "2026-12-10T13:30:01Z", "model": "gemini-4-neon-high",
               "input_tokens": 20, "cache_read_tokens": 50, "cache_write_tokens": 3,
               "output_tokens": 8, "tool_calls": [{"name": "read_file"}]}
        path = self.transcript("a", {"step_index": 0, "type": "USER_INPUT"},
                               {**row, "output_tokens": 2}, row,
                               {**row, "step_index": 4, "status": "ERROR", "model": "claude-opus-5-5-medium"})
        s = app.load_agy_transcript(path)
        self.assertTrue(s.history_complete)
        self.assertEqual((s.provider, s.id, s.steps, s.tools), ("agy", "a", 3, 2))
        self.assertEqual((s.prompt_tokens, s.cached_tokens, s.cache_write_tokens, s.out_cum), (146, 100, 6, 16))
        self.assertEqual(list(s.buckets.values()), [[16, 100, 40, 6]])
        self.assertAlmostEqual(app.session_cost(s), (20 * 7 + 50 * 0.35 + 3 * 5 + 8 * 35) / 1e6)
        hist = app.HistoryStore(str(self.home / "history.json"))
        hist.record_session(s)
        saved = hist.sessions["agy:a"]
        self.assertEqual(list(saved["hourly"].values()), [[16, 100, 40, 6]])
        self.assertEqual(saved["tools"], {"read_file": 2})
        cells = next(iter(saved["daily_usage"].values()))
        self.assertEqual([cell[:8] for cell in cells],
                         [[model, False, 73, 50, 3, 8, 0, 1] for model in ("Gemini 4 Neon", "Claude Opus 5.5")])

    def test_checkpoints_without_model_preserve_unpriced_usage(self):
        stamp = "2026-12-10T13:30:01Z"
        s = app.load_agy_transcript(self.transcript(
            "a", {"step_index": 0, "model": "gemini-4-neon-high", "input_tokens": 1, "created_at": stamp},
            {"step_index": 1, "type": "CHECKPOINT", "cache_read_tokens": 100, "created_at": stamp}))
        self.assertTrue(app.cost_incomplete(s))
        self.assertEqual(s.prompt_tokens, 101)
        self.assertAlmostEqual(app.session_cost(s), 3 / 1e6)
        empty = app.load_agy_transcript(self.transcript("b", {"step_index": 0, "type": "USER_INPUT"}))
        self.assertFalse(empty.history_complete)


if __name__ == "__main__":
    unittest.main()
