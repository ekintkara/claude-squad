#!/usr/bin/env python3
"""Regressions from the token/quality audit: empty worker result is a failure, stale-server notice, subagent label from
meta.json, background-agent runs are not left as fake failures."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_metrics import Base  # noqa: E402


class TokenQualityTests(Base):
    def test_empty_worker_result_is_fail_not_done(self):
        import squad_mcp
        seen = []
        orig = squad_mcp.telemetry.emit_event
        squad_mcp.telemetry.emit_event = lambda *a, **k: seen.append(k)
        orig_board = squad_mcp._board_append
        squad_mcp._board_append = lambda *a, **k: None
        try:
            squad_mcp._emit_result("core-implementer", Path("/tmp"), "s", "m", {})
            squad_mcp._emit_result("core-implementer", Path("/tmp"), "s", "m", {"status": "completed"})
        finally:
            squad_mcp.telemetry.emit_event = orig
            squad_mcp._board_append = orig_board
        self.assertEqual([k["status"] for k in seen], ["fail", "ok"])

    def test_stale_notice_only_when_source_newer(self):
        import squad_mcp
        resp = {"result": {"content": [{"type": "text", "text": "x"}]}}
        orig = squad_mcp._STARTED_AT
        try:
            squad_mcp._STARTED_AT = squad_mcp._source_mtime() + 100
            squad_mcp._flag_stale(resp)
            self.assertEqual(len(resp["result"]["content"]), 1)
            squad_mcp._STARTED_AT = squad_mcp._source_mtime() - 100
            squad_mcp._flag_stale(resp)
            self.assertEqual(len(resp["result"]["content"]), 2)
        finally:
            squad_mcp._STARTED_AT = orig

    def test_subagent_label_from_meta(self):
        import telemetry_hook
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "agent-abc.jsonl"
            t.write_text("")
            self.assertEqual(telemetry_hook._meta_agent_type(t), "")
            (Path(d) / "agent-abc.meta.json").write_text(json.dumps({"agentType": "oracle-architect"}))
            self.assertEqual(telemetry_hook._meta_agent_type(t), "oracle-architect")
            (Path(d) / "agent-abc.meta.json").write_text(json.dumps({"agentType": "bad name; rm"}))
            self.assertEqual(telemetry_hook._meta_agent_type(t), "")

    def test_background_agent_stop_after_turn_close_is_ok(self):
        repo = "/tmp/repo-x"
        self.emit("chat", "user", "squad-dispatcher", repo=repo, headline="go", payload={"text": "go"})
        self.emit("delegate", "squad-dispatcher", "oracle-architect", repo=repo, headline="d", payload={"agent_id": "A1"})
        self.emit("chat", "squad-dispatcher", "user", repo=repo, headline="bg started", payload={"text": "bg started"})
        self.assertEqual(self.rows("SELECT status FROM runs")[0]["status"], "orphaned")
        self.emit("chat", "oracle-architect", "squad-dispatcher", repo=repo, headline="done", payload={"text": "done", "agent_id": "A1"})
        self.assertEqual(self.rows("SELECT status FROM runs")[0]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
