"""Any lead and any member can use any registered assistant, and naming the default changes nothing."""
from copy import deepcopy
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_eng import Case, ROOT, eng
import test_team_launch
import test_team_resize
from agents.adapters import ADAPTERS, Adapter, _interactive, adapter
from agents.member_probe import external
from domain.assistants import PROFILES, Profile, profile
from domain.config import ConfigValidator
from domain.idle_cache import deadline
from domain.model_roles import configured_model, model_target
from domain.team_size import resized, runs
from engine import eligibility
from engine.model_cache import model_config
import team_launch

# bash keeps one process image. Python and macOS sh exec again, maybe while startup looks at them.
FAKE = r"""#!/bin/bash
printf '%s\n' "$ENG_MEMBER" "$0" "$@" > "call-$TMUX_PANE"
printf '› \r\n\r\n? for shortcuts\033[1;3H'
while read -r _; do :; done
"""
LATER = Profile("later", "Later", external=False, numbered=True)
LATER_ADAPTER = Adapter(LATER, launch=partial(_interactive, executable="later", named=True))


def examples():
    """Read the mixed team and its external member senders from the reference."""
    text = Path(ROOT, "notes", "reference.md").read_text(encoding="utf-8")
    section = text.split("### Mix assistants\n", 1)[1].split("\n## ", 1)[0]
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", section, re.S)]


def agents_of(cfg):
    leads = {who: cfg["meta"].get("lead_agents", {}).get(who, profile().name) for who in cfg["meta"]["lead"]}
    return leads, {who: m.get("agent", profile().name) for who, m in cfg["members"].items()}


