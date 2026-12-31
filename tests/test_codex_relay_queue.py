"""Queue to the thread that a relayed snapshot of the same process names. Codex is a stand-in in a private pane."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_codex_identity as identity
import test_codex_queue as base
import test_codex_snapshot as snapshots
from test_eng import eng
from agents import codex_layout, codex_provider, codex_queue, codex_snapshot
from cli import codex_input as cli
from domain.values import ActionKind

THREAD, OTHER, FOOTER = base.THREAD, base.OTHER, base.FOOTER
FALLBACK = base.refused("guarded composer fallback")
OPTIONS = list(codex_layout.LAUNCH_OPTIONS)
PLAIN = identity.MODEL + " · Context 37% left · ? for shortcuts"


def snapshot(thread=THREAD, state="ready"):
    data = snapshots.snapshot(thread)
    data["thread"]["agent"]["state"] = state
    return data


class Relayed(base.QueueDelivery):
    def setUp(self):
        super().setUp()
        self.status = Path(self.folder, "status")
        self.status.mkdir()
        born = patch.object(codex_queue, "process_started_at", side_effect=lambda birth: self.born)
        born.start()
        self.addCleanup(born.stop)
        self.born = time.time() - 60
        self.launch()
        self.save()

    def save(self, *args, age=0, who="member", **more):
        file = self.status / f"{who}.json"
        file.write_text(json.dumps(snapshot(*args, **more)))
        os.utime(file, (time.time() - age,) * 2)
        return file

    def launch(self, *, custom=False, who="member", folder=None, extra=(), marker=None, home="/sample", words=None):
        file = f"{folder or self.folder}/status/{who}.json"
        words = words or (snapshots.relay_options(file) if custom else codex_provider.builtin_overrides(file))
        self._invocation.return_value = (list(map(os.fsencode, ["codex", *words, *OPTIONS, *extra])), list(map(os.fsencode, [
            "HOME=" + home, "ENG_DIR=" + (folder or self.folder), "ENG_MEMBER=" + (who if marker is None else marker)])))

    def go(self, *, lead=False, action=None, run=None):
        self.delivery.attempted = False
        self.delivery.send.reset_mock()
        self.delivery.run.reset_mock()
        self.delivery.run.side_effect = run or [base.HELP, f"Queued message {base.QUEUED} for thread {THREAD}.\n"]
        self.line = None
        code, output, self.line = self.invoke(action or (ActionKind.WAKE_LEAD if lead else ActionKind.NEXT), lead=lead)
        return code, output

    def queued(self, **more):
        self.assertEqual(self.go(**more), (0, "queued"))
        self.delivery.run.assert_called_with(self.binary, "queue", "--thread", THREAD, "--message", str(self.line))
        self.delivery.send.assert_not_called()

    def test_own_footer_and_snapshot_agree_for_member_and_lead(self):
        self.queued()
        self.launch(extra=("--model", "sample"))
        self.queued()
        self.delivery.capture.return_value = base.frame(lead=True)
        self.launch(who="lead", marker="")
        self.save(who="lead")
        self.queued(lead=True)

    def test_custom_footer_queues_to_the_reported_thread(self):
        self.launch(custom=True)
        for footer in (FOOTER, f"{FOOTER} · {THREAD}"):
            self.delivery.capture.return_value = base.frame(footer, status=False)
            with self.subTest(footer=footer):
                self.queued()
        for name, footer, more in (("other thread below", f"{FOOTER} · {OTHER}", {}), ("working", FOOTER, {"state": "working"}),
                                   ("unknown state", FOOTER, {"state": "Ready"}), ("old", FOOTER, {"age": 20})):
            self.delivery.capture.return_value = base.frame(footer, status=False)
            self.save(**more)
            with self.subTest(name):
                self.assertEqual(self.go(), FALLBACK)
                self.delivery.run.assert_not_called()

    def test_disagreement_with_the_own_footer_sends_nothing(self):
        for more in (dict(thread=OTHER), dict(state="working"), dict(state="waiting")):
            with self.subTest(more=more):
                self.save(more.get("thread", THREAD), state=more.get("state", "ready"))
                self.assertEqual(self.go(), base.refused("Codex footer and status snapshot disagree"))
                self.delivery.run.assert_not_called()
                self.delivery.send.assert_not_called()

    def test_without_a_good_snapshot_of_this_process_the_composer_is_used(self):
        def fallback(name):
            with self.subTest(name):
                self.assertEqual(self.go(), FALLBACK)
                self.delivery.run.assert_not_called()
        self.save(age=20)
        fallback("old")
        self.save(age=5)
        self.born = time.time() - 3
        fallback("of the process before")
        self.born -= 60
        file = self.save()
        file.write_text("{")
        fallback("malformed")
        file.unlink()
        fallback("missing")
        self.save(who="other")
        self.launch(who="other", marker="member")
        fallback("file of another member")
        self.launch(who="other")
        fallback("process of another member")
        self.save()
        elsewhere = Path(self.folder, "elsewhere")
        (elsewhere / "status").mkdir(parents=True)
        (elsewhere / "status/member.json").write_text(json.dumps(snapshot()))
        self.launch(folder=str(elsewhere))
        fallback("another team")

    def test_a_changed_launch_or_home_gives_no_queue(self):
        file = f"{self.folder}/status/member.json"
        good = codex_provider.builtin_overrides(file)
        for name, more in {"script": dict(words=[*good[:3], good[3].replace("codex_footer", "footer"), *good[4:]]),
                           "provider": dict(words=[*good[:5], good[5].replace("statusline\"", "show\"")]),
                           "order": dict(words=[*good[2:4], *good[:2], *good[4:]]), "extra": dict(extra=("--remote", "x")),
                           "home": dict(home="/other")}.items():
            self.launch(**more)
            with self.subTest(name):
                self.assertIsNone(codex_layout.declared(31, self.delivery.env))
                self.assertEqual(self.go(), FALLBACK)
                self.delivery.run.assert_not_called()
        self.launch(custom=True, home="/other")
        self.delivery.capture.return_value = base.frame(FOOTER, status=False)
        self.assertEqual(self.go(), FALLBACK)
        self.delivery.run.assert_not_called()

    def test_a_snapshot_that_changes_or_expires_after_help_blocks_both_routes(self):
        for name, change in {"thread": lambda: self.save(OTHER), "state": lambda: self.save(state="working"),
                             "age": lambda: self.save(age=20), "gone": lambda: self.save().unlink()}.items():
            def run(*words, **more):
                change()
                return base.HELP
            self.save()
            with self.subTest(name):
                code, output = self.go(run=run)
                self.assertEqual(code, 2)
                self.assertRegex(output, "disagree|changed or expired before queueing")
                self.assertEqual(self.delivery.run.call_count, 1)
                self.delivery.send.assert_not_called()
                self.assertFalse(self.delivery.attempted)

    def test_slash_and_welcome_keep_the_guarded_composer(self):
        self.assertEqual(self.go(action=ActionKind.CLEAR), FALLBACK)
        self.delivery.capture.return_value = base.frame(history=base.WELCOME, draft="Ask Codex to do anything")._replace(native_placeholder=True)
        self.assertEqual(self.go(), FALLBACK)
        self.delivery.run.assert_not_called()

    def test_truncated_and_malformed_builtin_args_are_rejected(self):
        good = codex_provider.builtin_overrides(f"{self.folder}/status/member.json")
        for bad in (good[:5], good[:4], [*good[:3], "mcp_servers.aem_status.args={", "-c", good[5]],
                    [*good[:3], 'mcp_servers.aem_status.args=["-u"]', "-c", good[5]]):
            with self.subTest(bad=bad):
                self.assertFalse(codex_layout.builtin(bad))
                self.assertEqual(codex_snapshot._relay(bad), (None, bad))
                self.launch(words=bad)
                self.assertIsNone(codex_layout.declared(31, self.delivery.env))


class Panes(snapshots.Panes):
    """Real delivery to a launched stand-in, through its real process arguments, files and composer."""

    def send(self, kind="next"):
        who = self.who
        args = [sys.executable, os.path.join(base.cli._PROGRAM.rpartition("/")[0], "agents", "codex_input.py"), "--dir", self.team, "--from", who,
                *(["--lead"] if who == "lead" else [])]
        self.line = f"Run: {eng.command('notices' if who == 'lead' else kind, who)}"
        return subprocess.run(args, input=self.line, capture_output=True, text=True, timeout=20)

    def test_custom_footer_delivers_only_with_a_recent_matching_snapshot(self):
        for lead in (False, True):
            with self.subTest(lead=lead):
                self.launch(PLAIN, lead=lead)
                self.save(snapshot(identity.A))
                result = self.send()
                self.assertEqual((result.returncode, result.stdout.strip()), (0, "queued"), result.stderr)
                self.assertEqual(self.queued(), [f"{identity.A} (one) {self.line}"])
                self.assertEqual(self.queued("typed"), [])
                Path(self.dir, "queued").unlink()
                for data, age in ((snapshot(identity.A), 30), (snapshot(identity.A, "working"), 0)):
                    self.save(data, age)
                    line = "(one) " + self.line
                    self.write("echo", PLAIN, prompt=line, history=("• gpt-0.1 reply",))
                    self.write("next", PLAIN, prompt="", history=("• gpt-0.1 reply",))
                    self.assertNotEqual(self.send().stdout.strip(), "queued")
                    self.assertEqual(self.queued(), [])
                    self.restart(lead)

    def restart(self, lead):
        self.tmux("kill-pane", "-t", self.target)
        Path(self.dir, "typed").unlink(missing_ok=True)
        self.launch(PLAIN, lead=lead)

    def test_own_footer_delivers_and_refuses_a_conflict(self):
        footer = identity.ready()
        self.declare(None)
        self.who = "ben"
        self.file = Path(os.path.realpath(self.team), "status", "ben.json")
        self.file.parent.mkdir(exist_ok=True)
        with patch.object(codex_provider, "_config", return_value={}):
            self.start(footer, launched=True, history=("• gpt-0.1 reply",))
        self.save(snapshot(identity.A))
        self.assertEqual(self.seen()["session"], identity.A)
        result = self.send()
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "queued"), result.stderr)
        self.assertEqual(self.queued(), [f"{identity.A} (one) {self.line}"])
        self.save(snapshot(identity.B))
        conflict = self.send()
        self.assertEqual((conflict.returncode, conflict.stdout.strip()), base.refused("Codex footer and status snapshot disagree"))
        self.write("now", footer)
        self.assertEqual((len(self.queued()), self.queued("typed")), (1, []))


for _case, _parent in ((Relayed, base.QueueDelivery), (Panes, snapshots.Panes)):      # only the setup is shared
    for _name in dir(_parent):
        if _name.startswith("test_") and _name not in vars(_case):
            setattr(_case, _name, None)
del _case, _parent


if __name__ == "__main__":
    unittest.main()
