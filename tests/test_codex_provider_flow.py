"""Run a selected Codex footer through the command that AEM launches. Codex and the provider are stand-ins."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from test_codex_provider import needs_toml
from test_eng import Case, eng
from store.db import folder
import team_launch

STATE = "com.openai/codex-statusline-state"
PROVIDER = r"""
import json, os, sys
with open(sys.argv[1], 'a') as log:
    print(json.dumps([os.getpid(), os.getcwd(), sys.argv[2:]]), file=log)
for count, line in enumerate(sys.stdin, 1):
    request = json.loads(line)
    if 'id' in request:
        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': {'count': count, 'got': line}}), flush=True)
"""


def snapshot(used):
    return {"thread": {"id": "00000000-0000-4000-8000-000000000001",
                       "model": {"id": "small", "display_name": "Small é", "reasoning_level": "high"},
                       "usage": {"context": {"used_tokens": used * 10, "used_percentage": used,
                                             "context_window_size": 1000}},
                       "agent": {"state": "ready"}}}


def message(method, number=None, **params):
    call = {"jsonrpc": "2.0", "method": method, "params": params}
    return json.dumps(call if number is None else {**call, "id": number}, ensure_ascii=False).encode() + b"\n"


class ProviderFlow(Case):
    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        self.log = self.root / "provider log"
        self.work = self.root / "project"
        self.work.mkdir()
        script = self.root / "footer provider.py"
        script.write_text(PROVIDER)
        self.original = [sys.executable, str(script), str(self.log), "two words", 'a "quote"']
        codex = self.root / "codex"
        codex.write_text("#!/bin/sh\nexit 1\n")
        codex.chmod(0o700)
        home = self.root / "codex home"
        home.mkdir()
        self.config = home / "config.toml"
        self.config.write_text('[tui]\nstatus_line_provider = { server = "footer", tool = "show" }\n\n'
                               f"[mcp_servers.footer]\ncommand = {json.dumps(self.original[0])}\n"
                               f"args = {json.dumps(self.original[1:])}\n")
        env = patch.dict(os.environ, HOME=self.dir, CODEX_HOME=str(home),
                         PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)

    def launched(self):
        """The provider command that the launched Codex would run. Its overrides are JSON-compatible TOML."""
        cfg = eng.team()
        cfg["members"] = {"one": dict(group="group", levels=cfg["levels"], name="worker", agent="codex")}
        argv = team_launch.command(cfg, "one")
        self.assertEqual(argv[0], str(self.root / "codex"))
        options = dict(value.split("=", 1) for flag, value in zip(argv, argv[1:]) if flag == "-c")
        found = {key: json.loads(value) for key, value in options.items() if key.startswith("mcp_servers.")}
        self.assertEqual(set(found), {"mcp_servers.footer.command", "mcp_servers.footer.args"},
                         "the launch must override just the selected provider's command and args")
        return [found["mcp_servers.footer.command"], *found["mcp_servers.footer.args"]]

    def talk(self, argv, after=lambda state: None):
        """Handshake and two reads, one at a time, as Codex does. Returns the output bytes."""
        messages = [(message("initialize", 1, protocolVersion="2025-06-18", capabilities={},
                             clientInfo={"name": "stand-in", "version": "1"}), None),
                    (message("notifications/initialized"), None)]
        for number, used in ((2, 25), (3, 40)):
            state = snapshot(used)
            messages.append((message("resources/read", number, uri="ui://footer/show", _meta={STATE: state}), state))
        output = []
        with subprocess.Popen(argv, cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            limit = threading.Timer(10, process.kill)
            limit.start()
            try:
                for line, state in messages:
                    process.stdin.write(line)
                    process.stdin.flush()
                    if "id" in json.loads(line):
                        output.append(process.stdout.readline())
                        self.assertEqual(json.loads(output[-1] or b"{}").get("result", {}).get("got"), line.decode(),
                                         "the provider must answer each request while the stream stays open")
                    if state:
                        after(state)
                process.stdin.close()
                output.append(process.stdout.read())
                self.assertEqual(process.wait(), 0)
            finally:
                limit.cancel()
                process.kill()
        return b"".join(output)

    def saved(self, state):
        file = Path(folder(), "status", "one.json")
        end = time.monotonic() + 5
        while not file.exists() or json.loads(file.read_text()) != state:
            self.assertLess(time.monotonic(), end, f"no latest snapshot in {file}")
            time.sleep(.02)

    @needs_toml
    def test_selected_footer_keeps_its_output_and_saves_the_latest_snapshot(self):
        before = self.config.read_bytes()
        wrapped = self.launched()
        self.assertEqual(wrapped[-len(self.original):], self.original)
        direct = self.talk(self.original)
        self.assertFalse(Path(folder(), "status").exists())
        self.assertEqual(self.talk(wrapped, self.saved), direct)
        runs = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([run[1:] for run in runs], [[str(self.work), self.original[3:]]] * 2)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual([p.name for p in Path(folder(), "status").iterdir()], ["one.json"])
