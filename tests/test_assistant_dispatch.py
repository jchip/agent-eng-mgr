"""Capability policies fence placement and delivery for another trusted adapter."""
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'eng'))
from domain.assistants import Profile, PROFILES
from engine import eligibility, member_placement, round_delivery, send


class AssistantDispatch(unittest.TestCase):
    def setUp(self):
        PROFILES['example'] = Profile('example', 'Example', external=True, numbered=True, foreground='example')
        self.addCleanup(PROFILES.pop, 'example')
        self.m = {'agent': 'example', 'name': 'member', 'pane': '%1', 'send': ['send'], 'state': ['state']}
        self.cfg = {'members': {'m': self.m}, 'meta': {'tmux': 'server'}}

    def test_external_uses_guarded_send_and_pane_policy(self):
        self.assertTrue(member_placement.numbered(lambda m: False, self.m))
        self.assertFalse(eligibility.can_type_ctx(self.m))
        self.assertTrue(eligibility.uses_send(self.m, 'next'))
        self.assertFalse(eligibility.uses_send(self.m, 'clear'))
        with patch('engine.member_placement.value', return_value=[]):
            conflict = member_placement.place_members(self.cfg, None, ({}, {'%1': {'other'}}), lambda s: s, lambda m: False, [])
            self.assertNotIn('pane', conflict['members']['m'])
            unclaimed = member_placement.place_members(self.cfg, None, ({}, {}), lambda s: s, lambda m: False, [])
            self.assertIn('m', unclaimed['numbered'])

    def test_rechecks_pin_mode_identity_and_idle(self):
        cfg = {**self.cfg, 'numbered': ['m'], 'env': []}
        job = {'who': 'm', 'key': 'next m', 'external': (cfg, self.m)}
        flow = SimpleNamespace(team=lambda: cfg, timed_wake='timed ')
        @contextmanager
        def data():
            yield object()
        def ready(*args):
            return True
        def check(placed=lambda c: c, mode='live', check_ready=ready):
            with patch('engine.send.value', return_value=mode):
                return send._ready(job, flow, data, placed, check_ready, lambda *a: {'state': 'idle'}, lambda *a: {'state': 'idle'})
        self.assertTrue(check())
        self.assertFalse(check(mode='dry'))
        self.assertFalse(check(placed=lambda c: {**c, 'meta': {'tmux': 'changed'}}))
        self.assertFalse(check(placed=lambda c: {**c, 'members': {'m': {**self.m, 'pane': '%2'}}}))
        self.assertFalse(check(check_ready=lambda *args: False))

    def test_observation_uses_adapter_not_percent(self):
        PROFILES['example'] = Profile('example', 'Example', external=True, numbered=False, percent=True)
        cfg = {**self.cfg, 'env': ['m'], 'numbered': []}
        job = {'who': 'm', 'key': 'next m', 'external': (cfg, self.m)}
        flow = SimpleNamespace(team=lambda: cfg, timed_wake='timed ')
        probe = unittest.mock.Mock(side_effect=lambda m, seat: {'state': 'idle' if m.get('state') else 'busy'})
        self.assertFalse(send._ready(job, flow, None, lambda c: c, None, probe, probe))
        probe.assert_called_once_with({'agent': 'example', 'pane': '%1'}, None)
        self.assertTrue(send._ready(job, flow, None, lambda c: c, None, probe,
                                    lambda member, seat: {'state': 'idle'}))

    def test_direct_typing_is_blocked(self):
        @contextmanager
        def data():
            yield object()
        act = unittest.mock.Mock(return_value=[])
        with patch('engine.round_delivery.value', return_value='live'), \
             patch('engine.round_delivery.loop_notices.typed_at', return_value=None):
            round_delivery.perform_direct(data, lambda: self.cfg, lambda cfg: {},
                lambda cfg, db, seen: cfg, lambda *a: False, lambda *a: None, act,
                self.cfg, {'m': {}}, None, set(), {'m': [{'types': 'next', 'key': 'next m'}]}, [], 0)
        act.assert_not_called()


if __name__ == '__main__':
    unittest.main()
