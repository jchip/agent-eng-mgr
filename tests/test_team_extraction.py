import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import eng


class TeamExtraction(unittest.TestCase):
    def test_clock_uses_public_time_hook(self):
        now = 1700000000
        with patch.object(eng.time, 'time', return_value=now):
            result = eng.clock('12:00')
        self.assertGreater(result, now)
        self.assertLessEqual(result - now, 24 * 3600)
        self.assertEqual(time.localtime(result)[3:5], (12, 0))

    def test_workspace_functions_are_extracted_and_hooks_remain_callable(self):
        from engine import workspace
        self.assertIs(eng.team.func, workspace.team)
        with patch.object(eng, 'folder', return_value='/absent-workspace'), \
             patch.object(eng, 'team', return_value={'machines_db': 'temporary'}), \
             patch.object(eng, 'transaction', return_value='transaction') as transaction:
            self.assertEqual(eng.data(), 'transaction')
            transaction.assert_called_once_with('/absent-workspace', 'temporary', eng.PATIENCE)

    def test_team_uses_folder_validator_and_warning_hooks(self):
        cfg = {'members': {}}
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'team.json').write_text(json.dumps(cfg))
            with patch.object(eng, 'folder', return_value=folder), \
                 patch.object(eng, 'faults', return_value=[]) as faults, \
                 patch.object(eng, 'warn_free_ok') as warn:
                self.assertEqual(eng.team(), cfg)
                faults.assert_called_once_with(cfg)
                self.assertEqual(warn.call_args.args[0], cfg)

    def test_time_hook_can_be_replaced(self):
        with patch.object(eng, 'time', SimpleNamespace(time=lambda: 1700000000)):
            self.assertGreater(eng.clock('12:00'), 1700000000)
