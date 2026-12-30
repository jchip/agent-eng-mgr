"""CLI dispatch stays interceptable after extraction."""
import contextlib
import io
import unittest
from unittest.mock import patch

from test_eng import eng


class DispatchExtraction(unittest.TestCase):
    def test_dispatch_uses_public_identity_and_next_hooks(self):
        from cli import dispatch
        self.assertIs(eng.do.func, dispatch.do)
        with patch.object(eng, 'me', return_value='m1') as me, \
             patch.object(eng, 'next_task', return_value='assigned') as next_task:
            self.assertEqual(eng.do('next', 'member', {'task': 3}), 'assigned')
        me.assert_called_once_with('member')
        next_task.assert_called_once_with('m1', 3)

    def test_only_warning_and_change_hook(self):
        err = io.StringIO()
        with patch.object(eng, 'me', return_value='lead'), \
             patch.object(eng, 'change', return_value='saved') as change, \
             contextlib.redirect_stderr(err):
            self.assertEqual(eng.do('add', 'lead', {'only': ['m1'], 'task': None}), 'saved')
        self.assertIn('WARNING: --only', err.getvalue())
        change.assert_called_once_with('lead', None, {'only': ['m1']})

    def test_job_separator_forwards_arguments(self):
        with patch.object(eng, 'do', return_value=None) as call:
            eng.main(['job', 'run', '--from', 'm1', '--', 'tool', '--flag'])
        cmd, who, args = call.call_args.args
        self.assertEqual((cmd, who, args['argv']), ('job', 'm1', ['tool', '--flag']))

    def test_run_interrupt_preserves_exit_code(self):
        err = io.StringIO()
        with patch('dash.beside', return_value=contextlib.nullcontext()), \
             patch('loop.run', side_effect=KeyboardInterrupt), \
             contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            eng.do('run', None, {'rounds': 1, 'stop': False})
        self.assertEqual(raised.exception.code, 130)
        self.assertEqual(err.getvalue(), 'aem run interrupted\n')

    def test_internal_entrypoints_dispatch_with_explicit_arguments(self):
        import os
        import runpy
        import sys
        from pathlib import Path

        program = str(Path(eng.__file__).resolve())
        for mode in ('_supervisor', '_engine'):
            with self.subTest(mode=mode), patch.object(sys, 'argv', [program, mode, 'workspace', '4', '5', '{}']), \
                 patch.dict(os.environ), patch('engine.supervisor.supervise') as supervise, \
                 patch('loop.engine_child') as child:
                if mode == '_supervisor':
                    with patch('engine.supervisor.Timing', return_value='timing'):
                        runpy.run_path(program, run_name='__main__')
                    supervise.assert_called_once_with('workspace', program, 4, '5', 'timing')
                    child.assert_not_called()
                else:
                    runpy.run_path(program, run_name='__main__')
                    child.assert_called_once_with(4, 5, {})
                    supervise.assert_not_called()
                    self.assertEqual(os.environ['ENG_DIR'], 'workspace')

    def test_unknown_team_action_does_not_apply(self):
        import tempfile
        with tempfile.NamedTemporaryFile() as file, patch.object(eng, 'me', return_value='lead'), \
             patch('shuffle.apply') as apply, self.assertRaises(AttributeError):
            eng.do('team', 'lead', {'what': 'invalid', 'file': file.name})
        apply.assert_not_called()
