"""aem team integrate: one lead operation over injected setup, signals and restarts. No tmux, no assistant."""
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from agents.codex_provider import builtin_overrides
from engine import integration
from store.state import read


class Integrate(Case):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["meta"].update(lead=["lead", "other"], lead_agents={"other": "agy"})
        cfg["members"] = {i: dict(name=i + "-name", levels=["low"], group="workers", pane=f"%{n}", **more)
                          for n, (i, more) in enumerate({"one": {}, "two": {}, "three": {"agent": "codex"}}.items(), 1)}
        eng.write(cfg)
        self.panes = {i: dict(pane=m["pane"], pid=n, birth=[n, 0]) for n, (i, m) in enumerate(cfg["members"].items(), 100)}
        self.unowned, self.calls, self.restarts = set(), [], []
        self.states = dict.fromkeys(("claude", "agy", "codex"), "ready")
        self.answers, self.broken, self.since = {}, {}, []
        self.overrides, self.relayed, self.replaced = [], True, None

    def configure(self, agent, apply, restore):
        self.calls.append((agent, apply, restore))
        if agent in self.broken and apply >= self.broken[agent]:
            raise ValueError("the settings conflict")
        state = self.states[agent]
        if apply and state == "change":
            self.states[agent] = "absent" if restore else "ready"
            self.saved_first = self.pending()
            return "changed", 42.5
        return state, 42.5

    def restart(self, who):
        self.restarts.append(who)
        answer = self.answers.get(who, "restarted")
        if isinstance(answer, Exception):
            raise answer
        if answer == "restarted":
            self.replace(who)
        return answer

    def replace(self, who):
        self.panes[who] = dict(self.panes[who], pid=self.panes[who]["pid"] + 1000)

    def summary(self, agent, folder, since):
        self.since.append((agent, folder, since))
        return "status 2 sessions"

    def run_it(self, *a, who="lead"):
        io = integration.IntegrationIO(
            eng.team, eng.data, eng.folder, lambda cfg: cfg, lambda: {"panes": dict(self.panes)},
            lambda cfg, i, pane: i not in self.unowned and self.panes.get(i, {}).get("pane") == pane, self.restart,
            self.configure, self.summary, lambda file: self.overrides, lambda pid: self.relayed, self.footer)
        return integration.run(io, who, *a)

    def footer(self, agent):
        if isinstance(self.replaced, Exception):
            raise self.replaced
        return self.replaced if agent == "agy" else None

    def pending(self):
        with eng.data() as db:
            return read(db, integration.PENDING) or {}

    def test_only_a_lead(self):
        self.no("only lead, other can", self.run_it, True, who="one")
        self.assertEqual((self.calls, self.restarts), ([], []))

    def test_preview_changes_nothing(self):
        self.states["claude"] = "change"
        text = self.run_it()
        self.assertIn("PLAN, nothing was changed", text)
        self.assertIn("claude: would change", text)
        self.assertIn("one-name (one): would restart", text)
        self.assertNotIn("three-name", text)
        self.assertEqual(self.calls, [("claude", False, False), ("agy", False, False), ("codex", False, False)])
        self.assertEqual((self.restarts, self.pending()), ([], {}))
        with eng.data() as db:
            self.assertIsNone(read(db, integration.PENDING))
        self.assertFalse(os.path.exists(os.path.join(eng.folder(), "integrate.lock")))

    def test_restarts_only_affected_members_once(self):
        self.states["claude"] = "change"
        before = dict(self.panes)
        text = self.run_it(True)
        self.assertIn("claude: changed", text)
        self.assertEqual(self.restarts, ["one", "two"])
        self.assertEqual(self.saved_first, {i: before[i] for i in ("one", "two")})      # known before the write
        self.assertEqual(self.pending(), {})
        self.run_it(True)
        self.assertEqual(self.restarts, ["one", "two"])
        self.assertNotIn(("agy", True, False), self.calls)

    def test_deferred_stays_pending_for_the_same_process(self):
        self.states["claude"] = "change"
        self.answers = {"one": "deferred: it is busy", "two": eng.No("no proof")}
        text = self.run_it(True)
        self.assertIn("one-name (one): deferred: it is busy", text)
        self.assertIn("two-name (two): deferred: no proof", text)
        self.assertEqual(set(self.pending()), {"one", "two"})
        self.assertIn("one-name (one): would restart", self.run_it())
        self.replace("two")                                     # somebody restarted it meanwhile
        self.assertNotIn("two-name", self.run_it())
        self.answers, self.restarts = {}, []
        self.run_it(True)
        self.assertEqual((self.restarts, self.pending()), (["one"], {}))

    def test_replaced_just_before_its_restart(self):
        self.states["claude"] = "change"
        self.answers = {"one": "deferred: it is busy"}
        restart = self.restart
        self.restart = lambda who: (self.replace("two"), restart(who))[1]
        self.run_it(True)
        self.assertEqual((self.restarts, set(self.pending())), (["one"], {"one"}))

    def test_unowned_ended_and_leads_are_never_restarted(self):
        self.states["claude"] = "change"
        self.unowned = {"one"}
        self.answers = {"two": "deferred: it is busy"}
        text = self.run_it(True)
        self.assertRegex(text, r"one-name \(one\): manual, .*Restart it yourself")
        self.assertRegex(text, r"lead: a lead, not restarted.*next launch")
        self.assertRegex(text, r"other: a lead, not restarted")
        self.assertEqual((self.restarts, set(self.pending())), (["two"], {"two"}))
        cfg = eng.team()
        del cfg["members"]["two"]["pane"]
        eng.write(cfg)
        text = self.run_it(True)
        self.assertIn("two-name (two): deferred: it is not running", text)
        self.assertEqual((self.restarts, set(self.pending())), (["two"], {"two"}))

    def test_restore(self):
        self.states = dict(claude="change", agy="absent", codex="absent")
        self.overrides, self.relayed = ["-c", "x"], False
        self.assertIn("claude: would change", self.run_it(False, True))
        text = self.run_it(True, True)
        self.assertIn(("claude", True, True), self.calls)
        self.assertIn("agy: not configured", text)
        self.assertNotIn("Codex may ask", text)
        self.assertEqual(self.restarts, ["one", "two"])         # the relay is no reason to restart on the way back

    def test_a_refused_assistant_leaves_the_others(self):
        self.states.update(claude="change", codex="change")
        self.broken = {"claude": True}
        with self.assertRaises(eng.No) as caught:
            self.run_it(True)
        self.assertIn("claude: refused, the settings conflict", str(caught.exception))
        self.assertIn("codex: changed", str(caught.exception))
        self.assertEqual(self.restarts, ["three"])

    def test_codex_provider(self):
        self.relayed = False                                    # unsupported configurations have no overrides
        text = self.run_it(True)
        self.assertEqual(self.restarts, [])
        self.assertIn("Codex's own setting is kept", text)
        self.assertIn("Codex may ask to trust the hooks. Decide that yourself", text)

    def test_custom_codex_provider(self):
        self.overrides = ["-c", "x"]
        self.check_relay("custom provider selected, AEM relays it")

    def test_builtin_codex_provider(self):
        self.overrides = builtin_overrides(self.file)
        self.check_relay("AEM built-in provider selected")

    def check_relay(self, provider):
        for self.relayed in (True, None):                       # None: ps could not tell
            self.assertIn("  status line: " + provider, self.run_it(True).splitlines())
        self.relayed = False
        self.assertIn("three-name (three): would restart", self.run_it())
        self.assertEqual(self.restarts, [])
        self.unowned = {"three"}
        self.assertIn("three-name (three): manual", self.run_it(True))
        self.assertEqual(self.restarts, [])
        self.unowned.clear()
        self.assertIn("three-name (three): restarted", self.run_it(True))
        self.assertEqual(self.restarts, ["three"])

    def test_codex_lead_without_codex_members(self):
        cfg = eng.team()
        cfg["meta"]["lead_agents"]["lead"] = "codex"
        del cfg["members"]["three"]
        eng.write(cfg)
        self.overrides, self.relayed = builtin_overrides(self.file), False
        self.assertIn("status line: AEM built-in provider", self.run_it(True))
        self.assertEqual(self.restarts, [])

    def test_signals_are_of_the_project_since_the_change(self):
        self.states["agy"] = "change"
        text = self.run_it(True)
        self.assertEqual(text.count("signals of this project: status 2 sessions"), 3)
        self.assertIn(("agy", eng.folder(), 42.5), self.since)
        self.summary = lambda *a: (_ for _ in ()).throw(OSError("unreadable"))
        self.assertIn("signals of this project: unknown, unreadable", self.run_it())

    def test_custom_member_is_manual(self):
        cfg = eng.team()
        cfg["members"]["one"]["send"] = ["true"]
        eng.write(cfg)
        self.states["claude"] = "change"
        self.assertIn("one-name (one): manual, a custom assistant", self.run_it(True))
        self.assertEqual(self.restarts, ["two"])

    def custom(self, **commands):
        cfg = eng.team()
        cfg["members"]["one"] = dict(name="one-name", levels=["low"], group="workers", pane="%1", **commands)
        eng.write(cfg)
        return eng.team()

    def test_agy_without_its_agent_is_named(self):
        sender = ["python3", "/x/type_line.py", "--dir", "/x", "--from", "one", "--prompt", ">"]
        for key, commands in (("state", dict(state=["python3", "/x/agy_state.py"], send=["tool"])),
                              ("send", dict(state=["probe"], send=sender, answer_send=sender)),
                              ("answer_send", dict(send=["tool"], answer_send=["/x/send-agy"])),
                              ("restart", dict(send=["tool"], restart=["sh", "-c", "exec agy --model m"]))):
            for apply in (False, True):
                with self.subTest(key, apply=apply):
                    before = self.custom(**commands)
                    text = self.run_it(apply)
                    self.assertIn("one-name (one): manual, a custom assistant\n  warning: its " + key + " command points to agy", text)
                    self.assertIn('If it runs agy, add "agent": "agy" to one in the output of aem config, apply that with aem config FILE --from LEAD', text)
                    self.assertEqual(eng.team(), before)
        self.assertNotIn("warning", self.run_it(False, True))        # on the way back there is nothing to set up
        self.custom(agent="agy", state=["python3", "/x/agy_state.py"], send=sender, answer_send=sender)
        self.assertNotIn("warning", self.run_it())

    def test_unrelated_custom_members_get_no_agy_warning(self):
        for send in (["tool"], ["/agy/bin/tool"], ["imagy"], ["tool", "--from", "agy", "--dir", "/x/agy"],
                     ["python3", "/x/type_line.py", "--from", "one"], ["python3", "/x/type_line.py", "--prompt", "$"]):
            with self.subTest(send):
                self.custom(send=send)
                text = self.run_it()
                self.assertIn("one-name (one): manual, a custom assistant", text)
                self.assertNotIn("warning", text)

    def test_replaced_agy_footer_is_a_check_not_a_verdict(self):
        cfg = eng.team()
        cfg["members"]["two"]["agent"] = "agy"
        eng.write(cfg)
        self.assertNotIn("warning", self.run_it())
        self.replaced = "/x/settings.json"
        for apply in (False, True):
            text = self.run_it(apply)
            self.assertEqual(text.count("warning"), 1)
            self.assertIn("  warning: statusLine in /x/settings.json replaces agy's own footer", text)
            self.assertIn("check that aem status shows other, two as idle, not unreadable", text)
            self.assertIn('If not, set "stack_with_default": true', text)
        self.assertEqual(eng.team(), cfg)
        self.assertNotIn("warning", self.run_it(False, True))
        self.replaced = ValueError("odd")
        self.assertNotIn("warning", self.run_it())

    def test_one_at_a_time(self):
        with integration._alone(eng.folder(), True):
            self.no("another aem team integrate", self.run_it, True)
            self.run_it()

    def test_relay_is_read_from_the_live_process(self):
        code = "import sys; print(flush=True); sys.stdin.read()"
        for more, found in (([], False), (["/x/codex_relay.py"], True)):
            with subprocess.Popen([sys.executable, "-c", code, *more], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
                p.stdout.readline()
                self.assertIs(integration._relayed(p.pid), found)
                p.stdin.close()
                p.wait()
        self.assertIsNone(integration._relayed(p.pid))

    def test_command_line(self):
        with patch.object(integration, "run", return_value="") as run:
            eng.main(["team", "integrate", "--apply", "--restore", "--from", "lead"])
            self.assertEqual(run.call_args.args[1:], ("lead", True, True))
            for args in (["integrate", "FILE"], ["integrate", "--count", "2"], ["back", "--restore"]):
                with self.assertRaisesRegex(SystemExit, "takes only|only for aem team integrate"):
                    eng.main(["team", *args, "--from", "lead"])
            self.assertEqual(run.call_count, 1)

    def test_binding_reaches_the_team(self):
        with patch.object(eng.loop, "placed", side_effect=lambda cfg: cfg), \
                patch.object(eng.team_launch, "records", return_value={"panes": self.panes}), \
                patch.object(eng.team_launch, "owned", return_value=True), \
                patch.object(eng.team_resize, "restart_integration", self.restart, create=True), \
                patch.object(integration.IntegrationIO, "__init__", autospec=True, side_effect=self.fake_io):
            self.states["claude"] = "change"
            eng.main(["team", "integrate", "--apply", "--from", "lead"])
        self.assertEqual(self.restarts, ["one", "two"])

    def fake_io(self, io, *given):
        names = list(integration.IntegrationIO.__dataclass_fields__)
        fakes = [self.configure, self.summary, lambda file: [], lambda pid: True, self.footer]
        for name, item in zip(names, [*given, *fakes]):
            object.__setattr__(io, name, item)


if __name__ == "__main__":
    unittest.main()
