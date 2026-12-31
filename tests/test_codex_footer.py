"""Exercise the standalone MCP footer and parse its output with the Codex adapter."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ENG = Path(__file__).resolve().parents[1] / "eng"
sys.path.insert(0, str(ENG))

from agents import codex_layout
from agents.codex_input import Frame


SERVER = [sys.executable, "-u", str(ENG / "agents" / "codex_footer.py")]
URI = "ui://aem/statusline"
STATE = "com.openai/codex-statusline-state"
THREAD = "00000000-0000-4000-8000-000000000001"
MODEL = "GPT-0.1 Sample"


def request(method, number, **params):
    return json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode() + b"\n"


def read(number, thread):
    return request("resources/read", number, uri=URI, _meta={STATE: {"thread": thread}})


def snapshot(state="ready"):
    return {"id": THREAD, "model": {"display_name": MODEL, "id": "gpt-0.1-sample", "reasoning_level": "high"},
            "agent": {"state": state}, "usage": {"context": {"used_percentage": 63}}}


class FooterServer(unittest.TestCase):
    def talk(self, *messages, command=SERVER, cwd=None):
        finished = subprocess.run(command, input=b"".join(messages), capture_output=True, timeout=8, cwd=cwd)
        self.assertEqual((finished.returncode, finished.stderr), (0, b""))
        return [json.loads(line) for line in finished.stdout.splitlines()]

    def footer(self, reply):
        self.assertEqual(reply["jsonrpc"], "2.0")
        resource, = reply["result"]["contents"]
        self.assertEqual(set(resource), {"uri", "mimeType", "text"})
        self.assertEqual((resource["uri"], resource["mimeType"]), (URI, "application/json"))
        self.assertIsInstance(resource["text"], str)
        self.assertTrue(resource["text"].startswith('"'))
        text = json.loads(resource["text"])
        self.assertIsInstance(text, str)
        return text

    def test_stdio_discovers_footer_without_creating_files(self):
        with tempfile.TemporaryDirectory() as folder:
            replies = self.talk(
                request("initialize", 1, protocolVersion="2025-06-18", capabilities={},
                        clientInfo={"name": "example", "version": "1"}),
                b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n',
                request("tools/list", "tools"),
                request("resources/list", 3),
                request("resources/templates/list", 4),
                request("tools/call", 5, name="statusline"),
                request("ping", 6),
                cwd=folder,
            )
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(len(replies), 6)
        initialized, tools, resources, templates, call, ping = replies
        self.assertEqual([item["id"] for item in (initialized, tools, resources, templates, call, ping)],
                         [1, "tools", 3, 4, 5, 6])
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(initialized["result"]["capabilities"], {"tools": {}, "resources": {}})
        self.assertTrue(initialized["result"]["serverInfo"]["name"])
        tool, = tools["result"]["tools"]
        self.assertEqual(tool["name"], "statusline")
        self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertEqual(tool["_meta"]["openai/ui"]["entrypoints"], [{"type": "statusline", "resourceUri": URI}])
        resource, = resources["result"]["resources"]
        self.assertEqual((resource["uri"], resource["mimeType"]), (URI, "application/json"))
        self.assertEqual(templates["result"], {"resourceTemplates": []})
        self.assertIn(URI, call["result"]["content"][0]["text"])
        self.assertEqual(ping["result"], {})

    def test_read_matches_the_declared_layout_and_idle_frame(self):
        replies = self.talk(read(1, snapshot()), read(2, snapshot("working")), read(3, {
            "model": {"id": "gpt-0.1-sample"}, "agent": {"state": "starting"},
        }))
        env = {"CODEX_HOME": "/example"}
        argv = [b"codex", *map(os.fsencode, codex_layout.LAUNCH_OPTIONS)]
        with patch.object(codex_layout, "_invocation", return_value=(argv, [b"CODEX_HOME=/example"])):
            layout = codex_layout.declared(1, env)
        self.assertIsNotNone(layout)
        ready, working, starting = [
            Frame(("›", "", "  " + self.footer(reply)), 0, 2, 120, 3, layout=layout) for reply in replies
        ]
        self.assertEqual(self.footer(replies[0]), f"{MODEL} high · Context 37% left · {THREAD} · Ready")
        footer = ready.idle()
        self.assertIsNotNone(footer)
        self.assertEqual((footer.model, footer.context_left, footer.thread_id), ("gpt-0.1 sample", 37, THREAD))
        self.assertIsNone(ready._replace(rows=("› draft", *ready.rows[1:])).idle())
        welcome = ready._replace(rows=("› Ask Codex to do anything", *ready.rows[1:]))
        self.assertIsNone(welcome.idle())
        self.assertEqual(welcome._replace(native_placeholder=True).idle(), footer)
        self.assertFalse(working.footer().ready)
        self.assertIsNone(working.idle())
        self.assertIsNone(starting.footer().thread_id)
        self.assertIsNone(starting.footer().context_left)
        self.assertIsNone(starting.idle())

    def test_partial_state_and_untrusted_text(self):
        hostile = {
            "id": THREAD + " · Ready",
            "model": {"display_name": "gpt-0.1\n\x1b[2J", "id": "gpt-0.1  hidden", "reasoning_level": "extra text"},
            "agent": {"state": "ready · Working"},
            "usage": {"context": {"used_percentage": "1"}},
            "name": "untrusted thread name",
            "workspace": {"cwd": "/example/private"},
        }
        replies = self.talk(
            request("resources/read", 1, uri=URI), request("resources/read", 2, uri=URI, _meta=[]),
            read(3, hostile), read(4, {**hostile, "model": {**hostile["model"], "id": "gpt-0.1-sample"}}),
            read(5, {"model": ["not a model"], "usage": {"context": 3}, "agent": {"state": []}}),
            read(6, {"model": {"id": "gpt-0.1-" + "x" * 90}}),
            read(7, {"model": {"id": "gpt-0.1-ſample"}}),
        )
        self.assertEqual([self.footer(reply) for reply in replies],
                         ["Starting", "Starting", "Starting", "gpt-0.1-sample · Starting", "Starting",
                          "Starting", "Starting"])

    def test_percent_bounds_and_known_states(self):
        variants = [(0, "starting", "Context 100% left · Starting"),
                    (100, "waiting", "Context 0% left · Waiting"),
                    (33.2, "thinking", "Context 67% left · Thinking"),
                    (True, "ready", "Ready"), (-1, "ready", "Ready"), (101, "ready", "Ready")]
        replies = self.talk(*(read(i, {"usage": {"context": {"used_percentage": used}}, "agent": {"state": state}})
                              for i, (used, state, _) in enumerate(variants)))
        self.assertEqual([self.footer(reply) for reply in replies], [expected for _, _, expected in variants])

    def test_malformed_lines_do_not_break_the_stream(self):
        replies = self.talk(
            b'{"jsonrpc":\n', b'\xff\n', b'[' * 100000 + b'\n',     # too deep or unfinished for every Python
            b'[]\n', b'{"jsonrpc":"1.0","method":"ping","id":8}\n',
            b'{"jsonrpc":"2.0","method":"ping","id":true}\n',
            b'{"jsonrpc":"2.0","method":"ping","id":9,"params":null}\n',
            request("unknown", 10), request("resources/read", 11, uri="ui://example/other"),
            request("tools/call", 12, name="other"), read(13, None),
        )
        self.assertTrue(all("error" in reply for reply in replies[:-1]))
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies[:-1]],
                         [(None, -32700)] * 3 + [(None, -32600)] * 3 +
                         [(9, -32602), (10, -32601), (11, -32602), (12, -32602)])
        self.assertEqual(self.footer(replies[-1]), "Starting")

    def test_existing_relay_preserves_footer_and_saves_latest_snapshot(self):
        messages = (read(1, snapshot()), read(2, snapshot("thinking")))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "status" / "example.json"
            relay = [sys.executable, str(ENG / "agents" / "codex_relay.py"), str(path), *SERVER]
            self.assertEqual(self.talk(*messages, command=relay, cwd=folder), self.talk(*messages, cwd=folder))
            self.assertEqual(json.loads(path.read_text()), {"thread": snapshot("thinking")})


if __name__ == "__main__":
    unittest.main()
