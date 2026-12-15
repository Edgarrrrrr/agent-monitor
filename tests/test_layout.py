"""Exercise the dashboard without reading user transcripts or starting quota probes."""
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace

am = SimpleNamespace(**runpy.run_path(str(Path(__file__).resolve().parents[1] / "agent-monitor.py")))
NOW = 1_800_000_000


def sessions(**counts):
    rows = []
    for provider, size in counts.items():
        for i in range(size):
            s = am.Session("unused")
            s.id = s.nickname = f"{provider}-{i}"
            s.provider = provider
            s.mtime = NOW
            rows.append((0, s, ""))
    return rows


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.m = SimpleNamespace(
            usage=lambda: dict(primary=dict(used_percent=42, window_minutes=10080, resets_at=NOW),
                               plan_type="plus", credits=dict(balance=1234)),
            usage_ts=NOW - 4000, burn=lambda t: (2.4, 42, 0),
            probe=SimpleNamespace(value={"5h": 18, "weekly": 61}, checked=True),
            rec_probe=SimpleNamespace(value={"used": 37}, checked=True),
            processes=am.ProcessMap(), pane_for=lambda s: None, quota={}, window=604800,
        )
        self.offsets = {}

    def draw(self, rows, selected=0, width=80, height=24, **opts):
        lines, _, _ = am.render(self.m, NOW, width, height, selected, rows, False,
                                offsets=self.offsets, **opts)
        self.assertLess(len(lines), height)
        self.assertTrue(all(line.width() < width for line in lines))
        if rows:
            active = [line.text() for line in lines if any(style == "sel" for _, style in line.spans)]
            self.assertEqual(len(active), 1)
            self.assertIn(rows[selected][1].nickname, active[0])
        return "\n".join(line.text() for line in lines)

    def test_all_groups_and_quotas_survive_resize(self):
        rows = sessions(codex=40, agy=1, claude=6, reclaude=12)
        for width, height in [(150, 46), (80, 24), (60, 18), (120, 32)]:
            for idx in [0, 39, 40, 46, 58, 1]:
                view = self.draw(rows, idx, width, height)
                for label in ["codex", "antigravity", "claude", "reclaude"]:
                    self.assertIn("── " + label + " ", view)
                for pct in ["42%/7d", "18%/5h", "61%/wk", "37%/wk"]:
                    self.assertIn(pct, view)

    def test_scroll_is_independent(self):
        rows = sessions(codex=21, agy=3, reclaude=9)
        self.draw(rows, 20)
        view = self.draw(rows, 23)
        self.assertEqual(self.offsets, dict(codex=19, agy=1, reclaude=0))
        self.assertIn("20-21/21", view)
        self.assertIn("reclaude-0", view)
        self.draw(rows, 32, height=12)

    def test_reallocate_unused_rows_and_preserve_children(self):
        rows = sessions(codex=25, agy=1, reclaude=1)
        child = rows[1][1]
        child.parent = rows[0][1].id
        rows[1] = (1, child, "  ")
        kept = am.limit_roots(rows, 10)
        self.assertEqual(len(kept), 11)
        self.assertEqual(kept[:2], rows[:2])
        self.assertEqual(kept[-2:], rows[-2:])
        self.draw(kept, 1, expand_all=True)
        self.draw(kept, 1, filter_text="codex")
        self.assertIn("codex-24", self.draw(am.apply_view(rows, "codex-24")))

    def test_missing_quota_and_empty_list(self):
        self.m.probe.value = {"weekly": 61}
        self.m.rec_probe.value = None
        view = self.draw(sessions(reclaude=1))
        self.assertNotIn("%/5h", view)
        self.assertIn("reclaude quota n/a", view)
        self.assertIn("no agents", self.draw([]))
