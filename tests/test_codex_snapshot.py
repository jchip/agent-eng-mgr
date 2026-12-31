"""Metrics from a relayed snapshot: only fresh, only for the same team, process and thread, and never a state."""
import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_codex_identity as base
from test_eng import eng
from test_team_launch import CODEX_OPTIONS
from agents import codex_layout, codex_provider, codex_snapshot
from engine import model_roles

A, B = base.A, base.B
FOUND = {"model": "sample/other-1", "effort": "low", "context_left": 58}
CUSTOM = "my own status line"


def snapshot(thread=A, used=42, **model):
    return {"thread": {"id": thread, "model": {"id": "sample/Other-1", "display_name": "Other", "reasoning_level": "low", **model},
                       "usage": {"context": {"used_tokens": 420, "used_percentage": used, "context_window_size": 1000}},
                       "agent": {"state": "idle"}}}


def startup_snapshot():
    return {"thread": {"id": A, "model": {"id": "sample/Other-1", "display_name": "Other One"},
                       "usage": {"context": {}}, "agent": {"state": "ready"}}}


def relay_options(path, *, name="sample_status", script=codex_snapshot._RELAY, original=("/sample/status", "a b")):
    return ["-c", f"mcp_servers.{name}.command=" + json.dumps(sys.executable),
            "-c", f"mcp_servers.{name}.args=" + json.dumps(["-u", script, path, *original])]


@dataclass
class Seen:
    states: dict
    cfg: dict
    configured: dict
    server: object
    now: int


class Metrics(unittest.TestCase):
    def test_reads_the_schema(self):
        self.assertEqual(codex_snapshot.metrics(snapshot()), (A, FOUND))
        for used, left in ((0, 100), (100, 0), (41.5, 58), (99.9, 0)):
            self.assertEqual(codex_snapshot.metrics(snapshot(used=used))[1]["context_left"], left)
        self.assertNotIn("effort", codex_snapshot.metrics(snapshot(reasoning_level=None))[1])

    def test_startup_and_individually_missing_metrics(self):
        data = startup_snapshot()
        self.assertEqual(codex_snapshot.metrics(data), (A, {"model": FOUND["model"]}))
        data["thread"]["usage"]["context"]["used_percentage"] = 42
        self.assertEqual(codex_snapshot.metrics(data), (A, {"model": FOUND["model"], "context_left": 58}))
        del data["thread"]["usage"]["context"]["used_percentage"]
        del data["thread"]["model"]["id"]
        self.assertEqual(codex_snapshot.metrics(data), (A, {"model": "other-one"}))
        for unsafe in ("", "two\nlines", "bad\x1b[2J", "a" * 257):
            data["thread"]["model"]["display_name"] = unsafe
            self.assertIsNone(codex_snapshot.metrics(data))

        optional = {"id": ("model", "other"), "reasoning_level": ("effort", None),
                    "used_tokens": (None, None), "context_window_size": (None, None), "used_percentage": ("context_left", None)}
        for field, (key, replacement) in optional.items():
            with self.subTest(field=field):
                data = snapshot()
                thread = data["thread"]
                section = thread["model"] if field in thread["model"] else thread["usage"]["context"]
                del section[field]
                expected = FOUND.copy()
                if replacement:
                    expected[key] = replacement
                elif key:
                    del expected[key]
                self.assertEqual(codex_snapshot.metrics(data), (A, expected))

    def test_any_bad_field_rejects_the_whole_snapshot(self):
        bad = {("id",): (None, 7, "", A.upper(), A + "x"), ("model",): (None, []), ("model", "id"): (None, "", "two words", "a\n"),
               ("model", "display_name"): (None,), ("model", "reasoning_level"): (3, "extreme", []),
               ("usage",): (None,), ("usage", "context"): (None,), ("usage", "context", "used_tokens"): (None, -1, True, 1.5),
               ("usage", "context", "used_percentage"): (None, "42", True, -1, 100.1, float("nan")),
               ("usage", "context", "context_window_size"): (None, 0, -1), ("agent",): (None,), ("agent", "state"): (None, 1)}
        required = {("id",), ("model",), ("model", "display_name"), ("usage",), ("usage", "context"), ("agent",), ("agent", "state")}
        for path, values in bad.items():
            for value in (*values, KeyError) if path in required else values:
                data = snapshot()
                at = data["thread"]
                for key in path[:-1]:
                    at = at[key]
                if value is KeyError:
                    del at[path[-1]]
                else:
                    at[path[-1]] = value
                with self.subTest(path=path, value=value):
                    self.assertIsNone(codex_snapshot.metrics(data))
        for data in (None, [], "x", {}, {"thread": None}):
            self.assertIsNone(codex_snapshot.metrics(data))

    def test_fills_gaps_and_leaves_what_the_screen_shows(self):
        shown = {"state": "waiting", "draft": "text", "effort": "high", "session": A, "model": "gpt-0.1", "context_left": 9}
        for seen, expected in (({"state": "unreadable"}, {**FOUND, "model_source": "snapshot"}), (shown, {}),
                               ({"state": "idle", "model": "gpt-0.1"}, {"context_left": 58}),
                               ({"state": "busy", "model": FOUND["model"]},
                                                                      {"effort": "low", "context_left": 58})):
            with self.subTest(seen=seen):
                self.assertEqual(codex_snapshot.fill(seen, A, FOUND, ""), expected)
        for below, good in ((f"x {A} y", True), (B, False), (f"{B} {A}", False)):
            self.assertEqual(bool(codex_snapshot.fill({"state": "idle"}, A, FOUND, below)), good)
        self.assertEqual(codex_snapshot.fill({"state": "idle", "session": B}, A, FOUND, ""), {})