class MixedStart(Case):
    """aem config and aem start as a user runs them, with stand-in assistants on a private tmux server."""
    tmux, cleanup_team = test_team_launch.Startup.tmux, test_team_launch.Startup.cleanup_team
    own_tmux = test_team_launch.Startup.own_tmux
    until, start = test_team_launch.Startup.until, test_team_launch.Startup.start

    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        self.program = str(Path(ROOT, "eng", "eng.py"))
        for name in PROFILES:
            exe = self.root / name
            exe.write_text(FAKE)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        for name in ("TMUX", "TMUX_PANE", "ENG_MEMBER"):
            os.environ.pop(name, None)
        self.addCleanup(env.stop)
        self.own_tmux()
        self.addCleanup(self.cleanup_team)

    def launched(self, cfg):
        """{lead or member: its command line}, after the real commands took and started this team."""
        cfg = deepcopy(cfg)
        cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"))
        file = self.root / "my-team.json"
        file.write_text(json.dumps(cfg))
        Path(self.team, "team.json").unlink()
        p = subprocess.run([sys.executable, self.program, "config", str(file), "--dir", self.team, "--from", cfg["meta"]["lead"][0]],
                           text=True, capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        subprocess.run([sys.executable, self.program, "mode", "off", "--dir", self.team, "--from", cfg["meta"]["lead"][0]],
                       check=True, capture_output=True, timeout=20)
        self.start()
        now = eng.team()
        panes = {**now["meta"]["lead_panes"], **{who: m["pane"] for who, m in now["members"].items()}}
        got = {}
        for who, pane in panes.items():
            call = self.root / f"call-{pane}"
            self.until(lambda: call.exists() and len(call.read_text().splitlines()) > 1)
            sign, *got[who] = call.read_text().splitlines()
            self.assertEqual(sign, who if who in now["members"] else "")
        self.assertEqual(len(list(self.root.glob("call-*"))), len(panes))
        return got

    def check(self, cfg):
        got = self.launched(cfg)
        leads, members = agents_of(cfg)
        for who, agent in {**leads, **members}.items():
            with self.subTest(who=who, agent=agent):
                self.assertEqual(os.path.basename(got[who][0]), agent)
                self.assertEqual(" notices " in got[who][-1] and got[who][-1].endswith(f" --from {who}"), who in leads)

    def test_the_reference_example_starts_each_lead_and_member(self):
        cfg, _ = examples()
        leads, members = agents_of(cfg)
        self.assertGreater(len(set(leads.values())), 1)
        self.assertGreater(len(set(members.values())), 1)
        self.check(cfg)

    def test_the_reference_senders_fit_the_example(self):
        cfg, senders = examples()
        self.assertEqual(set(senders), {who for who, m in cfg["members"].items() if external(m)})
        for who, fields in senders.items():
            self.assertEqual(set(fields), {"send", "answer_send"})
            for name, words in fields.items():
                self.assertEqual(words[words.index("--from") + 1], who)
                script = Path(words[1].replace("/path/to/agent-eng-mgr", ROOT))
                self.assertTrue(script.is_file(), script)
                fields[name] = [sys.executable, str(script), *(self.team if w.startswith("/path/") else w for w in words[2:])]
                p = subprocess.run([*fields[name], "--unknown"], input="", text=True, capture_output=True, timeout=20)
                self.assertIn("unrecognized arguments: --unknown\n", p.stderr)      # it knows all the others
            cfg["members"][who].update(fields)
        self.check(cfg)

    def test_every_assistant_leads_and_works(self):
        base = examples()[0]
        member = dict(group="g", levels=base["levels"])
        cfg = {**base, "meta": {"project": "all", "lead": [f"lead-{a}" for a in PROFILES],
                                "lead_agents": {f"lead-{a}": a for a in PROFILES}},
               "members": {f"m-{a}": dict(member, name=f"n-{a}", agent=a) for a in PROFILES}}
        self.check(cfg)


class ExplicitDefault(Case):
    def pair(self, **fields):
        """The same member twice: without an agent, and with the default one named."""
        cfg = eng.team()
        cfg["members"]["ada"].update(fields)
        named = deepcopy(cfg)
        named["members"]["ada"]["agent"] = profile().name
        return cfg, named

    def test_guards_and_context_are_the_same(self):
        send = dict(send=["s"], answer_send=["a"])
        for fields in ({}, {"model": "claude-opus-5-6"}, {"manage_context": True}, {"manage_context": True, **send},
                       {"manage_context": True, "state": ["p"]}, {"manage_context": True, "send": ["s"]},
                       {"state": ["p"]}, {"state": ["p"], **send}, {"send": ["s"]}, send, {"restart": ["r"]}):
            with self.subTest(fields=fields):
                got = []
                for cfg in self.pair(**fields):
                    m = cfg["members"]["ada"]
                    got.append((ConfigValidator.validate(cfg), external(m), eligibility.can_type_ctx(m), model_target(m), runs(m),
                                [eligibility.uses_send(m, what) for what in ("next", "save", "clear", "stop", "restart")],
                                model_config(m), configured_model(cfg, "ada"), deadline(cfg, "ada", {"since": 1})))
                self.assertEqual(*got)
        self.assertEqual(ConfigValidator.validate(self.pair(manage_context=True)[1]), [])
        self.assertTrue(ConfigValidator.validate(self.pair(manage_context=True, send=["s"])[1]))

    def test_launch_is_the_same_and_refuses_the_same(self):
        with patch("team_launch.shutil.which", side_effect=lambda name: "/bin/" + name):
            plain, named = (team_launch.command(cfg, "ada") for cfg in self.pair())
            self.assertEqual(plain, named)
            for part in ("state", "send", "restart"):
                for cfg in self.pair(**{part: ["x"]}):
                    self.no("custom assistants", team_launch.command, cfg, "ada")
            cfg = eng.team()
            lead = cfg["meta"]["lead"][0]
            plain = team_launch.command(cfg, lead)
            cfg["meta"]["lead_agents"] = {lead: profile().name}
            self.assertEqual(team_launch.command(cfg, lead), plain)


class ExplicitDraft(test_team_resize.Managed):
    def test_a_draft_stops_a_resize_with_the_default_named(self):
        cfg = eng.team()
        cfg["members"]["m2"]["agent"] = profile().name
        eng.write(cfg)
        self.fake.calls.clear()
        self.tmux("send-keys", "-t", cfg["members"]["m2"]["pane"], "-l", "half a thought")
        time.sleep(0.3)
        self.no("m2.: a text stands in its input line", self.set, "--count", 3, "--model", test_team_resize.OPUS, "--apply")
        self.assertEqual(self.fake.calls, [])


class LaterAdapter(Case):
    """An assistant that somebody registers later, without a pane reader of its own."""
    def setUp(self):
        super().setUp()
        for table, item in ((PROFILES, LATER), (ADAPTERS, LATER_ADAPTER)):
            p = patch.dict(table, later=item)
            p.start()
            self.addCleanup(p.stop)

    def test_it_can_lead_and_work(self):
        self.assertIs(adapter("later"), LATER_ADAPTER)
        cfg = eng.team()
        lead = cfg["meta"]["lead"][0]
        cfg["meta"].update(lead_agents={lead: "later"}, model_defaults={"later": "sample-1"})
        cfg["members"]["ada"].update(agent="later", manage_context=True)
        self.assertEqual(ConfigValidator.validate(cfg), [])
        with patch("team_launch.shutil.which", side_effect=lambda name: "/bin/" + name):
            for who in (lead, "ada"):
                self.assertEqual(team_launch.command(cfg, who)[0], "/bin/later")
            cfg["members"]["ada"]["state"] = ["x"]
            self.no("custom assistants", team_launch.command, cfg, "ada")

    def test_a_resize_keeps_its_name(self):
        cfg = eng.team()
        for m in cfg["members"].values():
            m["model"] = "claude-opus-5-6"
        new = resized(cfg, len(cfg["members"]) + 1, "sample-1", "later")
        self.assertEqual({runs(m) for m in new["members"].values()}, {("later", "sample-1")})
        back = resized(new, 2, "claude-opus-5-6")
        self.assertEqual({runs(m) for m in back["members"].values()}, {("claude", "claude-opus-5-6")})


if __name__ == "__main__":
    unittest.main()
