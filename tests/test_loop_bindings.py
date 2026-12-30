"""The loop receives its dependencies from the composition root."""
import ast
from pathlib import Path
import unittest
from unittest.mock import patch

from test_eng import eng
import loop


class LoopBindings(unittest.TestCase):
    def test_loop_does_not_import_the_composition_root(self):
        tree = ast.parse(Path(loop.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertNotIn('eng', [name.name for name in node.names])
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, 'eng')

    def test_bound_callbacks_follow_public_patches(self):
        with patch.object(eng, 'hm', return_value='clock') as hm, \
             patch('engine.task_alerts.of_time', side_effect=lambda db, now, tell, clock: clock(now)):
            self.assertEqual(loop.of_time(None, 123, None), 'clock')
        hm.assert_called_once_with(123)
