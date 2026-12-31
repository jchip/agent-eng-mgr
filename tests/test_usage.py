"""Daily lead wake-ups and member token use, on private files and a private team."""
import json
import os
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop
from agents import session_delivery, usage_files
from domain.usage import counted, day_start
from engine import chat, chat_wake, lead_cache, usage
from engine.lead_delivery import DeliveryIO, LeadDelivery
from store.state import value
from views.usage import usage_part

SESSION, OTHER = "11111111-aaaa", "22222222-bbbb"
NOON = time.mktime((2026, 6, 10, 12, 0, 0, 0, 0, -1))


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


def answer(key, at, new, cached, out, write=0):
    return {"type": "assistant", "timestamp": stamp(at), "message": {"id": key, "usage": {
        "input_tokens": new, "cache_creation_input_tokens": write, "cache_read_input_tokens": cached,
        "output_tokens": out}}}


def count(at, total, last=None):
    def use(n):
        return {"input_tokens": n[0], "cached_input_tokens": n[1], "output_tokens": n[2]}
    return {"type": "event_msg", "timestamp": stamp(at), "payload": {"type": "token_count", "info": {
        "total_token_usage": use(total), "last_token_usage": use(last or total)}}}


class Home(Case):
    def setUp(self):
        with patch("window.server", return_value=None):
            super().setUp()
        env = patch.dict(os.environ, HOME=self.dir, CODEX_HOME=os.path.join(self.dir, "codex"))
        env.start()
        self.addCleanup(env.stop)
        cfg = eng.team()
        cfg["members"] = {"ada": {"name": "ada", "agent": "claude"}, "ben": {"name": "ben", "agent": "codex"},
                          "cyn": {"name": "cyn", "agent": "agy"}}
        self.cfg = cfg

    def write(self, path, records, tail=""):
        path = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in records) + tail)
        return path

    def claude(self, records, session=SESSION, **k):
        return self.write(f".claude/projects/p/{session}.jsonl", records, **k)

    def codex(self, records, session=OTHER):
        return self.write(f"codex/sessions/2026/06/10/rollout-x-{session}.jsonl", records)

    def sample(self, now=NOON, **sessions):
        states = {who: {"state": "idle", "session": s} for who, s in
                  (sessions or {"ada": SESSION, "ben": OTHER, "cyn": "agy-session"}).items()}
        return self.observed(states, now)

    def observed(self, states, now=NOON):
        with eng.data() as db:
            value(db, "states", states)
        usage.sample(eng.data, lambda: self.cfg, now)
        with eng.data() as db:
            return value(db, "token_use")["members"]


