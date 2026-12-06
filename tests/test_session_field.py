#!/usr/bin/env python3
"""Every event carries the Claude session id so the dashboard can keep chats apart (new chat = new session)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = str(ROOT / "hooks" / "telemetry_hook.py")
GUARD = str(ROOT / "hooks" / "guardrail.py")


class SessionFieldTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.tel = Path(self.d.name) / "tel"
        self.env = os.environ.copy()
        self.env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DIR": str(self.tel),
                         "SQUAD_USAGE_STATE_DIR": str(Path(self.d.name) / "st")})
        for k in ("SQUAD_TELEMETRY_DISABLED", "SQUAD_WORKER", "SQUAD_LAUNCH_PID"):
            self.env.pop(k, None)

    def run_hook(self, script, payload):
        subprocess.run([sys.executable, script], input=json.dumps(payload), text=True, env=self.env, check=True, capture_output=True)

    def events(self):
        f = self.tel / "events.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def test_prompt_reply_and_tools_carry_the_session(self):
        base = {"session_id": "sess-A", "cwd": "/tmp/p"}
        self.run_hook(HOOK, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "hello"})
        self.run_hook(HOOK, {**base, "hook_event_name": "PreToolUse", "tool_name": "Grep", "tool_input": {"pattern": "x"}, "tool_use_id": "t1"})
        self.run_hook(HOOK, {**base, "hook_event_name": "Stop", "last_assistant_message": "hi"})
        self.run_hook(GUARD, {**base, "hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "/tmp/p/a.py"}, "tool_use_id": "t2"})
        evs = self.events()
        self.assertGreaterEqual(len(evs), 4)
        self.assertTrue(all(e.get("session") == "sess-A" for e in evs), [(e["type"], e.get("session")) for e in evs])

    def test_new_chat_announces_itself(self):
        self.run_hook(HOOK, {"session_id": "sess-B", "cwd": "/tmp/p", "hook_event_name": "SessionStart", "source": "clear"})
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["session_start"])
        self.assertEqual(evs[0]["session"], "sess-B")
        self.assertEqual(evs[0]["payload"]["source"], "clear")

    def test_compaction_restart_is_not_a_new_chat(self):
        self.run_hook(HOOK, {"session_id": "sess-C", "cwd": "/tmp/p", "hook_event_name": "SessionStart", "source": "compact"})
        self.assertNotIn("session_start", [e["type"] for e in self.events()])

    def test_two_chats_in_one_repo_stay_separate(self):
        for sid in ("s1", "s2"):
            self.run_hook(HOOK, {"session_id": sid, "cwd": "/tmp/p", "hook_event_name": "UserPromptSubmit", "prompt": f"chat {sid}"})
        self.assertEqual([e["session"] for e in self.events()], ["s1", "s2"])


if __name__ == "__main__":
    unittest.main()
