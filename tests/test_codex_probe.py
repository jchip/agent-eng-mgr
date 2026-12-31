"""The pane probe receives its frame reader from the adapter."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import test_eng
from agents import adapters, codex, codex_layout


class CodexProbe(unittest.TestCase):
    def test_probe_does_not_import_its_consumers(self):
        tree = ast.parse(Path(codex.__file__).read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.update(alias.name.split(".")[-1] for alias in node.names)
                imports.add((getattr(node, "module", "") or "").split(".")[-1])
        self.assertFalse(imports & {"codex_layout", "codex_input", "adapters"}, imports)

    def test_adapter_supplies_the_layout_observer(self):
        probe = adapters.adapter("codex").probe
        self.assertIs(probe.keywords.get("observe_frame"), codex_layout.observed_frame)

    def test_supplied_frame_controls_identity_and_readiness(self):
        cfg, pane, text = {}, "%1", "›\n\n  Context 42% left"
        tmux = Mock(side_effect=["0 2 0 0 80 0", text])
        frame = Mock()
        frame.footer.return_value = SimpleNamespace(thread_id="thread", ready=False)
        frame.idle.return_value = False
        observer = Mock(return_value=frame)
        result = codex.codex_state(tmux, cfg, pane, observe_frame=observer)
        observer.assert_called_once_with(tmux, cfg, pane, text, 0, 2, 80)
        self.assertEqual(result, {"state": "busy", "session": "thread", "context_left": 42})