class Tokens(Home):
    def test_claude_answers_count_once_across_blocks_samples_and_copies(self):
        early = day_start(NOON) - 60
        self.claude([answer("old", early, 900, 900, 900), answer("a", NOON, 10, 100, 1, write=5),
                     answer("a", NOON, 10, 100, 7, write=5)])
        self.write(f".claude/projects/p/{SESSION}/subagents/agent-1.jsonl", [answer("s", NOON, 1, 2, 3)])
        self.assertEqual(self.sample()["ada"], {"total": [16, 102, 10], "why": ""})
        self.assertEqual(self.sample()["ada"]["total"], [16, 102, 10])
        self.claude([answer("a", NOON, 10, 100, 7, write=5), answer("b", NOON, 1, 1, 1)], session=OTHER)
        self.assertEqual(self.sample(ada=OTHER)["ada"]["total"], [17, 103, 11], "the cleared session stays counted")

    def test_codex_cumulative_counter_duplicates_reset_and_history(self):
        early = day_start(NOON) - 60
        self.codex([count(early, (500, 400, 50)), count(NOON, (600, 450, 60)), count(NOON, (600, 450, 60))])
        self.assertEqual(self.sample()["ben"]["total"], [50, 50, 10])
        self.codex([count(NOON, (30, 10, 4))])          # the counter started again
        self.assertEqual(self.sample()["ben"]["total"], [70, 60, 14])

    def test_a_resumed_codex_thread_does_not_count_its_history(self):
        self.codex([count(NOON, (9000, 8000, 900), last=(100, 80, 9))])
        self.assertEqual(self.sample()["ben"]["total"], [20, 80, 9])

    def test_busy_codex_needs_current_proof_even_after_a_restart_or_rotation(self):
        self.codex([count(NOON, (100, 80, 9))])
        busy = dict(state="busy", model="sample", context_used_tokens=123, last_session=OTHER)
        self.assertNotIn("total", self.observed({"ben": busy})["ben"])
        self.assertEqual(self.sample(ben=OTHER)["ben"]["total"], [20, 80, 9])
        self.codex([count(NOON, (150, 90, 12))])
        gap = self.observed({"ben": busy})["ben"]
        self.assertTrue(gap["why"])
        self.assertEqual(gap["total"], [20, 80, 9])
        self.codex([count(NOON, (7, 2, 1))], SESSION)
        rotated = dict(busy, _usage_session=SESSION)
        self.assertEqual(self.observed({"ben": rotated})["ben"], {"total": [25, 82, 10], "why": ""})
        self.assertNotIn("total", self.observed({"ben": busy}, NOON + 86400)["ben"])

    def test_an_off_round_cannot_reuse_a_previous_reading(self):
        self.codex([count(NOON, (100, 80, 9))])
        self.sample(ben=OTHER)
        with eng.data() as db:
            value(db, "mode", "off")
        self.codex([count(NOON, (150, 90, 12))])
        usage.sample(eng.data, lambda: self.cfg, NOON)
        with eng.data() as db:
            self.assertEqual(value(db, "token_use")["members"]["ben"]["total"], [20, 80, 9])

    def test_codex_requires_one_owner_and_one_rollout(self):
        self.codex([count(NOON, (100, 80, 9))])
        self.cfg["members"]["cyn"]["agent"] = "codex"
        busy = dict(state="busy", _usage_session=OTHER)
        for thread in ("", SESSION):
            conflict = dict(busy, session=OTHER, _usage_session=thread)
            self.assertNotIn("total", self.observed({"ben": conflict})["ben"])
        got = self.observed({"ben": busy, "cyn": dict(state="idle", session=OTHER)})
        for who in ("ben", "cyn"):
            self.assertNotIn("total", got[who])
        self.assertEqual(self.observed({"ben": busy})["ben"]["total"], [20, 80, 9])
        self.codex([count(NOON, (150, 90, 12))])
        self.assertNotIn("total", self.observed({"cyn": busy})["cyn"])
        self.write(f"codex/sessions/2026/06/11/rollout-y-{OTHER}.jsonl", [count(NOON, (10, 1, 2))])
        gap = self.observed({"ben": busy})["ben"]
        self.assertEqual(gap["total"], [20, 80, 9])
        self.assertTrue(gap["why"])

    def test_unknown_is_never_zero(self):
        got = self.sample()
        self.assertNotIn("total", got["cyn"])
        self.assertIn("no token counter", got["cyn"]["why"])
        self.assertNotIn("total", got["ada"])
        self.claude([])
        self.assertEqual(self.sample()["ada"], {"total": [0, 0, 0], "why": ""})

    def test_partial_readings_are_marked(self):
        path = self.claude([answer("a", NOON, 1, 1, 1)], tail='{"usage" broken}\n{"usage"')
        self.assertEqual(self.sample()["ada"], {"total": [1, 1, 1], "why": "some records unreadable"})
        os.remove(path)
        self.claude([answer("b", NOON, 1, 1, 1)])
        with patch.object(usage_files, "CHUNK", 1):
            self.claude([answer("c", NOON, 1, 1, 1)])
            self.assertIn("still reading", self.sample()["ada"]["why"])
        self.assertEqual(self.sample()["ada"]["total"], [3, 3, 3])
        self.assertIn("current session file was not found", self.sample(ada="33333333-cccc")["ada"]["why"])

    def test_a_line_still_being_written_is_read_when_complete(self):
        line = json.dumps(answer("a", NOON, 1, 2, 3))
        self.claude([], tail=line[:-5])
        self.assertEqual(self.sample()["ada"], {"total": [0, 0, 0], "why": ""})
        self.claude([], tail=line[-5:] + "\n")
        self.assertEqual(self.sample()["ada"], {"total": [1, 2, 3], "why": ""})

    def test_a_rewritten_file_does_not_count_twice(self):
        for make, who in ((lambda: self.claude([answer("a", NOON, 5, 5, 5)]), "ada"),
                          (lambda: self.codex([count(NOON, (6, 3, 3)), count(NOON, (10, 5, 5))]), "ben")):
            path = make()
            self.assertEqual(self.sample()[who]["total"], [5, 5, 5])
            os.rename(path, path + ".old")
            make()
            got = self.sample()[who]
            self.assertEqual(got["total"], [5, 5, 5])
            self.assertIn("rewritten", got["why"])

    def test_a_new_day_starts_at_zero(self):
        self.claude([answer("a", NOON, 5, 5, 5)])
        self.codex([count(NOON, (10, 5, 5))])
        self.sample()
        tomorrow = NOON + 86400
        self.codex([count(tomorrow, (12, 6, 6))])
        got = self.sample(tomorrow)
        self.assertEqual(got["ben"]["total"], [1, 1, 1])
        self.assertEqual(got["ada"].get("total", [0, 0, 0]), [0, 0, 0])

    def test_a_failing_sample_does_not_stop_the_round(self):
        with patch.object(usage, "sample", side_effect=ValueError("x")), patch.object(loop, "log") as log:
            loop.sample_usage(NOON)
        log.assert_called_once_with(NOON, "USAGE ValueError")


