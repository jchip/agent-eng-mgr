"""Display-cell column alignment across leads and members in every dashboard layout."""
import re
import unittest
from unittest.mock import patch

from test_eng import Case
from test_dashboard_views import selected_row
import dash
from views import adapter
from views.cells import cells


def _col(line, token, *, start=0):
    idx = line.index(token, start)
    return cells(line[:idx])


def _mixed_snapshot():
    now = 10_000
    tasks = [
        dict(id=1, title="Verify alignment", state="RUNNING", priority=1, kind="code", level="medium",
             member="m1", changed=now - 300, done_when="aligned", why="", note="", job="", hold="", due=None),
        dict(id=2, title="Check narrow layout", state="RUNNING", priority=2, kind="code", level="low",
             member="m3", changed=now - 60, done_when="fits", why="", note="", job="", hold="", due=None),
    ]
    return now, dict(
        project="sample",
        folder="/srv/sample",
        dead=[],
        loop=dict(mode="live", beat=now - 5),
        lead=[],
        lead_wake=dict(tries=0, last_at=None, gone=False, pane="%1", count=2, oldest=now - 10,
                       unanswered=False, lead_gone=False, blocked=False, blocked_since=0, blocked_why="",
                       cache_unavailable={}, low_context={}),
        leads={"manager": "%1", "lead": "%2"},
        lead_context={
            "manager": dict(agent="codex", state="shell", model="gpt-0.1", effort="xhigh",
                            context_left=68, quota=92, since=now - 75),
            "lead": dict(agent="agy", state="idle", model="Sample Nova", effort="high"),
        },
        members={"m1": [1], "m2": [], "m3": [2], "m4": []},
        names={"m1": "staff-1", "m2": "senior-1", "m3": "junior-1", "m4": "out-1"},
        called={"m1": "staff-1", "m2": "senior-1", "m3": "junior-1", "m4": "out-1"},
        plain={"m1": "works", "m2": "free", "m3": "waits", "m4": "out: break"},
        out={"m4": "break"},
        idle_ok={},
        rest={},
        idle_cache={},
        activity_since={"m1": now - 7500, "m2": now - 9, "m3": now - 45},
        context={"m1": 100_000},
        states={
            "m1": dict(state="busy", model="claude-test-4-6", effort="medium", used=136_000, quota=3, since=now - 7500),
            "m2": dict(agent="codex", state="idle", model="gpt-0.1-mini", effort="low", context_left=100, since=now - 9),
            "m3": dict(agent="agy", state="waiting", model="Sample Helios", used=4200, quota=50, since=now - 45),
            "m4": dict(state="idle", used=0),
        },
        tasks=tasks,
        done=[],
        machines={},
        typed=[],
        untils={},
        deferred={},
        reservations={},
        timed=[],
        checks=[],
        check_state={},
        machine_plugins=[],
        machine_plugin_state={},
    )


