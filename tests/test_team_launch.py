"""Launch only stand-in CLIs in a temporary project on its own tmux socket."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from test_eng import Case, ROOT, eng
from agents.codex_input import _executable
from engine import supervisor
from domain.values import FixedLine
import team_launch
import window

# On macOS, python3 execs its real binary, maybe while startup looks at it. The real one keeps one process image.
PYTHON = _executable(os.getpid())
CODEX_OPTIONS = ["-c", 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]']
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
            exe.write_text(f"#!{PYTHON}\n" + FAKE)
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
        log = self.root / "calls"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def ready(self, count, *shown):
        """A verified process may not have run its first line yet. Wait for all calls and these panes' prompts."""
        self.until(lambda: len(self.calls()) == count and all(
            "? for shortcuts" in (self.tmux("capture-pane", "-pt", pane) or "") for pane in shown))

    def worker(self):
        cfg = eng.team()
        pane = team_launch._spawn(cfg, "one", None, team_launch.command(cfg, "one"))
        cfg["members"]["one"]["pane"] = pane
        self.ready(1, pane)
        new = deepcopy(cfg)
        new["members"]["one"]["model"] = "large"
        return cfg, pane, new

    def test_stand_ins_and_loop_keep_one_process_image(self):
        self.start()
        self.assertEqual({who: record["image"] for who, record in team_launch.records()["panes"].items()},
                         dict.fromkeys(("one", "two", "lead", team_launch.LOOP), PYTHON))
        for file in ("claude", "agy", "codex"):
            self.assertEqual((self.root / file).read_text().splitlines()[0], "#!" + PYTHON)
        cfg = eng.team()
        started = self.tmux("display-message", "-pt", cfg["meta"]["loop_pane"], "#{pane_start_command}")
        self.assertIn(PYTHON, started)

    def test_restart_twice_then_remove(self):
        cfg, pane, new = self.worker()
        self.tmux("set-option", "-gw", "remain-on-exit", "on")
        for count, prior in enumerate(("", "on"), 2):
            if prior:
                self.tmux("set-option", "-p", "-t", pane, "remain-on-exit", prior)
            before = team_launch.records()["panes"]["one"]
            self.assertEqual(team_launch.restart_owned(cfg, "one", pane, new), pane)
            self.assertTrue(team_launch.owned(new, "one", pane))
            after = team_launch.records()["panes"]["one"]
            self.assertEqual(after["window"], before["window"])
            self.assertNotEqual(after["pid"], before["pid"])
            self.assertEqual(self.tmux("show-options", "-pv", "-t", pane, "remain-on-exit").strip(), prior)
            self.ready(count, pane)
            self.assertEqual(self.calls()[-1], [pane, "one", str(Path(self.team).resolve()),
                             [str(self.root / "codex"), *CODEX_OPTIONS, "--model", new["members"]["one"]["model"]]])
            cfg, new = new, cfg
        self.assertEqual(len(self.calls()), 3)
        self.assertTrue(team_launch.stop_owned(cfg, "one", pane))
        self.assertFalse(team_launch.panes(cfg))

    def test_owned_agy_launch_and_restart_use_the_configured_model(self):
        self.cfg["meta"]["model_defaults"] = {"agy": "gemini-4-neon-low"}
        self.cfg["members"]["one"].update(agent="agy", model="gemini-4-neon-high")
        self.file.write_text(json.dumps(self.cfg))
        cfg = eng.team()
        neighbor = team_launch._spawn(cfg, "two", None, team_launch.command(cfg, "two"))
        self.ready(1, neighbor)
        pane = team_launch.launch(cfg, "one", team_launch.records()["session"][2])
        cfg["members"]["one"]["pane"] = pane
        self.ready(2, pane)
        self.assertEqual(self.calls()[1][3], [str(self.root / "agy"), "--model", "gemini-4-neon-high"])
        tool = replace(team_launch.adapter("agy"), probe=lambda *_: {"state": "idle"})
        for count, model in ((3, "gemini-4-neon-high"), (4, "gemini-4-neon-low")):
            new = deepcopy(cfg)
            if count == 4:
                new["members"]["one"].pop("model")
            with patch("team_launch.adapter", return_value=tool):
                self.assertEqual(team_launch.restart_owned(cfg, "one", pane, new), pane)
            self.ready(count, pane)
            self.assertEqual(self.calls()[-1][3], [str(self.root / "agy"), "--model", model])
            self.assertTrue(team_launch.owned(new, "one", pane))
            cfg = new

    def test_restart_switches_program_and_leaves_neighbor_alone(self):
        cfg, pane, new = self.worker()
        other = self.tmux("new-window", "-dP", "-F", "#{pane_id}", "cat").strip()
        before = self.tmux("display-message", "-pt", other, team_launch.FORM)
        new["members"]["one"].update(agent="claude", name="second-worker")
        self.assertEqual(team_launch.restart_owned(cfg, "one", pane, new), pane)
        self.assertTrue(team_launch.owned(new, "one", pane))
        self.ready(2, pane)
        self.assertEqual(self.calls()[-1][3], [str(self.root / "claude"), "--name", "second-worker", "--model", "large"])
        self.assertEqual(self.tmux("display-message", "-pt", other, team_launch.FORM), before)

    def test_restart_failed_program_is_unowned(self):
        cfg, pane, new = self.worker()
        (self.root / "agy").write_text("#!/missing\n")        # Under load, even a program that ends at once can look alive
        new["members"]["one"]["agent"] = "agy"
        self.no("start", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertFalse(team_launch.owned(new, "one", pane))
        self.assertEqual(len(self.calls()), 1)

    def test_restart_preflight(self):
        cfg, pane, new = self.worker()
        restart = team_launch.restart_owned
        with patch("team_launch.shutil.which", return_value=None):
            self.no("PATH", restart, cfg, "one", pane, new)
        for key, value in (("model", "--unsafe"), ("model", "codex-auto-review"),
                           ("model", ""), ("model", "bad[]"), ("pane", "%99")):
            wrong = deepcopy(new)
            wrong["members"]["one"][key] = value
            self.no("model|pane", restart, cfg, "one", pane, wrong)
        new["meta"]["repo"] = str(self.root / "missing")
        self.no("directory", restart, cfg, "one", pane, new)
        new["meta"]["tmux"] = str(self.root / "other")
        self.no("server", restart, cfg, "one", pane, new)
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.assertEqual(len(self.calls()), 1)

    def test_restart_requires_empty_idle_and_single_pane(self):
        cfg, pane, new = self.worker()
        with patch("agents.adapters.Adapter.observe", return_value={"state": "busy"}):
            self.no("idle", team_launch.restart_owned, cfg, "one", pane, new)
        with patch("loop.claude", return_value={"state": "idle"}), patch("window.input_line", return_value="draft"):
            old = deepcopy(cfg)
            del old["members"]["one"]["agent"]
            self.no("idle", team_launch.restart_owned, old, "one", pane, new)
        self.assertIsNotNone(self.tmux("split-window", "-d", "-t", pane, "cat"))
        self.no("ownership", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertFalse(team_launch.stop_owned(cfg, "one", pane))
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.assertEqual(len(team_launch.panes(cfg)), 2)

    def test_restart_draft(self):
        (self.root / "codex").write_text(f"#!{PYTHON}\n" + FAKE.replace("› ", "› draft"))
        cfg, pane, new = self.worker()
        self.no("idle", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertTrue(team_launch.owned(cfg, "one", pane))

    def test_restart_changed_during_observation(self):
        cfg, pane, new = self.worker()

        def replace(*args):
            self.tmux("respawn-pane", "-k", "-t", pane, "cat")
            return {"state": "idle"}

        with patch("agents.adapters.Adapter.observe", side_effect=replace), patch("os.kill") as kill:
            self.no("ownership", team_launch.restart_owned, cfg, "one", pane, new)
            kill.assert_not_called()
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.assertEqual(len(self.calls()), 1)

    def test_restart_signal_failure_restores_option(self):
        cfg, pane, new = self.worker()
        self.tmux("set-option", "-p", "-t", pane, "remain-on-exit", "off")
        with patch("team_launch.os.kill", side_effect=PermissionError):
            self.no("restart", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.assertEqual(self.tmux("show-options", "-pv", "-t", pane, "remain-on-exit").strip(), "off")

    def test_restart_rechecks_dead_command(self):
        cfg, pane, new = self.worker()
        tmux = window.tmux

        def changed(config, *args):
            if args[-1] == "#{pane_start_command}" and tmux(config, "display-message", "-pt", pane, "#{pane_dead}") == "1\n":
                return "other"
            self.assertNotEqual(args[0], "respawn-pane")
            return tmux(config, *args)

        with patch("window.tmux", side_effect=changed):
            self.no("dead pane", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.assertEqual(len(self.calls()), 1)

    def test_restart_never_forces_respawn(self):
        cfg, pane, new = self.worker()
        tmux = window.tmux

        def race(config, *args):
            if args[0] == "respawn-pane":
                self.assertNotIn("-k", args)
                self.assertEqual(tmux(config, "display-message", "-pt", pane, "#{pane_dead}"), "1\n")
                self.assertIsNotNone(tmux(config, "respawn-pane", "-t", pane, "cat"))
            return tmux(config, *args)

        with patch("window.tmux", side_effect=race):
            self.no("restart", team_launch.restart_owned, cfg, "one", pane, new)
        self.assertEqual(self.tmux("display-message", "-pt", pane, "#{pane_dead}"), "0\n")
        self.assertFalse(team_launch.owned(cfg, "one", pane))
        self.assertEqual(self.tmux("show-options", "-pv", "-t", pane, "remain-on-exit").strip(), "")
        self.assertEqual(len(self.calls()), 1)

    def test_start_repeat_restore(self):
        text = self.start()
        cfg = eng.team()
        meta = cfg["meta"]
        self.ready(3)
        lead, worker, second = meta["lead_panes"]["lead"], cfg["members"]["one"]["pane"], cfg["members"]["two"]["pane"]
        calls = {pane: (who, where, argv) for pane, who, where, argv in self.calls()}
        for pane in (lead, worker, second, meta["loop_pane"]):
            self.assertIn(pane, text)
        self.assertEqual(calls[worker], ("one", str(Path(self.team).resolve()), [str(self.root / "codex"), *CODEX_OPTIONS, "--model", "small"]))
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
        self.ready(4)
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
        self.start()
        cfg = eng.team()
        pane = cfg["members"]["one"]["pane"]
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.ready(3)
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
        self.start()
        cfg = eng.team()
        worker = cfg["members"]["one"]
        pane = worker["pane"]
        session = self.tmux("display-message", "-pt", pane, "#{session_id}").strip()
        self.ready(3, pane)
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
        name = team_launch.session_name(self.cfg)
        self.assertIsNotNone(self.tmux("-f", "/dev/null", "new-session", "-ds", name, "cat"))
        self.start("ownership")
        self.assertFalse((self.root / "calls").exists())

    def test_wrong_server_or_moved_window(self):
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
        self.ready(3)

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
        self.ready(3)
        calls = self.calls()
        lead = next(call for call in calls if call[0] == cfg["meta"]["lead_panes"]["lead"])
        self.assertEqual(lead[3][1:4], ["--model", "lead-default", "-i"])
        self.assertIn([*CODEX_OPTIONS, "--model", "member-default"], [call[3][1:] for call in calls])
        self.assertIn("live", self.start())
        self.assertEqual(rows(), now)
        self.assertEqual(self.calls(), calls)
        self.tmux("kill-pane", "-t", cfg["members"]["one"]["pane"])
        self.start()
        restored = rows()
        self.assertEqual([r.split()[1:] for r in restored[-2:]], prior)
        self.assertEqual(restored[:2] + restored[3:], now[:2] + now[3:])
        self.assertNotEqual(restored[2], now[2])
        self.ready(4)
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
