"""Tell a real prompt from eng's own lines in invented Claude transcripts."""
import json
import os
from hashlib import sha256
from unittest.mock import patch

from test_eng import Case
from agents import claude_transcript
import loop

START = 1767225600              # 2026-01-01T00:00:00Z
RUN = "Run: python3 /srv/eng/eng.py {} --dir /srv/team --from ada"
FIXED = [RUN.format(a) for a in ("next", "save", "stop", "later", "end-wait", "notices")] + ["/clear", "/compact", "/rename new-name"]


def at(second):
    return f"2026-01-01T00:{second // 60:02}:{second % 60:02}.000Z"


def user(content, second=0, **more):
    return {"type": "user", "timestamp": at(second), "message": {"content": content}, **more}


def answer(tokens=20_000, second=1):
    return {"type": "assistant", "timestamp": at(second),
            "message": {"model": "claude-sample", "content": [], "usage": {"input_tokens": tokens}}}


def queued(prompt, **more):
    return {"type": "attachment", "timestamp": at(2), "attachment": {"type": "queued_command", "prompt": prompt, **more}}


def text(*parts):
    return [{"type": "text", "text": part} for part in parts]


def command(name, args="", message=None):
    return (f"<command-name>{name}</command-name>\n            <command-message>{message or name[1:]}</command-message>\n"
            f"            <command-args>{args}</command-args>")