class Wakes(Home):
    def leads(self):
        with eng.data() as db:
            return (value(db, "lead_wakes") or {}).get("leads", {}).get("lead", {})

    def delivery(self, why):
        def type_line(cfg, pane, text, before_enter, seen, agent):
            before_enter()
            return why
        io = DeliveryIO(data=eng.data, team=eng.team, folder=eng.folder, program="/tmp/eng.py", server=None,
                        seats=lambda cfg: None, probe=lambda *a: {"state": "idle"}, type_line=type_line, log=None)
        with patch("engine.lead_delivery.pane_obstacle", return_value=""), eng.data() as db:
            state = dict(value(db, "lead_wake") or {})
            LeadDelivery(io, None).deliver(db, self.cfg, "lead", "%0", {}, set(), state, NOON)

    def test_only_delivered_pane_wakes_count_and_retries_are_apart(self):
        self.delivery(session_delivery.UNCERTAIN)
        self.assertEqual(self.leads(), {})
        with eng.data() as db:
            value(db, "lead_wake", {})
        self.delivery(None)
        self.delivery(None)
        self.assertEqual(self.leads(), {"notice": 1, "retry": 1})

    def test_external_notice_and_cache_alert(self):
        cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%0"}}}
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", ["10", "20"])
        checks = type("Checks", (), dict(waiter_alive=lambda *a: False, waiting_notices=lambda *a: (1, 0),
                                         due=lambda *a: True))()
        seen = {"state": "idle", "pin": [1], "agent": "codex"}
        claim = dict(who="lead", cfg=cfg, pin=["10", "20"], seen=seen, kind="alert", expiry=NOON + 999)
        common = (eng.data, lambda: cfg, lambda c: ["10", "20"], lambda c: None, lambda *a: seen)
        for result in ("blocked", "uncertain", "sent", "sent"):
            lead_cache.deliver_notice(*common, lambda *a: result, checks, lambda: NOON, claim)
        self.assertEqual(self.leads(), {"notice": 1, "retry": 1})
        for result in ("blocked", "sent"):
            lead_cache.deliver_claim(*common, lambda *a: result, lambda *a: False, lambda: NOON, claim)
        self.assertEqual(self.leads(), {"notice": 1, "retry": 1, "cache": 1})

    def test_chat_wakes_count_for_the_lead_only(self):
        cfg = eng.team()
        cfg["meta"].update(lead_panes={"lead": "%0"}, lead_agents={"lead": "codex"})
        eng.write(cfg)
        ada = next(iter(cfg["members"]))
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", ["10", "20"])
            chat.run(db, cfg, "ben", "dm", target="lead", body="hello")
        io = chat_wake.ChatWakeIO(
            data=eng.data, team=eng.team, folder=eng.folder, program=lambda: "/tmp/eng.py",
            server=lambda c: ["10", "20"], seats=lambda c: None, chat_run=chat.run, observe_member=None,
            observe_lead=lambda *a: {"state": "idle", "pin": [1], "agent": "codex"}, deliver_member=None,
            deliver_lead=lambda c, who, seen, line, ready: "sent")
        self.assertEqual(chat_wake.step(io, eng.team(), None, NOON), ["lead"], ada)
        chat_wake.step(io, eng.team(), None, NOON + 1)
        self.assertEqual(self.leads(), {"chat": 1})

    def test_counts_reset_each_day(self):
        saved = counted(counted(None, NOON, "lead", "chat"), NOON, "lead", "chat")
        self.assertEqual(saved["leads"]["lead"], {"chat": 2})
        self.assertEqual(counted(saved, NOON + 86400, "lead", "chat")["leads"]["lead"], {"chat": 1})


class View(Home):
    def shown(self):
        return {"leads": {"lead": "%0"}, "called": {"ada": "ada", "ben": "a-rather-long-name", "cyn": "cyn"},
                "lead_wakes": counted(None, NOON, "lead", "retry"),
                "token_use": {"day": "2026-06-10", "since": NOON, "members": {
                    "ada": {"total": [5, 1234567, 45000], "why": ""},
                    "ben": {"total": [0, 0, 0], "why": "still reading"},
                    "cyn": {"why": "no counter"}}}}

    def test_columns_line_up_and_marks_show(self):
        sign, title, colour, more, rows = usage_part(self.shown(), NOON)
        text = ["".join(t for t, _ in row) for row in rows]
        self.assertIn("today · tracked since 12:00", more)
        self.assertEqual(text[0].split(), ["Lead", "wakes", "1", "retry", "1"])
        self.assertEqual(len({len(line) for line in text[1:]}), 1, text)
        self.assertEqual(text[2].split()[1:], ["5", "1.2M", "45k"])
        self.assertEqual(text[3].split()[1:], ["0+", "0+", "0+"])
        self.assertEqual(text[4].split()[1:], ["?", "?", "?"])
        self.assertNotIn(SESSION, repr([(row, row.details) for row in rows]))

    def test_yesterday_is_not_shown_as_today(self):
        self.assertEqual(usage_part(self.shown(), NOON + 86400)[4], [])

    def test_the_dashboard_pane_is_reachable(self):
        self.claude([answer("a", time.time(), 1, 2, 3)])
        self.sample(time.time(), ada=SESSION)
        screen = dash.Screen(False)
        screen.keys(b"LLh")
        with patch("window.server", return_value=None):
            frame = dash.plain(screen.lines(120, 40))
        self.assertIn("Usage", frame)
        self.assertEqual(screen.nav.pane, "Usage")


if __name__ == "__main__":
    unittest.main()
