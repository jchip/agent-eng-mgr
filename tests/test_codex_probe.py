"""The pane probe receives its frame reader from the adapter."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_eng
from agents import adapters, codex, codex_hook, codex_layout


class CodexProbe(unittest.TestCase):
    def test_probe_does_not_import_its_consumers(self):
        tree = ast.parse(Path(codex.__file__).read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.update(alias.name.split(".")[-1] for alias in node.names)
                imports.add((getattr(node, "module", "") or "").split(".")[-1])
        self.assertFalse(imports & {"codex_layout", "codex_input", "codex_hook", "adapters"}, imports)

    def test_adapter_supplies_the_layout_observer(self):
        probe = adapters.adapter("codex").probe
        self.assertIs(probe.keywords.get("observe_frame"), codex_layout.observed_frame)
        self.assertIs(probe.keywords.get("native_prompt"), codex_layout.native_prompt)
        self.assertIs(probe.keywords.get("hook_observer"), codex_hook.observed)

    def test_supplied_frame_controls_identity_and_readiness(self):
        cfg, pane, text = {}, "%1", "›\n\n  Context 42% left"
        tmux = Mock(side_effect=["0 2 0 0 80 0", text])
        frame = Mock()
        frame.footer.return_value = SimpleNamespace(thread_id="thread", ready=False)
        frame.idle.return_value = False
        frame.active_job.return_value = False
        observer = Mock(return_value=frame)
        result = codex.codex_state(tmux, cfg, pane, observe_frame=observer)
        observer.assert_called_once_with(tmux, cfg, pane, text, 0, 2, 80)
        self.assertEqual(result, {"state": "busy", "session": "thread", "context_left": 42})
        frame.active_job.return_value = True
        tmux.side_effect = ["0 2 0 0 80 0", text]
        self.assertEqual(codex.codex_state(tmux, cfg, pane, observe_frame=observer),
                         {"state": "busy", "session": "thread", "context_left": 42, "background": True})

    def test_a_pane_without_a_cursor_needs_the_supplied_prompt_reader(self):
        text = "›\n\n  Context 42% left"
        for reader, expected in ((None, {"state": "unreadable"}), (Mock(return_value=None), {"state": "unreadable"}),
                                 (Mock(return_value=(0, 2)), {"state": "idle", "context_left": 42})):
            tmux = Mock(side_effect=["  0 0 80 0", text])
            with patch.object(codex.terminal_read, "codex_pane", return_value=("%1", None, None, 0, 0, 80, 0)), \
                    patch.object(codex.terminal_read, "capture", return_value=text):
                self.assertEqual(codex.codex_state(tmux, {}, "%1", observe_frame=lambda *args: None,
                                                   native_prompt=reader), expected)

    def test_the_prompt_reader_needs_exactly_one_placeholder(self):
        row, dimmed = "› Ask Codex to do anything", "› \x1b[2mAsk Codex to do anything\x1b[22m"
        for rows, styled, expected in (((row,), (dimmed,), (0, 2)), ((row, "", row), (dimmed, "", dimmed), None),
                                       ((row,), (row,), None)):
            with patch.object(codex_layout.terminal_read, "capture", return_value="\n".join(styled)):
                self.assertEqual(codex_layout.native_prompt(None, {}, "%1", "\n".join(rows)), expected, rows)
