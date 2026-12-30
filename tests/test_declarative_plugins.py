"""Synthetic declarative mappings using separate temporary observations."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

import test_machine_plugins as base
import dash
import loop
from plugins import machine


class Declarative(base.MachinePlugins):
    def rule(self):
        self.filepath.write_text(json.dumps({"version": 2, "observation": "sample-data", "mapping": {
            "up": {"reachability": "reachable", "in_use": False},
            "sleeping": {"reachability": "asleep", "in_use": False},
            "occupied": {"reachability": "reachable", "in_use": True}}}))
        folder = self.folder / "observations"
        folder.mkdir(exist_ok=True)
        self.observation = folder / "sample-data.json"
        self.observation.write_text(json.dumps({"observed_at": time.time(), "machines": [
            {"name": "bench", "status": "occupied", "in_use_by": "worker"},
            {"name": "vm-1", "status": "sleeping"},
            {"name": "vm-2", "status": "up"},
            {"name": "vm-3", "status": "unrecognized"}]}))

    def test_try_and_round_use_same_rules_and_show_mapped_states(self):
        self.rule()
        before = hashlib.sha256(Path(self.team, "eng.db").read_bytes()).hexdigest()
        tried = self.cli("plugin", "try", "sample")
        self.assertEqual(tried.returncode, 0, tried.stderr)
        output = json.loads(tried.stdout)
        self.assertEqual(hashlib.sha256(Path(self.team, "eng.db").read_bytes()).hexdigest(), before)
        self.assertEqual([(m["name"], m["reachability"], m["in_use"]) for m in output["machines"]],
                         [("bench", "reachable", True), ("vm-1", "asleep", False),
                          ("vm-2", "reachable", False), ("vm-3", "unknown", False)])
        self.assertEqual(output["machines"][0]["in_use_by"], "worker")
        result = self.cli("run", "--rounds", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        with base.eng.data() as db:
            saved = loop.value(db, "machine_plugins")["sample"]
        self.assertEqual(saved["machines"], output["machines"])
        s = dash.snapshot()
        self.assertIn("worker", dash.plain(dash.picture(s, 200, 40, time.time())))
        self.assertEqual(s["machines"]["vm-3"]["observation"]["reachability"], "unknown")
        unknown = next(row for row in dash.machines_part(s)[4] if row.key == "vm-3")
        self.assertIn("use unknown", "".join(t for t, _ in unknown))

    def test_unmapped_status_remains_unknown(self):
        self.rule()
        result = machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())
        self.assertTrue(result["ok"])
        unknown = next(item for item in result["machines"] if item["name"] == "vm-3")
        self.assertEqual((unknown["reachability"], unknown["in_use"]), ("unknown", False))

    def test_bad_rule_and_observation_definitions_fail_closed(self):
        self.rule()
        rule = json.loads(self.filepath.read_text())
        for mutation in ({**rule, "observation": "../other"}, {**rule, "action": "execute"},
                         {**rule, "mapping": {"up": {"reachability": "reachable", "in_use": False, "action": "run"}}},
                         {**rule, "mapping": {"up": {"reachability": "reachable", "in_use": "no"}}},
                         {**rule, "mapping": {"up": {"reachability": "bad", "in_use": False}}},
                         {**rule, "mapping": {str(i): {"reachability": "unknown", "in_use": False} for i in range(65)}}):
            self.filepath.write_text(json.dumps(mutation))
            self.assertFalse(machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())["ok"])
        self.filepath.write_text(json.dumps(rule))
        for entry in ({"name": "bench", "status": "occupied"},
                      {"name": "other", "status": "up"},
                      {"name": "bench", "status": "up", "in_use_by": "someone"}):
            self.observation.write_text(json.dumps({"observed_at": time.time(), "machines": [entry]}))
            self.assertFalse(machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())["ok"])

    def test_observation_links_missing_and_stale_are_rejected(self):
        self.rule()
        known = list(base.eng.team()["machines"])
        original = self.observation.read_text()
        self.observation.unlink()
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])
        other = Path(self.dir, "other.json")
        other.write_text(original)
        self.observation.symlink_to(other)
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])
        self.observation.unlink()
        self.observation.write_text(json.dumps({"observed_at": time.time() - 301, "machines": []}))
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])

    def test_observation_hard_link_directory_symlink_and_size_are_rejected(self):
        self.rule()
        known = list(base.eng.team()["machines"])
        original = self.observation.read_text()
        self.observation.write_bytes(b"x" * (machine.MAX_BYTES + 1))
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])
        self.observation.unlink()
        other = Path(self.dir, "other.json")
        other.write_text(original)
        os.link(other, self.observation)
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])
        self.observation.unlink()
        directory = self.observation.parent
        directory.rmdir()
        outside = Path(self.dir, "outside")
        outside.mkdir()
        (outside / "sample-data.json").write_text(original)
        directory.symlink_to(outside, target_is_directory=True)
        self.assertFalse(machine.run(self.team, "sample", known, time.time())["ok"])

    def test_mapping_worker_receives_only_data_and_is_timed_out(self):
        self.rule()
        actual = subprocess.run
        def inspect(argv, **kwargs):
            request = json.loads(kwargs["input"])
            self.assertEqual(set(request), {"doc", "observation", "machines", "now"})
            self.assertNotIn(self.team, kwargs["input"])
            self.assertEqual(kwargs["env"], {})
            self.assertTrue(kwargs["close_fds"])
            self.assertEqual(argv[1:3], ["-I", "-S"])
            return actual(argv, **kwargs)
        with patch("plugins.machine.subprocess.run", side_effect=inspect):
            self.assertTrue(machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())["ok"])
        fake = Path(self.dir, "worker-v2")
        fake.mkdir()
        (fake / "worker.py").write_text("import time\ntime.sleep(10)\n")
        started = time.monotonic()
        with patch.object(machine, "__file__", str(fake / "machine.py")):
            result = machine.run(self.team, "sample", ["bench"], time.time(), timeout=1)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["error"])
        self.assertLess(time.monotonic() - started, 5)

    def test_disabled_rules_do_not_read_either_file(self):
        self.rule()
        cfg = base.eng.team()
        cfg["machine_plugins"][0]["enabled"] = False
        with patch.object(machine, "read", side_effect=AssertionError("should not read")):
            self.assertEqual(machine.collect(self.team, cfg, {}, time.time()), [])
        base.eng.config("lead", json.dumps(cfg))
        result = self.cli("run", "--rounds", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        with base.eng.data() as db:
            self.assertFalse(loop.value(db, "machine_plugins"))

    def test_duplicate_fields_are_not_interpreted(self):
        self.rule()
        doc = self.filepath.read_text()
        self.filepath.write_text(doc.replace('"version": 2', '"version": 2, "version": 2', 1))
        self.assertFalse(machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())["ok"])
        self.filepath.write_text(doc)
        self.observation.write_text('{"observed_at": ' + str(time.time()) + ', "machines": [], "machines": []}')
        self.assertFalse(machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())["ok"])

    def test_observation_changed_during_worker_run_is_rejected(self):
        self.rule()
        doc, obs = self.filepath.read_text(), self.observation.read_text()
        with patch.object(machine, "read", side_effect=[doc, obs, doc, obs + " "]):
            result = machine.run(self.team, "sample", list(base.eng.team()["machines"]), time.time())
        self.assertFalse(result["ok"])
        self.assertIn("changed", result["error"])
