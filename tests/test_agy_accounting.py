"""Synthetic Antigravity SQLite databases, no provider process required."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitor_test_support import app


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def field(key, value):
    if isinstance(value, int):
        return varint(key << 3) + varint(value)
    return varint(key << 3 | 2) + varint(len(value)) + value


def metadata(code, generation):
    usage = field(1, code) + field(2, 20) + field(3, 8) + field(4, 3) + field(5, 50) + field(9, 4)
    return field(1, field(1, 1800000000)) + field(9, usage) + field(20, field(3, generation))


class AntigravityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "a #?.db")
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.session = app.AgySession(self.path, {})

    def schema(self):
        self.conn.executescript("""
            CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type, metadata, step_payload, status, error_details);
            CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB);
        """)

    def generation(self, index, code, name):
        # Mentioning a model in prompt text must have no effect on prices.
        blob = field(1, field(1, b"gpt-6.3-astra") + field(3, code) + field(19, name))
        self.conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (index, blob))

    def step(self, idx, data, status=3):
        self.conn.execute("INSERT INTO steps VALUES (?,15,?,NULL,?,NULL)", (idx, data, status))
        self.conn.commit()

    def test_empty_summary_does_not_pin_start_before_first_real_step(self):
        self.schema()
        self.conn.executescript("""
            CREATE TABLE conversation_summaries (conversation_id, title, step_count,
                last_modified_time, workspace_uris, status, parent_conversation_id, nesting_depth);
            INSERT INTO conversation_summaries VALUES
                ('worker', '', 0, '0001-01-01 00:00:00+00:00', '', '', 'parent', 1);
        """)
        with patch.object(app, "AGY_SUMMARIES", self.path):
            summary = app.agy_summaries()["worker"]
        self.assertEqual(summary["mtime"], 0)
        s = app.AgySession(self.path, summary)
        s.poll()
        self.assertIsNone(s.last_event)
        self.assertIsNone(s.first_ts)
        s.refresh_activity(1800000004, dict(summary, mtime=1800000004))
        self.generation(0, 1532, b"gemini-4-neon")
        self.step(0, metadata(1532, 0) + field(6, field(1, 1800000004)))
        with patch.object(app, "agy_db_stamp", return_value=s.mtime + 1):
            s.poll()
        self.assertEqual((s.first_ts, s.last_event, s.out_cum), (1800000000, 1800000004, 8))
        self.assertEqual(len(s.daily_usage), 1)

    def test_unsigned_year_one_in_step_is_undated_and_usage_is_retained(self):
        self.schema()
        invalid = field(1, (1 << 64) - 62135596800)
        data = field(1, invalid) + field(6, invalid) + field(9, field(3, 8))
        self.assertEqual(app.agy_step_usage(data + field(7, field(1, 1800000004)))[:2],
                         (0, 1800000004))
        self.step(0, data)
        s = app.AgySession(self.path, {"mtime": 1800000004})
        s.poll()
        self.assertIsNone(s.first_ts)
        self.assertEqual(s.out_cum, 8)
        self.assertFalse(s.daily_usage)
        self.assertFalse(s.buckets)

    def test_generating_step_is_counted_once_after_in_place_completion(self):
        self.schema()
        self.generation(0, 1532, b"gemini-4-neon")
        start = 1800000000
        partial = metadata(1532, 0)
        self.step(0, partial, status=8)
        s = self.session
        # A newer row can advance the cursor before the generation completes.
        self.conn.execute("INSERT INTO steps VALUES (1,132,NULL,NULL,3,NULL)")
        self.conn.commit()
        with patch.object(app, "agy_db_stamp", return_value=start):
            s.poll()
            self.assertEqual((s.out_cum, s.seen_idx, s._pending_steps), (0, 1, {0}))
            self.assertEqual(s.first_ts, start)
            for status in (9, 11, 8):
                self.conn.execute("UPDATE steps SET status=? WHERE idx=0", (status,))
                self.conn.commit()
                s.poll()
                self.assertEqual((s.out_cum, s.turns), (0, 0))
            done = partial + field(6, field(1, start + 4))
            self.conn.execute("UPDATE steps SET metadata=?, status=3 WHERE idx=0", (done,))
            self.conn.commit()
            s.poll()
            s.poll()
        s.refresh_activity(start + 4, {"status": "CASCADE_RUN_STATUS_RUNNING", "mtime": start})
        self.assertEqual((s.out_cum, s.turns, s._pending_steps), (8, 1, set()))
        self.assertEqual(app.safe_tps(s, start + 4), 2)
        self.assertEqual(list(s.buckets.values()), [[8, 50, 20, 3]])

    def test_refresh_uses_late_summary_and_expires_stale_activity(self):
        s, now = self.session, 1800000000
        s.last_step_ts = s.last_event = s.mtime = now
        summary = {"status": "CASCADE_RUN_STATUS_BUSY", "mtime": now, "parent": "root", "depth": 1}
        s.refresh_activity(now, summary)
        self.assertEqual((s.kind, s.parent, s.depth, s.running), ("subagent", "root", 1, True))
        s.refresh_activity(now + 7 * 86400)
        self.assertFalse(s.running)
        s.refresh_activity(now, dict(summary, killed=True))
        self.assertFalse(s.running)
        s.refresh_activity(now, dict(summary, status="CASCADE_RUN_STATUS_IDLE"))
        self.assertFalse(s.running)
        s.steps, s._pending_steps = 1, {0}
        s.refresh_activity(now, {"status": "CASCADE_RUN_STATUS_IDLE", "mtime": now - 1})
        self.assertTrue(s.running)
        s.refresh_activity(now + 1, {"status": "CASCADE_RUN_STATUS_IDLE", "steps": 1, "mtime": now})
        self.assertFalse(s.running)

    def test_monitor_removes_stuck_running_session_outside_window(self):
        self.schema()
        s, now = self.session, 1800000000
        s.running = True
        m = app.Monitor.__new__(app.Monitor)
        m.sessions, m.loading, m.loader, m.window = {s.path: s}, {}, None, 3600
        with patch.object(app, "cached_lists", return_value=([], [])), \
                patch.object(app, "agy_summaries", return_value={}), \
                patch.object(app, "AGY_CONVERSATIONS", str(Path(s.path).parent)), \
                patch.object(app, "agy_db_stamp", return_value=now - 8 * 86400):
            m.discover(now)
        self.assertFalse(m.sessions)

    def test_usage_is_per_step_and_per_model_even_with_equal_timestamps(self):
        self.schema()
        self.generation(0, 1532, b"gemini-4-neon")
        self.generation(1, 1401, b"claude-opus-5-5-medium")
        self.step(0, metadata(1532, 0))
        self.step(1, metadata(1401, 1))
        s = self.session
        s.poll()
        s.poll()
        self.assertTrue(s.history_complete)
        self.assertEqual(s.model, "Claude Opus 5.5")
        self.assertEqual(s.totals["input_tokens"], 146)
        self.assertEqual(s.totals["cached_input_tokens"], 100)
        self.assertEqual(s.totals["cache_write_input_tokens"], 6)
        self.assertEqual(s.totals["reasoning_output_tokens"], 8)
        self.assertEqual(list(s.buckets.values()), [[16, 100, 40, 6]])
        self.assertEqual(s.usage_by_model, {("Gemini 4 Neon", False): [73, 50, 3, 8],
                                            ("Claude Opus 5.5", False): [73, 50, 3, 8]})
        self.assertAlmostEqual(app.session_cost(s), (20*7 + 50*0.35 + 3*5 + 8*35) / 1e6)

    def test_fork_only_excludes_verified_source_steps(self):
        self.schema()
        self.generation(0, 1532, b"gemini-4-neon")
        parent_id = b"11111111-2222-3333-4444-555555555555"
        source = Path(self.path).with_name(parent_id.decode() + ".db")
        def entry(response_id):
            usage = field(1, 1532) + field(2, 10) + field(3, 4) + field(11, response_id)
            return (field(1, field(1, 1800000000)) + field(9, usage)
                    + field(20, field(4, parent_id)))
        original = entry(b"original")
        db = sqlite3.connect(source)
        db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata)")
        db.execute("INSERT INTO steps VALUES (0, ?)", (original,))
        db.commit()
        db.close()
        self.step(0, original)
        self.step(1, entry(b"new"))
        self.step(2, original + field(30, 1))
        self.session.poll()
        self.assertEqual((self.session.seen_idx, self.session.prompt_tokens, self.session.out_cum), (2, 10, 4))
        # If the parent has disappeared, retain the only available readings.
        source.rename(source.with_suffix(".archived"))
        session = app.AgySession(self.path, {})
        session.poll()
        self.assertEqual(session.out_cum, 12)

    def test_pending_step_and_late_generation_in_wal(self):
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA wal_autocheckpoint=0")
        self.schema()
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        os.utime(self.path, (1700000000, 1700000000))
        self.step(0, b"", status=2)
        s = self.session
        s.poll()
        self.assertEqual(s.out_cum, 0)
        self.assertGreater(s.mtime, os.path.getmtime(self.path))
        self.conn.execute("UPDATE steps SET metadata=?, status=3 WHERE idx=0", (metadata(1532, 0),))
        self.conn.commit()
        wal = self.path + "-wal"
        os.utime(wal, (s.mtime + 1, s.mtime + 1))
        s.poll()
        self.assertEqual(s.out_cum, 8)
        self.assertTrue(app.cost_incomplete(s))
        self.generation(0, 1532, b"gemini-4-neon")
        self.conn.commit()
        os.utime(wal, (s.mtime + 1, s.mtime + 1))
        s.poll()
        self.assertEqual(s.out_cum, 8)
        self.assertFalse(app.cost_incomplete(s))

    def test_live_side_question_uses_parent_until_own_model_arrives(self):
        from types import SimpleNamespace
        self.schema()
        self.conn.execute("CREATE TABLE trajectory_meta (trajectory_type INTEGER)")
        self.conn.execute("INSERT INTO trajectory_meta VALUES (22)")
        self.step(0, metadata(1401, 0))
        s = app.AgySession(self.path, {"parent": "parent"})
        with patch.object(app, "agy_model_history", return_value=[(1799999999, "Gemini 4 Neon"),
                                                                (1800000001, "Claude Opus 5.5")]):
            s.poll()
        history = app.HistoryStore(os.devnull)
        history.record_session(s)
        for sessions in ({s.id: s}, {}):
            m = SimpleNamespace(history=history, sessions=sessions)
            day = app.daily_costs(m, 1800000000, 1)[0]
            self.assertAlmostEqual(day.usd, (20*3+50*.15+8*15)/1e6)
            self.assertAlmostEqual(day.parent_model_usd, day.usd)
            self.assertAlmostEqual(app.session_cost(s), day.usd)
        self.generation(0, 1401, b"claude-opus-5-5-medium")
        self.conn.commit()
        with patch.object(app, "agy_db_stamp", return_value=s.mtime+1):
            s.poll()
        history.record_session(s)
        day = app.daily_costs(m, 1800000000, 1)[0]
        self.assertEqual(day.parent_model_usd, 0)
        self.assertAlmostEqual(day.usd, (20*4+50*.20+3*5+8*20)/1e6)
        self.assertAlmostEqual(day.usd, app.session_cost(s))

    def test_parent_timeline_resolves_generation_per_model(self):
        self.schema()
        self.generation(0, 1401, b"claude-opus-5-5-medium")
        self.generation(1, 1532, b"gemini-4-neon-high")
        self.step(0, metadata(1401, 0))
        self.step(1, metadata(1532, 1))
        path = Path(self.path)
        with patch.object(app, "AGY_CONVERSATIONS", str(path.parent)):
            path.rename(path.with_name("parent.db"))
            timeline = app.agy_model_history("parent")
            self.assertEqual(timeline, [(1800000000, "Claude Opus 5.5"), (1800000000, "Gemini 4 Neon")])
            self.assertEqual(app._parent_model_at(timeline, 1800000000)["model"], "Gemini 4 Neon")

    def test_uninitialized_db_and_retry_at_same_timestamp(self):
        with patch.object(app, "agy_db_stamp", return_value=123):
            self.session.poll()
            self.assertFalse(self.session.history_complete)
            self.schema()
            self.step(0, metadata(1532, 0))
            self.session.poll()
            self.assertEqual(self.session.out_cum, 8)
            self.assertTrue(self.session.history_complete)

    def test_read_only_archived_db_fallback_never_ignores_a_live_wal(self):
        self.schema()
        connect = sqlite3.connect
        attempts = []

        def blocked(path, **kwargs):
            attempts.append(path)
            if "immutable=1" in path:
                return connect(path, **kwargs)
            error = sqlite3.OperationalError("unable to open database file")
            error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
            raise error

        with patch.object(app.sqlite3, "connect", side_effect=blocked):
            conn = app._agy_connect(self.path)
            self.addCleanup(conn.close)
            self.assertEqual(conn.execute("SELECT count(*) FROM steps").fetchone(), (0,))
            self.assertEqual(len(attempts), 2)
            with patch.object(app, "_agy_wal_stamp", return_value=123):
                with self.assertRaises(sqlite3.OperationalError):
                    app._agy_connect(self.path)
            self.assertEqual(len(attempts), 3)


if __name__ == "__main__":
    unittest.main()
