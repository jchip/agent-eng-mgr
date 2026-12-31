"""Add one assistant from a pinned lead in a manually managed private tmux session."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from private_tmux import PrivateTmux
from test_eng import Case, ROOT, eng
from test_team_launch import CODEX_OPTIONS, PYTHON
from agents import codex_provider
from engine import lead_cache, team_add
from store.state import read, value
import lead_wake
import team_launch
import team_start
import window


LEAD = """
import json, pathlib, subprocess, sys, time
request = pathlib.Path('request')
while True:
    if request.exists():
        args = json.loads(request.read_text())
        request.unlink()
        result = subprocess.run([sys.executable, *args], capture_output=True, text=True)
        path = pathlib.Path('response.new')
        path.write_text(json.dumps([result.returncode, result.stdout, result.stderr]))
        path.replace('response')
    time.sleep(0.03)
"""

ASSISTANT = """
import json, os, sys, time
with open('calls', 'a') as out:
    print(json.dumps([os.environ['TMUX_PANE'], os.environ['ENG_MEMBER'], sys.argv[1:]]), file=out)
time.sleep(90)
"""
CODEX_SCREEN = "Example conversation\r\n› \r\n\r\ngpt-0.1-sample · Context 50% left · ? for shortcuts\x1b[2;3H"


class AddMember(Case):
    def setUp(self):
        super().setUp()
        home = patch.dict(os.environ, HOME=self.dir)
        home.start()
        self.addCleanup(home.stop)
        os.environ.pop("CODEX_HOME", None)          # the launch reads the Codex settings of this home only
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        self.program = str(Path(ROOT, "eng", "eng.py"))
        self.socket = str(self.root / "socket")
        self.cfg = {"meta": {"tmux": self.socket}}
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            for name in ("agy", "claude", "codex"):
                fake = self.root / name
                fake.write_text(f"#!{PYTHON}\n" + ASSISTANT)
                fake.chmod(0o700)
            lead = self.root / "lead.py"
            lead.write_text(LEAD)
            self.server = PrivateTmux(socket=self.socket, env=dict(HOME=self.dir, ZDOTDIR=None, TMUX_TMPDIR=self.dir,
                                                             PATH=os.environ["PATH"]))
            self.addCleanup(self.server.close)
            self.session("-ds", "current", "-n", "lead", "-c", self.dir,
                      sys.executable, str(lead))
            self.tmux("new-window", "-d", "-t", "current:", "-n", "spare", "cat")
            self.tmux("new-window", "-d", "-t", "current:", "-n", "other", "cat")
        self.assertEqual(self.tmux("display-message", "-p", "#{pid}").strip(), str(self.server.pid))
        self.caller = self.tmux("display-message", "-pt", "current:lead", "#{pane_id}").strip()
        self.spare = self.tmux("display-message", "-pt", "current:spare", "#{pane_id}").strip()
        cfg = eng.team()
        cfg["meta"].update(repo=self.dir, tmux=self.socket, lead_panes={"lead": self.caller})
        other = self.tmux("display-message", "-pt", "current:other", "#{pane_id}").strip()
        cfg["members"] = {"one": dict(name="one", levels=["low"], group="workers", pane=self.spare),
                          "two": dict(name="two", levels=["medium"], group="review", pane=other, agent="codex")}
        eng.config("lead", json.dumps(cfg))

    def tmux(self, *args):
        result = window.tmux(self.cfg, *args)
        self.assertIsNotNone(result, args)
        return result

    def session(self, *args):
        """A new session on the owned server only. Production's tmux call would start a replacement for an ended one."""
        self.server.run("new-session", *args)

    def calls(self, count, folder=None):
        """A verified process may not have run its first line yet, so wait for its call."""
        log, end = (folder or self.root) / "calls", time.monotonic() + 10
        while len(rows := log.read_text().splitlines() if log.exists() else []) < count:
            self.assertLess(time.monotonic(), end, "a stand-in did not record its call")
            time.sleep(0.03)
        self.assertEqual(len(rows), count)
        return [json.loads(row) for row in rows]

    def request(self, *args, command=None, team_dir=None):
        command = command or [self.program]
        request = self.root / "request.new"
        request.write_text(json.dumps([*command, "team", "add", *args, "--dir", team_dir or self.team]))
        request.replace(self.root / "request")
        response = self.root / "response"
        end = time.monotonic() + 45
        while not response.exists():
            self.assertLess(time.monotonic(), end, "lead did not finish the command")
            time.sleep(0.03)
        result = json.loads(response.read_text())
        response.unlink()
        return result

    def add_assistant(self, *args, command=None):
        return self.request("helper", "--agent", "agy", "--model", "sample", *args, command=command)

    def panes(self):
        return self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid} #{window_index} #{window_name} #{window_active}").splitlines()

    def driver(self, body):
        file = self.root / "driver.py"
        file.write_text(f"import sys\nsys.path.insert(0, {str(Path(ROOT, 'eng'))!r})\nimport eng\n" + body)
        return [str(file)]

    def codex_lead(self, marker="", screen=CODEX_SCREEN):
        command = (sys.executable, "-c", f"import time; print({screen!r}, end='', flush=True); time.sleep(90)")
        pane = self.tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "current:", "-n", "agent-lead",
                         "/usr/bin/env", "ENG_MEMBER=" + marker, *command).strip()
        cfg = eng.team(raw=True)
        cfg["meta"].update(lead_panes={"lead": pane}, lead_agents={"lead": "codex"})
        eng.config("lead", json.dumps(cfg))
        limit = time.monotonic() + 5
        while "›" not in self.tmux("capture-pane", "-p", "-t", pane):
            self.assertLess(time.monotonic(), limit, "fake lead did not draw its composer")
            time.sleep(0.03)
        with eng.data() as db:
            value(db, "mode", "live")
        lead_cache.observe_round(eng.data, eng.team(), window.server, window.seats, lead_wake._observe, time.time())
        with eng.data() as db:
            episode = read(db, "lead_cache_episodes")["lead"]
        self.assertEqual(episode["pin"][1], pane)
        return pane, episode, command

    def detached(self, pane, *args, tmux=None, env_pane="%99999", marker=None, from_lead=True, command=None):
        if tmux is None:
            address = self.tmux("display-message", "-pt", self.caller, "#{socket_path},#{pid},#{session_id}")
            tmux = address.strip().replace("$", "")
        env = {**os.environ, "TMUX": tmux, "TMUX_PANE": env_pane,
               "PATH": str(self.root) + os.pathsep + os.environ["PATH"]}
        if marker is not None:
            env["ENG_MEMBER"] = marker
        else:
            env.pop("ENG_MEMBER", None)
        return subprocess.run([sys.executable, *(command or [self.program]), "team", "add", "helper", "--agent", "agy",
                               "--model", "sample", "--lead-pane", pane, "--dir", self.team,
                               *(["--from", "lead"] if from_lead else []), *args],
                              capture_output=True, text=True, timeout=45, env=env)

    def delayed_shell(self, setup):
        self.tmux("set-option", "-t", "current", "default-shell", "/bin/zsh")
        self.tmux("set-environment", "-t", "current", "ZDOTDIR", str(self.root))
        (self.root / ".zshrc").write_text("unset HISTFILE\nPROMPT='❯ '\n" + setup + "\n")

    @unittest.skipUnless(Path("/bin/zsh").exists(), "needs zsh")
    def test_five_second_prompt_and_history(self):
        self.delayed_shell("sleep 5")
        before = time.monotonic()
        code, _, err = self.add_assistant("--apply")
        self.assertEqual(code, 0, err)
        self.assertGreaterEqual(time.monotonic() - before, 5)
        pane = self.calls(1)[0][0]
        parent = team_launch.records()["panes"]["helper"]["shell"]
        self.tmux("send-keys", "-t", pane, "C-c")
        end = time.monotonic() + 5
        while team_launch.shell.foreground(parent["pid"]) != parent["pid"]:
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        self.tmux("send-keys", "-t", pane, "Up")
        while "--model sample" not in self.tmux("capture-pane", "-pJt", pane):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        self.assertEqual(team_launch.identity(team_launch.panes(self.cfg)[-1]), parent)

    def short_wait(self):
        return self.driver("import os\nos.environ['ENG_PROMPT_TIMEOUT'] = '0.3'\neng.main(sys.argv[1:])\n")

    @unittest.skipUnless(Path("/bin/zsh").exists(), "needs zsh")
    def test_detached_prompt_timeout_reuses_only_the_original_shell(self):
        pane, _, _ = self.codex_lead()
        self.delayed_shell("while [[ ! -f ready ]]; do sleep .1; done")
        first = self.detached(pane, "--apply", command=self.short_wait())
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("retry", first.stderr)
        opened = self.panes()
        waiting = team_launch.records()["additions"]["helper"]["waiting"]
        self.assertEqual(waiting["shell"], team_launch.identity(team_launch.panes(self.cfg)[-1]))
        self.assertNotIn("helper", eng.team()["members"])
        (self.root / "ready").touch()
        preview = self.detached(pane)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertFalse((self.root / "calls").exists())
        result = self.detached(pane, "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.panes(), opened)
        state = team_launch.records()
        self.assertNotIn("waiting", state["additions"]["helper"])
        self.assertEqual(state["panes"]["helper"]["shell"], waiting["shell"])
        self.assertEqual(self.calls(1)[0][0], waiting["shell"]["pane"])

    def local_add(self):
        here = next(r for r in team_launch.panes(self.cfg) if r[4] == self.caller)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]), \
                patch.object(team_add, "_caller", return_value=(here, {}, {})):
            return team_start.add_member(eng.team, eng.data, eng.write, "lead", "helper", "agy", "sample", apply=True)

    def test_final_timeout_removes_only_an_unchanged_empty_shell(self):
        before = self.panes()
        original = team_launch._prompt

        def timeout(*args, **kwargs):
            waiting = team_launch.records()["additions"]["helper"]["waiting"]
            self.assertEqual(waiting["shell"], args[3])
            original(*args, **kwargs)  # the shell becomes verifiably empty at the timeout boundary
            raise team_launch.PromptTimeout("test timeout")

        with patch.object(team_launch, "_prompt", timeout):
            self.no("retry", self.local_add)
            self.assertEqual(self.panes()[:-1], before)
            self.no("final launch failure.*removed", self.local_add)
        self.assertEqual(self.panes(), before)
        self.assertNotIn("helper", team_launch.records()["additions"])
        self.assertNotIn("helper", eng.team()["members"])
        self.assertFalse((self.root / "calls").exists())

    def test_final_failure_keeps_draft_and_never_replays(self):
        def refuse(cfg, state, row, *args):
            self.tmux("send-keys", "-t", row[4], "-l", "draft > ")
            raise eng.No("refused")

        with patch.object(team_launch, "_type", refuse):
            self.no("final launch failure.*left", self.local_add)
        panes = self.panes()
        pane = panes[-1].split()[0]
        self.assertTrue(self.tmux("capture-pane", "-pt", pane).rstrip().endswith("draft >"))
        self.tmux("send-keys", "-t", pane, "C-u")
        self.no("cannot recover", self.local_add)
        self.assertEqual(self.panes(), panes)
        self.assertFalse((self.root / "calls").exists())

    def test_waiting_shell_refuses_stale_ownership_or_another_pane(self):
        with patch.object(team_launch, "_prompt", side_effect=team_launch.PromptTimeout("timeout")):
            self.no("retry", self.local_add)
        state = team_launch.records()
        waiting = state["additions"]["helper"]["waiting"]
        pane = waiting["shell"]["pane"]
        before = self.panes()
        for obj, key, wrong in ((waiting["shell"], "birth", [0, 0]), (waiting["shell"], "window", "@99"),
                                (waiting, "token", "0" * 32), (waiting, "caller", []),
                                (waiting, "repo", ""), (waiting, "phase", "submitting"),
                                (state, "session", ["1", "2", "$9"])):
            with self.subTest(key=key), patch.dict(obj, {key: wrong}):
                team_launch.save(state)
                self.no("waiting|outside", self.local_add)
                self.assertEqual(self.panes(), before)
        team_launch.save(state)
        self.tmux("split-window", "-dt", pane, "cat")
        split = self.panes()
        self.no("cannot recover", self.local_add)
        self.assertEqual(self.panes(), split)
        self.assertFalse((self.root / "calls").exists())

    @unittest.skipUnless(Path("/bin/zsh").exists(), "needs zsh")
    def test_second_real_timeout_preserves_running_job(self):
        self.delayed_shell("sleep 90")
        with patch.dict(os.environ, ENG_PROMPT_TIMEOUT=".3"):
            self.no("retry", self.local_add)
            opened = self.panes()
            pane = opened[-1].split()[0]
            self.no("final launch failure.*left", self.local_add)
        self.assertEqual(self.panes(), opened)
        self.assertEqual(self.tmux("display-message", "-pt", pane, "#{pane_current_command}").strip(), "sleep")
        self.assertFalse((self.root / "calls").exists())

    def test_cleanup_checks_the_title_at_removal(self):
        run = window.tmux

        def rename(cfg, *args):
            if args[0] == "if-shell" and "kill-pane" in args[-2]:
                self.assertIsNotNone(run(cfg, "rename-window", "-t", args[3], "other-title"))
            return run(cfg, *args)

        with patch.object(window, "tmux", rename), patch.object(team_launch, "_type", side_effect=eng.No("refused")):
            self.no("final launch failure.*left", self.local_add)
        self.assertIn("other-title", self.panes()[-1])
        self.assertFalse((self.root / "calls").exists())

    def test_final_failure_never_removes_a_replacement_process(self):
        def replace(cfg, state, row, *args):
            self.tmux("respawn-pane", "-kt", row[4], "cat")
            raise eng.No("refused")

        with patch.object(team_launch, "_type", replace):
            self.no("final launch failure.*left", self.local_add)
        pane = self.panes()[-1].split()[0]
        self.no("cannot recover", self.local_add)
        self.assertEqual(self.tmux("display-message", "-pt", pane, "#{pane_current_command}").strip(), "cat")
        self.assertFalse((self.root / "calls").exists())

    def test_preview_apply_and_retry_preserve_the_manual_team(self):
        file = Path(self.team, "team.json")
        before = file.read_bytes()
        db = Path(self.team, "eng.db").read_bytes()
        panes = self.panes()
        code, out, err = self.add_assistant()
        self.assertEqual(code, 0, err)
        self.assertIn("PLAN", out)
        self.assertEqual(file.read_bytes(), before)
        self.assertEqual(Path(self.team, "eng.db").read_bytes(), db)
        self.assertEqual(self.panes(), panes)
        self.assertFalse(Path(self.team, "launch.json").exists())

        code, out, err = self.add_assistant("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("helper", out)
        actual = json.loads(file.read_text())
        member = actual["members"].pop("helper")
        self.assertEqual(actual, json.loads(before))
        self.assertEqual(self.panes()[:len(panes)], panes)
        self.assertTrue(team_launch.owned(eng.team(), "helper", member["pane"]))
        self.assertEqual(team_launch.records()["panes"]["helper"]["image"], PYTHON)
        self.assertEqual((self.root / "agy").read_text().splitlines()[0], "#!" + PYTHON)
        self.assertEqual((member["levels"], member["group"], member["agent"], member["model"]),
                         (["low"], "workers", "agy", "sample"))
        self.assertTrue(member["manage_context"])
        self.assertEqual(member["send"], member["answer_send"])
        self.assertEqual(member["send"][1:], [str(Path(ROOT, "eng", "type_line.py")), "--dir", str(Path(self.team).resolve()),
                                              "--from", "helper", "--prompt", ">"])
        self.assertEqual(self.calls(1), [[member["pane"], "helper", ["--model", "sample"]]])
        refused = subprocess.run(member["send"], input="ordinary draft\n", capture_output=True, text=True, timeout=10)
        self.assertEqual(refused.returncode, 6, refused.stdout + refused.stderr)
        code, out, err = self.add_assistant("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("already", out)
        self.assertEqual(len(self.panes()), len(panes) + 1)
        code, _, err = self.request("helper", "--agent", "agy", "--model", "different", "--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("different launch request", err)
        self.assertEqual(len(self.panes()), len(panes) + 1)

    def test_unrelated_name_and_spoofed_lead_are_refused(self):
        self.tmux("new-window", "-d", "-t", "current:", "-n", "helper", "cat")
        panes = self.panes()
        code, _, err = self.add_assistant("--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("helper", err)
        self.assertEqual(self.panes(), panes)
        address = self.tmux("display-message", "-pt", self.caller, "#{socket_path},#{pid},#{session_id}").strip()
        env = {**os.environ, "TMUX": address.replace("$", ""), "TMUX_PANE": self.caller,
               "PATH": str(self.root) + os.pathsep + os.environ["PATH"]}
        spoofed = subprocess.run([sys.executable, self.program, "team", "add", "different", "--agent", "agy",
                                  "--model", "sample", "--apply", "--from", "lead", "--dir", self.team],
                                 capture_output=True, text=True, env=env, timeout=10)
        self.assertNotEqual(spoofed.returncode, 0)
        self.assertIn("caller", spoofed.stderr)
        self.assertEqual(self.panes(), panes)

    def test_retry_after_interruption_on_either_side_of_ownership_record(self):
        panes = self.panes()
        for member, failed in (("first", "team_launch._record"), ("second", "eng.write")):
            with self.subTest(failed=failed):
                args = (member, "--agent", "agy", "--model", "sample", "--apply")
                driver = self.driver(f"from unittest.mock import patch\n"
                                     f"with patch({failed!r}, side_effect=OSError('sample interruption')):\n"
                                     "    eng.main(sys.argv[1:])\n")
                code, _, err = self.request(*args, command=driver)
                self.assertNotEqual(code, 0)
                self.assertIn("sample interruption", err)
                self.assertNotIn(member, eng.team()["members"])
                opened = self.panes()
                self.assertEqual(opened[:-1], panes)
                code, _, err = self.request(*args)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.panes(), opened)
                self.assertEqual(eng.team()["members"][member]["pane"], opened[-1].split()[0])
                panes = opened
        self.calls(2)

    def test_invalid_arguments_a_different_lead_and_a_stale_pin_leave_no_window(self):
        panes = self.panes()
        for arguments, reason in (
            (("bad name", "--agent", "agy", "--model", "sample"), "invalid member"),
            (("helper", "--agent", "agy", "--model", "bad;model"), "invalid or reserved model"),
            (("helper", "--agent", "agy", "--model", "codex-auto-review"), "invalid or reserved model"),
            (("helper", "--model", "sample"), "needs MEMBER"),
            (("helper", "--agent", "agy", "--model", "sample", "--count", "1"), "needs MEMBER"),
            (("one", "--agent", "agy", "--model", "sample"), "already a member"),
            (("workers", "--agent", "agy", "--model", "sample"), "already a team name"),
            (("helper", "--agent", "agy", "--model", "sample", "--from", "one"), "only lead"),
        ):
            with self.subTest(arguments=arguments):
                code, _, err = self.request(*arguments, "--apply")
                self.assertNotEqual(code, 0)
                self.assertIn(reason, err)
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": self.spare}
        cfg["members"]["one"].pop("pane")
        with patch.dict(os.environ):
            other = self.new_team("other")
            eng.config("lead", json.dumps(cfg))
        code, _, err = self.request("helper", "--agent", "agy", "--model", "sample", "--apply", "--from", "lead",
                                    team_dir=other)
        self.assertNotEqual(code, 0)
        self.assertIn("pinned lead pane", err)
        with eng.data() as db:
            eng.loop.value(db, "tmux", ["0", "0"])
        code, _, err = self.add_assistant("--apply")
        self.assertNotEqual(code, 0)
        self.assertIn("recorded team server", err)
        self.assertEqual(self.panes(), panes)
        self.assertFalse(Path(self.team, "launch.json").exists())

    def test_a_registered_adapter_supplies_its_launch_and_sender(self):
        driver = self.driver("from dataclasses import replace\n"
                             "from agents.adapters import ADAPTERS\n"
                             "from domain.assistants import PROFILES\n"
                             "PROFILES['sample'] = replace(PROFILES['agy'], name='sample')\n"
                             "ADAPTERS['sample'] = replace(ADAPTERS['agy'], profile=PROFILES['sample'])\n"
                             "eng.main(sys.argv[1:])\n")
        code, _, err = self.request("helper", "--agent", "sample", "--model", "sample", "--apply", command=driver)
        self.assertEqual(code, 0, err)
        member = json.loads(Path(self.team, "team.json").read_text())["members"]["helper"]
        self.assertEqual(member["agent"], "sample")
        self.assertEqual(member["send"][-2:], ["--prompt", ">"])

    def test_native_and_codex_launch_and_empty_roster_defaults(self):
        cfg = eng.team()
        cfg["members"] = {}
        eng.config("lead", json.dumps(cfg))
        code, _, err = self.request("native", "--agent", "claude", "--model", "sample", "--apply")
        self.assertEqual(code, 0, err)
        native = eng.team()["members"]["native"]
        self.assertTrue(native["manage_context"])
        self.assertNotIn("send", native)
        self.assertEqual((native["group"], native["levels"]), ("workers", cfg["levels"]))
        self.calls(1)

        code, _, err = self.request("external", "--agent", "codex", "--model", "sample", "--apply")
        self.assertEqual(code, 0, err)
        external = eng.team()["members"]["external"]
        self.assertEqual(external["send"], external["answer_send"])
        self.assertTrue(external["manage_context"])
        self.assertEqual(external["send"][1], str(Path(ROOT, "eng", "agents", "codex_input.py")))
        builtin = codex_provider.builtin_overrides(Path(self.team).resolve() / "status" / "external.json")
        calls = [[native["pane"], "native", ["--name", native["name"], "--model", "sample"]],
                 [external["pane"], "external", [*builtin, *CODEX_OPTIONS, "--model", "sample"]]]
        self.assertEqual(self.calls(2), calls)

        (self.root / ".codex").mkdir()
        (self.root / ".codex" / "config.toml").write_text("[mcp_servers.aem_status]\ncommand = 'sample'\n")
        code, _, err = self.request("legacy", "--agent", "codex", "--model", "sample", "--apply")
        self.assertEqual(code, 0, err)
        legacy = eng.team()["members"]["legacy"]
        self.assertEqual(self.calls(3), [*calls, [legacy["pane"], "legacy", [*CODEX_OPTIONS, "--model", "sample"]]])

    def test_existing_settings_and_quoted_project_directory_are_preserved(self):
        project = self.root / "sample's project"
        project.mkdir()
        cfg = eng.team(raw=True)
        cfg["meta"]["repo"] = str(project)
        cfg["members"]["two"]["model"] = "sample"
        settings = Path(self.team, "team.json")
        settings.write_text(json.dumps(cfg))
        code, _, err = self.add_assistant("--apply")
        self.assertEqual(code, 0, err)
        actual = json.loads(settings.read_text())
        member = actual["members"].pop("helper")
        self.assertEqual(actual, cfg)
        self.assertEqual(self.calls(1, project), [[member["pane"], "helper", ["--model", "sample"]]])

    def test_tmux_rechecks_the_target_at_window_creation(self):
        panes = self.panes()
        original = ("import team_launch\nfrom unittest.mock import patch\n"
                    "real = team_launch._new_window\n")
        stale = self.driver(original + "def changed(cfg, caller, argv, names):\n"
                            "    caller = caller[:5] + ['0'] + caller[6:]\n"
                            "    return real(cfg, caller, argv, names)\n"
                            "with patch.object(team_launch, '_new_window', changed):\n"
                            "    eng.main(sys.argv[1:])\n")
        code, _, err = self.add_assistant("--apply", command=stale)
        self.assertNotEqual(code, 0)
        self.assertIn("changed before launch", err)
        self.assertEqual(self.panes(), panes)

        late_window = self.driver(original + "def changed(cfg, caller, argv, names):\n"
                                  "    team_launch.window.tmux(cfg, 'new-window', '-d', '-t', caller[2] + ':', '-n', 'helper', 'cat')\n"
                                  "    return real(cfg, caller, argv, names)\n"
                                  "with patch.object(team_launch, '_new_window', changed):\n"
                                  "    eng.main(sys.argv[1:])\n")
        code, _, err = self.add_assistant("--apply", command=late_window)
        self.assertNotEqual(code, 0)
        self.assertIn("changed before launch", err)
        self.assertEqual(self.panes()[:-1], panes)
        self.assertFalse((self.root / "calls").exists())
        self.assertNotIn("helper", eng.team()["members"])

    def test_detached_preview_and_apply_with_a_stale_environment_pane(self):
        busy = CODEX_SCREEN.replace("Example conversation", "Working (1s · esc to interrupt)")
        pane, episode, _ = self.codex_lead(screen=busy)
        self.assertEqual(episode["state"], "busy")
        before = self.panes()
        result = self.detached(pane)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PLAN", result.stdout)
        self.assertEqual(self.panes(), before)
        with eng.data() as db:
            value(db, "lead_cache_episodes", {"lead": {k: v for k, v in episode.items() if k != "agent"}})
        result = self.detached(pane, "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.panes()[:-1], before)
        new = eng.team()["members"]["helper"]["pane"]
        self.assertEqual(self.panes()[-1].split()[0], new)

    def test_detached_requires_explicit_lead_and_matching_env_server_and_session(self):
        pane, _, _ = self.codex_lead()
        before = self.panes()
        addr = self.tmux("display-message", "-pt", pane, "#{socket_path},#{pid},#{session_id}")
        socket, pid, session = addr.strip().replace("$", "").rsplit(",", 2)
        for options, reason in (
            ({"from_lead": False}, "--from LEAD"), ({"tmux": ""}, "caller identity"),
            ({"tmux": f"{socket},0,{session}"}, "caller pane, server or session"),
            ({"tmux": f"{socket},{pid},999"}, "caller pane, server or session"),
            ({"tmux": f"{socket}-other,{pid},{session}"}, "caller socket"),
            ({"env_pane": self.spare}, "live caller pane"),
            ({"marker": "one"}, "member identity"),
        ):
            with self.subTest(options=options):
                result = self.detached(pane, "--apply", **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
        wrong = self.detached(self.spare, "--apply")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("configured lead pane", wrong.stderr)
        wrong = self.detached(pane, "--apply", "--from", "one")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("only lead", wrong.stderr)
        wrong = subprocess.run([sys.executable, self.program, "team", "back", "--lead-pane", pane, "--dir", self.team],
                               capture_output=True, text=True, timeout=10)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("only for aem team add", wrong.stderr)
        self.assertEqual(self.panes(), before)

    def test_detached_rejects_missing_or_changed_lead_identity(self):
        pane, episode, command = self.codex_lead()
        bad_birth = {**episode, "pin": [*episode["pin"][:3], "0", episode["pin"][4]]}
        for saved in ({}, {"lead": bad_birth}, {"lead": {**episode, "agent": "agy"}}):
            with self.subTest(saved=saved):
                with eng.data() as db:
                    value(db, "lead_cache_episodes", saved)
                result = self.detached(pane, "--apply")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("lead cache pin", result.stderr)
        with eng.data() as db:
            value(db, "lead_cache_episodes", {"lead": episode})
        self.tmux("respawn-pane", "-k", "-t", pane, *command)
        result = self.detached(pane, "--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lead cache pin", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_detached_rejects_a_member_marker_and_linked_windows(self):
        pane, _, _ = self.codex_lead(marker="one")
        result = self.detached(pane, "--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("identifies a member", result.stderr)
        pane, _, _ = self.codex_lead()
        self.session("-ds", "linked", "cat")
        self.tmux("link-window", "-s", "current:spare", "-t", "linked:")
        result = self.detached(pane, "--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("shared or ambiguous windows", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_explicit_target_cannot_override_the_actual_callers_pane(self):
        pane, _, _ = self.codex_lead()
        driver = self.driver("import os\nos.environ['TMUX_PANE'] = '%99999'\neng.main(sys.argv[1:])\n")
        code, _, err = self.add_assistant("--apply", "--lead-pane", pane, "--from", "lead", command=driver)
        self.assertNotEqual(code, 0)
        self.assertIn("live caller pane", err)
        self.assertFalse((self.root / "calls").exists())

    def test_detached_rejects_a_different_fresh_assistant(self):
        pane, _, _ = self.codex_lead()
        driver = self.driver("import lead_wake\nfrom unittest.mock import patch\n"
                             "real = lead_wake._observe\n"
                             "def changed(*args):\n"
                             "    return dict(real(*args), agent='agy')\n"
                             "with patch.object(lead_wake, '_observe', changed):\n"
                             "    eng.main(sys.argv[1:])\n")
        result = self.detached(pane, "--apply", command=driver)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fresh lead observation", result.stderr)
        self.assertFalse((self.root / "calls").exists())

    def test_detached_rechecks_fresh_observation_before_starting(self):
        pane, _, _ = self.codex_lead()
        driver = self.driver("import lead_wake\nfrom unittest.mock import patch\n"
                             "real = lead_wake._observe\n"
                             "observations = []\n"
                             "def changed(*args):\n"
                             "    if observations:\n"
                             "        return None\n"
                             "    observations.append(True)\n"
                             "    return real(*args)\n"
                             "with patch.object(lead_wake, '_observe', changed):\n"
                             "    eng.main(sys.argv[1:])\n")
        result = self.detached(pane, "--apply", command=driver)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fresh lead observation", result.stderr)
        self.assertFalse((self.root / "calls").exists())
        self.assertFalse(Path(self.team, "launch.json").exists())

    def test_a_fixture_session_never_starts_a_replacement_server(self):
        self.addCleanup(window.tmux, self.cfg, "kill-server")       # ends a replacement if this test fails
        for end in (lambda: self.server.run("kill-server"), self.server.close):
            end()
            with self.assertRaises((OSError, RuntimeError, subprocess.CalledProcessError)):
                self.session("-d", "cat")
            self.assertIsNone(self.server.answers())

    def test_detached_refuses_a_window_link_created_at_launch(self):
        pane, _, _ = self.codex_lead()
        self.session("-ds", "linked", "cat")
        driver = self.driver("import team_launch\nfrom unittest.mock import patch\n"
                             "real = team_launch._new_window\n"
                             "def linked(cfg, caller, argv, names):\n"
                             "    team_launch.window.tmux(cfg, 'link-window', '-s', 'current:spare', '-t', 'linked:')\n"
                             "    return real(cfg, caller, argv, names)\n"
                             "with patch.object(team_launch, '_new_window', linked):\n"
                             "    eng.main(sys.argv[1:])\n")
        result = self.detached(pane, "--apply", command=driver)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed before launch", result.stderr)
        self.assertFalse((self.root / "calls").exists())
        self.assertNotIn("helper", eng.team()["members"])


class PromptWait(unittest.TestCase):
    def test_timeout_is_positive_finite_seconds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(team_launch.prompt_timeout(), 30)
            for bad in ("", "0", "-1", "nan", "inf", "none"):
                os.environ["ENG_PROMPT_TIMEOUT"] = bad
                with self.assertRaisesRegex(eng.No, "ENG_PROMPT_TIMEOUT"):
                    team_launch.prompt_timeout()

    def test_wait_uses_elapsed_time_and_stops_on_changed_identity(self):
        parent = {"pid": 1}
        driver = unittest.mock.Mock()
        driver.prompt.return_value = None
        with patch.dict(os.environ, ENG_PROMPT_TIMEOUT="7.5"), patch.object(team_launch, "same_session", return_value=True), \
                patch.object(team_launch, "identity", return_value=parent) as check, \
                patch.object(team_launch.time, "monotonic", side_effect=[1, 8.4, 8.5, 9]), patch.object(team_launch.time, "sleep") as sleep:
            with self.assertRaises(team_launch.PromptTimeout):
                team_launch._prompt({}, {}, [], parent, driver, initial=True)
            sleep.assert_called_once()
            self.assertAlmostEqual(sleep.call_args.args[0], .1)
            self.assertEqual(check.call_count, 2)
            check.return_value = None
            with self.assertRaisesRegex(eng.No, "identity changed"):
                team_launch._prompt({}, {}, [], parent, driver, initial=True)
            self.assertEqual(driver.prompt.call_count, 2)
