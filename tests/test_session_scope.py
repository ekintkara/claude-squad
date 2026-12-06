#!/usr/bin/env python3
"""The claude-squad session keeps its persona rules; nested Claude sessions started by skills do not.
Identity is the process (survives /clear, which changes the session id inside the same process)."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "server"))
import session_scope  # noqa: E402

BIG = "\n".join(f"line {i}" for i in range(120))
CLAUDE = "/opt/homebrew/bin/claude"


class ClassifyTests(unittest.TestCase):
    def test_registered_claude_is_the_squad_session(self):
        self.assertFalse(session_scope.classify([(500, CLAUDE), (400, "/bin/zsh")], {500}))

    def test_unregistered_claude_is_nested(self):
        # hook <- nested claude (600) <- zsh <- squad claude (500)
        chain = [(600, CLAUDE), (550, "/bin/zsh"), (500, CLAUDE)]
        self.assertTrue(session_scope.classify(chain, {500}))

    def test_shell_wrapped_hook_still_finds_owner(self):
        self.assertFalse(session_scope.classify([(510, "/bin/sh"), (500, CLAUDE)], {500}))

    def test_inconclusive_chain_keeps_squad_rules(self):
        self.assertFalse(session_scope.classify([(7, "/bin/zsh"), (1, "launchd")], {500}))


class HookIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.repo = Path(self.d.name) / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.tel = Path(self.d.name) / "tel"
        (self.tel / "sessions").mkdir(parents=True)
        self.env = os.environ.copy()
        self.env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DIR": str(self.tel),
                         "SQUAD_USAGE_STATE_DIR": str(Path(self.d.name) / "st")})
        for k in ("SQUAD_LAUNCH_PID", "SQUAD_WORKER", "SQUAD_TELEMETRY_DISABLED"):
            self.env.pop(k, None)

    def run_guard_via_parent(self, register_parent: bool, session_id="whatever") -> bool:
        """Spawn the guardrail from a parent python process (the parent plays the claude process)."""
        pl = {"hook_event_name": "PreToolUse", "session_id": session_id, "cwd": str(self.repo), "tool_name": "Write",
              "tool_input": {"file_path": str(self.repo / "thoughts" / "plan.md"), "content": BIG}}
        code = (
            "import os,sys,subprocess,json;"
            f"pid=os.getpid();open({str(self.tel / 'sessions')!r}+'/'+str(pid)+'.json','w').write('{{}}') if {register_parent!r} else None;"
            f"r=subprocess.run([sys.executable,{str(ROOT / 'hooks' / 'guardrail.py')!r}],input={json.dumps(pl)!r},text=True,capture_output=True);"
            "print(r.stdout)"
        )
        out = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, env=self.env, check=True).stdout
        return "block" in out.lower() or '"deny"' in out

    def test_registered_squad_session_stays_guarded_even_with_a_new_session_id(self):
        # /clear gives the same process a new session id: rules must stay on
        self.assertTrue(self.run_guard_via_parent(True, session_id="brand-new-after-clear"))

    def test_worker_flag_keeps_guard(self):
        self.env["SQUAD_WORKER"] = "1"
        self.assertTrue(self.run_guard_via_parent(False))

    def test_no_claude_in_chain_is_inconclusive_so_guarded(self):
        self.assertTrue(self.run_guard_via_parent(False))

    def test_nested_claude_process_is_not_bound_by_persona_rules(self):
        import guardrail

        real_proc = session_scope._proc
        fake = {os.getppid(): (600, CLAUDE), 600: (550, "/bin/zsh")}
        session_scope._proc = lambda pid: fake.get(pid)
        os.environ.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DIR": str(self.tel)})
        (self.tel / "sessions" / "500.json").write_text("{}")  # the real squad session is another pid
        self.addCleanup(lambda: (setattr(session_scope, "_proc", real_proc), os.environ.pop("SQUAD_ACTIVE_PERSONA", None), os.environ.pop("SQUAD_TELEMETRY_DIR", None)))
        pl = {"hook_event_name": "PreToolUse", "session_id": "x", "cwd": str(self.repo), "tool_name": "Write",
              "tool_input": {"file_path": str(self.repo / "thoughts" / "plan.md"), "content": BIG}}
        secret = {**pl, "tool_input": {"file_path": str(self.repo / ".env"), "content": "A=1"}}
        for payload, expect_block in ((pl, False), (secret, True)):  # persona rules off, secret-file protection still on
            sys.stdin = io.StringIO(json.dumps(payload))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                guardrail.main()
            sys.stdin = sys.__stdin__
            self.assertEqual("block" in buf.getvalue().lower() or '"deny"' in buf.getvalue(), expect_block, buf.getvalue())
            os.environ["SQUAD_ACTIVE_PERSONA"] = "squad-dispatcher"  # main() pops it for external sessions

    def test_nested_session_telemetry_goes_to_external_lane(self):
        t = self.repo / "t.jsonl"
        t.write_text(json.dumps({"type": "assistant", "uuid": "u", "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5-5",
                                  "usage": {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 90, "output_tokens": 5}}}) + "\n")
        import telemetry_hook

        real_proc = session_scope._proc
        fake = {os.getppid(): (600, CLAUDE)}
        session_scope._proc = lambda pid: fake.get(pid)
        (self.tel / "sessions" / "500.json").write_text("{}")
        os.environ.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DIR": str(self.tel), "SQUAD_USAGE_STATE_DIR": str(Path(self.d.name) / "st")})
        os.environ.pop("SQUAD_TELEMETRY_DISABLED", None)
        sys.modules.pop("telemetry", None)
        sys.path.insert(0, str(ROOT / "server"))
        self.addCleanup(lambda: (setattr(session_scope, "_proc", real_proc), os.environ.pop("SQUAD_ACTIVE_PERSONA", None), os.environ.pop("SQUAD_TELEMETRY_DIR", None), os.environ.pop("SQUAD_USAGE_STATE_DIR", None)))
        for pl in ({"hook_event_name": "UserPromptSubmit", "session_id": "n", "prompt": "# Faz 1 — Analiz ve plan (Opus)\n\nalt görev", "cwd": "/tmp/p"},
                   {"hook_event_name": "PreToolUse", "session_id": "n", "tool_name": "Write", "tool_input": {"file_path": "/tmp/p/plan.md"}, "tool_use_id": "t1", "cwd": "/tmp/p"},
                   {"hook_event_name": "Stop", "session_id": "n", "transcript_path": str(t), "last_assistant_message": "plan hazır", "cwd": "/tmp/p"}):
            sys.stdin = io.StringIO(json.dumps(pl))
            telemetry_hook.main()
            sys.stdin = sys.__stdin__
        import importlib, telemetry
        importlib.reload(telemetry)
        evs = [json.loads(x) for x in (self.tel / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["type"] for e in evs], ["ext_start", "tool_use", "ext_end", "usage"])  # never "chat"
        self.assertTrue(all(e["from"] == "external-claude" for e in evs))


if __name__ == "__main__":
    unittest.main()
