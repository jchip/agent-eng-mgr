"""aem start for a lead that ended while its wakes are held. Private team, private tmux and stand-in assistants."""
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import time
import unittest
from unittest.mock import patch

from test_eng import Case, ROOT, eng
from agents.shell import LaunchLine, command
from domain.notice import notice
from domain.values import FixedLine
from engine import lead_reset_state, supervisor
from store import loop_notices
from store.state import read, value
import lead_wake
import loop
import team_launch
import test_team_launch as fixtures
import window

# The stand-in session of the typing tests, under the name of a real assistant. It ends with a clean screen.
SESSION = f"""#!{fixtures.PYTHON}
import json, os, signal, sys
def stop(*_):
    os.write(1, b"\\x1b[2J\\x1b[H")
    os._exit(0)
signal.signal(signal.SIGTERM, stop)
with open("calls", "a") as log:
    print(json.dumps([os.environ["TMUX_PANE"], os.environ.get("ENG_MEMBER"), os.environ["ENG_DIR"], sys.argv]), file=log)
os.environ["SESSION_NAME"] = "lead"
sys.argv[1:] = ["lead"]
exec(open({str(Path(__file__).with_name("fake_member.py"))!r}).read())
"""


class HeldLeadStart(Case):
    tmux, until, start = (getattr(fixtures.Startup, name) for name in ("tmux", "until", "start"))
    calls, cleanup_team, own_tmux = (
        fixtures.Startup.calls, fixtures.Startup.cleanup_team, fixtures.Startup.own_tmux)

    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        self.program = str(Path(ROOT, "eng", "eng.py"))
        for name, text in (("claude", SESSION), ("codex", f"#!{fixtures.PYTHON}\n" + fixtures.FAKE), ("agy", SESSION)):
            exe = self.root / name
            exe.write_text(text)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        for key in ("TMUX", "TMUX_PANE", "ENG_MEMBER"):
            os.environ.pop(key, None)
        cfg = eng.team()
        cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"), lead_agents={"lead": "claude"},
                           lead_models={"lead": "large"})
        cfg["members"] = {"one": dict(name="worker", group="group", levels=cfg["levels"], agent="codex", model="small")}
        eng.write(cfg)
        self.own_tmux()

    def leads(self):
        return [argv[1:] for _, who, _, argv in self.calls() if not who]

    def got(self):
        file = self.root / "lead.got"
        return file.read_text().splitlines() if file.exists() else []

    def observed(self):
        cfg = eng.team()
        return lead_wake._observe(cfg, "lead", cfg["meta"]["lead_panes"]["lead"], window.seats(cfg), window.server(cfg)) or {}

    def quiet(self):
        """Stop the detached loop, so that this test alone runs the rounds."""
        import team_start
        supervisor.request_stop(self.team)
        self.until(lambda: not team_start.supervised())

    def began(self, count):
        self.until(lambda: len(self.leads()) == count and self.observed().get("state") == "idle")
        self.tmux("resize-window", "-t", eng.team()["meta"]["lead_panes"]["lead"], "-x", "240")

    def cleared(self):
        """A real start, a registered handoff and a delivered clear. Then the lead ends before its restore."""
        self.addCleanup(self.cleanup_team)
        with eng.data() as db:
            value(db, "mode", "off")
        self.start()
        self.began(1)
        self.quiet()
        with eng.data() as db:
            value(db, "mode", "live")
        pane = eng.team()["meta"]["lead_panes"]["lead"]
        self.tmux("send-keys", "-t", pane, "example", "Enter")
        self.until(lambda: self.observed()["state"] == "idle" and self.observed()["used"])
        session = self.observed()["session"]
        eng.do("clear", "lead", {"file": self.file, "cancel": False})
        self.assertTrue(lead_wake._cache_step(eng.team(), time.time()))
        self.until(lambda: self.observed()["session"] != session)
        self.assertEqual(self.got(), ["example", "/clear"])
        record = team_launch.records()["panes"]["lead"]
        os.kill(record["pid"], signal.SIGTERM)
        self.until(lambda: team_launch.shell.foreground(record["shell"]["pid"], alone=True) == record["shell"]["pid"])
        with eng.data() as db:
            loop_notices.insert(db, time.time() - 600, notice("NOW", "example", None, None, "example event", "lead"))
            return record, read(db, lead_reset_state.STATE)

    def restores(self, held):
        """No notice before the restore, exactly one after it."""
        self.began(2)
        self.quiet()
        self.assertEqual(self.leads()[1], ["--name", "lead", "--model", "large"])
        with eng.data() as db:
            self.assertEqual(read(db, lead_reset_state.STATE), held)
        for _ in range(2):
            loop.one_round()
        self.assertEqual(self.got(), ["example", "/clear"])
        self.no("after aem lead-restore", eng.do, "notices", "lead", {})
        self.assertIn(self.file, eng.do("lead-restore", "lead", {}))
        loop.one_round()
        self.until(lambda: len(self.got()) == 3)
        self.assertTrue(FixedLine.is_fixed(self.got()[2]))
        self.assertIn(" notices ", self.got()[2])
        loop.one_round()
        self.assertEqual(len(self.got()), 3)

    def test_the_original_shell_gets_the_lead_back_and_its_notices_wait_for_the_restore(self):
        before, held = self.cleared()
        self.start()
        after = team_launch.records()["panes"]["lead"]
        self.assertEqual((after["pane"], after["shell"]), (before["pane"], before["shell"]))
        self.assertNotEqual(after["pid"], before["pid"])
        self.assertTrue(team_launch.owned(eng.team(), "lead", after["pane"]))
        self.assertIn(" notices ", self.leads()[0][-1])  # the regular start keeps its first line
        self.restores(held)

    def test_a_new_window_starts_the_lead_without_a_notice_too(self):
        before, held = self.cleared()
        self.tmux("kill-pane", "-t", before["pane"])
        self.start()
        self.assertNotEqual(eng.team()["meta"]["lead_panes"]["lead"], before["pane"])
        self.restores(held)

    def test_only_the_generated_line_without_a_notice_is_allowed(self):
        cfg, where = eng.team(), team_launch.folder()
        for agent in ("claude", "codex", "agy"):
            with self.subTest(agent=agent):
                cfg["meta"]["lead_agents"]["lead"] = agent
                full, held = (command(cfg, "lead", where, notice=notice) for notice in (True, False))
                self.assertNotEqual(full, held)
                self.assertFalse([arg for arg in held if " notices " in arg])
                self.assertIn(" --model large", LaunchLine(cfg, "lead", where, held, notice=False))
                self.assertIn(" notices ", LaunchLine(cfg, "lead", where, full))
                other = deepcopy(cfg)
                other["meta"]["lead_models"]["lead"] = "other"
                for args in (full, [*held, "text"], [*held, "--continue"], held[:-1], held[:1], ["/bin/sh"],
                             command(other, "lead", where, notice=False), command(cfg, "one", where)):
                    self.no("fixed launch", LaunchLine, cfg, "lead", where, args, notice=False)
                for call in ((LaunchLine, cfg, "lead", where, held), (team_launch._program, cfg, "lead", held),
                             (team_launch._spawn, cfg, "lead", None, held)):
                    self.no("fixed launch", *call)


if __name__ == "__main__":
    unittest.main()
