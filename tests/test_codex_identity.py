"""Thread identity, idle state and resets from a footer layout that the process declares."""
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

from test_eng import ROOT, eng
from test_window import Windows
import test_codex_input
from test_team_launch import CODEX_OPTIONS
from agents import codex, codex_input, codex_layout, codex_provider
from domain.notice import notice
from engine import idle_rotation
from store import loop_notices
from store.state import value
import loop
import shuffle
import team_launch

A = "01901234-5678-7abc-8def-0123456789ab"
B = "01901234-5678-7abc-8def-0123456789ac"
MODEL = "gpt-0.1-sample high"
READY = ("model-with-reasoning", "context-remaining", "thread-id", "status")
REGULAR = ("model-with-reasoning", "current-dir", "git-branch", "context-remaining", "thread-id")
PLACEHOLDER = "Ask Codex to do anything"
MODE = "Local  ⌃x b cycle"
BLANK = (">_ OpenAI Codex (v0.1.0)", "~/sample", "", MODE)


def config(items):
    return "[tui]\nstatus_line = " + json.dumps(list(items)) + "\n"


def ready(thread=A, state="Ready", left=37):
    return f"{MODEL} · Context {left}% left · {thread} · {state}      {MODE}"


def regular(thread=A, left=37):
    return f"{MODEL} · ~/sample · main · Context {left}% left · {thread} · ← for agents      {MODE}"


def frame(footer, items=READY, history=("• Earlier reply",), prompt=PLACEHOLDER, proven=True):
    rows = (*history, "", ("› " + prompt).rstrip(), "", "  " + footer)
    layout = codex_layout._configured(config(items))
    return codex_input.Frame(rows, len(history) + 1, 2, 240, 24, layout=layout, native_placeholder=proven)


