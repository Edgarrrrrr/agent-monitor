"""Exercise the tree, snapshots and actual key dispatch without a live terminal."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitor_test_support import app
from pricing_cases import GPT_6_RATES

NOW = 1_800_000_000


def agent(name, parent=None, cost=1, rate=10, age=0):
    s = app.Session("/dev/null")
    s.id = s.nickname = s.path = name
    s.parent = parent
    s.model = "gpt-6.3-astra" if cost is not None else "unknown"
    s.totals = {"output_tokens": (cost or 1) * 25_000}
    s.running = rate is not None
    s.last_event = NOW - age
    s.samples.append((s.last_event, 1))
    s.window_tps = lambda **_: rate
    s.last_tps = 55
    s.last_tps_ts = NOW - 200
    return s


class MonitorUI(unittest.TestCase):
    def setUp(self):
        self.root = agent("root")
        self.child = agent("测试", "root", 2, 20)
        self.leaf = agent("leaf", "测试", 3, 150)
        self.old = agent("old", "root", 4, None, 8 * 86400)
        self.other = agent("other", rate=None)
        sessions = [self.root, self.child, self.leaf, self.old, self.other]
        m = self.m = app.Monitor.__new__(app.Monitor)
        m.sessions = m.by_id = {s.id: s for s in sessions}
        m.window = 3600
        m.history = app.HistoryStore("/dev/null")
        m.scan_error = ""
        m.pending = 0
        m.processes = app.ProcessMap()
        m.processes.refresh = Mock()
        m.poll = Mock()
        m.probe = m.rec_probe = SimpleNamespace(value=None, checked=False)
        m.quota = {}
        m.seed_rl = None
        self.rows = m.roots_and_rows(NOW)

    def frame(self, w=120, h=35, **options):
        lines, _, _ = app.render(self.m, NOW, w, h, 0, self.rows, False, **options)
        self.assertLessEqual(len(lines), h - 1)
        self.assertTrue(all(line.width() < w for line in lines))
        return [line.text() for line in lines]

    def test_invalid_start_in_snapshot_cannot_crash_selection_or_detail(self):
        self.assertIs(self.rows[0][1], self.root)
        self.other.nickname = self.root.nickname
        for stamp in (-62135596800.0, float("nan"), float("inf"), 10**100, "bad"):
            with self.subTest(stamp=stamp):
                self.assertEqual(app.clock(stamp), "-")
                self.root.first_ts = stamp
                self.root.events.append((stamp, ">", "test"))
                for detail in (False, True):
                    frame = "\n".join(self.frame(187, 53, detail=detail))
                    self.assertNotIn("d old", frame)
                    self.assertNotIn("d ago", frame)

    def test_costs_and_live_rates_follow_branch_state(self):
        tree = app.subtree_totals(self.rows, NOW)
        self.assertEqual((tree["root"].count, tree["root"].usd, tree["root"].tps), (4, 10, 180))
        self.assertEqual((tree["测试"].count, tree["测试"].usd, tree["测试"].tps), (2, 5, 170))
        self.assertNotIn(self.old, [s for _, s, _ in app.visible_rows(self.rows)])
        for width in (45, 60, 80, 120, 187):
            rows = self.frame(width)
            root = next(line for line in rows if "▸ root" in line)
            self.assertIn("$10.00", root)
            self.assertIn("180.0", root)
            opened = self.frame(width, expand_ids={"root"})
            self.assertIn("$1.00", next(line for line in opened if "▾ root" in line))
            self.assertIn("$5.00", next(line for line in opened if "▸ 测试" in line))
            self.assertIn("$11.00", "".join(opened))
            self.assertTrue(any("树合计" in line and "$10.00" in line for line in opened))

    def test_auto_reviews_are_hidden_before_tree_totals_and_live_order(self):
        reviewer = agent("noisy-review", "root", rate=90)
        reviewer.model = "codex-auto-review"
        guardian = agent("guardian", "root", rate=90)
        guardian.model = ""
        guardian.kind = "guardian_review"
        historical = agent("past-review", "root", rate=90)
        historical.model = ""
        historical.usage_by_model = {("codex-auto-review", False): [5, 0, 0, 4]}
        for s in (reviewer, guardian, historical):
            self.m.sessions[s.id] = s
            self.assertIsNone(app.safe_tps(s, NOW))
        self.rows = self.m.roots_and_rows(NOW)
        self.assertEqual(len(self.rows), 5)
        total = app.subtree_totals(self.rows, NOW)["root"]
        self.assertEqual((total.count, total.running, total.tps, total.usd), (4, 3, 180, 10))
        self.assertIn("root +3 ▶2", "\n".join(self.frame(187)))
        self.assertNotIn("noisy-review", "\n".join(self.frame(187, expand_ids={"root"})))
        self.assertIn(reviewer, self.m.sessions.values())

    def test_partial_prices_and_stale_speed_are_not_zero_or_live(self):
        self.child.model = "unknown"
        self.child.samples[-1] = (NOW - 200, 1)
        self.root.running = False
        total = app.subtree_totals(self.rows, NOW)["root"]
        self.assertEqual(total.cost_text(), "$8.00+?")
        self.assertEqual(total.tps, 150)
        self.assertTrue(any("2 sub live" in line for line in self.frame()))

    def test_live_grandchild_lifts_whole_tree_above_newer_idle_providers(self):
        # The active branch is nested under two quiet ancestors. An inactive
        # sibling may have finished more recently than the running leaf.
        self.root.running = self.child.running = False
        self.root.last_event = self.child.last_event = NOW - 7200
        self.old.last_event = NOW
        self.leaf.last_event = NOW - 2
        for s in (self.root, self.child, self.leaf, self.old):
            s.provider, s.steps = "agy", 1
        backup = agent("backup", "root", age=20)
        backup.provider, backup.steps = "agy", 1
        self.m.sessions[backup.id] = backup
        second = agent("second", age=10)
        second.provider, second.steps = "agy", 1
        self.m.sessions[second.id] = second
        self.rows = self.m.roots_and_rows(NOW)
        self.assertEqual([s.id for _, s, _ in self.rows],
                         ["root", "测试", "leaf", "backup", "old", "second", "other"])
        self.assertEqual([s.id for d, s, _ in app.limit_roots(self.rows, 2) if not d],
                         ["root", "second"])
        self.assertEqual([s.id for _, s, _ in app.limit_roots(self.rows, 1)],
                         ["root", "测试", "leaf", "backup", "old"])
        text = "\n".join(self.frame(187, 53))
        self.assertLess(text.index("── LIVE"), text.index("▸ root"))
        self.assertLess(text.index("▸ root"), text.index("── codex"))
        self.assertIn("2 sub live", next(line for line in text.splitlines() if "▸ root" in line))
        self.assertEqual(app.tree_move(self.rows, app.visible_rows(self.rows, True),
                                       0, "right", True, set()), self.child.id)

    def test_live_order_and_visible_keyboard_order_match_across_providers(self):
        self.other.running, self.other.last_event = True, NOW + 1
        self.other.provider, self.other.steps = "reclaude", 1
        self.rows = self.m.roots_and_rows(NOW)
        self.assertEqual([s.id for _, s, _ in app.visible_rows(self.rows)], ["other", "root"])
        view = "\n".join(self.frame(187, 53))
        self.assertEqual(view.count("── LIVE"), 1)
        self.assertLess(view.index("rc   other"), view.index("cx ▸ root"))
        self.assertIn("root +3 ▶2", view)
        self.root.running = False
        self.assertIn("root +3 ▶2", "\n".join(self.frame(40)))

    def test_trend_combines_branches_at_frame_time_and_leaves_idle_intervals(self):
        for s in self.m.sessions.values():
            s.samples.clear()
        self.root.samples.extend([(NOW - 900, 0), (NOW - 400, 900)])
        self.child.samples.extend([(NOW - 300, 800), (NOW - 275, 830)])
        self.leaf.samples.extend([(NOW - 250, 5), (NOW - 225, 65)])
        self.old.samples.extend([(NOW - 250, 100), (NOW - 225, 120)])
        total = app.subtree_totals(self.rows, NOW)["root"]
        trend = app.sparkline(self.root, 12, now=NOW, series=total.trends)
        self.assertEqual(len(trend), 12)
        self.assertNotIn(trend[0], ("█", app.G.idle_mark))
        self.assertEqual(trend[1:], "·█" + "·" * 9)
        self.assertEqual(app.sparkline(self.root, 12, now=NOW), "")
        self.assertEqual(app.sparkline(self.root, 12, now=NOW+300, series=total.trends), "")
        self.assertIn(trend, next(line for line in self.frame(187) if "▸ root" in line))
        self.assertNotIn(trend, next(line for line in self.frame(187, expand_ids={"root"}) if "▾ root" in line))

    def test_waiting_for_output_is_distinct_from_idle(self):
        self.root.running = self.leaf.running = False
        self.child.window_tps = lambda **_: None
        for unicode_ok, marker in ((True, "…"), (False, "wait")):
            with patch.object(app, "G", app.Glyphs(unicode_ok)):
                total = app.subtree_totals(self.rows, NOW)["root"]
                cols = [("tps", 7, "right")]
                folded = app.agent_row(0, self.root, "", cols, NOW, total=total)
                opened = app.agent_row(0, self.root, "", cols, NOW, total=total, opened=True)
                self.assertTrue(folded.text().endswith(marker))
                self.assertTrue(opened.text().endswith("-"))
                self.assertTrue(app.agent_row(1, self.child, "", cols, NOW).text().endswith(marker))

    def test_navigation_in_expand_all_and_focus(self):
        rows = app.apply_view(self.rows, "leaf")
        self.assertEqual(len(rows), 4)
        exceptions = set()
        def move(i, action):
            shown = app.visible_rows(rows, True, exceptions)
            return app.tree_move(rows, shown, i, action, True, exceptions)
        self.assertEqual(move(0, "right"), "测试")
        self.assertEqual(move(2, "left"), "测试")
        self.assertEqual(move(1, "left"), "测试")
        self.assertEqual(len(app.visible_rows(rows, True, exceptions)), 3)
        self.assertEqual(move(1, "left"), "root")
        self.assertEqual(move(1, "toggle"), "测试")
        self.assertEqual(len(app.visible_rows(rows, True, exceptions)), 4)

    def test_limits_count_whole_roots_and_use_actual_size(self):
        self.assertEqual(app.step_limit(30, 4, -1), 3)
        self.assertEqual(app.step_limit(3, 4, 1), app.ALL_ROOTS)
        self.assertEqual(app.step_limit(app.ALL_ROOTS, 43, -1), 40)
        self.assertEqual(len(app.limit_roots(self.rows, 1)), 4)
        self.assertEqual(len(app.limit_roots(app.apply_view(self.rows, "other"), 1)), 1)
        self.other.running = True
        self.other.last_event = NOW + 1
        self.assertEqual(app.limit_roots(self.rows, 1)[0][1], self.other)

    def many_children(self, count=12):
        sessions = [agent("parent", rate=None)]
        sessions += [agent(f"worker{i:02}", "parent", rate=10, age=i) for i in range(count)]
        sessions += [agent("another", rate=None, age=600)]
        self.m.by_id = self.m.sessions = {s.id: s for s in sessions}
        self.rows = self.m.roots_and_rows(NOW)

    def test_child_pages_do_not_affect_totals_or_skip_other_roots(self):
        self.many_children()
        opened, limits = {"parent"}, {}
        shown = app.visible_rows(self.rows, False, opened, limits)
        self.assertEqual([s.id for _, s, _ in shown],
                         ["parent", "worker00", "worker01", "worker02", "worker03", "worker04",
                          "more:parent", "another"])
        self.assertEqual(shown[-2][2], app.G.le)
        self.assertEqual(app.tree_move(self.rows, shown, 6, "left", False, opened, limits), "parent")
        self.assertFalse(limits)
        for w in (40, 65, 100, 187):
            lines, count, _ = app.render(self.m, NOW, w, 35, 6, self.rows, False, expand_ids=opened)
            self.assertEqual(count, 8)
            self.assertTrue(all(line.width() < w for line in lines))
            selected = next(line.text() for line in lines if any(style == "sel" for _, style in line.spans))
            self.assertIn("再显示 5 个", selected)
            self.assertIn("5/12", selected)
            self.assertIn("Enter", selected)
        for index, next_id in [(6, "worker05"), (11, "worker10")]:
            self.assertEqual(app.tree_move(self.rows, shown, index, "right", False, opened, limits), next_id)
            shown = app.visible_rows(self.rows, False, opened, limits)
            self.assertEqual(shown[index][1].id, next_id)
        self.assertEqual(shown, self.rows)
        self.assertEqual(app.tree_move(self.rows, shown, 0, "left", False, opened, limits), "parent")
        self.assertEqual(limits, {})
        self.assertEqual(len(app.visible_rows(self.rows, False, opened, limits)), 2)
        total = app.subtree_totals(self.rows, NOW)["parent"]
        self.assertEqual((total.count, total.running, total.usd, total.tps), (13, 12, 13, 120))
        self.assertEqual(app.visible_rows(self.rows, True), self.rows)

    def test_nested_pages_hide_descendants_and_keep_selection_during_reordering(self):
        self.many_children()
        for owner in ("worker00", "worker08"):
            for i in range(8):
                s = agent(f"{owner}-leaf{i}", owner, rate=None)
                self.m.sessions[s.id] = s
        self.rows = self.m.roots_and_rows(NOW)
        opened = {"parent", "worker00", "worker08"}
        limits = {"worker00": 10}
        shown = app.visible_rows(self.rows, False, opened, limits)
        self.assertIn("worker00-leaf7", [s.id for _, s, _ in shown])
        self.assertFalse(any("worker08" in s.id for _, s, _ in shown))
        self.assertEqual([s.id for _, s, _ in shown if isinstance(s, app.MoreChildren)], ["more:parent"])
        self.assertTrue(app.reveal_child(self.rows, "worker08-leaf7", opened, limits))
        self.assertEqual(limits, {"parent": 10, "worker00": 10, "worker08": 10})
        shown = app.visible_rows(self.rows, False, opened, limits)
        self.assertIn("worker08-leaf7", [s.id for _, s, _ in shown])
        filtered = app.apply_view(self.rows, "worker08-leaf7")
        self.assertEqual(app.visible_rows(filtered, True), filtered)

    def test_child_page_controls_never_resume_or_jump(self):
        self.many_children()
        screen = Mock()
        screen.getmaxyx.return_value = (50, 144)
        screen.get_wch.side_effect = ["l", *"jjjjjj", "o", "\n", *"jjjjj", app.curses.KEY_RIGHT,
                                      "h", "d", "[", "]", "d", "h", "l", "Z", "q"]
        frames = []
        draw = app.render

        def capture(*args, **kwargs):
            lines, count, scroll = draw(*args, **kwargs)
            focus = kwargs["shown"][args[4]][1]
            frames.append((focus.id, count, "\n".join(line.text() for line in lines)))
            return lines, count, scroll

        with (patch.object(app, "init_attrs", return_value={"sel": 1}),
              patch.object(app.curses, "set_escdelay"), patch.object(app.curses, "curs_set"),
              patch.object(app, "load_ui_state", return_value={}),
              patch.object(app.time, "time", return_value=NOW),
              patch.object(app, "spawn_resume") as resume, patch.object(app, "focus_pane") as jump,
              patch.object(app, "render", side_effect=capture)):
            app.curses_main(screen, self.m, 1.5)
        resume.assert_not_called()
        jump.assert_not_called()
        self.assertEqual(frames[7][:2], ("more:parent", 8))
        self.assertEqual(frames[9][:2], ("worker05", 13))
        self.assertIn("再显示 2 个", frames[14][2])
        self.assertEqual(frames[15][:2], ("worker10", 14))
        self.assertIn("子代理  10/12", frames[18][2])
        self.assertIn("子代理  12/12", frames[19][2])
        self.assertEqual([f[1] for f in frames[-3:]], [2, 8, 14])

    def test_stats_replace_inflated_history_and_preserve_archived_totals(self):
        self.root.buckets = {NOW - 300: [100, 50, 35, 10], NOW: [5, 0, 0, 0]}
        self.root.tool_counts["exec"] = 1
        self.m.history.record("codex:root", {NOW: [900, 0, 0, 0]}, {"exec": 40}, 0, 900)
        self.m.history.record("codex:archive", {NOW: [50, 0, 0, 0]}, {"exec": 2}, 0, 50)
        hours, recent, tools, _ = app._stats_snapshot(self.m, NOW, [self.root], 24)
        self.assertEqual(sum(h[0] for h in hours), 155)
        self.assertEqual(sum(h[0] for h in recent), 100)
        self.assertEqual(tools["exec"], 3)
        for width in (40, 60, 80, 115, 160, 187):
            for h in (10, 24, 53):
                self.frame(width, h, stats=True)
                self.frame(width, h, detail=True)
                self.frame(width, h, expand_all=True)

    @patch.object(app, "init_attrs", return_value={"sel": 1})
    @patch.object(app.curses, "set_escdelay")
    @patch.object(app.curses, "curs_set")
    @patch.object(app, "load_ui_state", return_value={})
    @patch.object(app.time, "time", return_value=NOW)
    def test_keyboard_dispatch_and_cjk_search(self, *_):
        screen = Mock()
        screen.getmaxyx.return_value = (35, 100)
        screen.get_wch.side_effect = list("-+/测试\nsh\x1b\x1bZllhZq")
        with patch.object(app, "save_ui_state") as save, patch.object(app, "render", wraps=app.render) as render:
            app.curses_main(screen, self.m, 1.5)
        save.assert_any_call(row_limit=1)
        save.assert_any_call(row_limit=app.ALL_ROOTS)
        save.assert_any_call(stats_span=720)
        frames = [call.args for call in render.call_args_list]
        self.assertTrue(any(f[14] and f[16] == 720 for f in frames))
        self.assertTrue(any(f[20] == "测试" and len(f[5]) == 4 for f in frames))
        self.assertEqual(frames[-1][4], 0)

    def test_gpt_6_prices_match_catalog(self):
        for model, standard, long in GPT_6_RATES:
            for long_ctx, rates in ((False, standard), (True, long)):
                with self.subTest(model=model, long_ctx=long_ctx):
                    self.root.usage_by_model = {(model, long_ctx): [600_000, 150_000, 50_000, 100_000]}
                    fresh, read, write, output = rates
                    expected = 0.4 * fresh + 0.15 * read + 0.05 * write + 0.1 * output
                    self.assertAlmostEqual(app.session_cost(self.root), expected)


if __name__ == "__main__":
    unittest.main()
