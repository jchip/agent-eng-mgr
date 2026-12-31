"""Both agy limits in Members, once per account, with the weekly estimate."""
import unittest

import test_eng
import dash
from test_agy_context_view import snapshot
from views.cells import cells

DAY, NOW = 86400, 1_000_000_000


def quota(five=80.0, weekly=40.0, ends=4 * DAY, age=0, **more):
    """By default 60% went in the first 3 days, so the last 40% lasts 2 more, and the reset is in 4."""
    return dict(dict(five=five, five_reset=NOW + 3600, weekly=weekly, weekly_reset=NOW + ends, at=NOW - age), **more)


def team(*quotas, tasks=()):
    data, ids = snapshot(), [f"m{i}" for i in range(len(quotas))]
    seen = data["states"]["m"]
    data.update(names={m: f"worker-{m}" for m in ids}, members={m: list(tasks) for m in ids}, plain=dict.fromkeys(ids, "free"),
                states={m: dict(seen, **({"agy_quota": q} if q is not None else {})) for m, q in zip(ids, quotas)})
    data["tasks"] = [dict(id=n, title="Sample task") for n in tasks]
    return data


def limits(data, width=120):
    panel = dash.members_part(data, NOW, width)
    return panel, [row for row in panel[4] if isinstance(row.key, tuple) and row.key[0] == "agy_quota"]


class QuotaView(unittest.TestCase):
    def one(self, reading, width=120):
        panel, rows = limits(team(reading), width)
        self.assertEqual(len(rows), 1)
        return panel, dash.plain(rows), "\n".join(rows[0].details)

    def test_both_limits_countdown_and_warning(self):
        panel, line, details = self.one(quota())
        self.assertEqual(line, "🚨 Gemini 5h 80% week 40% reset 4d00 runs out in ~2d00 worker-m0")
        self.assertIn("weekly limit", panel[3])
        self.assertIn("Estimate   60% used in 3d00 since the weekly reset", details)
        self.assertIn("2d00 before the next reset", details)

    def test_pace_is_measured_at_the_reading_not_now(self):
        self.assertIn("runs out in ~1d00", self.one(quota(weekly=50.0, age=DAY))[1])   # 50% in 2 days, read a day ago
        self.assertIn("runs out about now", self.one(quota(weekly=10.0, age=DAY))[1])

    def test_no_warning_without_a_sound_projection(self):
        cases = dict(slow=quota(weekly=60.0), exact=quota(weekly=400 / 7), full=quota(weekly=100.0), unread=quota(weekly=None),
                     no_time=quota(at=None), future=quota(age=-60), no_reset=quota(weekly_reset=None),
                     expired=quota(ends=0), other_week=quota(age=3 * DAY), far=quota(ends=8 * DAY),
                     beyond=quota(weekly=101.0), flag=quota(weekly=True), nan=quota(weekly=float("nan")),
                     nan_reset=quota(weekly_reset=float("nan")), endless=quota(weekly_reset=float("inf")))
        for name, reading in cases.items():
            with self.subTest(name):
                panel, line, details = self.one(reading)
                self.assertTrue(line.startswith("📊 "), line)
                self.assertNotIn("runs out", line + details)
                self.assertEqual(panel[3], "")

    def test_partial_zero_missing_and_expired_readings(self):
        for reading, expected in ((quota(weekly=0.0), "🚨 Gemini 5h 80% week 0% reset 4d00 week is empty"),
                                  (quota(five=0.0, weekly=90.0), "5h 0% week 90%"),
                                  (quota(weekly=0.4, ends=DAY), "week <1%"),
                                  (quota(five=-1.0, weekly=101.0), "5h - week - reset"),
                                  (dict(five=70.0), "📊 Gemini 5h 70% week - worker"),
                                  (dict(weekly=70.0), "📊 Gemini 5h - week 70% worker"),
                                  (quota(five_reset=NOW), "5h - week 40%"),
                                  (quota(ends=0), "5h 80% week - worker"),
                                  (dict(five=70.0, weekly=70.0, at=NOW - DAY), "5h - week 70%"),
                                  (dict(five=70.0, weekly=70.0, at=NOW - 7 * DAY), "5h - week - worker")):
            with self.subTest(expected):
                self.assertIn(expected, self.one(reading)[1])
        for reading in (None, {}, "bad", dict(at=NOW, account="sample")):
            self.assertEqual(limits(team(reading))[1], [])

    def test_known_account_shows_once_with_its_newest_reading(self):
        data = team(quota(weekly=90.0, age=60, account="opaque"), None, quota(weekly=70.0, account="opaque"),
                    quota(weekly=80.0, account="opaque", at=None))
        data["leads"], data["lead_context"] = {"lead": "%1"}, {"lead": dict(agy_quota=quota(weekly=95.0, age=90, account="opaque"))}
        panel, rows = limits(data)
        self.assertEqual([row.key for row in panel[4]], [("lead", "lead"), ("agy_quota", ("lead", "lead")), "m0", "m1", "m2", "m3"])
        self.assertIn("week 70%", dash.plain(rows))
        self.assertIn("lead, worker-m0, worker-m2, worker-m3", dash.plain(rows))
        self.assertNotIn("opaque", dash.plain(panel[4]) + "".join(str(row.details) + row.title + str(row.key) for row in panel[4]))

    def test_unknown_and_different_accounts_stay_apart(self):
        panel, rows = limits(team(quota(weekly=90.0), quota(weekly=80.0), quota(weekly=70.0, account="a"), quota(weekly=60.0, account="b")))
        self.assertEqual([row.key for row in panel[4]][::2], ["m0", "m1", "m2", "m3"])
        for row, left in zip(rows, (90, 80, 70, 60)):
            self.assertIn(f"week {left}%", dash.plain([row]))

    def test_member_rows_and_generic_quota_are_unchanged(self):
        for width in (40, 60, 80, 140):
            with self.subTest(width):
                panel, rows = limits(team(quota(account="x"), quota(account="x"), tasks=(7,)), width)
                plain = dash.members_part(team(None, None, tasks=(7,)), NOW, width)
                self.assertEqual([row for row in panel[4] if row not in rows], plain[4])

    def test_warning_fits_narrow_panes(self):
        for width in (40, 50, 60, 72, 130):
            with self.subTest(width):
                panel = dash.members_part(team(quota(five=100.0)), NOW, width)
                title, _, line = dash.plain(dash.panel(panel, 2, width, 3, False)).splitlines()
                self.assertIn("🚨 weekly limit", title)
                self.assertLessEqual(cells(line), width)
                for part in ("🚨", "5h 100%", "40%", "reset 4d00", "~2d00"):
                    self.assertIn(part, line)

    def test_navigation_passes_the_limits_and_opens_their_details(self):
        nav = dash.Navigation()
        nav.bind([dash.members_part(team(quota(), None), NOW, 80)])
        for key in ("m0", ("agy_quota", "m0"), "m1"):
            nav.keys(b" ", lambda key: None)
            self.assertEqual(nav.popup.key, key)
            nav.keys(b" ", lambda key: None)
            nav.keys(b"\x1b[B", lambda key: None)


if __name__ == "__main__":
    unittest.main()
