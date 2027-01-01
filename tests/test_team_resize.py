"""eng team set: another size and model, and the way back, on a tmux server of the test's own."""
import fcntl, json, os, signal, subprocess, sys, time, unittest
from unittest import mock

from private_tmux import PrivateTmux
from test_eng import Case, eng
from test_window import FAKE
from agents.terminal_launch import FORM
from domain.model_roles import assign_roles, model_target
from domain.team_size import require_managed, resized, restored, same_model
import loop, shuffle, team_resize, window

OPUS, SONNET, HAIKU, TERRA = "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "gpt-6.1-terra"
MIXED = {"m1": OPUS, "m2": SONNET, "m3": TERRA, "m4": OPUS, "m5": HAIKU, "m6": SONNET}


class Launcher:
    """The interface of team_launch, with made-up sessions. fails: {member id: what goes wrong}."""
    def __init__(self, case):
        self.case, self.panes, self.at, self.fails, self.calls = case, {}, {}, {}, []

    def command(self, cfg, who):
        m = cfg["members"][who]
        if m["model"] == "claude-unsupported":
            raise eng.No(f"{who}: no launch adapter")
        return [m.get("agent", "claude"), m["model"]]

    def records(self):
        return {"panes": {i: {"pane": p, "window": self.at.get(p)} for i, (p, pid) in self.panes.items()}}

    def _slot(self, cfg, state, who, pane):
        record = state["panes"].get(who, {})
        rows = self.case.tmux("list-panes", "-a", "-F", FORM)
        return next((row.split(" ", 7) for row in rows.splitlines()
                     if row.split()[3:5] == [record.get("window"), pane]), None)

    def launch(self, cfg, who, session):
        self.calls.append(("launch", who, " ".join(self.command(cfg, who))))
        return self.begin(cfg, who, "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", session + ":", "-n", cfg["members"][who]["name"])

    def restart_owned(self, old, who, pane, new):
        """The same pane. With "respawn" the old program has ended, and its pane stays open without one."""
        if self.fails.get(who) == "refuse" or not self.idle(old, who, pane):
            raise eng.No(f"cannot verify {who} is idle with empty input")
        self.calls.append(("restart", who, " ".join(self.command(new, who))))
        window.tmux(old, "set-option", "-p", "-t", pane, "remain-on-exit", "on")
        os.kill(int(self.panes[who][1]), signal.SIGKILL)
        self.case.until(lambda: self.case.tmux("display-message", "-p", "-t", pane, "#{pane_dead}") == "1")
        if self.fails.get(who) == "respawn":
            raise eng.No(f"cannot restart {who}")
        window.tmux(old, "set-option", "-pu", "-t", pane, "remain-on-exit")
        self.begin(new, who, "respawn-pane", "-t", pane)
        return pane

    def begin(self, cfg, who, *where):
        if self.fails.get(who) == "launch":
            raise eng.No(f"cannot start {who}")
        m, home = cfg["members"][who], self.case.dir
        screen = "› \r\n\r\n" + m["model"] + " high · Context 90% left\x1b[1;3H"
        args = [sys.executable, FAKE, who] if not m.get("agent") else [
            sys.executable, "-c", f"import time; print({screen!r}, flush=True, end=''); time.sleep(300)"]
        if self.fails.get(who) == "dies":
            args = ["sleep", "0.01"]
        pane = window.tmux(cfg, *where, "-e", "ENG_MEMBER=" + who, "-e", "HOME=" + home, "-e", "SESSION_NAME=" + m["name"],
                           *args).strip() or where[2]
        if self.fails.get(who) == "dies":
            time.sleep(0.3)
        else:
            self.case.until(lambda: any(sign in self.case.tmux("capture-pane", "-p", "-t", pane) for sign in ("status", "›")))
        self.panes[who] = (pane, self.pid(cfg, pane))
        self.at[pane] = self.case.tmux("display-message", "-p", "-t", pane, "#{window_id}")
        return pane

    def pid(self, cfg, pane):
        got = window.tmux(cfg, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}") or ""
        return dict(row.split(" ") for row in got.splitlines()).get(pane)

    def owned(self, cfg, who, pane):
        saved, pid = self.panes.get(who, (None, None))
        return bool(pid) and saved == pane and self.pid(cfg, pane) == pid

    def idle(self, cfg, who, pane):
        m = cfg["members"][who]
        return (m["pane"] == pane and self.owned(cfg, who, pane) and loop.look(m, window.seats(cfg))["state"] == "idle"
                and (bool(m.get("agent")) or window.input_line(cfg, pane) == ""))

    def stop_owned(self, cfg, who, pane):
        if self.fails.get(who) == "stop" or not self.idle(cfg, who, pane):
            return False
        self.calls.append(("stop", who))
        os.kill(int(self.panes[who][1]), signal.SIGKILL)
        self.case.until(lambda: not self.pid(cfg, pane))
        return True


