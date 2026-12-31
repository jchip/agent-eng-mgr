"""Launch only temporary stand-ins. No provider from the user's home is involved."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_team_launch import CODEX_OPTIONS, ROOT
from agents import codex_layout, codex_provider
import team_launch


SELECTED = """[tui]
status_line_provider = {server="footer", tool="show"}
[mcp_servers.other]
command = "other"
[mcp_servers.footer]
command = "provider"
"""
RELAY = str(Path(ROOT, "eng", "agents", "codex_relay.py").resolve())
FOOTER = str(Path(ROOT, "eng", "agents", "codex_footer.py").resolve())
needs_toml = unittest.skipUnless(codex_provider._reader(), "needs a trusted Python with tomllib")


class Provider(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "config.toml"
        env = patch.dict(os.environ, HOME=str(self.root), CODEX_HOME=str(self.root),
                         ENG_DIR=str(self.root), PATH=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        for name in ("codex", "claude", "agy"):
            path = self.root / name
            path.touch(mode=0o700)
        self.cfg = {"meta": {"lead": ["lead"], "lead_agents": {"lead": "codex"},
                             "model_defaults": {"codex": "sample"}, "repo": str(self.root)},
                    "members": {"one": {"agent": "codex", "name": "worker"}}}

    def command(self, who="one"):
        return team_launch.command(self.cfg, who)

    def plain(self, who="one"):
        base = [str(self.root / "codex"), *CODEX_OPTIONS, "--model", "sample"]
        return base if who == "one" else [*base, self.command(who)[-1]]

    def test_unavailable_reader_or_oversized_file(self):
        plain = self.plain()
        self.config.write_text(SELECTED)
        with patch.object(codex_provider, "_reader", return_value=None):
            self.assertEqual(self.command(), plain)
        with patch.object(codex_provider, "_reader", return_value=str(self.root / "missing")):
            self.assertEqual(self.command(), plain)

        self.config.write_text(SELECTED + "#" + "x" * (1 << 20))
        with patch.object(codex_provider, "_reader") as reader:
            self.assertEqual(self.command(), plain)
            reader.assert_not_called()

    @needs_toml
    def test_only_selected_stdio_for_lead_and_member(self):
        args = ["a b", '"quoted"', "a\\b", "🌱", "--flag", ""]
        text = SELECTED + 'cwd = "here"\nenv = {KEY="value"}\nargs = ' + json.dumps(args, ensure_ascii=False)
        for who in ("one", "lead"):
            plain = self.plain(who)
            self.config.write_text(text)
            actual = self.command(who)
            expected = ["-u", RELAY, str(self.root / "status" / (who + ".json")), "provider", *args]
            self.assertEqual(actual[1:5:2], ["-c", "-c"])
            self.assertEqual(actual[2], "mcp_servers.footer.command=" + json.dumps(sys.executable, ensure_ascii=False))
            key, value = actual[4].split("=", 1)
            self.assertEqual(key, "mcp_servers.footer.args")
            self.assertEqual(json.loads(value), expected)
            self.assertEqual([actual[0], *actual[5:]], plain)
            self.assertEqual(self.config.read_text(), text)
            self.config.unlink()

    @needs_toml
    def test_default_home_no_args_and_non_codex(self):
        del os.environ["CODEX_HOME"]
        self.config = self.root / ".codex" / "config.toml"
        self.config.parent.mkdir()
        self.config.write_text(SELECTED.replace("footer", "other-2"))
        argv = self.command()
        self.assertEqual(argv[4].split("=")[0], "mcp_servers.other-2.args")
        self.assertEqual(json.loads(argv[4].split("=", 1)[1])[-1], "provider")
        for agent in ("claude", "agy"):
            self.cfg["members"]["one"]["agent"] = agent
            self.assertNotIn("-c", self.command())

    def test_builtin_default_when_no_provider_configured(self):
        self.assertEqual(str(codex_provider.FOOTER), FOOTER)
        for text in (None, "", "[tui]\n", "[mcp_servers.other]\ncommand = 'other'\n"):
            with self.subTest(text=text):
                if text is None and self.config.exists():
                    self.config.unlink()
                elif text is not None:
                    self.config.write_text(text)
                for who in ("one", "lead"):
                    status = self.root / "status" / f"{who}.json"
                    actual = self.command(who)
                    expected = codex_provider.builtin_overrides(status)
                    self.assertEqual(len(expected), 6)
                    self.assertEqual(actual[1:7], expected)
                    self.assertEqual([actual[0], *actual[7:]], self.plain(who))

    def test_unsupported_keeps_existing_launch(self):
        plain = self.plain()
        for text in (SELECTED + "[", 'profile="a"\n' + SELECTED, SELECTED + "[profiles.a]",
                     '[tui]\nstatus_line_provider = "default"\n',
                     '[mcp_servers.aem_status]\ncommand = "other"\n',
                     '[tui]\nstatus_line_provider = {server="aem_status", tool="statusline"}\n[mcp_servers.aem_status]\ncommand = "other"\n',
                     SELECTED.replace('"footer"', '"unknown"'), SELECTED.replace('"footer"', '"x.y"').replace('.footer]', '."x.y"]'),
                     SELECTED.replace('tool="show"', 'tool=false'), SELECTED.replace('tool="show"', 'tool=""'),
                     SELECTED.replace('"provider"', '""'), SELECTED.replace('"provider"', '["x"]'),
                     SELECTED.replace('"provider"', '"codex_relay.py"'), SELECTED + 'args=["-u","dir/codex_relay.py"]',
                     SELECTED + 'enabled=false', SELECTED + 'enabled=1', SELECTED + 'url="remote"',
                     SELECTED + 'transport="http"', SELECTED + 'type="sse"', SELECTED + 'disabled_tools=["show"]',
                     SELECTED + 'enabled_tools=["other"]', SELECTED + 'enabled_tools="show"',
                     SELECTED + 'args="x"', SELECTED + 'args=[1]', SELECTED + 'args=["a;b"]',
                     SELECTED + 'args=["a\\u0000b"]', SELECTED + 'args=["#{pane_id}"]'):
            with self.subTest(text=text):
                self.config.write_text(text)
                self.assertEqual(self.command(), plain)

    @needs_toml
    def test_overrides_do_not_authorize_a_footer(self):
        self.config.write_text(SELECTED)
        argv = self.command()
        env = {key: os.environ[key] for key in ("HOME", "CODEX_HOME", "ENG_DIR")}
        entries = [os.fsencode(k + "=" + v) for k, v in env.items()]
        with patch.object(codex_layout, "_invocation", return_value=(list(map(os.fsencode, argv)), entries)):
            self.assertIsNone(codex_layout.declared(1, env))

    @needs_toml
    def test_launch_runs_provider_with_original_arguments(self):
        # Stand in for Codex applying the two overrides and a relay forwarding argv.
        (self.root / "codex").write_text(f"#!{sys.executable}\n" + """
import json, os, sys
command, args = [json.loads(arg.split("=", 1)[1]) for arg in sys.argv[2:5:2]]
os.execv(command, [command, *args])
""")
        relay = self.root / "codex_relay.py"
        relay.write_text("import os, sys\nos.execvp(sys.argv[2], sys.argv[2:])\n")
        provider = self.root / "provider"
        provider.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        provider.chmod(0o700)
        args = ["a b", "a'b", "$var", "--sample=x"]
        self.config.write_text(SELECTED + "args=" + json.dumps(args))
        with patch.object(codex_provider, "RELAY", relay):
            _, line = team_launch._program(self.cfg, "one", self.command())
        import shlex
        result = subprocess.run(shlex.split(line), cwd=self.root, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), args)
