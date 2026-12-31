"""Model roles, scheduling, and guarded session renames with synthetic members."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import test_window
from agents.codex import observe as codex_observe
from domain.model_roles import assign_roles, configured_model, model_rank
from domain.team_size import resized
import loop
import shuffle


class Policy(unittest.TestCase):
    def test_family_uses_vendor_and_family_across_versions(self):
        for model, rank in {
            "claude-fable-5-2": "principal", "gemini-carbon": "principal", "gpt-6.3-astra": "principal",
            "claude-opus-5-6": "staff", "gemini-neon": "staff", "gpt-6.1-sol": "staff",
            "claude-3-5-sonnet": "senior", "Gemini Helium": "senior", "gpt-6.1-terra": "senior",
            "claude-haiku-5-5": "junior", "gemini-hydrogen": "junior", "gpt-6-luna": "junior",
            "gpt-reserve": "junior", "gpt-7.2-reserve": "junior",
            "gpt-6.1-solstice": "unknown", "claude-9-astro": "unknown", "sample-opus": "unknown",
            "gpt-6.3-opus": "unknown", "codex-auto-review": "unknown", "gpt-6.1": "unknown",
        }.items():
            with self.subTest(model=model):
                self.assertEqual(model_rank(model), rank)

    def test_effort_suffix_and_label_keep_the_family_rank(self):
        for level, shown in (("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh")):
            for model, rank in {
                f"gemini-4-neon-{level}": "staff", f"Gemini Neon ({shown})": "staff", f"Gemini 4 Neon ({shown})": "staff",
                f"gemini-helium-{level}": "senior", f"Gemini Neon 4 ({shown})": "staff",
                f"claude-opus-5-6-{level}": "staff", f"Claude Opus 5.6 ({shown})": "staff",
                f"gemini-4-sample-{level}": "unknown", f"Gemini Sample ({shown})": "unknown",
                f"gemini-4-{level}": "unknown", f"Orchestrator ({shown})": "unknown", f"reserve-{level}": "unknown",
                f"gemini-neon-{level}-{level}": "unknown", f"gemini-neon{level}": "unknown",
                f"Gemini Neon ({shown}": "unknown", f"Gemini Neon {shown})": "unknown",
            }.items():
                with self.subTest(model=model):
                    self.assertEqual(model_rank(model), rank)
        for model in ("gemini-4-neon-huge", "Gemini Neon (Huge)", "gemini-pro-orchestrator-neon", "Orchestrator (Neon)"):
            with self.subTest(model=model):
                self.assertEqual(model_rank(model), "unknown")

    def test_effort_suffix_respects_the_team_table_and_ambiguous_families(self):
        table = {"gemini": {"neon": "senior", "sol": "junior", "high": "principal"}}
        for model, rank in {"gemini-4-neon-high": "senior", "Gemini Neon (High)": "senior", "gemini-sol-high": "junior",
                            "sol-high": "unknown", "Sol (High)": "unknown", "gemini-4-high": "principal"}.items():
            with self.subTest(model=model):
                self.assertEqual(model_rank(model, table), rank)

    def test_codex_observes_reserve_and_review_footers(self):
        for model in ("gpt-reserve", "codex-auto-review"):
            with self.subTest(model=model):
                snap = codex_observe(f"› Ask Codex to do anything\n\n  {model} high · 50% context left", 0, 2, 0)
                self.assertEqual(snap.get("model"), model)

    def test_names_reserve_existing_numbers_ids_leads_and_groups(self):
        original = {"meta": {"lead": ["staff-2"]}, "members": {
            "new": dict(model="gemini-neon", group="staff-4", levels=["high"]),
            "stable": dict(model="claude-opus-5-6", name="staff-3"),
            "staff-5": dict(name="staff-8", seniority="senior"),
            "other": dict(model="gpt-6.1-sol", name="staff-7"),
            "last": dict(model="gpt-6.1-sol"),
            "extra": dict(model="gpt-6.1-sol"),
        }}
        before = deepcopy(original)
        roles = assign_roles(original)
        self.assertEqual({who: m["name"] for who, m in roles["members"].items()},
                         {"new": "staff-1", "stable": "staff-3", "staff-5": "staff-8",
                          "other": "staff-7", "last": "staff-6", "extra": "staff-9"})
        self.assertEqual(roles["members"]["staff-5"], original["members"]["staff-5"])
        self.assertEqual(assign_roles(roles), roles)
        roles["members"]["new"]["levels"].clear()
        self.assertEqual(original, before)

    def test_derived_rank_updates_and_override_survives_even_if_initially_equal(self):
        cfg = assign_roles({"members": {
            "first": dict(model="gpt-6.1-sol"), "second": dict(model="claude-opus-5-6"),
            "override": dict(model="gemini-neon", seniority="staff"),
        }})
        cfg["members"]["first"]["model"] = "gpt-6.1-terra"
        cfg["members"]["override"]["model"] = "gemini-helium"
        roles = assign_roles(cfg)["members"]
        self.assertEqual([(m["name"], m["seniority"]) for m in roles.values()],
                         [("senior-1", "senior"), ("staff-2", "staff"), ("staff-3", "staff")])
        self.assertNotIn("model_seniority", roles["override"])


    def test_team_family_defaults_keep_existing_numbers_and_manual_precedence(self):
        cfg = assign_roles({"members": {
            "changed": dict(model="gpt-6.1-sol"),
            "steady": dict(model="claude-opus-5-6"),
            "override": dict(model="gpt-6.1-sol", seniority="staff"),
        }})
        cfg["model_roles"] = {"gpt": {"sol": "senior", "sample": "srstaff"}}
        ranked = assign_roles(cfg)
        self.assertEqual([(m["name"], m["seniority"]) for m in ranked["members"].values()],
                         [("senior-1", "senior"), ("staff-2", "staff"), ("staff-3", "staff")])
        self.assertEqual(assign_roles(ranked), ranked)
        self.assertEqual(model_rank("gpt-6.1-sample", ranked["model_roles"]), "srstaff")
        self.assertEqual(model_rank("sample", ranked["model_roles"]), "srstaff")
        self.assertEqual(model_rank("gemini-sample", ranked["model_roles"]), "unknown")
        self.assertEqual(model_rank("gpt-6.1-sample", {}), "unknown")

    def test_bare_family_must_resolve_to_one_vendor_even_when_ranks_match(self):
        table = {"gemini": {"sol": "staff", "sample": "junior"}, "claude": {"sample": "junior"}}
        self.assertEqual(model_rank("sol", table), "unknown")
        self.assertEqual(model_rank("sample", table), "unknown")
        self.assertEqual(model_rank("Gemini Sol", table), "staff")
        self.assertEqual(model_rank("gpt-6.1-sol", table), "staff")
        self.assertEqual(model_rank("reserve", table), "unknown")
        self.assertEqual(model_rank("codex-auto-review", table), "unknown")


    def test_a_chosen_name_comes_before_automatic_numbers_and_follows_no_rank(self):
        original = {"members": {
            "first": dict(model="gpt-6.1-sol"), "second": dict(model="gpt-6.1-sol", name="staff-2"),
            "chosen": dict(model="claude-opus-5-6", name="staff-3", name_override="staff-1"),
            "other": dict(model="gpt-6.1-terra", name="senior-4", name_override="staff-2"),
        }}
        before = deepcopy(original)
        cfg = assign_roles(original)
        self.assertEqual(original, before)
        self.assertEqual([(m["name"], m["seniority"]) for m in cfg["members"].values()],
                         [("staff-3", "staff"), ("staff-4", "staff"), ("staff-1", "staff"), ("staff-2", "senior")])
        self.assertEqual(assign_roles(cfg), cfg)
        cfg["members"]["chosen"]["model"] = "claude-haiku-5-5"
        cfg = assign_roles(cfg)
        self.assertEqual((cfg["members"]["chosen"]["name"], cfg["members"]["chosen"]["seniority"]), ("staff-1", "junior"))
        for who in ("chosen", "other"):
            del cfg["members"][who]["name_override"]
        self.assertEqual([m["name"] for m in assign_roles(cfg)["members"].values()], ["staff-3", "staff-4", "junior-1", "senior-1"])

    def test_resize_keeps_a_chosen_name_but_does_not_copy_it(self):
        cfg = assign_roles({"meta": {"lead": ["lead"]}, "members": {
            "one": dict(model="claude-opus-5-6", name_override="reviewer", group="red", levels=["low"])}})
        members = assign_roles(resized(cfg, 2, "claude-sonnet-5-6"))["members"]
        self.assertEqual([(m["name"], m["seniority"], m.get("name_override")) for m in members.values()],
                         [("reviewer", "senior", "reviewer"), ("senior-1", "senior", None)])


class Settings(Case):
    def test_invalid_and_conflicting_chosen_names_are_refused(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="gpt-6.1-sol", name_override="reviewer")
        self.assertEqual(eng.faults(cfg), [])
        cfg["members"]["ada"]["name_override"] = "ada"
        self.assertEqual(eng.faults(cfg), [])
        for text, why in (("", "not empty"), (None, "must be a text"), (7, "must be a text"), ("two words", "letters, digits"),
                          ("-x", "letters, digits"), ("x" * 41, "letters, digits"), ("x\n", "letters, digits"),
                          ("ben", "id of another member"), ("lead", "or a lead"), ("cleo-name", "cleo has it too"),
                          ("dan-name", "dan.name_override: ada has it too"), (cfg["members"]["ben"]["group"], "group: ")):
            bad = deepcopy(cfg)
            bad["members"]["ada"]["name_override"] = text
            bad["members"]["cleo"]["name"] = "cleo-name"
            bad["members"]["dan"] = dict(cfg["members"]["ada"], name_override="dan-name", name="dan-old")
            bad["members"]["dan"].pop("pane", None)
            with self.subTest(text=text):
                wrong = eng.faults(bad)
                self.assertTrue(any(why in fault for fault in wrong), wrong)
                file = Path(self.team, "team.json").read_bytes()
                self.no("nothing was changed", shuffle.plan, "lead", json.dumps(bad))
                self.no("nothing was changed", shuffle.apply, "lead", json.dumps(bad))
                self.assertEqual(Path(self.team, "team.json").read_bytes(), file)
        del cfg["members"]["ada"]["model"]
        self.assertTrue(any("name_override: needs model" in fault for fault in eng.faults(cfg)), eng.faults(cfg))

    def test_plan_apply_clear_and_back_keep_the_id_and_history(self):
        cfg = eng.team()
        for who in ("ada", "ben"):
            cfg["members"][who]["model"] = "gpt-6.1-sol"
        shuffle.apply("lead", json.dumps(cfg))
        job = self.add(only=["ada"])
        self.gets("ada", job)
        file = Path(self.team, "team.json")

        def names():
            return [eng.team()["members"][who]["name"] for who in ("ada", "ben")]

        self.assertEqual(names(), ["staff-1", "staff-2"])
        cfg, before = eng.team(), file.read_bytes()
        cfg["members"]["ada"]["name_override"] = "reviewer"
        self.no("only with aem team apply", eng.config, "lead", json.dumps(cfg))
        self.assertIn("renamed: staff-1 -> reviewer (ada)", shuffle.plan("lead", json.dumps(cfg)))
        self.assertEqual(file.read_bytes(), before)
        shuffle.apply("lead", json.dumps(cfg))
        self.assertEqual(names(), ["reviewer", "staff-2"])
        self.assertEqual([eng.whose(n) for n in ("reviewer", "staff-1", "ada")], ["ada"] * 3)
        self.assertIn("Your name is reviewer now (before: staff-1)", eng.next_task("ada"))

        # An ordinary settings change keeps the name, also when the file has no generated name.
        cfg = eng.team()
        cfg["members"]["ada"]["context"] = 90_000
        cfg["members"]["ada"].pop("name")
        eng.config("lead", json.dumps(cfg))
        cfg["members"]["ada"]["model"] = "gpt-6.1-terra"
        eng.config("lead", json.dumps(cfg))
        self.assertEqual((names(), eng.team()["members"]["ada"]["seniority"]), (["reviewer", "staff-2"], "senior"))

        del cfg["members"]["ada"]["name_override"]
        self.no("only with aem team apply", eng.config, "lead", json.dumps(cfg))
        self.assertIn("renamed: reviewer -> senior-1 (ada)", shuffle.apply("lead", json.dumps(cfg)))
        self.assertEqual((names(), eng.whose("reviewer")), (["senior-1", "staff-2"], "ada"))
        shuffle.back("lead")
        self.assertEqual(names(), ["reviewer", "staff-2"])

        cfg = eng.team()
        cfg["members"]["ada"]["name_override"] = "staff-2"
        plan = shuffle.plan("lead", json.dumps(cfg))
        self.assertIn("renamed: staff-2 -> staff-1 (ben)", plan)
        self.assertEqual((self.task(job)["state"], self.task(job)["member"]), ("RUNNING", "ada"))

    def test_schema_and_launch_defaults(self):
        cfg = eng.team()
        cfg["meta"].update(loop_pane="%80", lead_models={"lead": "claude-fable-5-2"},
                           model_defaults={"claude": "claude-opus-5-6", "codex": "gpt-6.1-sol"})
        cfg["members"]["ada"].pop("name")
        cfg["members"]["ada"]["model"] = "claude-haiku-5-5"
        cfg["members"]["ben"]["agent"] = "codex"
        self.assertFalse(eng.faults(cfg))
        self.assertEqual(configured_model(cfg, "ada"), "claude-haiku-5-5")
        self.assertEqual(configured_model(cfg, "ben"), "gpt-6.1-sol")
        self.assertEqual(configured_model(cfg, "lead"), "claude-fable-5-2")
        self.assertEqual(configured_model(cfg, "cleo"), "claude-opus-5-6")
        self.assertEqual(assign_roles(cfg)["members"]["cleo"], cfg["members"]["cleo"])
        cases = [
            (("members", "ada", "model"), "codex-auto-review", "reserved"),
            (("members", "ada", "model"), "-flags", "expected a model ID"),
            (("members", "ada", "model"), [], "must be a text"),
            (("meta", "lead_models"), {"lead": "CODEX-AUTO-REVIEW"}, "reserved"),
            (("meta", "lead_models"), {"ghost": "gemini-neon"}, "unknown lead"),
            (("meta", "model_defaults"), {"claude": "codex-auto-review"}, "reserved"),
            (("meta", "model_defaults"), {"other": "gemini-neon"}, "unknown assistant"),
            (("meta", "loop_pane"), "80", "number of a tmux pane"),
            (("meta", "loop_pane"), cfg["members"]["ada"]["pane"], "loop has it too"),
        ]
        for keys, invalid, why in cases:
            bad = deepcopy(cfg)
            dest = bad
            for key in keys[:-1]:
                dest = dest[key]
            dest[keys[-1]] = invalid
            with self.subTest(keys=keys, invalid=invalid):
                self.assertTrue(any(why in fault for fault in eng.faults(bad)), eng.faults(bad))
        bad = deepcopy(cfg)
        bad["members"]["ada"]["model"] = "codex-auto-review"
        self.no("reserved", assign_roles, bad)

    def test_validated_team_family_table(self):
        cfg = {**eng.team(), "model_roles": {"gpt": {"sol": "senior"}, "claude": {"fable": "srstaff"}}}
        self.assertEqual(eng.faults(cfg), [])
        for table, outcome in (
            ({"codex": {"sol": "staff"}}, "model_roles.codex: unknown vendor"),
            ({"gpt": []}, "model_roles.gpt: must be an object"),
            ({"gpt": {"sol": []}}, "model_roles.gpt.sol: must be a text"),
            ({"gpt": {"sol": "unknown"}}, "model_roles.gpt.sol: unknown"),
            ({"gpt": {"codex-auto-review": "staff"}}, "model_roles.gpt.codex-auto-review: expected a family name"),
        ):
            with self.subTest(table=table):
                self.assertTrue(any(outcome in fault for fault in eng.faults({**cfg, "model_roles": table})))

    def test_family_table_applies_to_observation_status_notice_and_scheduling(self):
        cfg = eng.team()
        cfg["model_roles"] = {"gpt": {"sol": "junior", "sample": "staff"}, "gemini": {"sample": "principal"}}
        cfg["members"]["ada"].update(model="gpt-6.1-sol", state=["status"])
        cfg["members"]["ben"].update(model="gpt-6.1-sol", state=["status"], seniority="senior")
        shuffle.apply("lead", json.dumps(cfg))
        self.assertEqual(eng.status()["model_roles"]["ada"]["seniority"], "junior")
        job = self.add(only=["ada"], seniority="staff")
        self.refused("ada", job, "seniority staff")

        def state(model):
            return dict(state="idle", since=None, used=0, model=model)

        with patch("loop.look", side_effect=lambda m, _: state("sample") if m.get("model") else None):
            loop.one_round()
        roles = eng.status()["model_roles"]
        self.assertEqual((roles["ada"]["seniority"], roles["ben"]["seniority"]), ("unknown", "senior"))
        self.assertEqual(roles["ben"]["family_rank"], "unknown")
        with eng.data() as db:
            self.assertIn("model role ada sample", loop.value(db, "seen"))
        with patch("loop.look", side_effect=lambda m, _: state("gpt-6.1-sample") if m.get("model") else None):
            loop.one_round()
        roles = eng.status()["model_roles"]
        self.assertEqual((roles["ada"]["seniority"], roles["ben"]["seniority"]), ("staff", "senior"))
        self.assertEqual(roles["ben"]["family_rank"], "staff")
        with eng.data() as db:
            self.assertNotIn("model role ada gpt-6.1-sample", loop.value(db, "seen"))
        self.assertEqual(eng.team()["members"]["ben"]["name"], "senior-1")
        self.gets("ada", job)

        revised = eng.team()
        revised["model_roles"]["gpt"]["sample"] = "principal"
        self.assertIn("renamed: staff-1 -> principal-1 (ada)", shuffle.plan("lead", json.dumps(revised)))
        self.assertEqual(eng.status()["model_roles"]["ada"]["seniority"], "staff")
        shuffle.apply("lead", json.dumps(revised))
        self.assertEqual(eng.status()["model_roles"]["ada"]["seniority"], "principal")
        self.assertEqual((self.task(job)["state"], self.task(job)["member"]), ("RUNNING", "ada"))

    def test_effort_suffix_ranks_planned_and_observed_models_and_keeps_names(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="gemini-4-neon-high", state=["status"])
        cfg["members"]["ben"].update(model="gemini-4-neon-low", state=["status"], seniority="junior")
        self.assertIn("staff-1 (ada)", shuffle.plan("lead", json.dumps(cfg)))
        shuffle.apply("lead", json.dumps(cfg))
        job = self.add(only=["ada"], seniority="staff")
        self.gets("ada", job)

        def names():
            return [eng.team()["members"][who]["name"] for who in ("ada", "ben")]

        self.assertEqual(names(), ["staff-1", "junior-1"])
        for seen, name, rank in (("Gemini Neon (High)", "staff-1", "staff"), ("gemini-4-neon-xhigh", "staff-1", "staff"),
                                 ("Gemini Helium (Medium)", "senior-1", "senior"), ("Gemini Sample (High)", "unknown-1", "unknown")):
            with self.subTest(seen=seen), patch("loop.look", side_effect=lambda m, _: dict(
                    state="idle", since=None, used=0, model=seen) if m.get("model") else None):
                loop.one_round()
                role = eng.status()["model_roles"]["ada"]
                self.assertEqual((role["model"], role["seniority"], names()), (seen, rank, [name, "junior-1"]))
        with eng.data() as db:
            keys = [k for k in loop.value(db, "seen") if k.startswith("model role ada ")]
        self.assertEqual(keys, ["model role ada Gemini Sample (High)"])
        self.assertEqual((self.task(job)["state"], self.task(job)["member"]), ("RUNNING", "ada"))

    def test_initial_config_accepts_missing_name_and_legacy_conversion_clears_derived_rank(self):
        cfg = eng.team()
        cfg["members"]["ada"].pop("name")
        cfg["members"]["ada"]["model"] = "sample-future"
        with patch.dict("os.environ", ENG_DIR=str(Path(self.dir) / "new")):
            eng.init()
            eng.config(None, json.dumps(cfg))
            managed = eng.team()
            saved = json.loads((Path(self.dir) / "new" / "team.json").read_text())
            self.assertEqual(saved["members"]["ada"]["name"], "unknown-1")
            self.assertEqual(managed["members"]["ada"]["name"], "unknown-1")
            managed["members"]["ada"].pop("model")
            eng.config("lead", json.dumps(managed))
            legacy = eng.team()["members"]["ada"]
            self.assertEqual(legacy["name"], "unknown-1")
            self.assertNotIn("seniority", legacy)
            self.assertNotIn("model_seniority", legacy)

    def test_unknown_model_not_guessed_for_minimum_and_notified_once(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="sample-future", state=["status"])
        shuffle.apply("lead", json.dumps(cfg))
        no = self.add(only=["ada"], seniority="junior")
        self.refused("ada", no, "seniority junior")
        self.assertEqual(eng.status()["model_roles"]["ada"],
                         dict(model="sample-future", seniority="unknown", family_rank="unknown"))
        self.assertIn("unknown-1", eng.screen(eng.status()))
        with patch("loop.look", return_value={"state": "idle", "used": 0, "since": None}):
            loop.one_round()
            loop.one_round()
        with eng.data() as db:
            keys = loop.value(db, "seen")
            self.assertIn("model role ada sample-future", keys)
            notices = [b["text"] for b in loop.value(db, "batch")]              # it goes into the next summary
        self.assertEqual(sum("unknown model family for sample-future" in n for n in notices), 1)

    def test_claim_uses_the_role_inside_the_writer_transaction(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="gpt-6.1-sol")
        shuffle.apply("lead", json.dumps(cfg))
        no = self.add(only=["ada"], seniority="staff")
        demoted = eng.team()
        demoted["members"]["ada"]["model"] = "gpt-6.1-terra"
        transaction = eng.data

        @contextmanager
        def data():
            with transaction() as db:
                eng.write(assign_roles(demoted))
                yield db

        with patch("eng.data", data):
            self.refused("ada", no, "seniority staff")

    def test_review_model_observation_blocks_new_work_even_with_an_override(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="gpt-6.1-sol", seniority="principal", state=["status"])
        shuffle.apply("lead", json.dumps(cfg))
        observed = dict(state="idle", since=None, used=0, model="codex-auto-review")
        with patch("loop.look", side_effect=lambda m, _: dict(observed) if m.get("model") else None):
            loop.one_round()
        no = self.add(only=["ada"])
        self.refused("ada", no, "reserved for automatic reviews")
        role = eng.status()["model_roles"]["ada"]
        self.assertEqual((role["seniority"], role["family_rank"]), ("principal", "unknown"))


class Observations(test_window.Windows):
    sess = test_window.Live.sess

    def test_demotion_keeps_task_and_peer_number_and_renames_the_right_session(self):
        cfg = eng.team()
        ada, ben = cfg["members"]["ada"], cfg["members"]["ben"]
        ada.update(model="claude-opus-5-6")
        ben.update(model="claude-opus-5-6", name="staff-2",
                   pane=self.window("ben", "-e", "SESSION_NAME=staff-2"))
        shuffle.apply("lead", json.dumps(cfg))
        self.live()
        self.round()
        self.assertEqual(self.got(), ["/rename staff-1"])
        self.round()
        path, s = self.sess()
        ben_path, _ = self.sess("ben")
        cfg = eng.team()
        cfg["members"]["ada"].pop("pane")  # Now placement needs the session name or a saved pin.
        eng.config("lead", json.dumps(cfg))
        first = self.add(only=["ada"], seniority="staff")
        self.gets("ada", first)
        after = self.add(seniority="staff")
        with (Path(self.dir) / ".claude/projects/x" / (s["sessionId"] + ".jsonl")).open("a") as out:
            out.write(json.dumps(dict(type="assistant", timestamp=datetime.now(timezone.utc).isoformat(),
                                      message=dict(model="claude-sonnet-5-6", usage={}, content=[]))) + "\n")
        self.round()
        self.until(lambda: json.loads(Path(path).read_text())["name"] == "senior-1")
        self.assertEqual(json.loads(Path(ben_path).read_text())["name"], "staff-2")
        self.assertEqual(Path(self.dir, "ada.got").read_text().splitlines(), ["/rename staff-1", "/rename senior-1"])
        self.assertEqual((self.task(first)["state"], self.task(first)["member"]), ("RUNNING", "ada"))
        self.assertEqual(eng.whose("staff-1"), "ada")
        self.assertEqual(eng.team()["members"]["ada"]["model"], "claude-opus-5-6")
        self.assertEqual(eng.status()["model_roles"]["ada"],
                         dict(model="claude-sonnet-5-6", seniority="senior", family_rank="senior"))
        self.assertNotIn("YOUR TASK", self.done("ada", first))
        self.refused("ada", after, "seniority staff")
        self.gets("ben", after)

    def test_a_chosen_name_survives_an_observed_demotion(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="claude-opus-5-6", name_override="reviewer")
        cfg["members"]["ben"].update(model="claude-sonnet-5-6", name="senior-1", state=["status"])
        shuffle.apply("lead", json.dumps(cfg))
        self.live()
        self.round()
        self.assertEqual(self.got(), ["/rename reviewer"])
        path, s = self.sess()
        self.until(lambda: json.loads(Path(path).read_text())["name"] == "reviewer")
        first = self.add(only=["ada"], seniority="staff")
        self.gets("ada", first)
        after = self.add(only=["ada"], seniority="staff")
        with (Path(self.dir) / ".claude/projects/x" / (s["sessionId"] + ".jsonl")).open("a") as out:
            out.write(json.dumps(dict(type="assistant", timestamp=datetime.now(timezone.utc).isoformat(),
                                      message=dict(model="claude-sonnet-5-6", usage={}, content=[]))) + "\n")
        self.round()
        self.round()
        m = eng.team()["members"]["ada"]
        self.assertEqual((m["name"], m["name_override"], m["seniority"], m["model"], m["model_observation"]["model"]),
                         ("reviewer", "reviewer", "senior", "claude-opus-5-6", "claude-sonnet-5-6"))
        self.assertEqual(Path(self.dir, "ada.got").read_text().splitlines(), ["/rename reviewer"])
        self.assertEqual((self.task(first)["state"], self.task(first)["member"]), ("RUNNING", "ada"))
        self.done("ada", first)
        self.refused("ada", after, "seniority staff")

    def test_observation_cannot_overwrite_an_edit_made_while_reading(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(model="claude-opus-5-6")
        shuffle.apply("lead", json.dumps(cfg))
        real = loop.look

        def look(m, seat):
            seen = real(m, seat)
            if m.get("model"):
                eng.out("lead", "ada", "paused")
                seen["model"] = "claude-sonnet-5-6"
            return seen

        with patch("loop.look", side_effect=look):
            self.round()
        m = eng.team()["members"]["ada"]
        self.assertEqual((m["out"], m["name"], m["seniority"]), ("paused", "staff-1", "staff"))
        self.assertNotIn("model_observation", m)
