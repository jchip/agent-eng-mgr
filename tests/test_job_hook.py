"""Run installed pre-tool commands beneath a real process in a private team and home."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import integration_setup as setup
from agents.claude_probe import process_started
from agents.codex_input import _executable
from engine.integration import OPTED, _place
from store import state
from store.db import transaction


def assistant():
    """A disposable assistant process. Only it can have this pid and birth."""
    request = json.load(sys.stdin)
    pid = os.getpid()
    entry = dict(pid=pid, birth=process_started(pid), image=_executable(pid), pane="%1")
    entry.update(request["entry"])
    folder = os.environ["ENG_DIR"]
    launch = dict(folder=folder, server=None, project="example", panes={request["who"]: entry})
    launch.update(request["launch"])
    Path(folder, "launch.json").write_text(json.dumps(launch))
    argv = shlex.split(request["command"])
    if request["shell"]:
        argv = ["/bin/sh", "-c", request["command"] + "; exit $?"]
    result = subprocess.run(argv, input=json.dumps(request["payload"]),
                            text=True, capture_output=True, timeout=5, check=True,
                            env={**os.environ, **request["env"]})
    if result.stderr:
        raise AssertionError(result.stderr)
    print(result.stdout)


class Hook(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), CODEX_HOME=str(self.root / "codex home"),
                         ENG_DIR=str(self.root / "team"), ENG_MEMBER="worker", ENG_LAUNCH="1" * 32)
        env.start()
        self.addCleanup(env.stop)
        self.team = Path(os.environ["ENG_DIR"])
        self.team.mkdir()
        self.meta = dict(project="example", lead=["lead"], shell_gate=["/wrapper"], job_hosting=True)
        self.cfg = dict(meta=self.meta, members={"worker": {}})
        self.opt = dict(place=_place(self.team), lead="lead", agents=["claude", "codex", "agy"])
        self.enable()
        self.commands = {}
        for agent in self.opt["agents"]:
            folder, path, _ = setup.files(agent)
            folder.mkdir(parents=True, exist_ok=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            group = "aem" if agent == "agy" else "hooks"
            mine = {"matcher": "sample", "hooks": [{"type": "command", "command": "mine"}]}
            original = {group: {"PreToolUse": [mine]}}
            path.write_text(json.dumps(original))
            setup.configure(agent, apply=True)
            self.assertEqual(setup.configure(agent, apply=True)[0], "ready")
            first, hook = json.loads(path.read_bytes())[group]["PreToolUse"]
            self.assertEqual(first, mine)
            if agent == "agy":
                self.assertEqual(hook["matcher"], "*")
            self.commands[agent] = hook["hooks"][0]["command"]
            setup.configure(agent, apply=True, restore=True)
            self.assertEqual(json.loads(path.read_bytes()), original)

    def enable(self):
        with transaction(str(self.team), None, 1) as db:
            state.value(db, OPTED, self.opt)

    def call(self, name="Bash", args=None, *, agent="claude", who="worker", payload=None,
             entry=None, launch=None, env=None, configured=None, shell=False):
        self.cfg["members"]["worker"]["agent"] = configured or agent
        self.meta["lead_agents"] = {"lead": configured or agent}
        (self.team / "team.json").write_text(json.dumps(self.cfg))
        args = {"command": "work &"} if args is None else args
        if payload is None:
            payload = dict(cwd=str(self.root), session_id="sample", hook_event_name="PreToolUse",
                           tool_name=name, tool_input=args)
            if agent == "agy":
                payload = dict(cwd=str(self.root), conversationId="sample", hookEventName="PreToolUse",
                               toolCall=dict(name=name, args=args))
        request = dict(command=self.commands[agent], payload=payload, entry=entry or {},
                       launch=launch or {}, env=env or {}, who=who, shell=shell)
        result = subprocess.run([sys.executable, __file__, "assistant"], input=json.dumps(request),
                                text=True, cwd=self.root, timeout=10, capture_output=True)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return json.loads(result.stdout)

    def denied(self, *args, **options):
        result = self.call(*args, **options)
        if options.get("agent") == "agy":
            reason = result.get("reason")
            self.assertEqual(result, dict(decision="deny", reason=reason))
        else:
            reason = result.get("hookSpecificOutput", {}).get("permissionDecisionReason")
            self.assertEqual(result, dict(hookSpecificOutput=dict(hookEventName="PreToolUse",
                             permissionDecision="deny", permissionDecisionReason=reason)))
        self.assertIn("aem job run --eta 12m --from " + options.get("who", "worker") + " -- COMMAND", reason)
        self.assertNotIn("private", reason)

    def test_background_tools(self):
        for name, args in (("Bash", dict(command="private", run_in_background=True)),
                           ("PowerShell", dict(command="private", run_in_background=True)),
                           ("Monitor", {}), ("CronCreate", {}), ("ScheduleWakeup", {}),
                           ("Loop", {}), ("Skill", {"skill": "loop"})):
            with self.subTest(name):
                self.denied(name, args)
        self.denied("exec_command", dict(cmd="private", yield_time_ms=0), agent="codex")
        self.denied("shell", dict(command=["bash", "-lc", "private &"]), agent="codex")
        self.denied("shell_command", dict(command="setsid private"), agent="codex")
        self.denied("run_command", dict(CommandLine="private", Blocking=False), agent="agy")
        self.denied("run_command", dict(CommandLine="private", WaitMsBeforeAsync=500), agent="agy")
        self.denied("run_command", dict(CommandLine="private &", WaitMsBeforeAsync=5000), agent="agy")
        self.denied("schedule", {}, agent="agy")

    def test_detaches(self):
        for cmd in ("work&", "work 2>&1 & # comment", "work & wait", "true && nohup work",
                    "env X=yes /bin/setsid work", "work; disown -h", "bash -lc 'work &'", "work\nnohup work",
                    "tmux new-window work", "tmux new-session -d -s test 'work now'",
                    "tmux -L test neww -dt :1 -- work", "tmux -S /socket new -d work",
                    "zellij run -- work", "zellij -s test action new-tab --name test -- work",
                    "zellij --session test action new-pane -- work", "tmux split-window -b work"):
            with self.subTest(cmd):
                self.denied(args={"command": cmd})

    def test_foreground_and_data(self):
        for cmd in ("true", "true && echo ok", "echo ok 2>&1 | cat", "work &>log", "work |& cat",
                    "printf '%s' 'nohup private &' \"&\" \\&", "echo hello # nohup work &",
                    "cat <<'END'\nnohup work &\nEND", "echo $((1 & 2))", "tmux list-windows", "zellij run --help",
                    "tmux new-window -d -n work", "tmux new-session -ds test", "zellij action new-tab --name work",
                    "aem job run --eta 12m -- work", "aem job run --eta 1m -- printf 'private &'"):
            with self.subTest(cmd):
                self.assertEqual(self.call(args={"command": cmd}), {})
        self.assertEqual(self.call("exec_command", dict(cmd="true", yield_time_ms=1000), agent="codex"), {})
        self.assertEqual(self.call("run_command", dict(CommandLine="true", WaitMsBeforeAsync=5000), agent="agy"), {})
        self.assertEqual(self.call("run_command", dict(CommandLine="true", Blocking=True, WaitMsBeforeAsync=0), agent="agy"), {})
        for name in ("Write", "CronList", "CronDelete", "Other", "mcp__example__monitor"):
            self.assertEqual(self.call(name), {})

    def test_no_authority(self):
        for options in (dict(entry={"pid": 1}), dict(entry={"birth": [0]}), dict(entry={"image": "other"}),
                        dict(launch={"folder": str(self.root)}), dict(launch={"project": "other"}),
                        dict(launch={"server": "other"}), dict(launch={"panes": {}}),
                        dict(who="lead"), dict(configured="codex"), dict(env={"ENG_MEMBER": "other"}),
                        dict(env={"ENG_DIR": str(self.root)}), dict(payload={}),
                        dict(payload=dict(hook_event_name="Stop", session_id="sample", tool_name="Monitor"))):
            with self.subTest(options):
                self.assertEqual(self.call(**options), {})
        os.environ["ENG_MEMBER"] = ""
        self.denied(who="lead", shell=True)
        self.assertEqual(self.call(), {})

    def test_shared_home_never_shares_consent(self):
        self.denied()
        self.team = self.root / "second"
        self.team.mkdir()
        os.environ["ENG_DIR"] = str(self.team)
        self.enable()  # Even a copy of the first team's opt-in does not count.
        self.assertEqual(self.call(), {})
        self.opt["place"] = _place(self.team)
        self.enable()
        self.denied()
        os.environ["ENG_LAUNCH"] = ""
        self.assertEqual(self.call(), {})

    def test_team_opt_in_and_gate(self):
        for field, value in (("shell_gate", []), ("shell_gate", ["wrapper"]), ("job_hosting", False),
                             ("job_hosting", "true"), ("job_hosting", None), ("shell_gate", None)):
            with self.subTest(field=field, value=value), patch.dict(self.meta):
                if value is None:
                    del self.meta[field]
                else:
                    self.meta[field] = value
                self.assertEqual(self.call(), {})
        for change in ({"agents": ["codex"]}, {"lead": "other"}, {"place": _place(self.root)}):
            with patch.dict(self.opt, change):
                self.enable()
                self.assertEqual(self.call(), {})
        self.enable()
        self.denied()
        with transaction(str(self.team), None, 1) as db:
            state.discard(db, OPTED)
        self.assertEqual(self.call(), {})


if __name__ == "__main__":
    if sys.argv[1:] == ["assistant"]:
        assistant()
    else:
        unittest.main()
