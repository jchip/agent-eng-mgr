"""Focused tests for ending chat membership on roster removal using the real chat service."""
from copy import deepcopy
from dataclasses import dataclass
import json
import types
from typing import Callable
from unittest.mock import patch

from test_eng import Case, eng
from domain.errors import No
from engine import chat
import shuffle
import team_resize


class ChatRosterLifecycle(Case):
    def test_config_removes_dropped_member_and_lead_and_rolls_back_on_error(self):
        cfg = eng.team()
        cfg["meta"]["lead"] = ["lead", "deputy"]
        eng.config("lead", json.dumps(cfg))

        # Create a private group with dora as member and deputy as pending invitee, plus a message.
        with eng.data() as db:
            grp = chat.run(db, cfg, "ada", "group_create", name="review", invite=["dora", "deputy"])["id"]
            chat.run(db, cfg, "dora", "accept", ref=grp)
            chat.run(db, cfg, "dora", "send", ref=grp, body="dora note")

        # Drop deputy lead and member dora via aem config -> memberships & invites end, message stays.
        updated = deepcopy(cfg)
        updated["meta"]["lead"] = ["lead"]
        del updated["members"]["dora"]
        eng.config("lead", json.dumps(updated))
        with eng.data() as db:
            self.assertEqual(chat.run(db, updated, "ada", "members", ref=grp)["members"], ["ada"])
            msgs = chat.run(db, updated, "ada", "read", ref=grp)["messages"]
            self.assertEqual([m["body"] for m in msgs], ["dora note"])
            self.assertEqual(db.execute("SELECT count(*) FROM chat_invite WHERE who = 'deputy'").fetchone()[0], 0)

        # Validation error (open task held by ben) rolls back chat.remove_dropped.
        with eng.data() as db:
            chat.run(db, updated, "ada", "invite", ref=grp, target="ben")
            chat.run(db, updated, "ben", "accept", ref=grp)
        task = self.add(only=["ben"])
        self.gets("ben", task)
        bad = deepcopy(updated)
        del bad["members"]["ben"]
        with self.assertRaises(No):
            eng.config("lead", json.dumps(bad))
        with eng.data() as db:
            self.assertEqual(chat.run(db, updated, "ada", "members", ref=grp)["members"], ["ada", "ben"])

    def test_out_and_terminal_changes_preserve_chat_membership(self):
        cfg = eng.team()
        with eng.data() as db:
            grp = chat.run(db, cfg, "lead", "group_create", name="ops", invite=["ada"])["id"]
            chat.run(db, cfg, "ada", "accept", ref=grp)
            chat.run(db, cfg, "ada", "send", ref=grp, body="still here")

        eng.out("lead", "ada", "taking a break")
        eng.out("lead", "ada", "")
        cfg = eng.team()
        cfg["meta"]["tmux"] = "/tmp/other-socket"
        cfg["members"]["ada"]["pane"] = "%99"
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            self.assertEqual(chat.run(db, cfg, "ada", "members", ref=grp)["members"], ["lead", "ada"])
            self.assertEqual(chat.run(db, cfg, "ada", "read", ref=grp)["messages"][0]["body"], "still here")

    def test_team_apply_rename_preserves_history_and_back_removes_added_member(self):
        cfg = eng.team()
        with eng.data() as db:
            grp = chat.run(db, cfg, "lead", "group_create", name="design", invite=["ada"])["id"]
            chat.run(db, cfg, "ada", "accept", ref=grp)
            chat.run(db, cfg, "ada", "send", ref=grp, body="before rename")

        # Rename ada -> ada2 (same ID "ada"): history and membership preserved.
        renamed = deepcopy(cfg)
        renamed["members"]["ada"]["name"] = "ada2"
        with patch("window.moves", return_value=([], [])), patch("shuffle.pins", return_value={}), \
             patch("loop.signs", return_value=({}, {})):
            shuffle.apply("lead", json.dumps(renamed))
        with eng.data() as db:
            self.assertEqual(chat.run(db, renamed, "ada", "members", ref=grp)["members"], ["lead", "ada"])
            self.assertEqual(chat.run(db, renamed, "ada", "read", ref=grp)["messages"][0]["body"], "before rename")

        # Add eve, invite+accept into group, then team back -> eve loses membership.
        next_cfg = deepcopy(renamed)
        del next_cfg["members"]["dora"]
        next_cfg["members"]["eve"] = dict(name="eve", group="blue", levels=["low"])
        with patch("window.moves", return_value=([], [])), patch("shuffle.pins", return_value={}), \
             patch("loop.signs", return_value=({}, {})):
            shuffle.apply("lead", json.dumps(next_cfg))
        with eng.data() as db:
            chat.run(db, next_cfg, "lead", "invite", ref=grp, target="eve")
            chat.run(db, next_cfg, "eve", "accept", ref=grp)
            self.assertIn("eve", chat.run(db, next_cfg, "lead", "members", ref=grp)["members"])

        with patch("window.moves", return_value=([], [])), patch("shuffle.pins", return_value={}), \
             patch("loop.signs", return_value=({}, {})):
            shuffle.back("lead")
        with eng.data() as db:
            self.assertEqual(chat.run(db, renamed, "lead", "members", ref=grp)["members"], ["lead", "ada"])

    def test_team_resize_save_removes_dropped_member(self):
        @dataclass(frozen=True)
        class FakeSource:
            write: Callable
            invalidate_models: Callable
            remember_server: Callable

        old = eng.team()
        with eng.data() as db:
            grp = chat.run(db, old, "lead", "group_create", name="ci", invite=["cleo"])["id"]
            chat.run(db, old, "cleo", "accept", ref=grp)

        cfg = deepcopy(old)
        del cfg["members"]["cleo"]
        source = FakeSource(
            write=lambda new, *name: None,
            invalidate_models=lambda db, o, n: None,
            remember_server=lambda db, n: None,
        )
        change = types.SimpleNamespace(source=source, who="lead", before=old, undo={}, goal=cfg, recorded=True, done=[])
        with eng.data() as db, patch("shuffle.pins", return_value={}):
            team_resize._save(change, db, old, cfg, "cleo left")
            self.assertEqual(chat.run(db, cfg, "lead", "members", ref=grp)["members"], ["lead"])