class Managed(Case):
    """Windows 1 and 2 are the lead and the loop, then the members, then a window of somebody else."""
    models, renumber = MIXED, "off"

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, HOME=self.dir); p.start(); self.addCleanup(p.stop); os.environ.pop("TMUX_PANE", None)
        self.fake = Launcher(self)
        p = mock.patch.object(team_resize, "team_launch", self.fake); p.start(); self.addCleanup(p.stop)
        conf = os.path.join(self.dir, "conf")
        with open(conf, "w") as f: f.write(f"set -g base-index 1\nset -g renumber-windows {self.renumber}\n")
        server = PrivateTmux(socket=os.path.join(self.dir, "own"), config=conf,
                             env=dict(HOME=self.dir, ZDOTDIR=None, TMUX_TMPDIR=self.dir))
        self.addCleanup(server.close)
        self.tmux("new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "-n", "lead", "cat")
        self.assertEqual(self.tmux("display-message", "-p", "#{pid}"), str(server.pid))
        self.tmux("new-window", "-d", "-n", "loop", "cat")
        cfg = eng.team(); at = self.windows()
        cfg["meta"].update(tmux=os.path.join(self.dir, "own"), lead_panes={"lead": at[1][1]}, loop_pane=at[2][1])
        cfg["members"] = {i: {"name": i, "group": "red", "levels": ["low", "medium", "high"], "model": model, **({"agent": "codex"} if model == TERRA else {})}
                          for i, model in self.models.items()}
        cfg = assign_roles(cfg)
        session = self.tmux("display-message", "-p", "-t", "t", "#{session_id}")
        for n, (i, m) in enumerate(cfg["members"].items()):
            m.update(pane=self.fake.launch(cfg, i, session), window=n + 3)
        self.tmux("new-window", "-d", "-n", "notes", "cat")
        os.remove(os.path.join(self.team, "team.json")); eng.config(None, json.dumps(cfg)); self.fake.calls.clear()
        self.first = eng.team()

    def tmux(self, *a):
        return subprocess.run(["tmux", "-N", "-S", os.path.join(self.dir, "own"), *a], capture_output=True, text=True, timeout=20).stdout.strip()

    def until(self, f):
        end = time.monotonic() + 20
        while not f():
            self.assertLess(time.monotonic(), end, "nothing came"); time.sleep(0.03)

    def windows(self):
        """{number: (name, pane)}"""
        rows = self.tmux("list-panes", "-a", "-F", "#{window_index} #{window_name} #{pane_id}").splitlines()
        return {int(n): (name, pane) for n, name, pane in map(str.split, rows)}

    def eng(self, *a):
        a = vars(eng.parser().parse_args([str(x) for x in a])); a.pop("dir")
        return eng.do(a.pop("cmd"), a.pop("who"), a)

    def set(self, *a): return self.eng("team", "set", *a, "--from", "lead")
    def back(self): return self.eng("team", "back", "--from", "lead")
    def places(self):
        """{member: (pane, window id, window number)}"""
        rows = [r.split() for r in self.tmux("list-panes", "-a", "-F", "#{pane_id} #{window_id} #{window_index}").splitlines()]
        return {i: next(tuple(r) for r in rows if r[0] == m.get("pane")) for i, m in self.members().items()}

    def members(self): return eng.team()["members"]
    def models_now(self): return {i: m["model"] for i, m in self.members().items()}

    def busy(self, who):
        file = os.path.join(self.dir, ".claude/sessions", f"{self.fake.panes[who][1]}.json")
        with open(file) as f: s = json.load(f)
        with open(file, "w") as f: json.dump({**s, "status": "busy"}, f)

    def sound(self):
        """team.json, the sessions and the windows say the same: team first, no gaps, the others behind."""
        at, members = self.windows(), self.members()
        self.assertEqual([at[n][0] for n in sorted(at)], ["lead", "loop", *(m["name"] for m in members.values()), "notes"])
        self.assertEqual(sorted(at), list(range(1, len(members) + 4)))
        for i, m in members.items():
            self.assertEqual((at[m["window"]][1], self.fake.panes[i][0]), (m["pane"], m["pane"]))


class Six(Managed):
    def test_six_mixed_to_three_and_back(self):
        others = [self.windows()[n] for n in (1, 2, 9)]; places = self.places()
        out = self.set("--count", 3, "--model", OPUS, "--apply")
        self.assertIn("DONE. The way back: aem team back", out)
        self.assertEqual(self.models_now(), {"m1": OPUS, "m2": OPUS, "m3": OPUS})
        self.assertEqual([self.first["members"]["m1"]["pane"], 3, 4, 5], [self.members()["m1"]["pane"], *(m["window"] for m in self.members().values())])
        self.assertEqual(sorted(self.fake.calls), sorted([("stop", i) for i in ("m4", "m5", "m6")]
                         + [("restart", i, "claude " + OPUS) for i in ("m2", "m3")]))
        self.assertEqual({i: self.places()[i] for i in ("m1", "m2", "m3")}, {i: places[i] for i in ("m1", "m2", "m3")})
        self.assertNotIn("agent", self.members()["m3"]); self.sound()
        self.assertEqual([self.windows()[n] for n in (1, 2, 6)], others)
        self.assertNotIn("WARNING", out)

        calls = list(self.fake.calls)                                               # again: nothing, and the way back stays
        self.assertEqual(self.set("--count", 3, "--model", OPUS, "--apply"), "the team is the same")
        self.assertEqual(self.fake.calls, calls)

        out = self.back(); self.sound()
        self.assertEqual(self.models_now(), MIXED)
        plain = lambda members: {i: {k: v for k, v in m.items() if k != "pane"} for i, m in members.items()}
        self.assertEqual(plain(self.members()), plain(self.first["members"]))
        self.assertEqual({i: self.places()[i] for i in ("m1", "m2", "m3")}, {i: places[i] for i in ("m1", "m2", "m3")})
        self.assertEqual([self.windows()[n] for n in (1, 2, 9)], others)
        self.assertEqual({k: v for k, v in eng.team().items() if k != "members"}, {k: v for k, v in self.first.items() if k != "members"})

    def test_the_preview_says_all_and_changes_nothing(self):
        before, at = eng.team(), self.windows()
        names = {i: m["name"] for i, m in self.first["members"].items()}
        out = self.set("--count", 3, "--model", OPUS)
        for text in ("PLAN, nothing was changed. To do it: --apply",
                     f"stays: {names['m1']} (m1), claude {OPUS}, window 3",
                     f"restarts: {names['m2']} -> ", f"(m2), claude {SONNET} -> claude {OPUS}, window 4",
                     f"(m3), codex {TERRA} -> claude {OPUS}, window 5",
                     f"ends: {names['m4']} (m4), claude {OPUS}, window 6", "ends: " + names["m6"], "moves: window notes 9 -> 6"):
            self.assertIn(text, out)
        self.assertNotIn("NOT POSSIBLE", out)
        self.assertEqual((eng.team(), self.windows(), self.fake.calls), (before, at, []))
        self.assertFalse(os.path.exists(os.path.join(self.team, shuffle.BEFORE)))

    def test_work_and_strange_sessions_are_refused_and_nothing_ends(self):
        task, held = self.add(only=["m2"]), self.add(only=["m5"])
        self.eng("next", "--from", "m2"); self.eng("next", "--from", "m5"); self.eng("edit", held, "--hold", "later", "--from", "lead")
        self.busy("m6")
        self.fake.panes["m3"] = ("%99", "1")                                         # somebody else started what sits there
        before, at = eng.team(), self.windows()
        for do in ((), ("--apply",)):
            try: out = self.set("--count", 3, "--model", OPUS, *do); self.assertFalse(do)
            except eng.No as e: out = str(e); self.assertTrue(do)
            for text in (f"(m2): task {task} is RUNNING", f"(m5): task {held} is held", "(m6): it is not idle, but busy",
                         "(m3): AEM did not start the session in " + self.members()["m3"]["pane"]):
                self.assertIn(text, out)
        self.assertEqual((eng.team(), self.windows(), self.fake.calls), (before, at, []))
        self.assertEqual((self.task(task)["state"], self.task(task)["member"]), ("RUNNING", "m2"))


class Renumbered(Managed):
    """tmux closes a gap at once."""
    models, renumber = {"m1": OPUS, "m2": SONNET, "m3": SONNET}, "on"

    def test_the_numbers_are_right_and_a_window_that_went_away_is_told(self):
        notes = self.windows()[6][1]; real = self.fake.launch
        def launch(cfg, who, session):
            self.tmux("kill-pane", "-t", notes); return real(cfg, who, session)
        self.set("--count", 2, "--model", OPUS, "--apply"); self.sound(); self.assertEqual(self.windows()[5][1], notes)
        with mock.patch.object(self.fake, "launch", launch): out = self.back()
        self.assertIn(f"WARNING: pane {notes} ended meanwhile. AEM did not end it", out)
        self.assertEqual([m["window"] for m in self.members().values()], [3, 4, 5])


class Three(Managed):
    models = {"m1": OPUS, "m2": SONNET, "m3": SONNET}

    def test_a_named_task_a_job_and_a_split_window_are_refused(self):
        task = self.add(only=["m3"])
        self.no(f"m3: can't go, task {task} names it", self.set, "--count", 1, "--model", OPUS, "--apply")
        self.assertEqual(self.fake.calls, [])                                        # m2 would go first
        self.edit(task, only=[])
        with eng.data() as db:
            from store.timed import TimedRepo
            job = TimedRepo(db).add("job", "x", "m3", None, {})
        self.no(rf"m3\): its job {job} is active", self.set, "--count", 2, "--model", SONNET, "--apply")
        with eng.data() as db: TimedRepo(db).change(job, "cancelled")
        extra = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", self.members()["m3"]["pane"], "cat")
        self.no("m3.: its window has another pane too", self.set, "--count", 2, "--model", SONNET, "--apply")
        self.assertEqual(self.fake.calls, []); self.tmux("kill-pane", "-t", extra)

    def test_a_machine_lease_stays(self):
        task = self.add(machines=["bench"], only=["m1"]); self.eng("next", "--from", "m1")
        self.set("--count", 2, "--model", OPUS, "--apply")                          # m1 has the model already
        self.assertEqual((self.used(), self.task(task)["member"], self.task(task)["state"]), ({"bench": task}, "m1", "RUNNING"))
        self.no(f"m1.: task {task} is RUNNING", self.set, "--count", 2, "--model", SONNET, "--apply")
        self.assertEqual(self.used(), {"bench": task})

    def test_more_members_and_who_is_out(self):
        self.eng("out", "m2", "rests", "--from", "lead"); self.set("--count", 5, "--model", OPUS, "--apply"); self.sound()
        members = self.members(); self.assertEqual(list(members), ["m1", "m2", "m3", "m4", "m5"])
        self.assertEqual((members["m2"]["out"], members["m5"]["levels"]), ("rests", ["low", "medium", "high"])); self.assertNotIn("out", members["m4"])
        self.eng("out", "m2", "--from", "lead"); self.back(); self.sound()
        self.assertEqual(self.models_now(), self.models); self.assertNotIn("out", self.members()["m2"])

    def test_a_new_session_that_does_not_start_then_again(self):
        self.fake.fails = {"m3": "respawn"}; place = self.places()["m3"]
        with self.assertRaises(eng.No) as e: self.set("--count", 4, "--model", OPUS, "--apply")
        for text in ("its session ended, and the new one did not start: cannot restart m3", "done before that:", "(m2) started", "aem team back"): self.assertIn(text, str(e.exception))
        self.assertEqual(self.tmux("display-message", "-p", "-t", place[0], "#{pane_dead}"), "1"); self.assertNotIn("m4", self.members())
        self.fake.fails = {}; self.fake.calls.clear(); out = self.set("--count", 4, "--model", OPUS, "--apply"); self.sound()       # the dead pane is gone too
        self.assertEqual([c[:2] for c in self.fake.calls], [("launch", "m3"), ("launch", "m4")]); self.assertNotIn("WARNING", out)   # m2 is not started twice
        self.assertEqual(self.places()["m3"][2], place[2])
        self.back(); self.sound(); self.assertEqual(self.models_now(), self.models)                   # the way back is the first team

    def test_back_from_the_middle_and_back_that_fails(self):
        self.fake.fails = {"m3": "respawn"}; self.no("did not start", self.set, "--count", 4, "--model", OPUS, "--apply")
        self.fake.fails = {"m3": "launch"}; self.no("cannot start m3", self.back); self.fake.fails = {}
        self.back(); self.sound(); self.assertEqual(self.models_now(), self.models)
        self.back(); self.assertEqual(self.models_now(), dict.fromkeys(("m1", "m2", "m3", "m4"), OPUS)); self.sound()

    def test_a_session_that_does_not_end_or_ends_at_once(self):
        before = eng.team(); self.fake.fails = {"m3": "stop"}
        self.no("m3.: the session in .* was not ended(.|\n)*nothing was changed before", self.set, "--count", 2, "--model", OPUS, "--apply")
        self.fake.fails = {"m2": "refuse"}
        self.no("cannot verify m2 is idle(.|\n)*nothing was changed before", self.set, "--count", 3, "--model", OPUS, "--apply")
        self.assertEqual(eng.team(), before); self.assertFalse(os.path.exists(os.path.join(self.team, shuffle.BEFORE)))
        self.fake.fails = {"m3": "dies"}; self.no("m3.: the new session ended at once", self.set, "--count", 3, "--model", OPUS, "--apply")
        self.fake.fails = {}; self.set("--count", 3, "--model", OPUS, "--apply"); self.sound()

    def test_a_draft_stays(self):
        self.tmux("send-keys", "-t", self.members()["m3"]["pane"], "-l", "half a thought"); time.sleep(0.3)
        self.no("m3.: a text stands in its input line", self.set, "--count", 3, "--model", OPUS, "--apply")
        self.assertEqual(self.fake.calls, [])

    def seen_on(self, who, model):
        with eng.data() as db: cfg = eng.team(); m = cfg["members"][who]; m["model_observation"] = {"target": model_target(m), "model": model}; eng.write(assign_roles(cfg))

    def test_a_session_on_another_model_restarts(self):
        self.set("--count", 3, "--model", OPUS, "--apply"); self.fake.calls.clear(); places = self.places()
        self.seen_on("m1", "Opus 5.6"); self.assertEqual(self.set("--count", 3, "--model", OPUS, "--apply"), "the team is the same")
        self.seen_on("m2", SONNET); self.assertTrue(self.members()["m2"]["name"].startswith("senior-"))
        self.assertIn(f"(m2), claude {SONNET} -> claude {OPUS}, window 4", self.set("--count", 3, "--model", OPUS))
        self.set("--count", 3, "--model", OPUS, "--apply"); self.sound()
        self.assertEqual((self.fake.calls, self.places()), ([("restart", "m2", "claude " + OPUS)], places))
        self.assertNotIn("model_observation", self.members()["m2"]); self.assertTrue(self.members()["m2"]["name"].startswith("staff-"))
        self.assertEqual(self.set("--count", 3, "--model", OPUS, "--apply"), "the team is the same")

    def test_what_the_loop_saw_before_is_forgotten(self):
        loop.one_round(); self.set("--count", 3, "--model", SONNET, "--apply"); self.assertEqual(set(eng.status()["states"]), {"m2", "m3"})
        loop.one_round(); self.fake.calls.clear(); old = self.members()["m2"]["name"]; self.assertEqual(eng.status()["states"]["m2"]["name"], old)
        real = loop.read_lead_context
        def during(*a):                                                             # the round has looked at the old sessions, and writes later
            if not self.fake.calls: self.set("--count", 3, "--model", OPUS, "--apply")
            return real(*a)
        with mock.patch("loop.read_lead_context", side_effect=during): loop.one_round()
        states = eng.status()["states"]; self.assertEqual((set(states), old in eng.screen(eng.status())), (set(), False))
        loop.one_round(); self.assertEqual({i: s["name"] for i, s in eng.status()["states"].items()}, {i: m["name"] for i, m in self.members().items()})

    def test_a_session_that_was_not_written_down_is_not_doubled(self):
        real = shuffle._save
        def save(source, db, old, cfg, *more):
            if self.full in cfg["members"] and self.fake.calls[-1][1] == self.full: raise OSError("disk full")
            return real(source, db, old, cfg, *more)
        for self.full in ("m1", "m4"):                                              # one that restarts, one that is new
            with mock.patch.object(shuffle, "_save", save): self.no("disk full", self.set, "--count", 4, "--model", SONNET, "--apply")
        self.assertNotIn("m4", self.members()); self.set("--count", 4, "--model", SONNET, "--apply"); self.sound()

    def test_a_task_that_comes_in_between(self):
        problems = team_resize._problems
        def late(change):
            found = problems(change); self.task_no = self.add(only=["m3"]); self.eng("next", "--from", "m3"); return found
        with mock.patch.object(team_resize, "_problems", late):
            with self.assertRaises(eng.No) as e: self.set("--count", 3, "--model", OPUS, "--apply")
        self.assertIn(f"(m3): task {self.task_no} is RUNNING", str(e.exception)); self.assertNotIn(("stop", "m3"), self.fake.calls)
        self.assertEqual(self.models_now(), {"m1": OPUS, "m2": OPUS, "m3": SONNET})

    def test_what_is_refused_at_once(self):
        self.no("--count must be 1", self.set, "--count", 0, "--model", OPUS)
        self.no("no member has gpt-6.1-sol yet.*--agent", self.set, "--count", 3, "--model", "gpt-6.1-sol")
        self.no("needs --count", self.set, "--model", OPUS); self.no("only for aem team reshuffle", self.eng, "team", "back", "--apply", "--from", "lead")
        self.no("only lead can", self.eng, "team", "set", "--count", 2, "--model", OPUS, "--from", "m1")
        self.no("no launch adapter", self.set, "--count", 2, "--model", "claude-unsupported", "--apply")     # m3 would go first
        with open(os.path.join(self.team, "team-set.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX); self.no("another aem team set", self.set, "--count", 2, "--model", OPUS, "--apply")
        cfg = eng.team(); cfg["members"]["m2"].pop("model")
        with mock.patch.object(eng, "team", lambda: cfg): self.no("no model in team.json", self.set, "--count", 2, "--model", OPUS)
        self.assertEqual(self.fake.calls, [])

    def test_team_apply_and_its_way_back_stay(self):
        self.set("--count", 2, "--model", OPUS, "--apply"); calls = list(self.fake.calls); cfg = eng.team(); del cfg["members"]["m2"]
        self.assertIn("Its session stays open", self.eng("team", "apply", self.write(cfg), "--from", "lead"))
        self.back(); self.assertEqual((list(self.members()), self.fake.calls), (["m1", "m2"], calls))

    def write(self, cfg):
        file = os.path.join(self.dir, "new.json")
        with open(file, "w") as f: json.dump(cfg, f)
        return file


class Empty(unittest.TestCase):
    def test_a_team_without_members_is_refused_and_back_still_works(self):
        meta = {"lead": ["lead"], "lead_panes": {"lead": "%1"}, "loop_pane": "%2"}
        cfg = {"meta": meta, "members": {}}
        for model in (OPUS, TERRA):
            with self.assertRaisesRegex(eng.No, "first member.*group and levels"):
                resized(cfg, 3, model)
        self.assertEqual(cfg, {"meta": meta, "members": {}})
        before = {"members": {"m1": {"name": "m1", "group": "red", "levels": ["low"], "model": OPUS}}}
        require_managed(cfg)
        self.assertEqual(restored(cfg, before)["members"], before["members"])


class SameModel(unittest.TestCase):
    def test_labels_and_versions(self):
        for asked, seen in ((OPUS, "Opus 5.6"), (OPUS, OPUS + "-20261001"), ("opus", OPUS), (TERRA, "GPT-6.1-Terra"), ("gemini-neon", "Gemini Neon 4 (High)"), ("claude-opus-5-6[1m]", OPUS)):
            self.assertTrue(same_model(asked, seen), (asked, seen))
        for asked, seen in ((OPUS, SONNET), ("claude-opus-5", OPUS), (TERRA, "gpt-6.1-sol"), ("gpt-6-terra", TERRA)):
            self.assertFalse(same_model(asked, seen), (asked, seen))


if __name__ == "__main__": unittest.main()
