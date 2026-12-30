"""Capability policies fence placement and delivery for another trusted adapter."""
import sys
import unittest
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'eng'))
from agents import adapters, member_probe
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

    def test_a_custom_state_cannot_hide_a_pane_that_is_not_idle(self):
        cfg = {**self.cfg, 'numbered': ['m'], 'env': []}
        @contextmanager
        def data():
            yield object()
        for state, pane, ready in (('idle', 'waiting', False), ('idle', 'busy', False), ('idle', 'unreadable', False),
                                   ('busy', 'idle', False), ('idle', 'idle', True)):
            probe, asked = Mock(return_value={'state': pane}), Mock(return_value={'state': state})
            io = adapters.ProbeIO(object(), None, {name: Mock(side_effect=AssertionError(name)) for name in ('agy', 'codex')})
            look = partial(member_probe.look, io, lambda: cfg, asked)
            def check(member):
                current = {**cfg, 'members': {'m': member}}
                return eligibility.agy_ready('m', current, member, True, data, lambda: current,
                                             lambda c: 'pin', None, lambda c: c, look)
            with self.subTest(state=state, pane=pane), \
                 patch.dict(adapters.ADAPTERS, example=adapters.Adapter(PROFILES['example'], probe, lambda *a: True)), \
                 patch('engine.eligibility.value', return_value='pin'):
                self.assertEqual(check(self.m), ready)
                asked.assert_called_once_with(['state'])
                if state == 'idle':
                    probe.assert_called_once_with(io.tmux, cfg, '%1')
                probe.reset_mock()
                self.assertEqual(check({k: v for k, v in self.m.items() if k != 'state'}), pane == 'idle')
                probe.assert_called_once_with(io.tmux, cfg, '%1')       # without a custom state one look is enough
                asked.assert_called_once()

    def test_direct_typing_is_blocked(self):
        @contextmanager
        def data():
            yield object()
        act = unittest.mock.Mock(return_value=[])
        with patch('engine.round_delivery.value', return_value='live'), \
             patch('engine.round_delivery.loop_notices.typed_at', return_value=None):
            gate = round_delivery.Gate(data, lambda: self.cfg, lambda cfg: {}, lambda cfg, db, signs: cfg)
            dispatcher = round_delivery.Dispatcher(gate, uses_send=lambda *a: False, prepare_send=None, run_send=None,
                                                   act=act, keep=lambda *a: None)
            seen = SimpleNamespace(cfg=self.cfg, states={'m': {}}, seat=None, now=0)
            plan = SimpleNamespace(restarted=set(), actions=[{'member': 'm', 'types': 'next', 'key': 'next m', 'task': None}])
            self.assertEqual(dispatcher.dispatch(seen, plan), [])
        act.assert_not_called()


if __name__ == '__main__':
    unittest.main()