class SessionPrompts(Case):
    def setUp(self):
        super().setUp()
        for hook in (patch.dict(os.environ, HOME=self.dir), patch.dict(claude_transcript._scans, clear=True)):
            hook.start()
            self.addCleanup(hook.stop)
        self.projects = os.path.join(self.dir, ".claude", "projects")
        os.makedirs(os.path.join(self.projects, "x"), exist_ok=True)
        self.session = {"pid": 7, "sessionId": "first", "status": "idle", "statusUpdatedAt": START * 1000 + 9000,
                        "startedAt": START * 1000}
        for target, value in (("loop.sessions", lambda seat: iter([("%1", 0, self.session)])),
                              ("loop.model_process", lambda pane, s: None)):
            hook = patch(target, value)
            hook.start()
            self.addCleanup(hook.stop)

    def transcript(self, folder="x"):
        return os.path.join(self.projects, folder, self.session["sessionId"] + ".jsonl")

    def write(self, *rows, mode="w", end="\n", folder="x"):
        with open(self.transcript(folder), mode) as f:
            f.write("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows)[:-1] + end)

    def seen(self):
        return loop.claude("%1", None)

    def prompt(self, *rows):
        """True, False, or None when the observation says nothing."""
        if rows:
            self.write(*rows)
        return self.seen().get("user_prompt")

    def test_fixed_lines_do_not_count_at_any_size(self):
        for tokens in (20_000, 55_000, 60_000, 120_000):
            for line in FIXED:
                for row in (user(line), user(text(line)), queued(line), queued(text(line), commandMode="prompt")):
                    with self.subTest(tokens=tokens, line=line, kind=row["type"]):
                        self.assertIs(self.prompt(row, answer(tokens)), False)
                        self.assertEqual(self.seen()["used"], tokens)
        for name, args in (("/clear", ""), ("/compact", ""), ("/rename", "new-name")):
            self.assertIs(self.prompt(user(command(name, args))), False)

    def test_socket_peer_wrapper_requires_exact_envelope_and_fixed_body(self):
        run = RUN.format("next")
        queued = {"type": "queue-operation", "operation": "enqueue", "content": run}
        peer = {"kind": "peer", "from": "other"}
        header, footer = "Incoming message:", "End of message."
        wrapper = sha256((header + "\n\n" + footer).encode()).hexdigest()
        wrapped = f"{header}\n{run}\n\n{footer}"
        with patch.object(claude_transcript, "_PEER_WRAPPER", wrapper):
            self.assertIs(self.prompt(queued, user(wrapped, origin=peer)), False)
            self.assertIs(self.prompt(queued, user(wrapped, origin=peer, isMeta=True)), False)
            self.assertIs(self.prompt(queued, user(wrapped.replace(run, "work"), origin=peer, isMeta=True)), True)
            self.assertIs(self.prompt(user("work", origin=peer, isMeta=True, isSidechain=True)), False)
            self.assertIs(self.prompt(user(text(wrapped), origin=peer)), False)
            for body in ("other request", run + " now", "prefix " + run, run + "\nkeep going", "/clear"):
                self.assertIs(self.prompt(queued, user(wrapped.replace(run, body), origin=peer)), True)
            self.assertIs(self.prompt(queued, user(wrapped + " extra", origin=peer)), True)
            self.assertIs(self.prompt(queued, user(wrapped, origin={"kind": "human"})), True)
            self.assertIs(self.prompt(queued, user(wrapped, origin=peer), user("work", origin=peer)), True)

    def test_the_line_in_its_named_envelope_is_no_prompt(self):
        run = RUN.format("next")
        current = f'<cross-session-message from-name="AEM">\n(sample) {run}\n</cross-session-message>'
        legacy = f'<cross-session-message from-name="AEM (sample)">\n{run}\n</cross-session-message>'
        def queued(content, **more):
            return {"type": "queue-operation", "operation": "enqueue", "content": content, **more}
        def wrapped(content):
            return user(f"Incoming message:\n{content}\n\nEnd of message.", origin=peer, isMeta=True)
        with patch.object(claude_transcript, "_PEER_WRAPPER", sha256(b"Incoming message:\n\nEnd of message.").hexdigest()):
            tagged = current.replace("(sample)", "(sample) [123456abcdef]")
            for named, name in ((tagged, "AEM"), (current, "AEM"), (legacy, "AEM (sample)")):
                peer = {"kind": "peer", "from": "unknown", "name": name}
                self.assertIs(self.prompt(queued(named), wrapped(named)), False)
                for other in (named.replace("AEM", "other"), named.replace(" next ", " report "), named + "\nmore",
                              named.replace(" from-name", ' from-mode="bypass" from-name'), named.replace("\n</", "\nand more\n</"),
                              named.replace(run, run + " && more"), named.replace(run, "/clear"), named.replace("sample", "x" * 61)):
                    with self.subTest(other=other):
                        self.assertIs(self.prompt(queued(other)), True)
                        self.assertIs(self.prompt(wrapped(other)), True)
                self.assertIs(self.prompt(queued(named, origin={"kind": "human"})), True)
                self.assertIs(self.prompt(user(named, origin={"kind": "human"})), True)

    def test_anything_near_a_fixed_line_is_a_prompt(self):
        run = RUN.format("next")
        for line in ("hi", run + " now", "Please " + run, run + "\nand fix it", " " + run, run.replace("next", "report"),
                     run.replace("next", "clear"), run.replace("next", "restart"), run.replace("python3", "python"),
                     run.replace("eng.py", "other.py"), run.replace("--from ada", "--from"), run.replace("ada", "a;b"),
                     run.replace("/srv/team", "team"), run.replace("/srv/team", "/srv/$x"), run + " --extra x",
                     "/clear now", "/compact keep the plan", "/rename", "/rename two words", "/rename a;b", "/other",
                     command("/compact", "keep the plan"), command("/other"), command("/rename", "two words"),
                     command("/clear", message="other"), command("/clear") + " fix it", "<bash-input>ls</bash-input>"):
            for row in (user(line), user(text(line)), queued(line), queued(text(line), commandMode="prompt")):
                with self.subTest(line=line, kind=row["type"]):
                    self.assertIs(self.prompt(row, answer()), True)

    def test_structured_and_queued_prompts_are_recognized(self):
        image = {"type": "image", "source": {}}
        fixed = RUN.format("next")
        for row in (user(text(fixed, "and fix it")), user(text("fix it", fixed)), user([image]), user([*text(fixed), image]), queued([image]),
                    user([{"type": "tool_result", "content": "ok"}, *text("stop that")]),
                    queued("ls", commandMode="bash"),
                    {"type": "queue-operation", "operation": "enqueue", "timestamp": at(1), "content": "fix it"},
                    user("<system-reminder>a</system-reminder> fix it <system-reminder>b</system-reminder>"),
                    user("<task-notification>typed by hand</task-notification>", origin={"kind": "human"})):
            with self.subTest(row=row):
                self.assertIs(self.prompt(user(fixed), row), True)

    def test_noise_of_the_program_is_no_prompt(self):
        for row in (user("caveat", isMeta=True), user("work of a helper", isSidechain=True),
                    user([{"type": "tool_result", "content": "fix it"}]),
                    user([{"type": "tool_result", "content": "ok"}, *text("<system-reminder>note</system-reminder>")]),
                    user("<local-command-stdout>Compacted</local-command-stdout>"), user("[Request interrupted by user]"),
                    user("<task-notification>done</task-notification>"), user("done", origin={"kind": "task-notification"}),
                    queued("done", commandMode="task-notification"), queued("note", isMeta=True),
                    {"type": "queue-operation", "operation": "enqueue", "content": "<task-notification>x</task-notification>"},
                    {"type": "queue-operation", "operation": "remove"}, {"type": "attachment", "attachment": {"type": "date"}},
                    user("The session is being continued.", isCompactSummary=True)):
            with self.subTest(row=row):
                self.assertIs(self.prompt(user(RUN.format("next")), answer(), row), False)

    def test_an_earlier_prompt_counts_until_the_session_changes(self):
        fixed = user(RUN.format("next"), 5)
        self.assertIs(self.prompt(user("fix it"), answer()), True)
        noise = {"type": "attachment", "attachment": {"type": "file", "content": "x" * (5 << 20)}}     # beyond the tail
        self.write(noise, {"type": "system", "subtype": "compact_boundary", "timestamp": at(4)},
                   user("Summary", 4, isCompactSummary=True), fixed, answer(30_000, 6), mode="a")
        for forget in (False, True):
            with self.subTest(forget=forget):
                if forget:
                    claude_transcript._scans.clear()
                self.assertIs(self.prompt(), True)
        self.session.update(sessionId="second", sessionSince=(START + 60) * 1000)
        self.assertIs(self.prompt(user(command("/clear"), 60), user(RUN.format("next"), 61), answer(120_000, 62)), False)
        self.assertEqual(self.seen()["session_started_at"], START + 60)
        self.write(user("fix it", 63), mode="a")
        self.assertIs(self.prompt(), True)

    def test_uncertain_evidence_says_nothing_but_a_known_prompt_stands(self):
        fixed = user(RUN.format("next"))
        for bad in ('{"type": "user", "mess', "[1]", '{"usage": 3}', '{"type": "user", "message": 3}', user(None),
                    user([{"type": "new-kind"}]), user(["fix it"]), queued(None), {"type": "attachment", "attachment": 3}):
            with self.subTest(bad=bad):
                self.assertIsNone(self.prompt(fixed, bad, answer()))
                self.assertEqual(self.seen()["used"], 20_000)
                self.assertIs(self.prompt(fixed, bad, user("fix it")), True)
        boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": at(0)}
        self.assertIsNone(self.prompt(boundary, user("Summary", isCompactSummary=True), fixed))     # its history is elsewhere

    def test_an_unfinished_last_line_is_read_again(self):
        self.write(user(RUN.format("next")))
        row = json.dumps(user("fix it"))
        self.write(row[:30], mode="a", end="")
        self.assertIsNone(self.prompt())
        with open(self.transcript(), "a") as f:
            f.write(row[30:])
        self.assertIs(self.prompt(), True)
        self.write(user(RUN.format("next")), user(RUN.format("save")), end="")
        self.assertIs(self.prompt(), False)

    def test_only_new_lines_are_read(self):
        self.write(user(RUN.format("next")), answer())
        with patch.object(claude_transcript, "_add_line", wraps=claude_transcript._add_line) as add:
            def lines():
                self.prompt()
                read = [c.args[1] for c in add.call_args_list if c.args[1]]
                add.reset_mock()
                return len(read)
            self.assertEqual([lines(), lines()], [2, 0])
            self.write(user(RUN.format("save")), mode="a")
            self.assertEqual([lines(), lines()], [1, 0])
            self.write(user("fix it"), user("more"), mode="a")
            self.assertEqual([lines(), lines()], [1, 0])        # the first real prompt settles it
        self.assertNotIn("fix it", repr(claude_transcript._scans))

    def test_a_long_transcript_is_unknown_until_it_is_read(self):
        self.write(*[user(RUN.format("next"))] * 4)
        with patch.object(claude_transcript, "SCAN", os.path.getsize(self.transcript()) // 2):
            self.assertEqual([self.prompt(), self.prompt()], [None, False])

    def test_a_rewritten_transcript_is_read_from_the_start(self):
        fixed = user(RUN.format("next"))
        self.assertIs(self.prompt(fixed, fixed), False)
        self.assertIs(self.prompt(user("fix it" + "x" * 500), fixed, fixed), True)      # same file, longer
        self.assertIs(self.prompt(fixed), False)                                        # shorter
        self.write(user("fix it"))
        os.replace(self.transcript(), self.transcript() + ".new")
        self.write(fixed, fixed)
        self.assertIs(self.prompt(), False)

    def test_forgotten_transcripts_do_not_pile_up(self):
        with patch.object(claude_transcript, "SCANS", 2):
            for name in ("a", "b", "c"):
                self.session["sessionId"] = name
                self.prompt(user(RUN.format("next")))
        self.assertEqual(len(claude_transcript._scans), 2)

    def test_no_transcript_is_empty_only_when_that_is_certain(self):
        self.assertIs(self.prompt(), False)
        self.assertEqual(self.seen()["session_started_at"], START)
        for changed in ({"promptedAt": START * 1000}, {"status": "busy"}, {"status": None}):
            with self.subTest(changed=changed), patch.dict(self.session, changed):
                self.assertIsNone(self.prompt())
        with patch("os.access", return_value=False):
            self.assertIsNone(self.prompt())
        with patch("os.scandir", side_effect=PermissionError):
            self.assertIsNone(self.prompt())
        self.write(user(RUN.format("next")))
        with patch.object(claude_transcript, "open", side_effect=PermissionError, create=True):
            self.assertEqual(claude_transcript.prompt_evidence(self.transcript()), {})

    def test_two_transcripts_of_one_session_are_joined(self):
        os.makedirs(os.path.join(self.projects, "y"))
        rows = {True: [user("fix it", 9)], False: [user(RUN.format("next"), 5)], None: [user(None, 7)]}
        for x, y, expected in ((True, False, True), (False, True, True), (None, True, True), (None, False, None),
                               (False, None, None), (False, False, False)):
            with self.subTest(x=x, y=y):
                self.write(*rows[x])
                self.write(*rows[y], folder="y")
                self.assertIs(self.prompt(), expected)

    def test_session_start_is_never_later_than_its_first_record(self):
        first = user(RUN.format("next"), 30)
        for since, started, expected in ((None, START, START), (None, START + 500, START + 30), (START + 29, START, START + 29),
                                         (START + 500, START, START + 30), (None, None, None), ("x", START, None)):
            with self.subTest(since=since, started=started):
                stamp = lambda v: v * 1000 if isinstance(v, int) else v
                self.session.update(sessionSince=stamp(since), startedAt=stamp(started))
                self.write(first)
                self.assertEqual(self.seen().get("session_started_at"), expected)
        self.session.update(sessionSince=None, startedAt=START * 1000)
        self.write({"type": "user", "message": {"content": "/clear"}})
        self.assertNotIn("session_started_at", self.seen())