class Trust(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = os.path.realpath(tmp.name)
        Path(self.folder, "status").mkdir()
        self.file = Path(self.folder, "status", "ben.json")
        self.file.write_text(json.dumps(snapshot()))
        self.cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%2"}}, "members": {"ben": {"pane": "%1"}, "ann": {"pane": "%3"}}}

    def argv(self, who="ben", folder=None):
        return ["/sample/codex", *relay_options(f"{folder or self.folder}/status/{who}.json"), *CODEX_OPTIONS, "--model", "sample"]

    def path(self, pane="%1", argv=None, marker=("ben",), folders=None, env=None, cfg=None):
        entries = ["ENG_MEMBER=" + who for who in marker] + ["ENG_DIR=" + at for at in folders or [self.folder]]
        return codex_snapshot._path(cfg or self.cfg, pane, argv or self.argv(), entries, {"ENG_DIR": self.folder} if env is None else env)

    def test_the_launch_names_the_file_of_the_pane_owner(self):
        self.assertEqual(self.path(), str(self.file))
        self.assertEqual(self.path(env={}), str(self.file))
        placed = copy.deepcopy(self.cfg)
        del placed["members"]["ben"]["pane"]
        self.assertEqual(self.path("%9", cfg=placed), str(self.file))
        self.assertIsNone(self.path("%3", cfg=placed))
        self.assertEqual(self.path("%2", self.argv("lead"), [""]), f"{self.folder}/status/lead.json")

    def test_another_owner_team_or_launch_gives_no_file(self):
        twice = copy.deepcopy(self.cfg)
        twice["members"]["ann"]["pane"] = "%1"
        plain = [self.argv()[0], *self.argv()[5:]]
        for name, case in {"pane": dict(pane="%3"), "unknown pane": dict(pane="%9"), "shared pane": dict(cfg=twice),
                           "file": dict(argv=self.argv("ann")), "marker": dict(marker=["ann"]), "no marker": dict(marker=[]),
                           "two markers": dict(marker=["ben", "ann"]), "member as lead": dict(marker=[""]),
                           "lead with marker": dict(pane="%2", argv=self.argv("lead"), marker=["lead"]),
                           "lead elsewhere": dict(pane="%9", argv=self.argv("lead"), marker=[""]),
                           "no launch options": dict(argv=[*self.argv()[:5], "--model", "sample"]),
                           "folder": dict(argv=self.argv(folder="/other")), "team": dict(env={"ENG_DIR": "/other"}),
                           "process team": dict(folders=["/other"], argv=self.argv(folder="/other")),
                           "two teams": dict(folders=[self.folder, "/other"]), "no relay": dict(argv=plain),
                           "order": dict(argv=[self.argv()[0], *CODEX_OPTIONS, *self.argv()[1:5]]),
                           "custom prompt": dict(argv=[*self.argv(), "extra"]),
                           "missing model": dict(argv=self.argv()[:-1]),
                           "second override": dict(argv=[*self.argv(), *self.argv()[1:5]]),
                           "repeated": dict(argv=[*self.argv()[:5], *self.argv()[1:]])}.items():
            with self.subTest(name):
                self.assertIsNone(self.path(**case))
        self.file.unlink()
        self.file.symlink_to(Path(self.folder, "status", "ann.json"))
        self.assertIsNone(self.path())

    def test_the_file_is_recent_and_written_after_the_start(self):
        now, read = time.time(), codex_snapshot._read
        for age, started, good in ((1, now - 60, True), (14, now - 60, True), (17, now - 60, False), (-60, now - 60, False),
                                   (5, now - 3, False), (5, now - 5, False)):
            os.utime(self.file, (now - age, now - age))
            with self.subTest(age=age, started=started - now):
                self.assertEqual(read(self.file, started), snapshot() if good else None)

    def test_an_unsafe_file_is_refused(self):
        started = time.time() - 60
        self.file.chmod(0o666)
        self.assertIsNone(codex_snapshot._read(self.file, started))
        self.file.chmod(0o600)
        self.file.write_text(json.dumps(snapshot()) + " " * codex_snapshot._LIMIT)
        self.assertIsNone(codex_snapshot._read(self.file, started))

    def observe(self, processes, seen=None):
        with patch.object(codex_snapshot, "_process", side_effect=processes) as process, \
                patch.dict(os.environ, {"ENG_DIR": self.folder}), \
                patch.object(codex_snapshot, "_started_at", side_effect=lambda birth: birth[0]):
            result = codex_snapshot.observed_metrics(None, self.cfg, "%1", seen or {"state": "busy"}, "")
        return result, process.call_count

    def test_a_replaced_process_or_bad_file_gives_nothing(self):
        start = [int(time.time()) - 60, 0]
        first = (7, start, self.argv(), ["ENG_MEMBER=ben", "ENG_DIR=" + self.folder])
        self.assertEqual(self.observe([first, first])[0], {**FOUND, "model_source": "snapshot"})
        for other in ((8, *first[1:]), (7, [start[0] + 1, 0], *first[2:]), (*first[:2], self.argv("ann"), first[3])):
            self.assertEqual(self.observe([first, other])[0], {})
        self.assertEqual(self.observe([OSError()])[0], {})
        self.assertEqual(self.observe([], dict(state="idle", model="m", effort="low", context_left=1)), ({}, 0))
        self.assertEqual(self.observe([], dict(state="gone")), ({}, 0))
        for text in ("", "{", "[" * 30000, "null", "\ud800".encode("utf-8", "surrogatepass")):
            self.file.write_bytes(text if isinstance(text, bytes) else text.encode())
            self.assertEqual(self.observe([first, first])[0], {})
        self.file.unlink()
        self.assertEqual(self.observe([first, first])[0], {})

    def test_no_status_directory_skips_the_process_probe(self):
        self.file.unlink()
        self.file.parent.rmdir()
        self.assertEqual(self.observe([]), ({}, 0))


class Declaration(unittest.TestCase):
    def test_only_the_exact_relay_is_read_and_it_never_authorizes_a_footer(self):
        path = "/sample/status/ben.json"
        good, tail = relay_options(path), [*CODEX_OPTIONS, "--model", "sample"]
        swapped = good[2:] + good[:2]
        for args in (good, swapped):
            self.assertEqual(codex_snapshot._relay(args + tail), (path, tail))
        other = relay_options(path, name="other")
        for args in ([], tail, good[:2], good[2:], good[:2] + other[2:], relay_options("status/ben.json"),
                     relay_options("/sample/../ben.json"), relay_options(path, script="/other/codex_relay.py"),
                     relay_options(path, original=()), relay_options(path, name="a.b"), ["-c", "model=x", *good],
                     ["-c", good[1], "-c", good[3][:-1]], ["-c", good[1].replace('"', ""), *good[2:]]):
            with self.subTest(args=args):
                self.assertEqual(codex_snapshot._relay(args), (None, args))
        with patch.object(codex_layout, "_invocation") as read:
            for args, layout in ((good + tail, False), (tail, True), (good + good + tail, False), (other + good + tail, False),
                                 (tail + good, False), (good, False), (good + CODEX_OPTIONS + good, False),
                                 (good + ["-c", "model=x"] + tail, False), (good + ["-c", 'tui.status_line=["model","thread-id"]'], False)):
                read.return_value = [os.fsencode(word) for word in ("/sample/codex", *args)], [b"HOME=/sample"]
                with self.subTest(args=args):
                    self.assertEqual(codex_layout.declared(1, {"HOME": "/sample"}) is not None, layout)


class Roles(unittest.TestCase):
    def test_a_snapshot_model_never_changes_the_role(self):
        cfg = {"meta": {}, "members": {"ben": {"name": "luna-1", "group": "one", "agent": "codex", "pane": "%1", "model": "gpt-0.1-luna"}}}
        for source, changed in (("snapshot", False), (None, True)):
            seen = Seen({"ben": dict(state="busy", model="gpt-0.1-astra", model_source=source)}, copy.deepcopy(cfg), cfg, None, 1)
            with self.subTest(source=source), patch.object(model_roles, "value", return_value=None), \
                    patch.object(model_roles, "read", return_value=None), patch.object(model_roles.shuffle, "remember_names"):
                self.assertEqual(model_roles.refresh(None, seen, cfg, {})[1] is not None, changed)


class Panes(base.PlainCodex):
    """The same made-up Codex, launched with the relay option and a custom footer."""

    def launch(self, footer=CUSTOM, *, lead=False, **more):
        self.declare(None)
        self.who = "lead" if lead else "ben"
        self.file = Path(os.path.realpath(self.team), "status", self.who + ".json")
        self.file.parent.mkdir(exist_ok=True)
        provider = {"tui": {"status_line_provider": {"server": "sample_status", "tool": "show"}},
                    "mcp_servers": {"sample_status": {"command": "/sample/status", "args": ["a b"]}}}
        with patch.object(codex_provider, "_config", return_value=provider):
            self.start(footer, lead=lead, launched=True, history=("• gpt-0.1 reply", *more.pop("above", ())), **more)

    def save(self, data=None, age=0):
        self.file.write_text(json.dumps(data or snapshot()))
        os.utime(self.file, (time.time() - age,) * 2)

    def test_custom_footer_keeps_its_state_and_gains_metrics(self):
        for lead, more in ((False, {}), (True, {}), (False, {"prompt": "my draft"}),
                           (False, {"above": ("• Working (7s • esc to interrupt)",)})):
            with self.subTest(lead=lead, more=more):
                self.launch(lead=lead, **more)
                before = self.seen()
                self.assertNotIn("context_left", before)
                self.save()
                self.assertEqual(self.seen(), {**before, **FOUND, "model_source": "snapshot"})
                self.save(age=30)
                self.assertEqual(self.seen(), before)
                self.tmux("kill-pane", "-t", self.target)

    def test_another_thread_below_the_composer_rejects_the_snapshot(self):
        self.launch(f"{CUSTOM} · {A} · Ready")
        before = self.seen()
        self.assertNotIn("session", before)
        self.save(snapshot(B))
        self.assertEqual(self.seen(), before)
        self.save()
        self.assertEqual(self.seen(), {**before, **FOUND, "model_source": "snapshot"})

    def test_startup_snapshot_from_launched_lead(self):
        self.launch(lead=True)
        before = self.seen()
        self.assertNotIn("model", before)
        self.save(startup_snapshot())
        self.assertEqual(self.seen(), {**before, "model": FOUND["model"], "model_source": "snapshot"})

    def test_a_file_older_than_the_process_or_of_a_reused_pane_is_ignored(self):
        self.launch()
        self.save()
        self.assertEqual(self.seen()["context_left"], 58)
        self.tmux("respawn-pane", "-k", "-t", self.target, "-e", "HOME=" + self.dir, self.binary)
        self.until(lambda: "gpt-0.1" in self.tmux("capture-pane", "-p", "-t", self.target))
        self.save()
        self.assertNotIn("context_left", self.seen())

    def test_a_round_shows_the_snapshot_model(self):
        self.launch(above=("• Working (7s • esc to interrupt)",))
        self.save()
        self.round()
        seen = eng.status()["states"]["ben"]
        self.assertEqual({key: seen.get(key) for key in ("state", *FOUND)}, {"state": "busy", **FOUND})

    def test_the_lead_context_reaches_the_team_view(self):
        self.launch(lead=True)
        self.save()
        self.round()
        self.assertEqual(eng.status()["lead_context"]["lead"]["context_left"], 58)


for _name in dir(base.PlainCodex):          # only the setup is shared
    if _name.startswith("test_") and _name not in vars(Panes):
        setattr(Panes, _name, None)


if __name__ == "__main__":
    unittest.main()