class Layouts(unittest.TestCase):
    def test_reads_the_declared_place_of_every_field(self):
        for items, footer, location in ((READY, ready(), ()), (REGULAR, regular(), ("~/sample", "main")),
                                        (REGULAR, regular().replace(" · main", ""), ("~/sample",)),
                                        (("model", "session-id", "run-state"), f"{MODEL} · {A} · Ready", ())):
            with self.subTest(footer=footer):
                seen = frame(footer, items).footer()
                self.assertEqual((seen.thread_id, seen.location, seen.ready), (A, location, True))
                self.assertIsNotNone(frame(footer, items).idle())
        self.assertIsNone(frame(ready(state="Working")).idle())
        self.assertIsNone(frame(ready(), proven=False).idle())

    def test_shortcuts_never_override_a_declared_state(self):
        before = frame(ready(A))
        for hint in ("? for shortcuts", "← for agents · ? for shortcuts"):
            for thread in (f" · {B}", ""):
                def shown(state, history=BLANK, **more):
                    seen = frame(ready(B, state).replace(f" · {B}", thread), history=history, **more)
                    return seen._replace(rows=(*seen.rows, "  " + hint))
                for state in ("Working", "Waiting", "Starting", "Not Ready"):
                    with self.subTest(hint=hint, thread=thread, state=state):
                        seen = shown(state)
                        self.assertEqual((seen.footer().ready, seen.footer().shortcuts), (False, True))
                        self.assertIsNone(seen.idle())
                        self.assertIsNone(shown(state, prompt="").idle())
                        self.assertFalse(seen.fresh())
                        self.assertFalse(seen.cleared(before))
                        running = shown(state, history=("• Working (2s • esc to interrupt)",))
                        self.assertIsNone(running.idle())
                        self.assertTrue(running.submitted())
                with self.subTest(hint=hint, thread=thread, state="Ready"):
                    self.assertIsNotNone(shown("Ready").idle())
                    self.assertTrue(shown("Ready").fresh())
                    self.assertEqual(shown("Ready").cleared(before), bool(thread))
                    self.assertIsNone(shown("Ready", proven=False).idle())
            legacy = codex_input.Frame(("", "› " + PLACEHOLDER, "", f"  {MODEL} · Context 37% left · {hint}"), 1, 2, 240, 24)
            with self.subTest(hint=hint, layout=None):
                self.assertIsNotNone(legacy.idle())

    def test_a_uuid_in_any_other_place_is_no_thread(self):
        for items, footer in ((REGULAR, f"{MODEL} · ~/sample · {A} · Context 37% left"),
                              (REGULAR, f"{MODEL} · ~/sample · {A} · Context 37% left · {B}"),
                              (REGULAR, f"{MODEL} · ~/sample · main · {A} · Context 37% left"),
                              (READY, f"{MODEL} · Context 37% left · {A}"), (READY, ready() + " · IDE context"),
                              (READY, ready(A[:-1] + "…")), (READY, ready(A.upper())), (READY, ready(f"{A} · {B}")),
                              (READY, ready(left=101)), (READY, "other · " + ready())):
            with self.subTest(footer=footer):
                seen = frame(footer, items).footer()
                self.assertIsNone(seen and seen.thread_id)

    def test_only_a_plain_unambiguous_setting_declares_a_layout(self):
        good = '"model", "thread-id"'
        for text in (config(READY), 'tui.status_line = [' + good + ']', "[ tui ] # look\nx = 1\nstatus_line=['model','thread-id',]",
                     '[a]\nstatus_line = ["model"]\n[tui]\nstatus_line = [\n  "model", # name\n  "thread-id",\n]\n[[b]]\nc = 1'):
            with self.subTest(text=text):
                self.assertIsNotNone(codex_layout._configured(text))
        for text in ("", "[tui]\n# status_line = [" + good + "]", "[a]\nstatus_line = [" + good + "]",
                     "[tui.x]\nstatus_line = [" + good + "]", "[tui]\na = 1\n[[b]]\nstatus_line = [" + good + "]",
                     'profile = "x"\n' + config(READY), config(READY) + 'status_line_provider = "default"',
                     'note = """\n' + config(READY) + '"""', config(READY) + config(READY),
                     config(("model", "context-remaining")), config(("model", "thread-id", "thread-name")),
                     config(("model", "thread-id", "session-id"))):
            with self.subTest(text=text):
                self.assertIsNone(codex_layout._configured(text))

    def test_the_declaration_belongs_to_this_home_and_a_plain_start(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".codex").mkdir()
            Path(home, ".codex", "config.toml").write_text(config(READY))
            env, mine = {"HOME": home}, [b"HOME=" + os.fsencode(home)]
            option = b'tui.status_line=["model","thread-id"]'
            for argv, entries, expected in (
                    ([b"codex"], mine, codex_layout._configured(config(READY))),
                    ([b"codex", b"-c", option], mine, codex_layout.Layout(("model", "thread"))),
                    ([b"codex", b"-c", b"model=x"], mine, None), ([b"codex", b"--remote", b"x"], mine, None),
                    ([b"codex", b"resume"], mine, None), ([b"codex", b"-c", option, b"-c", option], mine, None),
                    ([b"codex"], [b"HOME=/other"], None), ([b"codex"], [*mine, b"CODEX_HOME=/other"], None),
                    ([b"codex"], mine * 2, None), ([b"codex"], [], None)):
                with self.subTest(argv=argv, entries=entries), \
                        patch.object(codex_layout, "_invocation", return_value=(argv, entries)):
                    self.assertEqual(codex_layout.declared(1, env), expected)

    def test_empty_lead_marker_never_hides_a_member_identity(self):
        with patch.object(sys, "platform", "darwin"), patch.object(codex_input, "_mac_args") as read:
            for ids, expected in (([""], set()), (["", "worker", "other"], {"worker", "other"})):
                read.return_value = ([], [os.fsencode("ENG_MEMBER=" + who) for who in ids])
                self.assertEqual(codex_input.member_markers(1), expected)

    def test_only_the_exact_launch_options_can_accompany_the_layout(self):
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            cfg = {"meta": {"lead": ["lead"], "lead_agents": {"lead": "codex"}}, "members": {"worker": {"agent": "codex"}}}
            env = {"HOME": home, "ENG_DIR": home}
            mine = [f"{key}={value}" for key, value in env.items()]
            def read(argv, entries=mine, expected=env):
                invocation = list(map(os.fsencode, argv)), list(map(os.fsencode, entries))
                with patch.object(codex_layout, "_invocation", return_value=invocation):
                    return codex_layout.declared(1, expected)
            with patch("team_launch.folder", return_value=home), patch("team_launch.shutil.which", return_value=home + "/codex"), \
                    patch.dict(os.environ, {"HOME": home, "CODEX_HOME": ""}):
                for model in (None, "sample/one:2"):
                    if model:
                        cfg["meta"]["model_defaults"] = {"codex": model}
                    for who in ("worker", "lead"):
                        argv = team_launch.command(cfg, who)
                        builtin = codex_provider.builtin_overrides(Path(home, "status", who + ".json"))
                        self.assertEqual(argv[1:9], builtin + CODEX_OPTIONS)
                        self.assertEqual(read(argv), codex_layout._configured(config(READY)))
                        self.assertEqual(read(argv[:1] + argv[7:]), codex_layout._configured(config(READY)))
                Path(home, ".codex").mkdir()
                Path(home, ".codex", "config.toml").write_text("[mcp_servers.aem_status]\ncommand = 'sample'\n")
                legacy = team_launch.command(cfg, "lead")
                self.assertEqual(legacy, argv[:1] + argv[7:])
            binary, flag, status, option, model, prompt = legacy
            for lead in ([], builtin):
                base = [binary, *lead, flag, status]
                self.assertIsNotNone(read([*base, option, model, prompt]))
                for args in (["resume"], ["--profile", "sample"], ["--remote", "sample"], [flag, status],
                             [option], [option, model, option, model], [option, "--profile"], [option, "bad;model"],
                             [option, "codex-auto-review"], [option, "x" * 257], [option, model, "draft"], [prompt, prompt],
                             [prompt.replace(" notices ", " next ")], [prompt.replace("eng.py", "other/eng.py")],
                             [prompt.replace("--dir " + home, "--dir /other")], [prompt + " && more"]):
                    with self.subTest(builtin=bool(lead), args=args):
                        self.assertIsNone(read(base + args))
                tail = [*lead, *legacy[1:]]
                for changed in ([binary, *lead, option, model, flag, status], [binary, *lead, "--config", status, option, model],
                                [binary, *lead, flag, status.replace("thread-id", "session-id"), option, model],
                                ["../codex", *tail], [home + "/other", *tail],
                                [home + "/../codex", *tail], [home + "/bad\n/codex", *tail]):
                    with self.subTest(builtin=bool(lead), argv=changed):
                        self.assertIsNone(read(changed))
                for entries in (mine + ["ENG_MEMBER=worker"], mine + ["ENG_DIR=" + home], ["HOME=" + home, "ENG_DIR=/other"],
                                mine + ["CODEX_HOME=/other"], mine + ["CODEX_SQLITE_HOME=/other"]):
                    with self.subTest(builtin=bool(lead), entries=entries):
                        self.assertIsNone(read([binary, *tail], entries))
                for unsafe in ("", "relative", home + "/../other", home + "/bad\npath"):
                    with self.subTest(builtin=bool(lead), unsafe=unsafe):
                        self.assertIsNone(read(base + [option, model], ["HOME=" + unsafe], {"HOME": unsafe}))
                self.assertIsNone(read(base + [option, model], [], {}))
                self.assertIsNone(read([binary, *tail], mine, dict(env, ENG_DIR=home + "/different")))
            self.reject_changed_provider(read, binary, builtin, [flag, status, option, model])

    def reject_changed_provider(self, read, binary, builtin, tail):
        """Only the exact words of the launcher, once and in front, are AEM's own footer provider."""
        def swap(at, old, new):
            self.assertIn(old, builtin[at])
            return [*builtin[:at], builtin[at].replace(old, new), *builtin[at + 1:]]
        self.assertIsNotNone(read([binary, *builtin, *tail]))
        for name, args in {
                "alone": builtin, "no layout": [*builtin, *tail[2:]], "after the layout": [*tail[:2], *builtin, *tail[2:]],
                "at the end": [*tail, *builtin], "twice": [*builtin, *builtin, *tail], "no provider": [*builtin[:4], *tail],
                "no server": [*builtin[4:], *tail], "no command": [*builtin[2:], *tail],
                "order": [*builtin[2:4], *builtin[:2], *builtin[4:], *tail],
                "interpreter": [*swap(1, sys.executable, "/other/python"), *tail],
                "relay": [*swap(3, "codex_relay.py", "other.py"), *tail], "footer": [*swap(3, "codex_footer.py", "other.py"), *tail],
                "extra word": [*swap(3, '"]', '", "more"]'), *tail], "malformed": [*swap(3, '"]', '"'), *tail],
                "server name": [*swap(5, "aem_status", "other"), *tail], "tool": [*swap(5, "statusline", "other"), *tail],
                "long flag": ["--config", *builtin[1:], *tail]}.items():
            with self.subTest(name):
                self.assertIsNone(read([binary, *args]))


