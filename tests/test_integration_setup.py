"""Set up made-up assistants in a temporary home. No real settings, assistant or team."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import integration_setup as setup

HOOKS = {"claude": ".claude/settings.json", "codex": "codex home/hooks.json", "agy": ".gemini/config/hooks.json"}
LINES = {"claude": ".claude/settings.json", "agy": ".gemini/antigravity-cli/settings.json"}
EVENTS = {"claude": ["SessionStart", "UserPromptSubmit", "Stop"], "codex": ["SessionStart", "UserPromptSubmit", "Stop"],
          "agy": ["SessionStart", "PreInvocation", "Stop"]}


class Integration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        for folder in (".claude", "codex home", ".codex", ".gemini/antigravity-cli"):
            (self.home / folder).mkdir(parents=True)
        self.script = self.checkout("it's one")
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home / "codex home")}),
                      mock.patch.object(setup, "LIFECYCLE", self.script)):
            patch.start()
            self.addCleanup(patch.stop)

    def checkout(self, name):
        script = self.home / name / "eng/agents/lifecycle.py"
        script.parent.mkdir(parents=True)
        script.touch()
        return script

    def write(self, file, data):
        path = self.home / file
        path.parent.mkdir(exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")

    def load(self, file):
        return json.loads((self.home / file).read_text(encoding="utf-8"))

    def tree(self):
        return {str(p): p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}

    def state(self, *args, **options):
        return setup.configure(*args, **options)[0]

    def test_only_a_line_without_the_default_replaces_the_agy_footer(self):
        file = LINES["agy"]
        self.assertIsNone(setup.replaced_footer("agy"))
        for line, found in (({"command": "mine"}, True), ({"command": "mine", "stack_with_default": False}, True),
                            ({"command": "mine", "stack_with_default": True}, False), ({"command": "mine", "enabled": False}, False),
                            ({"command": ""}, False), ("odd", False)):
            with self.subTest(line):
                self.write(file, {"statusLine": line})
                before = self.tree()
                self.assertEqual(setup.replaced_footer("agy"), self.home / file if found else None)
                self.assertEqual(self.tree(), before)
        for line, found in ((None, False), ({"command": "mine"}, True)):        # after AEM's own wrapper
            self.write(file, {"statusLine": line} if line else {})
            setup.configure("agy", apply=True)
            self.assertEqual(bool(setup.replaced_footer("agy")), found)
        self.write(LINES["claude"], {"statusLine": {"command": "mine"}})
        self.assertIsNone(setup.replaced_footer("claude"))

    def refused(self, agent, restore=False):
        before = self.tree()
        for apply in (False, True):
            with self.assertRaises((ValueError, OSError)):
                setup.configure(agent, apply=apply, restore=restore)
        self.assertEqual(self.tree(), before)

    def entry(self, agent, command=None):
        hook = {"type": "command", "command": command or shlex.join(["python3", str(self.script), agent])}
        return hook if agent == "agy" else {"hooks": [hook]}

    def group(self, agent):
        return self.load(HOOKS[agent])["aem" if agent == "agy" else "hooks"]

    def test_fresh_install_and_restore(self):
        for agent in HOOKS:
            with self.subTest(agent=agent):
                before = self.tree()
                self.assertEqual(setup.configure(agent, restore=True), ("absent", 0.0))
                self.assertEqual(setup.configure(agent), ("change", 0.0))
                self.assertEqual(self.tree(), before)
                state, changed = setup.configure(agent, apply=True)
                self.assertEqual(state, "changed")
                self.assertEqual(changed, max((self.home / f[agent]).stat().st_mtime for f in (HOOKS, LINES) if agent in f))
                job = self.entry(agent, shlex.join(["python3", str(setup.JOB_HOOK), agent]))
                if agent == "agy":
                    job = {"matcher": "*", "hooks": [job]}
                expected = {event: [self.entry(agent)] for event in EVENTS[agent]}
                self.assertEqual(self.group(agent), {**expected, "PreToolUse": [job]})
                if agent in LINES:
                    self.assertIn("/eng/agents/statusline.py", self.load(LINES[agent])["statusLine"]["command"])
                self.assertEqual((self.home / HOOKS[agent]).stat().st_mode & 0o777, 0o600)
                once = self.tree()
                self.assertEqual(self.state(agent), "ready")
                self.assertEqual(self.state(agent, apply=True), "ready")
                self.assertEqual(self.state(agent, restore=True), "change")
                self.assertEqual(self.tree(), once)
                self.assertEqual(self.state(agent, apply=True, restore=True), "changed")
                self.assertEqual(self.load(HOOKS[agent]), {})
                self.assertEqual(self.state(agent, apply=True, restore=True), "absent")
        self.assertFalse((self.home / ".codex/hooks.json").exists())
        self.assertFalse((self.home / "codex home/config.toml").exists())

    def test_other_settings_come_back_exactly(self):
        for agent in HOOKS:
            with self.subTest(agent=agent):
                own = f"python3 /mine/tool.py {agent}"
                mine = {"Stop": [self.entry(agent, own)], "Other": []}
                data = {"aem": mine, "more": {"Stop": []}} if agent == "agy" else {"hooks": mine, "more": ["é", None]}
                if agent in LINES:
                    self.write(LINES[agent], {"statusLine": {"type": "command", "command": "mine"}})
                if agent == "claude":
                    data["statusLine"] = {"type": "command", "command": "mine", "padding": 1}
                self.write(HOOKS[agent], data)
                (self.home / HOOKS[agent]).chmod(0o640)
                before = self.tree()
                self.assertEqual(self.state(agent, apply=True), "changed")
                self.assertEqual(self.group(agent)["Stop"], [self.entry(agent, own), self.entry(agent)])
                self.assertEqual((self.home / HOOKS[agent]).stat().st_mode & 0o777, 0o640)
                self.state(agent, apply=True, restore=True)
                self.assertEqual(self.tree(), before)

    def test_moved_checkout_and_duplicates_keep_one_hook_in_place(self):
        self.state("codex", apply=True)
        data = self.load(HOOKS["codex"])
        data["hooks"]["Stop"] += [self.entry("codex", "later"), self.entry("codex")]
        self.write(HOOKS["codex"], data)
        self.script = self.checkout("two")
        with mock.patch.object(setup, "LIFECYCLE", self.script):
            self.assertEqual(self.state("codex", apply=True), "changed")
            self.assertEqual(self.group("codex")["Stop"], [self.entry("codex"), self.entry("codex", "later")])
            self.assertEqual(self.state("codex"), "ready")

    def test_restore_handles_one_part_alone(self):
        self.state("agy", apply=True)
        (self.home / LINES["agy"]).unlink()
        self.assertEqual(self.state("agy", apply=True, restore=True), "changed")
        self.state("agy", apply=True)
        (self.home / HOOKS["agy"]).unlink()
        self.assertEqual(self.state("agy", apply=True, restore=True), "changed")
        self.assertEqual(self.load(LINES["agy"]), {})

    def test_refuses_edited_hooks(self):
        for agent in HOOKS:
            own = self.entry(agent)
            hook = own if agent == "agy" else own["hooks"][0]
            wrong = [{**own, "matcher": "x"}, self.entry(agent, hook["command"] + " | cat"),
                     self.entry(agent, hook["command"].replace("python3", "'python3'")),
                     self.entry(agent, hook["command"].rsplit(" ", 1)[0] + " other")]
            if agent != "agy":
                wrong += [{"hooks": [{**hook, "timeout": 1}]}, {"hooks": [hook, {"type": "command", "command": "mine"}]}]
            for value in wrong:
                for event in ("Stop", "Other"):
                    with self.subTest(agent=agent, value=value, event=event):
                        self.write(HOOKS[agent], {"aem" if agent == "agy" else "hooks": {event: [value]}})
                        self.refused(agent)
                        self.refused(agent, restore=True)
        self.write(HOOKS["agy"], {"copy": {"Stop": [self.entry("agy")]}})
        self.refused("agy")

    def test_edited_job_hook_is_never_overwritten(self):
        for agent, path in HOOKS.items():
            self.state(agent, apply=True)
            settings = self.load(path)
            group = settings["aem" if agent == "agy" else "hooks"]
            group["PreToolUse"][0]["matcher"] = "other"
            self.write(path, settings)
            self.refused(agent)
            self.refused(agent, restore=True)

    def test_refuses_unsupported_settings(self):
        for agent in HOOKS:
            name = "aem" if agent == "agy" else "hooks"
            for data in ("{", "[]", '{"a": 1, "a": 2}', {name: []}, {name: None}, {name: {"Stop": {}}}):
                with self.subTest(agent=agent, data=data):
                    self.write(HOOKS[agent], data)
                    self.refused(agent)
        self.write(HOOKS["claude"], {"disableAllHooks": True})
        self.refused("claude")
        self.write(HOOKS["agy"], {"aem": {"enabled": False}})
        self.refused("agy")
        self.refused("other")

    def test_bad_status_line_leaves_the_hooks_alone(self):
        self.write(LINES["agy"], {"statusLine": {"type": "command", "command": "mine", "enabled": False}})
        self.refused("agy")

    def test_needs_the_assistant_and_the_script(self):
        (self.home / "codex home").rmdir()
        self.refused("codex")
        self.assertEqual(self.state("codex", restore=True), "absent")
        self.script.unlink()
        self.refused("claude")

    def test_codex_default_folder(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            self.state("codex", apply=True)
        self.assertTrue((self.home / ".codex/hooks.json").exists())

    def test_link_stays_a_link(self):
        self.write("dotfile.json", {})
        (self.home / HOOKS["claude"]).symlink_to(self.home / "dotfile.json")
        self.state("claude", apply=True)
        self.assertTrue((self.home / HOOKS["claude"]).is_symlink())
        self.assertIn("hooks", self.load("dotfile.json"))

    def test_a_change_during_setup_is_kept(self):
        self.write(HOOKS["codex"], {"old": 1})
        parse = setup.parse

        def edit(text):
            self.write(HOOKS["codex"], {"new": 1})
            return parse(text)

        with mock.patch.object(setup, "parse", edit), self.assertRaises(ValueError):
            setup.configure("codex", apply=True)
        self.assertEqual(self.load(HOOKS["codex"]), {"new": 1})

    def test_a_failed_write_leaves_the_file_whole(self):
        self.write(HOOKS["codex"], {"old": 1})
        before = self.tree()
        with mock.patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            setup.configure("codex", apply=True)
        self.assertEqual(self.tree(), before)


if __name__ == "__main__":
    unittest.main()
