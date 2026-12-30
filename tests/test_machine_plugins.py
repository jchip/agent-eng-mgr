"""Data-only machine plugins on temporary teams and private servers."""
import hashlib
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from test_eng import Case, ROOT, eng
import dash
import loop
from plugins import machine


class MachinePlugins(Case):
    def setUp(self):
        super().setUp()
        self.socket = os.path.join(self.dir, "private")
        subprocess.run(["tmux", "-S", self.socket, "-f", "/dev/null", "new-session", "-d", "-s", "test", "cat"],
                       check=True, capture_output=True, timeout=10)
        self.addCleanup(subprocess.run, ["tmux", "-S", self.socket, "kill-server"], capture_output=True, timeout=10)
        cfg = eng.team()
        cfg["meta"]["tmux"] = self.socket
        for m in cfg["members"].values():
            m.pop("pane", None)
        cfg["machine_plugins"] = [{"name": "sample", "enabled": True}]
        eng.config("lead", json.dumps(cfg))
        self.folder = Path(self.team, "plugins")
        self.folder.mkdir()
        self.filepath = self.folder / "sample.json"

    def write(self, machines, at=None):
        self.filepath.write_text(json.dumps({"version": 1, "observed_at": time.time() if at is None else at,
                                             "machines": machines}))

    def cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *args, "--dir", self.team],
                              text=True, capture_output=True, timeout=15)

    def test_try_is_read_only_and_loop_shows_results_and_leases(self):
        self.write([{"name": "bench", "reachability": "reachable", "in_use": True, "in_use_by": "worker"},
                    {"name": "vm-1", "reachability": "asleep", "in_use": False},
                    {"name": "vm-2", "reachability": "reachable", "in_use": False}])
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(self.team).glob("*.db")}
        result = self.cli("plugin", "try", "sample")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("worker", result.stdout)
        self.assertEqual({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(self.team).glob("*.db")}, before)
        result = self.cli("run", "--rounds", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("the round failed:", result.stdout)
        snap = dash.snapshot()
        panel = dash.machines_part(snap)
        view = "\n".join("".join(t for t, _ in row) for row in panel[4])
        for word in ("bench", "reachable", "worker", "vm-1", "asleep", "vm-2", "free"):
            self.assertIn(word, view)
        plugins = dash.plugins_part(snap, time.time())
        self.assertTrue(any("sample" in "".join(t for t, _ in r) and "ok" in "".join(t for t, _ in r) for r in plugins[4]))
        dashboard = dash.plain(dash.picture(snap, 200, 40, time.time()))
        for word in ("Machines", "bench", "worker", "asleep", "Plugins", "sample"):
            self.assertIn(word, dashboard)
        status = self.cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        for word in ("bench", "reachable", "worker", "asleep"):
            self.assertIn(word, status.stdout)
        task = self.add(machines=["vm-2"])
        self.gets("ada", task)
        self.assertIn("ada", "\n".join("".join(t for t, _ in r) for r in dash.machines_part(dash.snapshot())[4]))

    def test_data_validation_explicit_optin_and_isolation(self):
        self.write([{"name": "bench", "reachability": "reachable", "in_use": False}])
        cfg = eng.team()
        cfg["machine_plugins"][0]["enabled"] = False
        eng.config("lead", json.dumps(cfg))
        self.cli("run", "--rounds", "1")
        with eng.data() as db:
            self.assertFalse(loop.value(db, "machine_plugins"))
        self.assertEqual(machine.collect(self.team, cfg, {}, time.time()), [])
        for doc in (
            {"version": 1, "observed_at": time.time(), "machines": [], "execute": "text"},
            {"version": 1, "observed_at": time.time(), "machines": [{"name": "unknown", "reachability": "reachable", "in_use": False}]},
            {"version": 1, "observed_at": time.time(), "machines": [{"name": "bench", "reachability": "reachable", "in_use": True}]},
            {"version": 1, "observed_at": time.time(), "machines": [{"name": "bench", "reachability": "reachable", "in_use": True, "in_use_by": "bad\x1b[2J"}]},
            {"version": 1, "observed_at": time.time() - 500, "machines": []},
        ):
            self.filepath.write_text(json.dumps(doc))
            self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])
        marker = Path(self.dir, "executed")
        self.filepath.write_text("open(" + repr(str(marker)) + ", 'w').write('x')")
        self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])
        self.assertFalse(marker.exists())
        self.filepath.write_bytes(b"x" * (machine.MAX_BYTES + 1))
        self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])
        self.filepath.unlink()
        other = Path(self.dir, "outside.json")
        other.write_text(json.dumps({"version": 1, "observed_at": time.time(),
                                     "machines": [{"name": "bench", "reachability": "reachable", "in_use": False}]}))
        self.filepath.symlink_to(other)
        self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])
        self.assertFalse(machine.run(self.team, "../sample", list(cfg["machines"]), time.time())["ok"])
        self.filepath.unlink()
        os.link(other, self.filepath)
        self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])
        self.filepath.unlink()
        self.folder.rmdir()
        outside = Path(self.dir, "outside")
        outside.mkdir()
        (outside / "sample.json").write_text(other.read_text())
        self.folder.symlink_to(outside, target_is_directory=True)
        self.assertFalse(machine.run(self.team, "sample", list(cfg["machines"]), time.time())["ok"])

    def test_timeout_is_bounded_and_sanitized(self):
        self.write([])
        with patch("plugins.machine.subprocess.run", side_effect=subprocess.TimeoutExpired("worker", 1)):
            result = machine.run(self.team, "sample", ["bench"], time.time(), timeout=1)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["error"])

    def test_worker_is_isolated_and_a_hang_is_stopped(self):
        self.write([{"name": "bench", "reachability": "reachable", "in_use": False}])
        actual = subprocess.run
        seen = []
        def inspect(argv, **kwargs):
            seen.append((argv, kwargs))
            self.assertEqual(kwargs["env"], {})
            self.assertTrue(kwargs["close_fds"])
            self.assertNotEqual(kwargs["cwd"], self.team)
            self.assertEqual(kwargs["cwd"], str(Path(machine.__file__).parent))
            self.assertEqual(set(json.loads(kwargs["input"])), {"doc", "machines", "now"})
            self.assertNotIn(self.team, kwargs["input"])
            self.assertEqual(argv[1:3], ["-I", "-S"])
            return actual(argv, **kwargs)
        with patch("plugins.machine.subprocess.run", side_effect=inspect):
            self.assertTrue(machine.run(self.team, "sample", ["bench"], time.time())["ok"])
        self.assertEqual(len(seen), 1)
        fake = Path(self.dir, "worker")
        fake.mkdir()
        (fake / "worker.py").write_text("import time\ntime.sleep(10)\n")
        started = time.monotonic()
        with patch.object(machine, "__file__", str(fake / "machine.py")):
            result = machine.run(self.team, "sample", ["bench"], time.time(), timeout=1)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["error"])
        self.assertLess(time.monotonic() - started, 5)

    def test_worker_has_no_file_network_or_process_interface(self):
        tree = ast.parse(Path(ROOT, "eng", "plugins", "worker.py").read_text())
        imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(imports, {"json", "math", "sys"})
        self.assertFalse(any(isinstance(node, ast.ImportFrom) for node in ast.walk(tree)))
        forbidden = {"open", "eval", "exec", "compile", "__import__"}
        self.assertFalse(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in forbidden
                             for node in ast.walk(tree)))

    def test_worker_output_is_revalidated(self):
        from types import SimpleNamespace
        self.write([])
        bad = {"ok": True, "observed_at": time.time(), "machines": [
            {"name": "not-configured", "reachability": "reachable", "in_use": False}]}
        with patch("plugins.machine.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(bad))):
            result = machine.run(self.team, "sample", ["bench"], time.time())
        self.assertFalse(result["ok"])

    def test_changing_snapshot_during_validation_is_rejected(self):
        self.write([])
        doc = self.filepath.read_text()
        with patch.object(machine, "read", side_effect=[doc, doc + " "]):
            result = machine.run(self.team, "sample", ["bench"], time.time())
        self.assertFalse(result["ok"])
        self.assertIn("changed", result["error"])

    def test_disabled_during_collection_does_not_commit_result(self):
        self.write([{"name": "bench", "reachability": "reachable", "in_use": False}])
        def disable(folder, cfg, saved, now):
            updated = eng.team()
            updated["machine_plugins"][0]["enabled"] = False
            eng.config("lead", json.dumps(updated))
            return [("sample", {"ok": True, "observed_at": now, "machines": [
                {"name": "bench", "reachability": "reachable", "in_use": False}]})]
        with patch.object(machine, "collect", side_effect=disable):
            loop.one_round()
        with eng.data() as db:
            self.assertFalse(loop.value(db, "machine_plugins"))

    def test_snapshot_expiry_conflicts_and_status_fail_closed(self):
        now = time.time()
        cfg = {"machines": {"bench": {}}, "machine_plugins": [{"name": "one", "enabled": True},
                                                                 {"name": "two", "enabled": True}]}
        item = {"name": "bench", "reachability": "reachable", "in_use": False}
        state = {"one": {"ok": True, "last_run": now, "observed_at": now, "machines": [item], "config": cfg["machine_plugins"][0]}}
        self.assertEqual(machine.visible(cfg, state, now)["bench"], item)
        self.assertFalse(machine.visible(cfg, state, now + 301))
        state["two"] = {"ok": True, "last_run": now, "observed_at": now, "machines": [item], "config": cfg["machine_plugins"][1]}
        self.assertEqual(machine.visible(cfg, state, now)["bench"]["reachability"], "unknown")
        state["one"]["ok"] = False
        self.assertEqual(machine.visible(cfg, state, now)["bench"], item)
        cfg["machine_plugins"][1] = {"name": "two", "enabled": True, "every": 30}
        self.assertFalse(machine.visible(cfg, state, now))
        self.assertEqual(len(machine.collect(self.team, cfg, state, now)), 1)

    def test_invalid_snapshot_surfaces_error_and_unknown(self):
        self.write([{"name": "bench", "reachability": "reachable", "in_use": False}])
        self.assertEqual(self.cli("run", "--rounds", "1").returncode, 0)
        self.filepath.write_text('{"version": 1, "unexpected": "code"}')
        with eng.data() as db:
            saved = loop.value(db, "machine_plugins")
            saved["sample"]["last_run"] -= 100
            loop.value(db, "machine_plugins", saved)
        result = self.cli("run", "--rounds", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        s = dash.snapshot()
        self.assertEqual(s["machines"]["bench"]["observation"]["reachability"], "unknown")
        rows = dash.plugins_part(s, time.time())[4]
        self.assertTrue(any("sample" in "".join(t for t, _ in row) and "error" in "".join(t for t, _ in row) for row in rows))

    def test_expired_success_is_unavailable_and_shows_error(self):
        now = time.time()
        self.write([{"name": "bench", "reachability": "reachable", "in_use": False}], at=now - 301)
        self.assertNotEqual(self.cli("plugin", "try", "sample").returncode, 0)
        s = {"checks": [], "machine_plugins": [{"name": "sample", "enabled": True}],
             "machine_plugin_state": {"sample": {"last_run": now - 10, "ok_at": now - 10,
                                       "observed_at": now - 301,
                                       "config": {"name": "sample", "enabled": True},
                                       "history": [{"at": now - 10, "ok": True, "summary": "1 machine"}]}}}
        row = dash.plugins_part(s, now)[4][0]
        self.assertIn("error", "".join(t for t, _ in row))
        self.assertIn("Snapshot expired", "".join(t for t, _ in row))

    def test_plugin_config_is_strict_and_defaults_to_disabled(self):
        cfg = eng.team()
        for value in ([{"name": "../escape", "enabled": True}],
                      [{"name": "one", "enabled": True}, {"name": "one", "enabled": True}],
                      [{"name": "one", "enabled": "yes"}], [{"name": "one", "timeout": 6}],
                      [{"name": "one", "every": 301}], [{"name": "one", "path": "outside"}]):
            with self.subTest(value=value):
                self.assertTrue(eng.faults({**cfg, "machine_plugins": value}))
        self.assertEqual(machine.collect(self.team, {**cfg, "machine_plugins": [{"name": "sample"}]}, {}, time.time()), [])