class Resets(unittest.TestCase):
    def test_a_known_thread_must_give_way_to_another(self):
        for items, footer in ((READY, ready), (REGULAR, regular)):
            before = frame(footer(A), items)
            self.assertFalse(before.fresh())
            for left in (0, 37, 100):
                with self.subTest(items=items, left=left):
                    self.assertTrue(frame(footer(B, left=left), items, BLANK).cleared(before))
                    self.assertFalse(frame(footer(A, left=left), items, BLANK).cleared(before))
                    self.assertFalse(frame(footer(B, left=left), items).cleared(before))
            gone = footer(B).replace(f" · {B}", "")
            self.assertTrue(frame(gone, items, BLANK).fresh())
            self.assertFalse(frame(gone, items, BLANK).cleared(before))
        for history in (BLANK[:2], (*BLANK, "• Earlier reply"), ("other", *BLANK[1:]), (*BLANK[:1], "sample", *BLANK[2:])):
            self.assertFalse(frame(ready(B), history=history).fresh())
        self.assertFalse(frame(regular(B), REGULAR, (BLANK[0], "~/other", *BLANK[2:])).fresh())


FIXTURE = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>
static FILE *at(const char *name, const char *mode) {
    char path[2048];
    snprintf(path, sizeof path, "%s/%s", getenv("HOME"), name);
    return fopen(path, mode);
}
static void draw(const char *name) {
    /* One write for each new view, so that no capture sees half a frame. */
    static const char *shown;
    static char frame[8192];
    FILE *f = shown == name ? NULL : at(name, "r");
    if (!f) return;
    write(1, frame, fread(frame, 1, sizeof frame, f));
    fclose(f);
    shown = name;
}
int main(int argc, char **v) {
    if (argc == 3 && !strcmp(v[1], "queue")) {
        puts("Usage: codex queue [OPTIONS]\n  --thread <THREAD>\n  --message <TEXT>");
        return 0;
    }
    if (argc == 6 && !strcmp(v[1], "queue")) {
        FILE *f = at("queued", "a");
        fprintf(f, "%s %s\n", v[3], v[5]);
        fclose(f);
        printf("Queued message 1 for thread %s.\n", v[3]);
        return 0;
    }
    struct termios tty;
    tcgetattr(0, &tty);
    tty.c_lflag &= ~(ECHO | ICANON);
    tty.c_iflag &= ~ICRNL;
    tcsetattr(0, TCSANOW, &tty);
    static const char *const views[] = {"now", "echo", "next"};
    draw(views[0]);
    char line[1024] = "";
    for (int c; (c = getchar()) != EOF;) {
        size_t n = strlen(line);
        if (c != '\r') {
            if (n + 1 < sizeof line) line[n] = c;
        } else {
            FILE *f = at("typed", "a");
            fprintf(f, "%s\n", line);
            fclose(f);
            memset(line, 0, sizeof line);
        }
        draw(views[c == '\r' ? 2 : 1]);
    }
}
'''


@unittest.skipUnless(shutil.which("cc") and shutil.which("tmux"), "needs cc and tmux")
class PlainCodex(Windows):
    """A made-up program named codex in a private home."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = str(Path(tmp.name).resolve() / "codex")
        subprocess.run(["cc", "-x", "c", "-", "-o", cls.binary], input=FIXTURE, text=True, check=True,
                       capture_output=True, timeout=30)

    def setUp(self):
        clean = patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        for key in ("CODEX_HOME", "CODEX_SQLITE_HOME", "ENG_MEMBER"):
            os.environ.pop(key, None)
        super().setUp()
        self.declare(READY)

    def declare(self, items):
        Path(self.dir, ".codex").mkdir(exist_ok=True)
        Path(self.dir, ".codex", "config.toml").write_text(config(items) if items else "")

    def write(self, name, footer, history=("• Earlier reply",), prompt=None):
        styled = "\x1b[2m" + PLACEHOLDER + "\x1b[22m" if prompt is None else prompt
        rows = (*history, "", "› " + styled, "", "  " + footer)
        cursor = f"\x1b[{len(history) + 2};{3 + len(prompt or '')}H"
        Path(self.dir, name).write_text("\x1b[2J\x1b[H" + "\r\n".join(rows) + cursor)

    def start(self, footer, *, lead=False, launched=False, **more):
        self.write("now", footer, **more)
        if launched:
            who = "lead" if lead else "ben"
            cfg = eng.team()
            cfg["meta"]["repo"] = self.dir
            if lead:
                cfg["meta"].update(lead_agents={who: "codex"}, lead_models={who: "sample"})
            else:
                cfg["members"][who].update(agent="codex", model="sample")
            Path(self.dir, ".zshrc").write_text("unset HISTFILE\n")
            row = team_launch.panes(cfg)[0]
            with patch("team_launch.shutil.which", return_value=self.binary):
                self.target = team_launch._spawn(cfg, who, row[2], team_launch.command(cfg, who),
                                                 team_launch.session_record(cfg, row))
        else:
            args = [*(() if lead else ("-e", "ENG_MEMBER=ben")), self.binary]
            self.target = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", "HOME=" + self.dir, *args)
        self.tmux("resize-window", "-t", self.target, "-x", "240", "-y", "24")
        self.until(lambda: "gpt-0.1" in self.tmux("capture-pane", "-p", "-t", self.target))
        send = [sys.executable, os.path.join(ROOT, "eng", "agents", "codex_input.py"), "--dir", self.team]

        def setup(cfg):
            if lead:
                cfg["meta"].update(lead_panes={"lead": self.target}, lead_agents={"lead": "codex"})
            else:
                cfg["members"]["ben"].update(agent="codex", send=[*send, "--from", "ben"], answer_send=[*send, "--from", "ben"])
        self.settings(setup)
        self.live()

    def queued(self, name="queued"):
        file = Path(self.dir, name)
        return file.read_text().splitlines() if file.exists() else []

    def seen(self):
        return loop.codex_state(eng.team(), self.target)

    def clear(self, *, refused=False):
        python, _, *args = eng.team()["members"]["ben"]["send"]
        seam = test_codex_input.SHORT_CHECK if refused else ""
        args = [python, "-c", f"import sys\nsys.path.insert(0, {os.path.join(ROOT, 'eng')!r})\n"
                "from cli import codex_input as a\n" + seam + "raise SystemExit(a.main())", *args]
        return subprocess.run(args, input="/clear", capture_output=True, text=True, timeout=20)

    def report(self, who, thread=A, state="ready"):
        """What the relay of a launched Codex saves."""
        file = Path(self.team, "status", who + ".json")
        file.parent.mkdir(exist_ok=True)
        file.write_text(json.dumps({"thread": {"id": thread, "agent": {"state": state}, "usage": {"context": {}},
                                               "model": {"id": "gpt-0.1-sample", "display_name": "Sample"}}}))

    def test_launched_lead_and_member_queue_without_global_configuration(self):
        for relayed, settings in ((True, ""), (False, "[mcp_servers.aem_status]\ncommand = 'sample'\n")):
            Path(self.dir, ".codex", "config.toml").write_text(settings)
            for lead in (False, True):
                with self.subTest(lead=lead, relayed=relayed):
                    who, action = ("lead", "notices") if lead else ("ben", "next")
                    Path(self.team, "status", who + ".json").unlink(missing_ok=True)
                    self.start(ready(), lead=lead, launched=True)
                    if relayed:
                        self.report(who)
                    args = [sys.executable, os.path.join(ROOT, "eng", "agents", "codex_input.py"), "--dir", self.team,
                            "--from", who, *(["--lead"] if lead else [])]
                    line = f"Run: {eng.command(action, who)}"
                    result = subprocess.run(args, input=line, capture_output=True, text=True, timeout=20)
                    self.assertEqual((result.returncode, result.stdout.strip()), (0, "queued"), result.stderr)
                    self.assertEqual(self.seen()["session"], A)
                    self.assertEqual(self.queued()[-1], f"{A} (one) {line}")
                    self.assertFalse(self.queued("typed"))
                    Path(self.dir, "queued").unlink()
                    self.tmux("kill-pane", "-t", self.target)
            self.assertEqual(Path(self.dir, ".codex", "config.toml").read_text(), settings)

    def test_a_relayed_launch_never_queues_to_a_thread_that_its_report_denies(self):
        self.declare(None)
        self.start(ready(), launched=True)
        for thread, state in ((B, "ready"), (A, "working")):
            with self.subTest(thread=thread, state=state):
                self.report("ben", thread, state)
                result = subprocess.run(eng.team()["members"]["ben"]["send"], input=f"Run: {eng.command('next', 'ben')}",
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual((self.queued(), self.queued("typed")), ([], []))

    def test_launch_without_a_visible_thread_uses_the_guarded_composer(self):
        self.declare(None)
        footer = ready().replace(" · " + A, "")
        self.start(footer, launched=True)
        line = "(one) " + loop.line("next", "ben")
        self.write("echo", footer, prompt=line)
        self.write("next", ready())
        self.add(only=["ben"])
        self.round()
        self.round(200)
        self.assertEqual(self.queued("typed"), [line])
        self.assertFalse(self.queued())

    def test_member_dispatch_observes_the_thread_and_queues_there(self):
        for items, footer in ((READY, ready()), (REGULAR, regular())):
            with self.subTest(items=items):
                self.declare(items)
                self.start(footer)
                self.assertEqual({k: self.seen()[k] for k in ("state", "session", "context_left")},
                                 {"state": "idle", "session": A, "context_left": 37})
                self.add(only=["ben"])
                Path(self.dir, "queued").unlink(missing_ok=True)
                self.round()
                self.round(200)
                self.assertEqual(self.queued(), [f"{A} (one) {loop.line('next', 'ben')}"])
                self.assertEqual(eng.status()["states"]["ben"]["session"], A)
                self.tmux("kill-pane", "-t", self.target)
                with eng.data() as db:
                    db.execute("UPDATE task SET state = 'DROPPED'")
                    db.execute("DELETE FROM notice")

    def test_shuffle_queues_next_without_renaming_the_verified_thread(self):
        self.declare(None)
        self.start(ready(), launched=True)
        self.report("ben")
        cfg = eng.team()
        cfg["members"]["ben"].update(name="eve", manage_context=True)
        shuffle.apply("lead", json.dumps(cfg))
        self.add(only=["eve"])
        self.round()
        seen = eng.status()["states"]["ben"]
        self.assertEqual((seen["state"], seen["session"], seen.get("name")), ("idle", A, None))
        self.assertEqual(self.queued(), [f"{A} (one) {loop.line('next', 'ben')}"])      # on the first idle round

        self.round(200)
        self.assertEqual(self.queued(), [f"{A} (one) {loop.line('next', 'ben')}"])
        self.assertEqual(self.queued("typed"), [])
        self.assertNotIn('"/rename eve"', Path(self.team, "loop.log").read_text())

    def test_lead_dispatch_queues_the_notices_line(self):
        self.start(ready(), lead=True)
        with eng.data() as db:
            loop_notices.insert(db, time.time(), notice("NOW", "for the lead", None, None, "look", "lead"))
        loop.one_round()
        self.assertEqual(self.queued(), [f"{A} (one) Run: {eng.command('notices', 'lead')}"])

    def test_undeclared_or_malformed_footers_give_no_identity_and_no_queue(self):
        for items, footer in ((None, ready()), (("model", "context-remaining", "git-branch"), ready()),
                              (READY, ready(A[:-1])), (READY, ready(f"{A} · {B}"))):
            with self.subTest(items=items, footer=footer):
                self.declare(items)
                self.start(footer)
                self.assertEqual(self.seen()["state"], "waiting")
                self.assertNotIn("session", self.seen())
                self.add(only=["ben"])
                self.round()
                self.round(200)
                self.assertEqual(self.queued(), [])
                self.tmux("kill-pane", "-t", self.target)

    def test_draft_and_running_state_are_not_idle(self):
        for footer, prompt, state in ((ready(), PLACEHOLDER, "waiting"), (ready(), "half", "waiting"),
                                      (ready(state="Working"), "", "busy"), (ready(), "", "idle")):
            with self.subTest(footer=footer, prompt=prompt):
                self.start(footer, prompt=prompt)
                self.assertEqual((self.seen()["state"], self.seen()["session"]), (state, A))
                self.tmux("kill-pane", "-t", self.target)

    def rotate(self, old, new, *, handoff=None):
        """Save, offer a valid clear and a new chat, and run the rounds after it. handoff replaces the saved session."""
        save, resume = "(one) " + loop.line("save", "ben"), "(one) " + loop.line("next", "ben")
        self.start(old)
        self.settings(lambda c: c["members"]["ben"].update(manage_context=True))
        task = self.add(only=["ben"])
        self.gets("ben", task)
        self.write("echo", old, prompt=save)
        self.write("next", old)
        self.round()
        self.round(310)
        os.utime(self.file, (time.time(), time.time()))
        loop.save("ben", self.file)
        with eng.data() as db:
            saved = value(db, "saved")["ben"]
            if handoff:
                value(db, "saved", {"ben": {**saved, "session": handoff}})
        menu = ("• Earlier reply", "", "› /clear  clear the terminal and start a new chat")
        self.write("echo", old, history=menu, prompt="/clear")
        self.write("next", new, history=BLANK)
        self.round(1)
        with eng.data() as db:
            phase = idle_rotation.entry(db, "ben").get("phase")
        self.write("echo", new, history=BLANK, prompt=resume)
        self.write("next", new, history=(*BLANK, "", "• Continued"))
        for _ in range(4):
            self.round(5)
        self.assertEqual(self.task(task)["state"], "RUNNING")
        return saved.get("session"), phase, self.queued(), self.queued("typed")

    def test_managed_member_continues_once_in_the_new_thread(self):
        save, resume = "(one) " + loop.line("save", "ben"), "(one) " + loop.line("next", "ben")
        self.assertEqual(self.rotate(ready(A), ready(B)), (A, "cleared", [f"{A} {save}"], ["/clear", resume]))
        self.assertEqual(self.seen()["session"], B)

    def test_managed_member_continues_once_beside_a_passive_warning_count(self):
        hint = "\r\n  ← for agents · ? for shortcuts" + " " * 150 + "⚠ 1 warning · f2 to view"
        save, resume = "(one) " + loop.line("save", "ben"), "(one) " + loop.line("next", "ben")
        self.assertEqual(self.rotate(ready(A) + hint, ready(B) + hint),
                         (A, "cleared", [f"{A} {save}"], ["/clear", resume]))
        self.assertEqual(self.seen()["session"], B)

    def test_managed_member_without_a_thread_id_continues_once(self):
        self.declare(None)
        footer = f"{MODEL} · ~/sample · main · Context 37% left · ? for shortcuts"
        self.assertEqual(self.rotate(footer, footer),
                         (None, "cleared", [], ["(one) " + loop.line("save", "ben"), "/clear", "(one) " + loop.line("next", "ben")]))
        self.assertNotIn("session", self.seen())

    def test_a_handoff_from_another_thread_does_not_clear(self):
        self.assertEqual(self.rotate(ready(A), ready(B), handoff=B),
                         (A, "saving", [f"{A} (one) {loop.line('save', 'ben')}"], []))

    def test_clear_needs_a_blank_chat_in_another_thread(self):
        menu = ("• Earlier reply", "", "› /clear  clear the terminal and start a new chat")
        for footer, history, expected in ((ready(B), BLANK, 0), (ready(A), BLANK, 5), (ready(A, left=100), BLANK, 5),
                                          (ready(B, left=100), ("• Earlier reply",), 5)):
            with self.subTest(footer=footer, history=history):
                self.start(ready())
                self.write("echo", ready(), history=menu, prompt="/clear")
                self.write("next", footer, history=history)
                result = self.clear(refused=bool(expected))
                self.assertEqual(result.returncode, expected, result)
                if not expected:
                    self.assertEqual(self.seen()["session"], B)
                    self.assertIn("already blank", self.clear().stdout)
                self.tmux("kill-pane", "-t", self.target)
        self.declare(None)
        self.start(f"{MODEL} · Context 37% left · {A} · ? for shortcuts")
        result = self.clear()
        self.assertIn("cannot be verified", result.stdout)
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(self.queued(), [])


if __name__ == "__main__":
    unittest.main()
