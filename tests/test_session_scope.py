#!/usr/bin/env python3
"""A nested (non-squad) Claude session must not inherit squad persona rules; squad sessions/subagents/workers must."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = str(ROOT / "hooks" / "guardrail.py")
TEL = str(ROOT / "hooks" / "telemetry_hook.py")
BIG = "\n".join(f"line {i}" for i in range(120))


class SessionScopeTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.repo = Path(self.d.name)
        (self.repo / ".git").mkdir()
        self.tel = Path(self.d.name) / "tel"

    def guard(self, session_id, env_extra=None, path="thoughts/plan.md"):
        env = os.environ.copy()
        env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_SESSION_ID": "main-sid", "SQUAD_TELEMETRY_DIR": str(self.tel)})
        env.update(env_extra or {})
        pl = {"hook_event_name": "PreToolUse", "session_id": session_id, "cwd": str(self.repo), "tool_name": "Write",
              "tool_input": {"file_path": str(self.repo / path), "content": BIG}}
        out = subprocess.run([sys.executable, GUARD], input=json.dumps(pl), text=True, capture_output=True, env=env, check=True).stdout
        return "block" in out.lower() or '"deny"' in out

    def test_squad_session_is_still_guarded(self):
        self.assertTrue(self.guard("main-sid"))

    def test_nested_session_is_not_bound_by_persona_rules(self):
        self.assertFalse(self.guard("some-other-session"))

    def test_nested_session_keeps_secret_file_protection(self):
        self.assertTrue(self.guard("some-other-session", path=".env"))

    def test_claude_fallback_worker_stays_guarded(self):
        self.assertTrue(self.guard("worker-sid", {"SQUAD_WORKER": "1"}))

    def test_legacy_without_session_id_stays_guarded(self):
        self.assertTrue(self.guard("main-sid", {"SQUAD_SESSION_ID": ""}))

    def test_nested_session_telemetry_only_counts_usage(self):
        t = self.repo / "t.jsonl"
        t.write_text(json.dumps({"type": "assistant", "uuid": "u", "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5-5",
                                  "usage": {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 90, "output_tokens": 5}}}) + "\n")
        env = os.environ.copy()
        env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_SESSION_ID": "main-sid", "SQUAD_TELEMETRY_DIR": str(self.tel),
                    "SQUAD_USAGE_STATE_DIR": str(Path(self.d.name) / "st")})
        env.pop("SQUAD_TELEMETRY_DISABLED", None)
        for pl in ({"hook_event_name": "UserPromptSubmit", "session_id": "nested", "prompt": "# Faz 1", "cwd": "/tmp/p"},
                   {"hook_event_name": "PreToolUse", "session_id": "nested", "tool_name": "Grep", "tool_input": {"pattern": "x"}, "cwd": "/tmp/p"},
                   {"hook_event_name": "Stop", "session_id": "nested", "transcript_path": str(t), "last_assistant_message": "done", "cwd": "/tmp/p"}):
            subprocess.run([sys.executable, TEL], input=json.dumps(pl), text=True, env=env, check=True)
        evs = [json.loads(x) for x in (self.tel / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["type"] for e in evs], ["usage"])        # no chat bubble, no tool row
        self.assertEqual(evs[0]["from"], "external-claude")
        self.assertEqual(evs[0]["payload"]["cr"], 90)


if __name__ == "__main__":
    unittest.main()