class MembersAlignment(Case):
    def _member_lines(self, data, now, width, height=40, layout="C", nav=None):
        if nav:
            nav.layout = layout
        if layout == "A" and not nav:
            panel = dash.members_part(data, now, width, frame=width >= dash.WIDE and height >= dash.TALL)
            lines = dash.plain(dash.panel(panel, len(panel[4]), width, len(panel[4]) + (2 if width >= dash.WIDE and height >= dash.TALL else 1),
                                          width >= dash.WIDE and height >= dash.TALL)).splitlines()
            return [ln for ln in lines if any(icon in ln for icon in ("🌀", "🔶", "✨"))]
        frame = dash.picture(data, width, height, now, nav)
        rendered = ["".join(t for t, _ in row) for row in frame]
        left = width * 3 // 5 if (not nav or nav.layout == "C") and width >= dash.WIDE else width
        out = []
        for ln in rendered:
            # Trim right-column text by cell width rather than character count.
            pos, kept = 0, []
            for ch in ln:
                w = cells(ch)
                if pos + w > left:
                    break
                kept.append(ch)
                pos += w
            part = "".join(kept)
            if any(icon in part for icon in ("🌀", "🔶", "✨")):
                out.append(part)
        return out

    def _assert_aligned(self, lines, *, full_models=True):
        self.assertEqual(len(lines), 6, lines)
        # Icon, name, model with effort, state, brain icon, battery icon, and tail start must all align.
        names = ("manag", "lead", "staff-1", "senior-1", "junior-1", "out-1")
        models = ("gpt-0.1", "Sample", "test-4-6", "gpt-0.1", "Sample", None) if not full_models else (
            "gpt-0.1", "Sample Nova", "test-4-6", "gpt-0.1-mini", "Sample Helios", None)
        efforts = (" (xhigh) ", " (high) ", " (medium) ", " (low) ", None, None)
        states = ("idle ", "idle ", "working ", "idle ", "waiting ", "out ")
        tails = ("2 unread", "2 unread", "#1 Verify", "free", "#2 Check", "out: break") if full_models else (
            "2 unread", "2 unread", "#1 Veri…", "free", "#2 Chec…", "out: br…")

        name_cols = {_col(ln, tok) for ln, tok in zip(lines, names)}
        model_cols = {_col(ln, tok, start=6) for ln, tok in zip(lines, models) if tok}
        state_cols = {_col(ln, tok, start=12) for ln, tok in zip(lines, states)}
        icon_cols = {_col(ln, icon) for ln, icon in zip(lines, ("💤", "💤", "🟢", "💤", "⏳", "🌙"))}
        brain_cols = {_col(ln, "🧠") for ln in lines}
        battery_cols = {_col(ln, "🆘" if "🆘" in ln else "🔋") for ln in lines}
        tail_cols = {_col(ln, tok, start=20) for ln, tok in zip(lines, tails)}

        self.assertEqual(len(name_cols), 1, (name_cols, lines))
        self.assertEqual(len(model_cols), 1, (model_cols, lines))
        for ln, model, effort in zip(lines, models, efforts):
            if effort:
                self.assertRegex(ln, re.escape(model) + "[^(]*" + re.escape(effort))
        self.assertEqual(len(state_cols), 1, (state_cols, lines))
        self.assertEqual(icon_cols, {min(state_cols) - 3}, lines)       # right before its word
        self.assertEqual(len(brain_cols), 1, (brain_cols, lines))
        self.assertEqual(len(battery_cols), 1, (battery_cols, lines))
        self.assertEqual(len(tail_cols), 1, (tail_cols, lines))
        # Ensure strict left-to-right order without excessive gaps.
        cols = [next(iter(s)) for s in (name_cols, model_cols, state_cols, brain_cols, battery_cols, tail_cols)]
        self.assertEqual(cols, sorted(cols))
        self.assertLess(cols[2] - cols[1], 32)  # model + effort stays bounded

    def test_columns_align_across_leads_and_members_at_regular_wide_and_190(self):
        now, data = _mixed_snapshot()
        for width, height, layout, select, full_models in (
            (100, 30, "C", False, True),
            (140, 40, "C", False, False),
            (190, 42, "C", False, True),
            (190, 42, "C", True, True),
            (190, 42, "A", True, True),
        ):
            with self.subTest(width=width, layout=layout, select=select):
                nav = dash.Navigation() if select else None
                lines = self._member_lines(data, now, width, height, layout, nav)
                self._assert_aligned(lines, full_models=full_models)
                self.assertIn("🆘  3%", lines[2])
                self.assertIn("🧠 136k", lines[2])
                self.assertIn("🧠68% left", lines[0])
                self.assertIn("🧠   -", lines[1])

    def test_leads_and_members_stay_aligned_when_selection_moves(self):
        now, data = _mixed_snapshot()
        for width, height, border in ((190, 43, "│ "), (72, 24, "")):
            for layout in ("A", "C"):
                with self.subTest(width=width, layout=layout):
                    nav = dash.Navigation()
                    lines = self._member_lines(data, now, width, height, layout, nav)
                    nav.keys(b"\x1b[B\x1b[B")
                    member_selected = self._member_lines(data, now, width, height, layout, nav)
                    self.assertEqual(nav.selected["Members"], "m1")
                    self.assertEqual(lines, member_selected)
                    self.assertEqual(len(lines), 6)
                    icons = ("🌀", "✨", "🔶", "🌀", "✨", "🔶")
                    self.assertTrue(all(ln.startswith(border + icon) for ln, icon in zip(lines, icons)), lines)
                    if border:
                        self._assert_aligned(lines)
                    else:
                        for tokens in (("🧠",) * 6, ("🔋", "🔋", "🆘", "🔋", "🔋", "🔋"),
                                       ("2 unread", "2 unread", "#1", "free", "#2", "out:")):
                            self.assertEqual(len({_col(ln, tok) for ln, tok in zip(lines, tokens)}), 1, lines)

    def test_focus_moves_between_members_and_tasks_without_shifting_rows(self):
        now, data = _mixed_snapshot()
        nav = dash.Navigation()
        for key, icon in ((b"a", "🌀"), (b"\x1b[B\x1b[B", "🔶"), (b"b", "🏃")):
            nav.keys(key)
            frame = dash.picture(data, 190, 43, now, nav)
            self.assertTrue(selected_row(frame).startswith(icon + " "))
            lines = dash.plain(frame).splitlines()
            for prefix in ("│ 🌀 ", "│ ✨ ", "│ 🔶 ", "│ 🏃 "):
                self.assertEqual(sum(ln.startswith(prefix) for ln in lines), 2)

    def test_members_use_all_inner_cells_before_truncating(self):
        now, data = _mixed_snapshot()
        data["lead_wake"]["count"] = 22
        for width, frame in ((60, False), (64, True)):
            part = dash.members_part(data, now, width, frame=frame)
            lead = dash.plain([part[4][0]])
            self.assertTrue(lead.endswith("22 unread"))
            self.assertEqual(cells(lead), 60)

    def test_regular_80_columns_aligns_all_visible_columns(self):
        now, data = _mixed_snapshot()
        data["leads"] = {"backup": "%1", "lead": "%2"}
        data["lead_context"] = {
            "backup": dict(agent="codex", state="idle", model="gpt-0.1", effort="high", context_left=68, quota=92, since=now - 75),
            "lead": dict(agent="agy", state="idle", model="Sample Nova", effort="high"),
        }
        lines = self._member_lines(data, now, 80, 24)
        self.assertEqual(len(lines), 6)
        self.assertEqual(len({_col(ln, "🧠") for ln in lines}), 1, lines)
        self.assertEqual(len({_col(ln, "🆘" if "🆘" in ln else "🔋") for ln in lines}), 1, lines)
        state_cols = {_col(ln, st, start=12) for ln, st in zip(lines, ("idle ", "idle ", "working ", "idle ", "waiting ", "out "))}
        self.assertEqual(len(state_cols), 1, lines)
        tail_cols = {_col(ln, tok, start=20) for ln, tok in zip(lines, ("2 unread", "2 unread", "#1", "free", "#2", "out:"))}
        self.assertEqual(len(tail_cols), 1, lines)

    def test_unicode_wide_names_align_in_display_cells(self):
        now, data = _mixed_snapshot()
        data["leads"] = {"管理者": "%1"}
        data["lead_context"] = {
            "管理者": dict(agent="codex", state="busy", model="gpt-0.1", effort="xhigh", context_left=55, quota=80, since=now - 12),
        }
        data["names"] = {"m1": "開発者", "m2": "スタッフ", "m3": "ada", "m4": "out-1"}
        lines = self._member_lines(data, now, 190, 42, "A", dash.Navigation())
        self.assertEqual(len(lines), 5)
        self.assertEqual(len({_col(ln, "🧠") for ln in lines}), 1, lines)
        self.assertEqual(len({_col(ln, "🆘" if "🆘" in ln else "🔋") for ln in lines}), 1, lines)
        model_cols = {_col(ln, tok) for ln, tok in zip(lines, ("gpt-0.1", "test-4-6", "gpt-0.1-mini", "Sample Helios"))}
        self.assertEqual(len(model_cols), 1, lines)
        tail_cols = {_col(ln, tok) for ln, tok in zip(lines, ("2 unread", "#1 Verify", "free", "#2 Check", "out: break"))}
        self.assertEqual(len(tail_cols), 1, lines)

    def test_cache_warning_badge_preserves_alignment_without_gap_when_absent(self):
        now, data = _mixed_snapshot()
        clean_lines = self._member_lines(data, now, 190, 42, "A")
        data["idle_cache"] = {"m1": dict(warn=True, risk="expired", message="cache expired")}
        warn_lines = self._member_lines(data, now, 190, 42, "A")
        self.assertIn("CACHE!", warn_lines[2])
        self.assertEqual(len({_col(ln, "🧠") for ln in warn_lines}), 1, warn_lines)
        self.assertEqual(len({_col(ln, "🆘" if "🆘" in ln else "🔋") for ln in warn_lines}), 1, warn_lines)
        self.assertEqual(_col(warn_lines[0], "🧠") - _col(clean_lines[0], "🧠"), 7)

    def test_narrow_panes_degrade_gracefully_and_keep_selection_and_keys(self):
        now, data = _mixed_snapshot()
        with patch("dash.snapshot", return_value=data), patch("dash.member_window", return_value=None), \
                patch("time.time", return_value=now):
            for width in (40, 50, 60, 72):
                with self.subTest(width=width):
                    screen = dash.Screen(False)
                    screen.keys(b"LL")
                    frame = screen.lines(width, 24)
                    rendered = ["".join(t for t, _ in row) for row in frame]
                    self.assertEqual({cells(ln) for ln in rendered}, {width})
                    selected = selected_row(frame)
                    self.assertIn("2 unread", selected)
                    self.assertIn("🧠68% left", selected)
                    screen.keys(b" ")
                    self.assertEqual(screen.nav.popup.key, ("lead", "manager"))
                    self.assertIn("gpt-0.1 (xhigh)", dash.plain(screen.lines(width, 24)))
                    screen.keys(b"\x1b\x1b[B\x1b[B ")
                    self.assertEqual(screen.nav.popup.key, "m1")
                    self.assertIn("test-4-6 (medium)", dash.plain(screen.lines(width, 24)))
                    screen.keys(b"\x1b")

    def test_selected_unread_count_fits_with_cache_badge_and_alarm(self):
        now, data = _mixed_snapshot()
        data["lead_wake"].update(count=1234, unanswered=True)
        data["idle_cache"] = {"m1": dict(warn=True, risk="expired", message="cache expired")}
        with patch("dash.snapshot", return_value=data), patch("time.time", return_value=now):
            for width, height in ((40, 24), (50, 24), (60, 24), (72, 24), (130, 42), (190, 42)):
                with self.subTest(width=width):
                    line = selected_row(dash.Screen(False).lines(width, height))
                    self.assertTrue(line.startswith("🌀 "))
                    self.assertIn(" 🧭 ", line)
                    self.assertIn("💤", line)
                    self.assertIn("1234 unread", line)
                    self.assertIn("🧠68% left", line)
                    if width >= 60:
                        self.assertIn("🔋 92%", line)

    def test_the_assistant_comes_from_the_reading_then_from_the_settings(self):
        now, data = _mixed_snapshot()
        def signs():
            return {row.key: (row[0][0], next(d for d in row.details if d.startswith("Agent "))) for row in dash.members_part(data, now, 120)[4]}
        codex, claude, agy, unknown = (("🌀 ", "Agent   Codex"), ("🔶 ", "Agent   Claude Code"), ("✨ ", "Agent   agy"), ("🤖 ", "Agent   unknown"))
        # An older snapshot has no settings: a reading without a name is that of Claude Code, and no reading is unknown.
        data["states"]["m4"] = {}
        self.assertEqual(signs(), {("lead", "manager"): codex, ("lead", "lead"): agy, "m1": claude, "m2": codex, "m3": agy, "m4": unknown})
        kinds = dict(m1="codex", m2="claude", m3=None, m4="agy")
        data["adapters"] = dict(members={who: dict(assistant=kind) for who, kind in kinds.items()},
                                leads=dict(manager=dict(assistant="claude"), lead=dict(assistant="codex")))
        self.assertEqual(signs(), {("lead", "manager"): codex, ("lead", "lead"): agy, "m1": codex, "m2": codex, "m3": agy, "m4": agy})
        data["states"], data["lead_context"] = {"m3": dict(state="idle", model="gpt-claude-agy")}, {}
        self.assertEqual(signs(), {("lead", "manager"): claude, ("lead", "lead"): codex, "m1": codex, "m2": claude, "m3": unknown, "m4": agy})

    def test_settings_name_the_assistant_of_each_lead(self):
        cfg = dict(meta=dict(lead=["a", "b"], lead_agents={"b": "agy"}), members={"m": dict(agent="codex"), "own": dict(state=["x"])})
        facts = adapter.facts(cfg)
        self.assertEqual(facts["leads"], dict(a=dict(assistant="claude"), b=dict(assistant="agy")))
        self.assertEqual({who: m["assistant"] for who, m in facts["members"].items()}, dict(m="codex", own=None))

    def test_marks_survive_a_cut_and_names_start_together(self):
        now, data = _mixed_snapshot()
        data["leads"] = {"管理者-with-a-long-name": "%1", "lead": "%2"}
        data["lead_context"]["管理者-with-a-long-name"] = data["lead_context"].pop("manager")
        data["names"]["m3"] = "開発者-with-a-long-name"
        data["remote"] = {"m3": dict(host="h", presence="online", connector="c")}
        for width in range(36, 200):
            for frame in (False, True):
                part = dash.members_part(data, now, width, frame=frame)
                lines = ["".join(t for t, _ in row) for row in dash.panel(part, 6, width, 9, frame)[1:7]]
                self.assertEqual({cells(line) for line in lines}, {width})
                left = 2 if frame else 0
                for line, mark, name in zip(lines, ("🧭", "🧭", "", "", "🌐", ""), ("管", "lead", "staff", "senior", "開", "out")):
                    self.assertEqual(_col(line, name), left + 3, (width, line))
                    self.assertIn(mark, line, width)
                if width >= 60:     # every column of every row
                    for icons in (("💤", "💤", "🟢", "💤", "⏳", "🌙"), ("🧠",) * 6, ("🔋", "🔋", "🆘", "🔋", "🔋", "🔋")):
                        self.assertEqual(len({_col(line, icon) for line, icon in zip(lines, icons)}), 1, (width, lines))

    def test_a_narrow_row_has_only_the_sign_of_the_status_and_the_details_its_word(self):
        now, data = _mixed_snapshot()
        words = ("idle", "idle", "working", "idle", "waiting", "out")
        for width in (40, 59, 60, 80):
            rows = dash.members_part(data, now, width)[4]
            for row, icon, word in zip(rows, ("💤", "💤", "🟢", "💤", "⏳", "🌙"), words):
                at = [text for text, _ in row].index(icon + " ")
                self.assertEqual(row[at + 1][0].strip() == word, width >= 60, (width, row))
                self.assertIn(f"Status   {word}", row.details)

    def test_a_narrow_lead_keeps_its_name_and_context_before_role_and_model(self):
        now, data = _mixed_snapshot()
        data["lead_context"]["manager"].update(state="idle", model="gpt-0.1-with-a-long-name")
        for width in range(40, 60):
            part = dash.members_part(data, now, width)
            line = "".join(text for text, _ in dash.panel(part, 6, width, 7, False)[1])
            self.assertTrue(line.startswith(("🌀 manager 🧭 ", "🌀 manager (lead) 🧭 ")), (width, line))
            self.assertIn("2 unread 💤 ", line)
            self.assertIn("🧠68% left", line, width)
            for row in part[4]:         # a model is readable or not there
                self.assertFalse([text for text, colour in row if colour == "blue" and cells(text) < 5], (width, row))

    def test_a_long_narrow_lead_drops_its_model_before_its_context(self):
        now, data = _mixed_snapshot()
        for count in (2, 123, 1234):
            data["lead_wake"]["count"] = count
            for width in range(40, 60):
                part = dash.members_part(data, now, width)
                line = "".join(text for text, _ in dash.panel(part, 6, width, 7, False)[1])
                for piece in (" [bg]", " 🧭 ", f"{count} unread 💤 ", "🧠68% left"):
                    self.assertTrue(piece in line or piece == " [bg]" and width < 44, (count, width, line))

    def test_a_lead_shows_as_much_of_its_role_as_fits(self):
        now, data = _mixed_snapshot()
        for width, label in ((40, "man… [bg] 🧭"), (46, "manager [bg] 🧭"), (50, "manager (lead) [bg] 🧭"), (59, "manager (lead) [bg] 🧭"), (80, "manager [bg] 🧭"), (100, "manager (lead) [bg] 🧭")):
            row = dash.members_part(data, now, width)[4][0]
            self.assertEqual(row[1][0].strip(), label, width)
            self.assertEqual(row.title, "Lead · manager")
            self.assertIn("2 unread", "".join(text for text, _ in row))


if __name__ == "__main__":
    unittest.main()
