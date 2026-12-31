"""Exercise statusline capture with temporary projects and local shell commands."""
import json
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest


WRAPPER = Path(__file__).resolve().parents[1] / "eng/agents/statusline.py"
SESSION = "shared-id_1"
KEY = {"claude": "session_id", "agy": "conversation_id"}


class Statusline(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.repo("sample project")
        self.team = self.make_team(self.project)
        self.other = self.repo("other project")
        self.other_team = self.make_team(self.other)
        echo = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stderr.write('sample stderr\\n')"
        self.echo = shlex.join([sys.executable, "-c", echo])

    def repo(self, name):
        project = self.root / name
        project.mkdir(mode=0o700)
        (project / ".git").mkdir()
        return project

    def make_team(self, project):
        (project / ".temp").mkdir(mode=0o700)
        team = project / ".temp/eng-mgr"
        team.mkdir(mode=0o700)
        (team / "team.json").write_text("{}", encoding="utf-8")
        (team / "team.json").chmod(0o600)
        return team

    def payload(self, assistant="claude", project=None, session=SESSION, **extra):
        workspace = {"project_dir": str(self.project if project is None else project), "current_dir": str(self.other)}
        payload = {"workspace": workspace, KEY[assistant]: session, **extra}
        return b" \r\n" + json.dumps(payload, ensure_ascii=False, indent=2).encode() + b"\r\n"

    def run_wrapper(self, data, *args, cwd=None, env=None, harness=None):
        launcher = [] if harness is None else ["-c", harness]
        return subprocess.run([sys.executable, *launcher, str(WRAPPER), *args], input=data,
                              cwd=self.other if cwd is None else cwd, env={} if env is None else env,
                              capture_output=True, timeout=5)

    def snapshot(self, team, assistant="claude"):
        return team / "status" / f"{assistant}-{SESSION}.json"

    def assert_forwarded(self, data, assistant="claude", harness=None):
        result = self.run_wrapper(data, assistant, self.echo, harness=harness)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, data, b"sample stderr\n"))

    def test_same_session_is_separate_for_each_assistant_and_project(self):
        expected = {}
        for project, team, misleading in ((self.project, self.team, self.other),
                                           (self.other, self.other_team, self.project)):
            for assistant in KEY:
                data = self.payload(assistant, project, cwd=str(misleading), model="é")
                env = {} if assistant == "claude" else {"ENG_DIR": str(misleading / ".temp/eng-mgr"),
                                                         "TMUX": "sample", "GIT_DIR": str(misleading / ".git")}
                result = self.run_wrapper(data, assistant, cwd=misleading, env=env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
                expected[self.snapshot(team, assistant)] = data
        for path, data in expected.items():
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for team in (self.team, self.other_team):
            self.assertEqual(set((team / "status").iterdir()), {self.snapshot(team, assistant) for assistant in KEY})

    def test_uses_nearest_team_and_stops_at_nested_git_directory_or_file(self):
        near = self.project / "near"
        leaf = near / "leaf"
        leaf.mkdir(parents=True)
        near_team = self.make_team(near)
        data = self.payload(project=leaf)
        self.assert_forwarded(data)
        self.assertEqual(self.snapshot(near_team).read_bytes(), data)
        self.assertFalse((self.team / "status").exists())

        for kind in ("directory", "file"):
            with self.subTest(git=kind):
                inner = near / kind
                child = inner / "child"
                child.mkdir(parents=True)
                if kind == "directory":
                    (inner / ".git").mkdir()
                else:
                    (inner / ".git").write_text("gitdir: ../sample-worktree\n", encoding="utf-8")
                nested = self.payload(project=child)
                self.assert_forwarded(nested)
                self.assertEqual(self.snapshot(near_team).read_bytes(), data)
                self.assertFalse((self.team / "status").exists())
                nested_team = self.make_team(inner)
                self.assert_forwarded(nested)
                self.assertEqual(self.snapshot(nested_team).read_bytes(), nested)

    def test_original_shell_command_runs_once_after_atomic_capture(self):
        before = self.payload(model="early")
        self.assert_forwarded(before)
        snapshot = self.snapshot(self.team)
        expected_cwd = self.other / "sample marker"
        data = self.payload(model="later")
        assert_saved = "import sys; from pathlib import Path; assert Path(sys.argv[1]).read_bytes() == sys.stdin.buffer.read()"
        command = f"printf x >> 'sample marker'; {shlex.join([sys.executable, '-c', assert_saved, str(snapshot)])}"
        command += " && printf 'sample out\\n' && printf 'sample err\\n' >&2 && exit 29"
        with snapshot.open("rb") as old:
            result = self.run_wrapper(data, "claude", command)
            self.assertEqual(old.read(), before)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (29, b"sample out\n", b"sample err\n"))
        self.assertEqual(expected_cwd.read_bytes(), b"x")
        self.assertEqual(snapshot.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
        self.assertEqual(list(snapshot.parent.iterdir()), [snapshot])

    def test_missing_and_signaled_provider_keep_capture(self):
        missing = self.payload(model="missing")
        result = self.run_wrapper(missing, "claude", shlex.quote(str(self.root / "missing provider")))
        self.assertEqual((result.returncode, result.stdout), (127, b""))
        self.assertIn(b"missing provider", result.stderr)
        self.assertEqual(self.snapshot(self.team).read_bytes(), missing)
        signaled = self.payload(model="signaled")
        result = self.run_wrapper(signaled, "claude", "kill -TERM $$")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (143, b"", b""))
        self.assertEqual(self.snapshot(self.team).read_bytes(), signaled)

    def test_unknown_project_or_invalid_data_is_only_forwarded(self):
        unconfigured = self.repo("unconfigured")
        duplicate = self.payload().replace(b'"session_id"', b'"session_id": "ambiguous", "session_id"')
        for payload in (self.payload(project=unconfigured), self.payload(project="."), self.payload(project=""),
                        self.payload(project=self.root / "missing"), self.payload(project=f"{unconfigured}/../sample project"),
                        self.payload(workspace={"current_dir": str(self.project)}),
                        json.dumps({"cwd": str(self.project), "session_id": SESSION}).encode(),
                        self.payload(session=None), self.payload(session=1), self.payload(session="../escaped"),
                        self.payload(session="one/two"), self.payload(session="one\\two"), self.payload(session="a\nb"),
                        self.payload(session="é"), self.payload(session="x" * 129),
                        self.payload(session=""), self.payload(model=float("nan")), duplicate,
                        b"\x80\n", b"{", b"[]", b"", b"[" * 2000):
            with self.subTest(payload=payload[:90]):
                self.assert_forwarded(payload)
        self.assert_forwarded(self.payload(), "agy")
        self.assertFalse((self.team / "status").exists())
        self.assertFalse((self.other_team / "status").exists())

    def test_never_executes_payload_or_team_configuration(self):
        command = "touch 'unexpected marker'"
        (self.team / "team.json").write_text(json.dumps({"statusLine": {"command": command}}), encoding="utf-8")
        data = self.payload(command=command, statusLine={"command": command})
        result = self.run_wrapper(data, "claude")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        self.assertEqual(self.snapshot(self.team).read_bytes(), data)
        self.assertFalse((self.other / "unexpected marker").exists())
        self.assertFalse((self.project / "unexpected marker").exists())
        result = self.run_wrapper(data, "unknown", command)
        self.assertEqual(result.returncode, 2)
        result = self.run_wrapper(data, "claude", command, "unexpected arg")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.other / "unexpected marker").exists())

    def test_symlinks_cannot_redirect_project_lookup_or_status_publication(self):
        outside = self.snapshot(self.other_team)
        outside.parent.mkdir(mode=0o700)
        outside.write_bytes(b"outside")
        link = self.root / "project link"
        link.symlink_to(self.other, target_is_directory=True)
        self.assert_forwarded(self.payload(project=link))
        self.assertEqual(outside.read_bytes(), b"outside")
        for name in (".temp", "eng-mgr", "team.json", "status", outside.name):
            with self.subTest(link=name):
                project = self.repo(f"linked {name}")
                team = project / ".temp/eng-mgr"
                if name == ".temp":
                    link, destination = project / name, self.other / name
                elif name == "eng-mgr":
                    team.parent.mkdir(mode=0o700)
                    link, destination = team, self.other_team
                else:
                    self.make_team(project)
                    if name == "team.json":
                        (team / name).unlink()
                    if name == outside.name:
                        (team / "status").mkdir(mode=0o700)
                        link, destination = team / "status" / name, outside
                    else:
                        link, destination = team / name, self.other_team / name
                link.symlink_to(destination, target_is_directory=destination.is_dir())
                self.assert_forwarded(self.payload(project=project))
                self.assertTrue(link.is_symlink())
                self.assertEqual(outside.read_bytes(), b"outside")
                if name == "team.json":
                    self.assertFalse((team / "status").exists())

    def test_shared_writable_or_foreign_team_paths_are_refused(self):
        status = self.team / "status"
        status.mkdir(mode=0o700)
        for path in (self.project, self.team.parent, self.team, self.team / "team.json", status):
            with self.subTest(path=path.name):
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode | 0o020)
                try:
                    self.assert_forwarded(self.payload())
                    self.assertEqual(list(status.iterdir()), [])
                finally:
                    path.chmod(mode)
        self.assert_forwarded(self.payload(), harness="""
import os, runpy, sys
from unittest.mock import patch

stat = os.stat
def foreign(path, *args, **kwargs):
    info = stat(path, *args, **kwargs)
    if path == 'team.json':
        fields = list(info)
        fields[4] = os.geteuid() + 1
        return os.stat_result(fields)
    return info

with patch('os.stat', foreign):
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
""")
        self.assertEqual(list(status.iterdir()), [])

    def test_write_failure_preserves_old_snapshot_and_still_forwards(self):
        old = self.payload(model="old")
        self.assert_forwarded(old)
        snapshot = self.snapshot(self.team)
        self.assert_forwarded(self.payload(model="new"), harness="""
import runpy, sys
from unittest.mock import patch

with patch('os.replace', side_effect=OSError('sample write failure')):
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
""")
        self.assertEqual(snapshot.read_bytes(), old)
        self.assertEqual(list(snapshot.parent.iterdir()), [snapshot])


if __name__ == "__main__":
    unittest.main()
