"""Launch only stand-in CLIs in a temporary project on its own tmux socket."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from test_eng import Case, ROOT, eng
from engine import supervisor
from domain.values import FixedLine
import window

FAKE = r"""
import json, os, sys, time
with open('calls', 'a') as log:
    print(json.dumps([os.environ['TMUX_PANE'], os.environ.get('ENG_MEMBER'), os.environ['ENG_DIR'], sys.argv]), file=log)
print('› \r\n\r\n? for shortcuts\x1b[1;3H', flush=True, end='')
time.sleep(90)
"""


class Startup(Case):
    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        self.program = str(Path(ROOT, "eng", "eng.py"))
        for name in ("claude", "agy", "codex"):
            exe = self.root / name
            exe.write_text(f"#!{sys.executable}\n" + FAKE)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        self.addCleanup(env.stop)
        self.cfg = eng.team()
        self.cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"),
                                lead_agents={"lead": "agy"}, lead_models={"lead": "large"})
        member = dict(group="group", levels=self.cfg["levels"])
        self.cfg["members"] = {"one": dict(member, name="worker", agent="codex", model="small"),
                               "two": dict(member, name="second", model="claude-opus-5-6")}
        self.file = Path(self.team, "team.json")
        self.file.write_text(json.dumps(self.cfg))
        self.addCleanup(self.cleanup_team)

    def tmux(self, *args):
        return window.tmux({"meta": {"tmux": str(self.root / "socket")}}, *args)

    def cleanup_team(self):
        try:
            supervisor.request_stop(self.team)
            import team_start
            self.until(lambda: not team_start.supervised())
        finally:
            self.tmux("kill-server")

    def until(self, fn):
        end = time.monotonic() + 8
        while not fn():
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)

    def start(self, error=None):
        p = subprocess.run([sys.executable, self.program, "start", "--dir", self.team],
                           text=True, capture_output=True, timeout=20)
        if error:
            self.assertNotEqual(p.returncode, 0, p.stdout)
            self.assertIn(error, p.stderr)
        else:
            self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def calls(self):
        return [json.loads(row) for row in (self.root / "calls").read_text().splitlines()]

    def test_start_repeat_restore(self):
        text = self.start()
        cfg = eng.team()
        meta = cfg["meta"]
        self.until(lambda: len(self.calls()) == 3)
        lead, worker, second = meta["lead_panes"]["lead"], cfg["members"]["one"]["pane"], cfg["members"]["two"]["pane"]
        calls = {pane: (who, where, argv) for pane, who, where, argv in self.calls()}
        for pane in (lead, worker, second, meta["loop_pane"]):
            self.assertIn(pane, text)
        self.assertEqual(calls[worker], ("one", str(Path(self.team).resolve()), [str(self.root / "codex"), "--model", "small"]))
        self.assertEqual(cfg["members"]["two"]["name"], "staff-1")
        self.assertEqual(calls[second][2], [str(self.root / "claude"), "--name", "staff-1", "--model", "claude-opus-5-6"])
        self.assertFalse(calls[lead][0])
        self.assertNotIn("ENG_MEMBER=two", self.tmux("show-environment", "ENG_MEMBER") or "")
        self.assertEqual(calls[lead][2][:-1], [str(self.root / "agy"), "--model", "large", "-i"])
        line = calls[lead][2][-1]
        self.assertTrue(FixedLine.is_fixed(line))
        self.assertIn(" notices ", line)
        self.assertTrue(line.endswith(" --from lead"))
        self.assertEqual(self.tmux("display-message", "-pt", second, "#{window_index}").strip(),
                         str(cfg["members"]["two"]["window"]))
        self.assertEqual(eng.status()["loop"]["mode"], "live")
        self.until(lambda: eng.status()["loop"]["beat"])
        lock = Path(self.team, "loop.lock")
        token, old = lock.read_bytes(), self.file.stat().st_mtime_ns
        self.start()
        self.assertEqual((len(self.calls()), self.file.stat().st_mtime_ns), (3, old))
        self.tmux("kill-pane", "-t", worker)
        self.tmux("kill-pane", "-t", meta["loop_pane"])
        self.start()
        self.until(lambda: len(self.calls()) == 4)
        after = eng.team()
        self.assertNotEqual(after["members"]["one"]["pane"], worker)
        self.assertNotEqual(after["meta"]["loop_pane"], meta["loop_pane"])
        self.assertEqual(after["members"]["two"]["pane"], second)
        self.assertEqual(after["meta"]["lead_panes"]["lead"], lead)
        self.assertEqual(token, lock.read_bytes())
        supervisor.request_stop(self.team)
        self.until(lambda: after["meta"]["loop_pane"] not in (self.tmux("list-panes", "-a", "-F", "#{pane_id}") or "").split())
        self.start()
        self.assertNotEqual(token, lock.read_bytes())
        self.assertEqual(len(self.calls()), 4)

    def test_live_replacement_is_never_owned_or_replaced(self):
        import team_launch
        self.start()
        cfg = eng.team()
        pane = cfg["members"]["one"]["pane"]
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.tmux("respawn-pane", "-k", "-t", pane, "cat")
        before = self.tmux("display-message", "-pt", pane, "#{pane_pid}")
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.assertFalse(team_launch.stop_owned(cfg, "one", pane))
        self.start("ownership")
        self.assertEqual(self.tmux("display-message", "-pt", pane, "#{pane_pid}"), before)
        self.assertEqual(len(self.calls()), 3)

    def test_preflight_refuses_existing_pane(self):
        pane = self.tmux("-f", "/dev/null", "new-session", "-ds", "other", "-P", "-F", "#{pane_id}", "cat").strip()
        self.cfg["members"]["one"]["pane"] = pane
        self.file.write_text(json.dumps(self.cfg))
        self.start("ownership")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "other\n")
        self.assertFalse((self.root / "calls").exists())

    def test_resize_requires_owned_idle_and_uses_the_recorded_session(self):
        import team_launch
        self.start()
        cfg = eng.team()
        worker = cfg["members"]["one"]
        pane = worker["pane"]
        session = self.tmux("display-message", "-pt", pane, "#{session_id}").strip()
        self.assertFalse(team_launch.owned(cfg, "two", pane))
        with patch("team_launch._executable", return_value="other"):
            self.assertFalse(team_launch.owned(cfg, "one", pane))
        with patch("team_launch.process_started", return_value=[1, 2]):
            self.assertFalse(team_launch.owned(cfg, "one", pane))
            self.assertFalse(team_launch.stop_owned(cfg, "one", pane))
        with patch("agents.adapters.Adapter.observe", return_value={"state": "busy"}):
            self.assertFalse(team_launch.stop_owned(cfg, "one", pane))
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.assertTrue(team_launch.stop_owned(cfg, "one", pane))
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.no("ownership", team_launch.launch, cfg, "one", "$999")
        worker["pane"] = team_launch.launch(cfg, "one", session)
        self.assertNotEqual(worker["pane"], pane)
        self.assertTrue(team_launch.owned(cfg, "one", worker["pane"]))
        self.no("live pane", team_launch.launch, cfg, "one", session)

    def test_refuse_unsupported_or_unsafe_before_launch(self):
        from agents.adapters import adapter
        import team_launch
        for name in ("claude", "codex", "agy"):
            build = adapter(name).launch
            self.no("fixed", build, "worker", None, "arbitrary text")
            for model in ("--other", "bad;exit", "name\nfoo", "$(cmd)"):
                self.no("model", build, "worker", model, None)
        self.cfg["members"]["two"]["state"] = ["probe"]
        self.file.write_text(json.dumps(self.cfg))
        self.start("custom assistants")
        self.assertFalse((self.root / "calls").exists())
        self.assertFalse(team_launch.records())
        self.assertIsNone(self.tmux("list-sessions"))

    def test_same_name_is_not_ownership(self):
        import team_launch
        name = team_launch.session_name(self.cfg)
        self.assertIsNotNone(self.tmux("-f", "/dev/null", "new-session", "-ds", name, "cat"))
        self.start("ownership")
        self.assertFalse((self.root / "calls").exists())

    def test_wrong_server_or_moved_window(self):
        import team_launch
        self.start()
        cfg = eng.team()
        pane = cfg["members"]["one"]["pane"]
        wrong = {**cfg, "meta": {**cfg["meta"], "tmux": str(self.root / "other")}}
        self.addCleanup(window.tmux, wrong, "kill-server")
        self.assertFalse(team_launch.owned(wrong, "one", pane))
        self.file.write_text(json.dumps(wrong))
        self.start("ownership")
        self.file.write_text(json.dumps(cfg))
        self.assertIsNotNone(self.tmux("new-session", "-ds", "other", "cat"))
        self.assertIsNotNone(self.tmux("move-window", "-s", pane, "-t", "other:"))
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.start("ownership")
        self.assertEqual(len(self.calls()), 3)

    def current(self):
        conf = self.root / "config"
        conf.write_text("set -g base-index 1\nset -g renumber-windows on\n")
        self.tmux("-f", str(conf), "new-session", "-ds", "current", "-n", "owner", "cat")
        self.tmux("new-window", "-d", "-t", "current:8", "-n", "spare", "cat")
        address = self.tmux("display-message", "-pt", "current:1", "#{socket_path},#{pid},#{session_id}")
        os.environ["TMUX"] = address.strip().replace("$", "")
        os.environ["TMUX_PANE"] = self.tmux("display-message", "-pt", "current:1", "#{pane_id}").strip()

    def test_current_session_preserves_owner_and_spare(self):
        self.current()
        def rows():
            return self.tmux("list-panes", "-s", "-t", "current", "-F",
                             "#{window_index} #{pane_id} #{pane_pid} #{window_active}").splitlines()
        prior = [r.split()[1:] for r in rows()]
        self.cfg["meta"].pop("tmux")
        self.cfg["meta"].pop("lead_models")
        self.cfg["meta"]["model_defaults"] = {"agy": "lead-default", "codex": "member-default"}
        self.cfg["members"]["one"].pop("model")
        self.file.write_text(json.dumps(self.cfg))
        self.assertIn("current", self.start())
        cfg = eng.team()
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "current\n")
        self.assertEqual(cfg["meta"]["tmux"], str(self.root / "socket"))
        now = rows()
        self.assertEqual([int(r.split()[0]) for r in now], list(range(1, 7)))
        self.assertEqual([r.split()[1:] for r in now[-2:]], prior)
        self.assertEqual([r.split()[1] for r in now[:4]], [cfg["meta"]["lead_panes"]["lead"], cfg["meta"]["loop_pane"],
                                                         *[m["pane"] for m in cfg["members"].values()]])
        calls = self.calls()
        self.assertEqual(calls[-1][3][1:4], ["--model", "lead-default", "-i"])
        self.assertIn(["--model", "member-default"], [call[3][1:] for call in calls])
        self.assertIn("live", self.start())
        self.assertEqual(rows(), now)
        self.assertEqual(self.calls(), calls)
        self.tmux("kill-pane", "-t", cfg["members"]["one"]["pane"])
        self.start()
        restored = rows()
        self.assertEqual([r.split()[1:] for r in restored[-2:]], prior)
        self.assertEqual(restored[:2] + restored[3:], now[:2] + now[3:])
        self.assertNotEqual(restored[2], now[2])
        self.assertEqual(len(self.calls()), 4)
        with eng.data() as db:
            import loop
            self.assertEqual(loop.value(db, "tmux"), window.server(cfg))

    def test_stale_mismatched_or_ambiguous_caller(self):
        self.current()
        socket, pid, sid = os.environ["TMUX"].rsplit(",", 2)
        for override in ({"TMUX_PANE": "%999"}, {"TMUX_PANE": ""}, {"TMUX": "bad"},
                         {"TMUX": f"{socket},{pid},999"}, {"TMUX": f"{socket},999,{sid}"},
                         {"TMUX": f"{socket}-other,{pid},{sid}"}):
            with patch.dict(os.environ, override):
                self.start("caller")
        self.tmux("new-session", "-ds", "shared", "-t", "current")
        self.start("caller")
        self.assertFalse((self.root / "calls").exists())

    def test_explicit_modes_survive(self):
        import loop
        for mode in ("dry", "off"):
            with eng.data() as db:
                loop.value(db, "mode", mode)
            self.assertIn(mode, self.start())
            self.assertEqual(eng.status()["loop"]["mode"], mode)
