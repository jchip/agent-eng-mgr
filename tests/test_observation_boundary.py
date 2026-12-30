import ast
from pathlib import Path
import unittest
from unittest.mock import patch

import test_eng
import loop


class ObservationBoundary(unittest.TestCase):
    def test_loop_only_wires_observation(self):
        source = Path(loop.__file__).read_text()
        tree = ast.parse(source)
        anchors = [(target.id, node) for node in tree.body if isinstance(node, ast.Assign)
                   for target in node.targets if isinstance(target, ast.Name) and target.id in ("line", "last_step")]
        self.assertEqual([name for name, _ in anchors], ["line", "last_step"])
        (_, first), (_, last) = anchors
        count = sum(bool(line.strip()) and not line.lstrip().startswith("#")
                    for line in source.splitlines()[first.lineno - 1:last.end_lineno])
        self.assertLessEqual(count, 30)

    def test_claude_hook_runs_in_observation_and_session_lookup(self):
        cfg = {"members": {"member": {"pane": "%1"}}}
        seat = object()
        reading = {"state": "idle"}
        with patch("loop.claude", return_value=reading) as claude, \
             patch("loop.placed", return_value=cfg), patch("window.seats", return_value=seat):
            self.assertIs(loop.look(cfg["members"]["member"], seat), reading)
            self.assertIs(loop.session_of(cfg, "member"), reading)
        self.assertEqual([call.args for call in claude.call_args_list], [("%1", seat)] * 2)

    def test_claude_process_and_transcript_hooks_use_selected_session(self):
        session = {"sessionId": "sample", "pid": 7}
        with patch("loop.sessions", return_value=iter([("%1", 0, session)])), \
             patch("loop.model_process", return_value=[7, "start"]) as identify, \
             patch("loop.glob.glob", return_value=["sample.jsonl"]), \
             patch("loop.os.path.getmtime", return_value=10), \
             patch("loop.last_step", return_value={"used": 42}) as transcript:
            reading = loop.claude("%1", object())
        identify.assert_called_once_with("%1", session)
        transcript.assert_called_once_with("sample.jsonl")
        self.assertEqual((reading["_model_identity"], reading["used"], reading["wrote"]), ([7, "start"], 42, 10))

    def test_lead_observation_requires_live_pane_on_pinned_server(self):
        cfg = {"meta": {"lead_panes": {"lead": "%4"}}}
        with patch("window.tmux", return_value="5 20 %4 0\n7 20 %5 0"), \
             patch("loop.codex_state", return_value={"state": "idle", "context_left": 17}) as codex:
            self.assertEqual(loop.read_lead_context(cfg, ["7", "20"]), {})
            codex.assert_not_called()
            observed = loop.read_lead_context(cfg, ["5", "20"])
            self.assertEqual(loop.visible_lead_context(cfg, ["5", "20"], observed), {"lead": {"context_left": 17}})
        codex.assert_called_once_with(cfg, "%4")
