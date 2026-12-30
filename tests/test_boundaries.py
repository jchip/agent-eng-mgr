"""Identity and delivery checks using temporary teams and simulated panes."""
import json
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import lead_wake
import loop
import window


class Boundaries(Case):
    def test_lead_identity_and_target_are_unambiguous(self):
        original = eng.team()
        member = next(iter(original["members"]))
        for change in (dict(lead=[member]), dict(lead_panes={"lead": "0"}),
                       dict(lead=["lead", "other"], lead_panes={"lead": "%9", "other": "%9"}),
                       dict(lead=["bad id"], lead_panes={"bad id": "%9"})):
            cfg = eng.team()
            cfg["meta"].update(change)
            with self.subTest(change=change):
                self.no("nothing was changed", eng.config, "lead", json.dumps(cfg))
                self.assertEqual(eng.team(), original)

    def test_raw_text_never_reaches_an_empty_pane(self):
        cfg = eng.team()
        with patch("window.input_line", side_effect=["", "anything"]), patch("window.tmux") as tmux:
            with self.assertRaises(TypeError):
                window.type_line(cfg, "%9", "anything")
            tmux.assert_not_called()

    def test_lead_only_pane_pins_server(self):
        cfg = eng.team()
        for member in cfg["members"].values():
            member.pop("pane", None)
        cfg["meta"]["lead_panes"] = {"lead": "%9"}
        with patch("window.server", return_value=["1", "2"]):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            self.assertEqual(loop.value(db, "tmux"), ["1", "2"])

    def test_wake_rechecks_pin_config_and_session_before_typing(self):
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%9"}
        pin = ["1", "2"]
        with patch("window.server", return_value=pin):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.keep(db, [loop.notice("NOW", "pending", None, None, "pending", "lead")], 100)
        for fault in ("unreachable", "restart", "reassigned", "missing session", "unconfirmed"):
            with self.subTest(fault=fault):
                probed = eng.team()
                if fault == "reassigned":
                    probed["meta"]["lead_panes"]["lead"] = "%8"
                if fault == "unconfirmed":
                    with eng.data() as db:
                        loop.value(db, "tmux", [])
                session = dict(state="busy", session=None if fault == "missing session" else "active")
                servers = [None, None] if fault == "unreachable" else [pin, ["3", "4"] if fault == "restart" else pin]
                with patch("window.server", side_effect=servers), patch("loop.claude", return_value=session), \
                     patch("window.seats"), patch("window.type_line", return_value=None) as send:
                    lead_wake.LeadWake().step(probed, None, 1000)
                    send.assert_not_called()
                with eng.data() as db:
                    self.assertEqual(lead_wake.LeadWake.status(db, 1000)["tries"], 0)
