"""Pin the foreground process and recheck its identity before delivery."""
import unittest

from test_codex_input import DeliveryCase, PLACEHOLDER


class Placement(DeliveryCase):
    def missing_process(self, observations, *panes, children=False):
        pids = tuple(int(self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")) for pane in panes)
        return f"""process_table = probe.process_table
observations = 0
def observe(run):
    global observations
    observations += 1
    (a._LOCK_DIR.parent / 'observations').write_text(str(observations))
    table = process_table(run)
    if observations in {observations!r}:
        pids = [pid for pid, row in table.items() if row[0] in {pids!r}] if {children!r} else {pids!r}
        for pid in pids:
            table.pop(pid, None)
    return table
probe.process_table = observe
"""

    def test_missing_member_process_is_observed_once_more_before_input(self):
        pane = self.pane(mode="paste-burst")
        line = self.line("next")
        result = self.send(line, seam=self.missing_process((1, 3, 5), pane))
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.path / "observations").read_text(), "6")
        self.assertEqual(self.received(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])

    def test_missing_native_child_is_observed_again_before_enter(self):
        pane = self.pane(wrapper=True)
        line = self.line("next")
        result = self.send(line, seam=self.missing_process((3,), pane, children=True))
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.path / "observations").read_text(), "4")
        self.assertEqual(self.received(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])

    def test_persistent_missing_member_process_refuses_after_one_fresh_observation(self):
        for missing, count, code in (((1, 2), 2, 4), ((3, 4), 4, 5)):
            with self.subTest(missing=missing):
                pane = self.pane()
                line = self.line("next")
                result = self.send(line, seam=self.missing_process(missing, pane))
                self.assertEqual(result.returncode, code, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), str(count))
                screen = self.tmux("capture-pane", "-p", "-t", pane)
                self.assertIn(PLACEHOLDER if code == 4 else "› " + line, screen)
                self.assertEqual(self.received(), [])
                self.assertFalse((self.path / "enter-events").exists())
                self.tmux("kill-pane", "-t", pane)

    def test_ambiguous_member_placement_refuses_on_either_observation(self):
        other = self.pane()
        pane = self.pane()
        for seam, count in ((self.missing_process((2,), pane), "1"),
                            (self.missing_process((1,), other, pane), "2")):
            with self.subTest(count=count):
                result = self.send(self.line("next"), seam=seam)
                self.assertEqual(result.returncode, 4, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), count)
                self.assertEqual(self.received(), [])
                self.assertFalse((self.path / "enter-events").exists())

    def test_missing_member_process_does_not_retry_past_probe_errors(self):
        other = self.pane(marker="other")
        pane = self.pane()
        pid = self.tmux("display-message", "-p", "-t", other, "#{pane_pid}")
        for error in ("PermissionError", "probe.ForegroundConflict"):
            with self.subTest(error=error):
                seam = self.missing_process((1,), pane) + f"""foreground = probe.foreground
def inspect(root, tty, table):
    if observations == 1 and root == {pid}:
        raise {error}
    return foreground(root, tty, table)
probe.foreground = inspect
"""
                result = self.send(self.line("next"), seam=seam)
                self.assertEqual(result.returncode, 4, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), "1")
                self.assertEqual(self.received(), [])

    def failing(self, pane, looks, body, name="member_markers", native=False):
        """Make one probe of a pane's process fail in the numbered process listings."""
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        return self.missing_process((), pane) + f"""real_{name} = probe.{name}
def fail_{name}(pid):
    if pid == {pid} and observations in {looks!r}:
        {body}
    return real_{name}(pid)
probe.{name} = fail_{name}
"""

    def test_a_short_helper_in_the_codex_job_does_not_lose_enter(self):
        for wrapper in (False, True):
            with self.subTest(wrapper=wrapper):
                pane = self.pane(mode="helper 1.2", wrapper=wrapper)
                line = self.line("next")
                self.enters_once(self.send(line), line)
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_a_helper_that_stays_refuses_enter(self):
        self.pane(mode="helper 5")
        line = self.line("next")
        self.refuses_enter(self.send(line), line, "no unique foreground", "A child of Codex shares its foreground job")

    def test_one_failed_read_of_the_pinned_process_does_not_lose_enter(self):
        for name, body in (("member_markers", "raise OSError('process arguments changed')"), ("member_markers", "return set()"),
                           ("_executable", "raise OSError('foreground executable unavailable')")):
            with self.subTest(name=name, body=body):
                pane = self.pane()
                line = self.line("next")
                self.enters_once(self.send(line, seam=self.failing(pane, (3,), body, name)), line)
                self.assertEqual((self.path / "observations").read_text(), "4")
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_one_failed_read_of_the_wrapper_or_birth_does_not_lose_enter(self):
        for wrapper in (True, False):
            with self.subTest(wrapper=wrapper):
                pane = self.pane(wrapper=wrapper)
                line = self.line("next")
                seam = self.failing(pane, (3,), "raise OSError('process arguments changed')")
                if not wrapper:
                    seam = self.missing_process((), pane) + """started = a.process_started
a.process_started = lambda pid: None if observations == 3 else started(pid)
"""
                self.enters_once(self.send(line, seam=seam), line)
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_an_unreadable_unrelated_pane_does_not_stop_the_second_look(self):
        other = self.pane(marker="other")
        pane = self.pane()
        line = self.line("next")
        seam = self.failing(other, range(9), "raise PermissionError('unrelated')")
        miss = self.missing_process((3,), pane).replace("def observe", "def observe_pinned").replace("= observe\n", "= observe_pinned\n")
        self.enters_once(self.send(line, seam=miss + seam.partition("probe.process_table = observe\n")[2]), line)

    def test_a_slow_second_look_does_not_lose_enter(self):
        pane = self.pane()
        line = self.line("next")
        seam = self.missing_process((3,), pane) + """listed = probe.process_table
def slow(run):
    if observations == 3:
        import time
        time.sleep(0.4)
    return listed(run)
probe.process_table = slow
"""
        self.enters_once(self.send(line, seam=seam), line)

    def test_a_second_failed_look_names_its_reason(self):
        for name, body, reason in (("member_markers", "raise OSError('changed')", "changed"),
                                   ("member_markers", "return set()", "shows no name"),
                                   ("_executable", "raise OSError('unavailable')", "unavailable")):
            with self.subTest(name=name, body=body):
                pane = self.pane()
                line = self.line("next")
                self.refuses_enter(self.send(line, seam=self.failing(pane, (3, 4), body, name)), line, "no unique foreground", reason)
                self.assertEqual((self.path / "observations").read_text(), "4")
                self.tmux("kill-pane", "-t", pane)
                (self.path / "paste-events").unlink()

    def test_a_denied_or_conflicting_look_is_not_repeated_before_enter(self):
        for name, body, reason in (("member_markers", "raise PermissionError('denied')", "denied"),
                                   ("member_markers", "return {'other'}", "no unique foreground"),
                                   ("member_markers", "return {'worker', 'other'}", "conflicting environment")):
            with self.subTest(body=body):
                pane = self.pane()
                line = self.line("next")
                self.refuses_enter(self.send(line, seam=self.failing(pane, (3,), body, name)), line, reason)
                self.assertEqual((self.path / "observations").read_text(), "3")
                self.tmux("kill-pane", "-t", pane)
                (self.path / "paste-events").unlink()

    def test_a_second_claim_during_the_second_look_refuses_enter(self):
        other = self.pane(marker="other")
        pane = self.pane()
        line = self.line("next")
        seam = self.missing_process((3,), pane) + self.failing(other, (4,), "return {'worker'}").partition("probe.process_table = observe\n")[2]
        self.refuses_enter(self.send(line, seam=seam), line, "2 panes show its name")

    def test_changed_member_process_after_a_missing_observation_refuses_enter(self):
        pane = self.pane()
        seam = self.missing_process((3,), pane) + """started = a.process_started
def identity(pid):
    return started(pid) if observations < 4 else ['replacement']
a.process_started = identity
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("placement or process changed", result.stdout)
        self.assertIn("before Enter", result.stdout)
        self.assertEqual((self.path / "observations").read_text(), "4")
        self.assertIn("› " + line, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])
        self.assertFalse((self.path / "enter-events").exists())

    def test_pid_pin_and_actual_foreground_executable(self):
        pane = self.pane()
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        result = self.send(self.line("next"), "--pid", pid, fixture=False)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("foreground Codex", result.stdout)
        result = self.send(self.line("next"), "--pid", pid)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [self.line("next")])

    def test_duplicate_marker_and_numeric_fallback_refuse(self):
        pane = self.pane(marker="")
        self.cfg["members"]["worker"]["pane"] = pane
        self.configure()
        self.assertEqual(self.send("/clear").returncode, 4)
        self.pane()
        self.pane()
        self.assertEqual(self.send("/clear").returncode, 4)
        self.assertEqual(self.received(), [])

    def test_member_skips_unrelated_shell_environment_and_inaccessible_codex(self):
        shell = self.tmux("display-message", "-p", "-t", "example:0", "#{pane_pid}")
        unrelated = self.pane(marker="other")
        other_pid = self.tmux("display-message", "-p", "-t", unrelated, "#{pane_pid}")
        self.pane()
        seam = f"""markers = probe.member_markers
