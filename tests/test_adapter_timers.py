"""An adapter's Timers pane shows its own members' times and nothing else."""
import unittest
from unittest.mock import patch

from test_eng import eng      # puts the package on the path
from views.timers import adapter_timers_part

NOW = 1000
SECRET = "SECRET"
MINE = {"ada": {"name": "Ada"}}


def snapshot():
    until = lambda n, who, ended=None: dict(id=n, task=n, member=who, by=NOW + 50, at=NOW - 5, ended=ended,
                                            file=f"/{SECRET}", matches=[SECRET], pos=3, line="Status   " + SECRET)
    task = lambda n, who: dict(id=n, state="READY", not_before=NOW + 60, member=who, title=SECRET, job=SECRET)
    timed = lambda n, who: dict(id=n, kind="Job", owner=who, due=NOW + 70, name=SECRET, status="paused",
                                details=["Command   " + SECRET, "Deadline   " + SECRET])
    return dict(called={"ada": "Ada", "ben": "Ben"},
                states={"ada": {"timer_end": NOW + 10}, "ben": {"timer_end": NOW + 20}},
                untils={"1": until(1, "ada"), "2": until(2, "ben"), "3": until(3, "ada", "matched")},
                tasks=[task(4, "ada"), task(5, "ben"), task(6, None), task(7, "ben"), task(8, None)],
                deferred={"6": {"prefer": "ada", "file": f"/{SECRET}"}, "7": {"prefer": "ada"}},
                reservations={"8": {"member": "ada"}},
                checks=[dict(name=SECRET, run=[SECRET])], check_state={},
                timed=[timed(9, "ada"), timed(10, "ben")])


def keys(part):
    return sorted(row.key for row in part[4])


def text(part):
    return " ".join(str(x) for row in part[4] for x in (*(piece for piece, _ in row), row.title, *row.details))


class AdapterTimers(unittest.TestCase):
    RECORDS = [("task", "4"), ("task", "6"), ("task", "7"), ("task", "8"), ("timed", 9), ("until", 1, 1), ("until", 3, 3)]

    def test_only_this_adapters_members_and_no_checks(self):
        part = adapter_timers_part(snapshot(), MINE, NOW, embedded=True)
        self.assertEqual(keys(part), sorted([*self.RECORDS, ("timer", "ada")]))
        self.assertEqual(part[:4], ("⏰", "Timers", "cyan", "8"))

    def test_a_member_named_like_the_check_owner_gets_no_checks(self):
        self.assertEqual(adapter_timers_part(snapshot(), {"team": {}}, NOW)[4], [])

    def test_no_text_path_or_file_read(self):
        with patch("os.path.isfile", side_effect=AssertionError("file read")):
            part = adapter_timers_part(snapshot(), MINE, NOW, embedded=True)
        self.assertNotIn(SECRET, text(part))
        for hidden in ("Log ", "Match ", "Offset ", "On match"):     # lines that mean nothing without their text
            self.assertNotIn(hidden, text(part))
        for wanted in ("Deadline   ", "Requested   ", "Not before   ", "Next run   ", "Task #1", "#4", "paused", "matched"):
            self.assertIn(wanted, text(part))

    def test_stale_or_remote_shows_records_without_screen_timers(self):
        for options in (dict(embedded=True, current=False), dict(embedded=False)):
            with self.subTest(**options):
                self.assertEqual(keys(adapter_timers_part(snapshot(), MINE, NOW, **options)), sorted(self.RECORDS))

    def test_a_pending_request_is_no_timer_and_a_removed_member_leaves_nothing(self):
        empty = dict(snapshot(), untils={}, tasks=[], timed=[], states={})
        pending = {"ada": {"name": "Ada", "pending": True, "delivery": "pending"}}
        self.assertEqual(adapter_timers_part(empty, pending, NOW, embedded=True)[3:], ("none scheduled", []))
        self.assertEqual(adapter_timers_part(snapshot(), {}, NOW, embedded=True)[3:], ("none scheduled", []))

    def test_without_the_team_only_the_rows_deadlines_show(self):
        rows = {"ada": {"name": "Ada", "timer_end": NOW + 10}, "ben": {"last_timer_end": NOW + 20, "timer_end": None},
                "cy": {"timer_end": NOW - 1}, "dee": {}}
        part = adapter_timers_part(None, rows, NOW)
        self.assertEqual(keys(part), [("timer", "ada"), ("timer", "ben")])
        self.assertIn("unconfirmed", text(part))
        self.assertEqual(adapter_timers_part(None, rows, NOW, current=False)[4], [])
