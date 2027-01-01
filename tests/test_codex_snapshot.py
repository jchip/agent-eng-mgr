"""State and metrics that Codex reports: only fresh, only for the same team, process and thread."""
import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_codex_identity as base
from test_eng import eng
from test_team_launch import CODEX_OPTIONS
from test_usage import count
from agents import codex_layout, codex_provider, codex_snapshot
from engine import model_roles
from store.state import read

A, B, MODEL = base.A, base.B, base.MODEL
FOUND = {"model": "sample/other-1", "effort": "low", "context_left": 58, "context_used_tokens": 420, "context_window_size": 1000}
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
                    "used_tokens": ("context_used_tokens", None), "context_window_size": ("context_window_size", None), "used_percentage": ("context_left", None)}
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

    def test_the_snapshot_comes_before_the_screen(self):
        source = {"model_source": "snapshot"}
        shown = {"state": "waiting", "draft": "text", "effort": "high", "session": A, "model": "gpt-0.1", "context_left": 9}
        for seen, expected in (({"state": "unreadable"}, {**FOUND, **source}), (shown, {**FOUND, **source}),
                               ({"state": "busy", "model": FOUND["model"], "effort": "high"}, FOUND)):
            with self.subTest(seen=seen):
                self.assertEqual(codex_snapshot.prefer(seen, A, FOUND, ""), expected)
        for below, good in ((f"x {A} y", True), (B, False), (f"{B} {A}", False)):
            self.assertEqual(bool(codex_snapshot.prefer({"state": "idle"}, A, FOUND, below)), good)
        self.assertEqual(codex_snapshot.prefer({"state": "idle", "session": B}, A, FOUND, ""), {})

    def test_a_missing_value_stays_on_the_screen_but_not_the_effort_of_another_model(self):
        only = {"model": FOUND["model"]}
        self.assertEqual(codex_snapshot.prefer({"model": FOUND["model"], "effort": "high", "context_left": 9}, A, only, ""), only)
        self.assertEqual(codex_snapshot.prefer({"model": "gpt-0.1", "effort": "high", "context_left": 9}, A, only, ""),
                         {**only, "model_source": "snapshot", "effort": None})

    def test_tokens_are_never_worked_out_from_a_percentage(self):
        data = snapshot()
        context = data["thread"]["usage"]["context"]
        del context["used_tokens"]
        self.assertNotIn("context_used_tokens", codex_snapshot.metrics(data)[1])
        context.update(used_tokens=0)
        del context["used_percentage"]
        found = codex_snapshot.metrics(data)[1]
        self.assertEqual((found["context_used_tokens"], found.get("context_left")), (0, None))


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

    def test_builtin_overrides_are_recognized_and_validated_in_relay_and_path(self):
        status_file = str(self.file)
        builtin = codex_provider.builtin_overrides(status_file)
        argv = ["/sample/codex", *builtin, *CODEX_OPTIONS, "--model", "sample"]
        self.assertEqual(codex_snapshot._relay(argv[1:]), (status_file, [*CODEX_OPTIONS, "--model", "sample"]))
        self.assertEqual(self.path(argv=argv), status_file)
        self.assertEqual(codex_snapshot._relay(builtin[:-2]), (None, builtin[:-2]))
        bad_footer = [*builtin[:3], "mcp_servers.aem_status.args=" + json.dumps(
            ["-u", str(codex_provider.RELAY), status_file, sys.executable, "-u", "/tmp/evil.py"]), *builtin[4:]]
        self.assertEqual(codex_snapshot._relay(bad_footer), (None, bad_footer))

    def test_builtin_relay_requires_the_exact_override_prefix(self):
        builtin = codex_provider.builtin_overrides(self.file)
        for name, prefix in (
            ("reordered overrides", builtin[2:4] + builtin[:2] + builtin[4:]),
            ("different JSON spelling", [*builtin[:3], builtin[3].replace("=", "= ", 1), *builtin[4:]]),
        ):
            with self.subTest(name=name):
                args = [*prefix, *CODEX_OPTIONS, "--model", "sample"]
                self.assertEqual(codex_snapshot._relay(args), (None, args))
                self.assertIsNone(self.path(argv=["/sample/codex", *args]))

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
                self.assertEqual((read(self.file, started) or [None])[0], snapshot() if good else None)

    def test_an_unsafe_file_is_refused(self):
        started = time.time() - 60
        self.file.chmod(0o666)
        self.assertIsNone(codex_snapshot._read(self.file, started))
        self.file.chmod(0o600)
        self.file.write_text(json.dumps(snapshot()) + " " * codex_snapshot._LIMIT)
        self.assertIsNone(codex_snapshot._read(self.file, started))

    def observe(self, processes, seen=None, *, bound=None, below=""):
        with patch.object(codex_snapshot, "_process", side_effect=processes) as process, \
                patch.dict(os.environ, {"ENG_DIR": self.folder}), \
                patch.object(codex_snapshot, "_started_at", side_effect=lambda birth: birth[0]):
            result = codex_snapshot.observed_metrics(None, self.cfg, "%1", seen or {"state": "busy"}, below, bound=bound)
        return result, process.call_count

    def test_only_the_bound_adapter_gets_a_name_from_the_same_verified_thread(self):
        birth = [int(time.time()) - 60, 0]
        process = (7, birth, self.argv(), ["ENG_MEMBER=ben", "ENG_DIR=" + self.folder])
        seen, bound = dict(state="idle", session=A), (7, birth, A)
        data = snapshot()
        data["thread"]["name"] = "review"
        self.file.write_text(json.dumps(data))

        def read(binding=bound, screen=seen, after=process, below=""):
            return self.observe([process, after], screen, bound=binding, below=below)[0]

        ordinary = {**FOUND, "model_source": "snapshot"}
        self.assertEqual(codex_snapshot.metrics(data), (A, FOUND))
        self.assertEqual(read(), {**ordinary, "session_name": "review"})
        for other in (None, (8, birth, A), (7, [birth[0], 1], A), (7, birth, B)):
            self.assertEqual(read(other), ordinary)
        self.assertEqual(read(screen=dict(state="idle")), {**ordinary, "_usage_session": A})
        self.assertNotIn("session_name", read(screen=dict(state="idle", session=B)))
        self.assertNotIn("session_name", read(below=B))
        self.assertEqual(read(after=(8, *process[1:])), {})
        os.utime(self.file, (time.time() - codex_snapshot.MAX_AGE - 1,) * 2)
        self.assertEqual(read(), {})
        for bad in (None, 7, [], {}, "a b", "x" * 41, "a\n", "_private"):
            data["thread"]["name"] = bad
            self.file.write_text(json.dumps(data))
            self.assertEqual(read(), ordinary)
        del data["thread"]["name"]
        self.file.write_text(json.dumps(data))
        self.assertEqual(read(), ordinary)
        self.file.write_text("{")
        self.assertEqual(read(), {})
        self.file.unlink()
        self.assertEqual(read(), {})

    def test_a_replaced_process_or_bad_file_gives_nothing(self):
        start = [int(time.time()) - 60, 0]
        first = (7, start, self.argv(), ["ENG_MEMBER=ben", "ENG_DIR=" + self.folder])
        self.assertEqual(self.observe([first, first])[0], {**FOUND, "model_source": "snapshot", "_usage_session": A})
        conflict = self.observe([first, first], dict(state="busy", session=B))[0]
        self.assertEqual(conflict.get("_usage_session"), "")
        for other in ((8, *first[1:]), (7, [start[0] + 1, 0], *first[2:]), (*first[:2], self.argv("ann"), first[3])):
            self.assertEqual(self.observe([first, other])[0], {})
        self.assertEqual(self.observe([OSError()])[0], {})
        self.assertEqual(self.observe([], dict(state="gone")), ({}, 0))
        for text in ("", "{", "[" * 30000, "null", "\ud800".encode("utf-8", "surrogatepass")):
            self.file.write_bytes(text if isinstance(text, bytes) else text.encode())
            self.assertEqual(self.observe([first, first])[0], {})
        self.file.unlink()
        self.assertEqual(self.observe([first, first])[0], {})

    def event(self, name="Stop", thread=A, age=1, **more):
        now = time.time() - age
        file = Path(self.folder, "status", f"codex-{thread}.event.json")
        file.write_text(json.dumps({"session_id": thread, "event": name, "at": int(now), **more}))
        os.utime(file, (now, now))
        return file

    def reported(self, state, age=1, thread=A):
        data = snapshot(thread)
        data["thread"]["agent"]["state"] = state
        self.file.write_text(json.dumps(data))
        os.utime(self.file, (time.time() - age,) * 2)

    def state(self, seen="idle", pane="%1", argv=None, entries=None, age=60, **more):
        """The state after the signals. Every metric is on the screen."""
        process = (7, [time.time() - age, 0], argv or self.argv(), entries or ["ENG_MEMBER=ben", "ENG_DIR=" + self.folder])
        shown = {"state": seen, "model": "gpt-0.1", "effort": "low", "context_left": 9, **more}
        shown = {key: item for key, item in shown.items() if item is not None}
        with patch.object(codex_snapshot, "_process", return_value=process), patch.dict(os.environ, {"ENG_DIR": self.folder}), \
                patch.object(codex_snapshot, "_started_at", side_effect=lambda birth: birth[0]):
            return {**shown, **codex_snapshot.observed_metrics(None, self.cfg, pane, shown, "")}["state"]

    def test_the_reported_run_state_replaces_only_idle_or_busy(self):
        for name, expected in (("ready", "idle"), ("starting", "busy"), ("working", "busy"), ("thinking", "busy"), ("waiting", "busy")):
            self.reported(name)
            for seen in ("idle", "busy", "waiting", "unreadable", "shell", "gone"):
                with self.subTest(name=name, seen=seen):
                    for left in (9, None):          # with and without a gap that the snapshot fills
                        self.assertEqual(self.state(seen, context_left=left), expected if seen in ("idle", "busy") else seen)
        lead = dict(pane="%2", argv=self.argv("lead"), entries=["ENG_MEMBER=", "ENG_DIR=" + self.folder])
        self.file = Path(self.folder, "status", "lead.json")
        self.reported("working")
        self.assertEqual(self.state("idle", session=A, **lead), "busy")

    def test_an_unknown_old_or_foreign_snapshot_leaves_the_screen_state(self):
        for name, more, how in (("idle", {}, {}), ("Ready", {}, {}), ("", {}, {}), ("ready", dict(age=17), {}), ("ready", {}, dict(age=0)),
                                ("ready", {}, dict(session=B)), ("ready", {}, dict(pane="%3")),
                                ("ready", {}, dict(entries=["ENG_MEMBER=ben", "ENG_DIR=/other"]))):
            with self.subTest(name=name, more=more, how=how):
                self.reported(name, **more)
                self.assertEqual(self.state("busy", **how), "busy")

    def test_a_lifecycle_event_of_the_shown_thread_sets_the_state(self):
        self.file.unlink()
        for name, seen, expected in (("Stop", "busy", "idle"), ("UserPromptSubmit", "idle", "busy"), ("SessionStart", "busy", "busy"),
                                     ("SessionStart", "idle", "idle"), ("Interrupt", "busy", "busy"), ("Stop", "waiting", "waiting"),
                                     ("Stop", "unreadable", "unreadable")):
            with self.subTest(name=name, seen=seen):
                self.event(name, turn_id="t1")
                self.assertEqual(self.state(seen, session=A), expected)
        self.event("UserPromptSubmit")
        lead = dict(pane="%2", argv=[self.argv()[0]], entries=["ENG_MEMBER=", "ENG_DIR=" + self.folder])
        self.assertEqual(self.state("idle", session=A, **lead), "busy")

    def test_an_event_that_proves_nothing_leaves_the_screen_state(self):
        self.file.unlink()
        self.event()
        for how in (dict(session=B), {}, dict(session=A, pane="%3"), dict(session=A, pane="%9"), dict(session=A, age=0),
                    dict(session=A, entries=["ENG_MEMBER=ann", "ENG_DIR=" + self.folder]),
                    dict(session=A, entries=["ENG_MEMBER=ben", "ENG_DIR=/other"]), dict(session=A, entries=["ENG_MEMBER=ben"])):
            with self.subTest(how=how):
                self.assertEqual(self.state("busy", **how), "busy")
        for more in (dict(age=17), dict(age=-5), dict(session_id=B), dict(at=None), dict(at=True), dict(at=int(time.time()) - 90),
                     dict(at=int(time.time()) + 9)):
            with self.subTest(more=more):
                self.event(**more)
                self.assertEqual(self.state("busy", session=A), "busy")
        file = self.event()
        self.assertEqual(self.state("busy", session=A), "idle")
        with tempfile.TemporaryDirectory() as other:
            shutil.copytree(Path(self.folder, "status"), Path(other, "status"))
            self.assertEqual(self.state("busy", session=A, entries=["ENG_MEMBER=ben", "ENG_DIR=" + other]), "busy")
        file.chmod(0o666)
        self.assertEqual(self.state("busy", session=A), "busy")
        for text in ("", "[]", "null", "{"):
            self.event().write_text(text)
            self.assertEqual(self.state("busy", session=A), "busy")

    def test_only_the_newest_signal_counts(self):
        for name, at, event, when, seen, expected in (
                ("working", 5, "Stop", 1, "busy", "idle"), ("working", 1, "Stop", 5, "idle", "busy"),
                ("ready", 5, "UserPromptSubmit", 1, "idle", "busy"), ("ready", 1, "UserPromptSubmit", 5, "busy", "idle"),
                ("ready", 5, "SessionStart", 1, "busy", "busy"), ("mystery", 1, "Stop", 5, "busy", "busy")):
            with self.subTest(name=name, event=event, when=when):
                self.reported(name, at)
                self.event(event, age=when)
                self.assertEqual(self.state(seen), expected)

    def test_verified_footer_uses_only_the_same_process_and_keeps_a_draft(self):
        self.reported("ready")
        first = (7, [int(time.time()) - 60, 0], self.argv(), ["ENG_MEMBER=ben", "ENG_DIR=" + self.folder])
        shown = dict(state="busy", session=A, model="m", effort="low", context_left=1)
        self.event("UserPromptSubmit", age=30)
        self.assertEqual(self.observe([first, first], shown)[0], {**FOUND, "model_source": "snapshot", "state": "idle"})
        draft = dict(shown, state="waiting", draft="text")
        self.assertEqual(self.observe([first, first], draft)[0], {**FOUND, "model_source": "snapshot"})
        self.assertEqual(self.observe([first, (8, *first[1:])], shown)[0], {})
        del self.cfg["members"]["ben"]["pane"]
        self.assertEqual(self.observe([first, first], shown)[0].get("state"), "idle")

    def test_complete_footer_skips_the_probe_without_a_recent_signal_for_this_pane(self):
        shown = dict(state="idle", session=A, model="m", effort="low", context_left=1)
        self.reported("working", age=30)
        self.event(age=30)
        self.file.with_name("ann.json").write_text(json.dumps(snapshot()))
        self.assertEqual(self.observe([], shown), ({}, 0))
        self.file.unlink()
        del self.cfg["members"]["ann"]["pane"]
        self.assertEqual(self.observe([], shown), ({}, 0))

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
                usage = {} if lead else {"_usage_session": A}
                self.assertEqual(self.seen(), {**before, **FOUND, **usage, "model_source": "snapshot"})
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
        self.assertEqual(self.seen(), {**before, **FOUND, "model_source": "snapshot", "_usage_session": A})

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

    def test_the_reported_state_wins_on_a_live_pane_but_not_over_a_draft_or_copy_mode(self):
        def reported(state):
            data = snapshot()
            data["thread"]["agent"]["state"] = state
            self.save(data)
        for lead in (False, True):
            with self.subTest(lead=lead):
                self.launch(f"{MODEL} · Context 37% left", lead=lead, prompt="")
                self.assertEqual(self.seen()["state"], "idle")
                reported("working")
                self.assertEqual((self.seen()["state"], self.seen()["context_left"]), ("busy", 58))
                self.save(age=30)
                self.assertEqual(self.seen()["state"], "idle")
                reported("ready")
                self.write("now", CUSTOM, prompt="my draft")
                self.tmux("copy-mode", "-t", self.target)
                self.assertEqual(self.seen()["state"], "unreadable")
                self.tmux("kill-pane", "-t", self.target)
        self.launch(prompt="my draft")
        reported("ready")
        self.assertEqual(self.seen()["state"], "waiting")

    def test_the_snapshot_wins_over_a_complete_screen_and_a_draft_stays(self):
        self.launch(f"{MODEL} · Context 37% left", prompt="my draft")
        before = self.seen()
        self.assertEqual({key: before.get(key) for key in ("state", "model", "effort", "context_left")},
                         {"state": "waiting", "model": "gpt-0.1-sample", "effort": "high", "context_left": 37})
        self.save(snapshot(id="gpt-0.1-Sample"))
        same = {**before, **FOUND, "_usage_session": A, "model": "gpt-0.1-sample"}
        self.assertEqual(self.seen(), same)             # the screen confirms the model, so it stays the source
        data = snapshot()
        del data["thread"]["model"]["reasoning_level"]
        self.save(data)
        other = {**same, "model": FOUND["model"], "model_source": "snapshot"}
        del other["effort"]
        self.assertEqual(self.seen(), other)
        self.save(snapshot(used="42"))
        self.assertEqual(self.seen(), before)
        self.save(age=30)
        self.assertEqual(self.seen(), before)

    def test_ready_snapshot_keeps_the_draft_and_reports_exact_metrics(self):
        self.launch(f"{MODEL} · tab to queue message", prompt="unsent")
        data = snapshot()
        data["thread"]["agent"]["state"] = "ready"
        self.save(data)
        seen = self.seen()
        self.assertEqual({key: seen.get(key) for key in FOUND}, FOUND)
        self.assertEqual((seen["state"], seen.get("draft")), ("waiting", "text"))

    def test_stop_cannot_clear_a_running_threads_draft_or_authorize_delivery(self):
        self.declare(None)
        self.start(base.ready(), launched=True, history=("• Working (7s • esc to interrupt)",), prompt="unsent")
        status = Path(self.team, "status")
        status.mkdir(exist_ok=True)
        (status / f"codex-{A}.event.json").write_text(json.dumps({"session_id": A, "event": "Stop", "at": int(time.time())}))
        seen = self.seen()
        self.assertEqual(seen.get("session"), A)
        args = eng.team()["members"]["ben"]["send"]
        sent = subprocess.run(args, input=f"Run: {eng.command('next', 'ben')}", text=True, capture_output=True, timeout=20)
        self.assertEqual(sent.returncode, 2, sent.stderr)
        self.assertFalse(self.queued())
        self.assertFalse(self.queued("typed"))
        self.assertEqual((seen["state"], seen.get("draft")), ("waiting", "text"))

    def test_builtin_snapshot_wins_with_a_complete_verified_footer_and_no_recent_event(self):
        self.declare(None)
        with patch.object(codex_provider, "_config", return_value={}):
            self.start(base.ready(), launched=True)
        before = self.seen()
        self.assertEqual({key: before.get(key) for key in ("state", "session", "model", "effort", "context_left")},
                         dict(state="idle", session=A, model="gpt-0.1-sample", effort="high", context_left=37))
        self.file = Path(self.team, "status", "ben.json")
        self.file.parent.mkdir(exist_ok=True)
        data = snapshot(id=before["model"], reasoning_level="high")
        data["thread"]["name"] = "other"      # a local member's identity and placement never use this label
        data["thread"]["agent"]["state"] = "working"
        self.save(data)
        self.assertEqual(self.seen(), {**before, "state": "busy", "context_left": 58,
                                       "context_used_tokens": 420, "context_window_size": 1000})

    def test_an_event_of_the_verified_thread_wins_on_a_live_pane(self):
        self.declare(None)
        for lead, history, before, event, after in ((False, ("• Earlier reply",), "idle", "UserPromptSubmit", "busy"),
                                                    (True, ("• Working (7s • esc to interrupt)",), "busy", "Stop", "idle")):
            with self.subTest(lead=lead):
                self.start(base.ready(), lead=lead, launched=True, history=history)
                self.assertEqual((self.seen()["state"], self.seen()["session"]), (before, A))
                status = Path(self.team, "status")
                status.mkdir(exist_ok=True)
                for thread, expected in ((B, before), (A, after)):
                    Path(status, f"codex-{thread}.event.json").write_text(
                        json.dumps({"session_id": thread, "event": event, "at": int(time.time())}))
                    self.assertEqual(self.seen()["state"], expected)
                self.tmux("kill-pane", "-t", self.target)
                Path(status, f"codex-{A}.event.json").unlink()

    def test_a_round_shows_the_snapshot_model(self):
        self.launch(above=("• Working (7s • esc to interrupt)",))
        self.save()
        self.round()
        seen = eng.status()["states"]["ben"]
        self.assertEqual({key: seen.get(key) for key in ("state", *FOUND)}, {"state": "busy", **FOUND})

    def test_busy_snapshot_counts_on_the_first_round_without_authorizing_a_session(self):
        self.launch(above=("• Working (7s • esc to interrupt)",))
        folder = Path(self.dir, ".codex/sessions/2026/06/10")
        folder.mkdir(parents=True)
        for thread, tokens in ((A, (100, 80, 9)), (B, (200, 70, 6))):
            (folder / f"rollout-x-{thread}.jsonl").write_text(json.dumps(count(time.time(), tokens)) + "\n")

        def sample(age):
            self.save(age=age)
            # Each round starts a fresh loop process while the member keeps working.
            subprocess.run([sys.executable, "-B", "-c", "import eng, loop; loop.one_round()"],
                           cwd=Path(eng.__file__).parent, check=True, timeout=30)
            with eng.data() as db:
                state = read(db, "states")["ben"]
                self.assertEqual(state["state"], "busy")
                self.assertFalse(state.get("session"))
                return read(db, "token_use")["members"]["ben"]

        self.assertEqual(sample(0), {"total": [20, 80, 9], "why": ""})
        with (folder / f"rollout-x-{A}.jsonl").open("a") as file:
            file.write(json.dumps(count(time.time(), (150, 90, 12))) + "\n")
        gap = sample(30)
        self.assertTrue(gap["why"])
        self.assertEqual(gap["total"], [20, 80, 9])
        self.assertEqual(sample(0), {"total": [60, 90, 12], "why": ""})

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