def inspect(pid):
    if pid == {shell}:
        raise AssertionError('unrelated shell environment was read')
    if pid == {other_pid}:
        raise PermissionError('unrelated Codex environment is inaccessible')
    return markers(pid)
probe.member_markers = inspect
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [line])

    def test_inaccessible_target_and_conflicting_wrapper_refuse(self):
        pane = self.pane()
        native = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        seam = f"""markers = probe.member_markers
def inspect(pid):
    if pid == {native}:
        raise PermissionError('target environment is inaccessible')
    return markers(pid)
probe.member_markers = inspect
"""
        result = self.send(self.line("next"), seam=seam)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("no unique foreground", result.stdout)
        self.tmux("kill-pane", "-t", pane)

        pane = self.pane(wrapper=True)
        root = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        seam = ("markers = probe.member_markers; "
                f"probe.member_markers = lambda pid: {{'other'}} if pid == {root} else markers(pid); ")
        result = self.send(self.line("next"), seam=seam)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("conflicting environment", result.stdout)
        self.assertEqual(self.received(), [])

    def test_pinned_lead_checks_only_its_own_pane(self):
        other = self.pane(marker="other", installed=True)
        other_pid = self.tmux("display-message", "-p", "-t", other, "#{pane_pid}")
        pane = self.pane(marker="", installed=True)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        seam = f"""inspect = probe.foreground
def foreground(pid, tty, table):
    if pid == {other_pid}:
        raise AssertionError('unrelated pane was probed')
    return inspect(pid, tty, table)
probe.foreground = foreground
"""
        line = self.line("notices", "owner")
        result = self.send(line, "--lead", who="owner", seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [line])

    def test_missing_server_pin_copy_mode_and_wrap_refuse_before_typing(self):
        pane = self.pane(width=80)
        result = self.send(self.line("next"))
        self.assertIn("wrap", result.stdout)
        self.tmux("copy-mode", "-t", pane)
        self.assertNotEqual(self.send("/clear").returncode, 0)
        self.tmux("send-keys", "-X", "-t", pane, "cancel")
        self.pin(["1", "2"])
        result = self.send("/clear")
        self.assertIn("does not match", result.stdout)
        self.assertIn(PLACEHOLDER, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])


if __name__ == "__main__":
    unittest.main()
