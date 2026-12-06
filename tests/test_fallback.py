#!/usr/bin/env python3
"""Fallback chain tests with fake provider CLIs (no network, no LLM): GLM -> Gemini -> Claude."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

AGY_QUOTA = """#!/bin/sh
echo run >> "$FAKE_MARK_AGY"
echo 'error: Individual quota reached. Resets in 1h46m43s.' >&2
echo '{"conversation_id":"c","status":"ERROR","response":"","error":"Individual quota reached. Resets in 1h46m43s.","usage":{"input_tokens":0}}'
exit 1
"""
AGY_OK = """#!/bin/sh
echo run >> "$FAKE_MARK_AGY"
echo '{"conversation_id":"c","status":"OK","response":"{\\"status\\":\\"completed\\",\\"summary\\":\\"gemini did it\\"}","usage":{"input_tokens":10,"output_tokens":2}}'
"""
OPENCODE_AUTH = """#!/bin/sh
echo run >> "$FAKE_MARK_OC"
echo '{"type":"error","error":{"type":"provider.auth","message":"auth failed","status":401}}'
exit 1
"""
CLAUDE_OK = """#!/bin/sh
echo run >> "$FAKE_MARK_CLAUDE"
echo "$@" > "$FAKE_ARGS_CLAUDE"
echo '{"type":"result","result":"{\\"status\\":\\"completed\\",\\"summary\\":\\"claude did it\\"}","num_turns":3,"session_id":"s","usage":{"input_tokens":5,"output_tokens":2}}'
"""


def make_bin(d: Path, name: str, body: str) -> None:
    p = d / name
    p.write_text(body)
    p.chmod(0o755)


@unittest.skipIf(os.name == "nt", "uses POSIX shell fake CLIs")
class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.bins = self.d / "bin"
        self.bins.mkdir()
        self.tel = self.d / "tel"
        self.repo = self.d / "repo"
        self.repo.mkdir()
        self.env = os.environ.copy()
        self.env.update({
            "PATH": f"{self.bins}:{os.environ['PATH']}", "SQUAD_TELEMETRY_DIR": str(self.tel),
            "FAKE_MARK_AGY": str(self.d / "agy.mark"), "FAKE_MARK_OC": str(self.d / "oc.mark"),
            "FAKE_MARK_CLAUDE": str(self.d / "claude.mark"), "FAKE_ARGS_CLAUDE": str(self.d / "claude.args"),
        })
        self.env.pop("SQUAD_TELEMETRY_DISABLED", None)

    def run_py(self, code: str) -> str:
        pre = f"import sys,pathlib,json;sys.path.insert(0,{str(ROOT / 'server')!r});import squad_mcp as m,providers;R=pathlib.Path({str(self.repo)!r});"
        out = subprocess.run([sys.executable, "-c", pre + code], text=True, capture_output=True, env=self.env, check=True)
        return out.stdout.strip()

    def events(self):
        f = self.tel / "events.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def marks(self, name):
        f = self.d / name
        return len(f.read_text().split()) if f.is_file() else 0

    def test_gemini_quota_falls_back_to_claude_and_is_remembered(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        out = self.run_py("c=[m.AGY_BIN,'--agent','ui-specialist','--model','gemini-4-carbon-high','-p','do it'];"
                          "r=m.run_worker_subprocess(c,R,'ui-specialist','t1');print(json.dumps({k:r.get(k) for k in ('actual_model','failover_used','returncode')}));"
                          "print(json.dumps(m.extract_json_object(r['stdout'])))")
        first, parsed = out.splitlines()
        self.assertIn("claude-sonnet", first)
        self.assertEqual(json.loads(parsed)["summary"], "claude did it")
        self.assertEqual(self.marks("agy.mark"), 1)
        state = json.loads((self.tel / "provider-state.json").read_text())
        self.assertEqual(state["gemini"]["reason"], "quota")
        self.assertGreater(state["gemini"]["until"] - __import__("time").time(), 6000)  # parsed "Resets in 1h46m"
        # second worker: Gemini is skipped without being called
        self.run_py("c=[m.AGY_BIN,'--agent','ui-specialist','--model','gemini-4-carbon-high','-p','again'];m.run_worker_subprocess(c,R,'ui-specialist','t2')")
        self.assertEqual(self.marks("agy.mark"), 1)
        self.assertEqual(self.marks("claude.mark"), 2)
        args = (self.d / "claude.args").read_text()
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--effort high", args)  # carbon-high maps to high effort
        kinds = [e["type"] for e in self.events()]
        self.assertIn("failover", kinds)

    def test_glm_auth_error_goes_to_gemini_then_skips_glm_next_time(self):
        make_bin(self.bins, "opencode", OPENCODE_AUTH)
        make_bin(self.bins, "agy", AGY_OK)
        make_bin(self.bins, "claude", CLAUDE_OK)
        code = ("oc=[m.OPENCODE_BIN,'run','--format','json','--agent','core-implementer','--model','zai-coding-plan/glm-5.4','prompt'];"
                "ag=[m.AGY_BIN,'--agent','core-implementer','--model','gemini-4-neon-high','-p','prompt'];"
                "r=m.run_opencode_with_gemini_failover(oc,ag,R,'core-implementer','t1',{},'gemini-4-neon-high');"
                "print(json.dumps(m.extract_json_object(r['stdout'])['summary']), r.get('failover_used'))")
        out = self.run_py(code)
        self.assertIn("gemini did it", out)
        self.assertEqual(json.loads((self.tel / "provider-state.json").read_text())["glm"]["reason"], "auth")
        self.run_py(code)  # GLM is now in cooldown: opencode must not be called again
        self.assertEqual(self.marks("oc.mark"), 1)
        self.assertEqual(self.marks("claude.mark"), 0)  # Gemini healthy -> Claude never used

    def test_everything_down_ends_on_claude(self):
        make_bin(self.bins, "opencode", OPENCODE_AUTH)
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        out = self.run_py("oc=[m.OPENCODE_BIN,'run','--format','json','--agent','qa-engineer','--model','zai-coding-plan/glm-5.4','p'];"
                          "ag=[m.AGY_BIN,'--agent','qa-engineer','--model','gemini-4-neon-high','-p','p'];"
                          "r=m.run_opencode_with_gemini_failover(oc,ag,R,'qa-engineer','t1',{},'gemini-4-neon-high');print(r.get('actual_model'), r['returncode'])")
        self.assertIn("claude-sonnet 0", out)
        self.assertEqual(self.marks("claude.mark"), 1)

    def test_providers_status_cli(self):
        out = subprocess.run([sys.executable, str(ROOT / "server" / "providers.py")], text=True, capture_output=True, env=self.env).stdout
        self.assertIn("glm", out)
        self.assertIn("chain:", out)


@unittest.skipIf(os.name == "nt", "uses POSIX shell fake CLIs")
class RecoveryTests(FallbackTests):
    def test_provider_is_used_again_after_cooldown_and_failures_are_forgotten(self):
        make_bin(self.bins, "agy", AGY_OK)
        make_bin(self.bins, "claude", CLAUDE_OK)
        code = ("c=[m.AGY_BIN,'--agent','ui-specialist','--model','gemini-4-carbon-high','-p','x'];"
                "r=m.run_worker_subprocess(c,R,'ui-specialist','t');print(r.get('failover_used'),r.get('actual_model'))")
        self.run_py("providers.mark_down('gemini','rate_limit',1)")          # cooldown ends in 1 s
        self.assertEqual(self.run_py(code).split()[0], "True")                 # still cooling down -> Claude
        self.assertEqual(self.marks("agy.mark"), 0)
        __import__("time").sleep(1.3)
        out = self.run_py(code)
        self.assertTrue(out.startswith("None") or out.startswith("False"), out)  # cooldown over -> Gemini again
        self.assertEqual(self.marks("agy.mark"), 1)
        st = json.loads((self.tel / "provider-state.json").read_text()) if (self.tel / "provider-state.json").is_file() else {}
        self.assertNotIn("gemini", st)                                         # success cleared the failure history

    def test_backoff_doubles_while_failing_but_exact_reset_is_respected(self):
        out = self.run_py(
            "providers.mark_down('glm','quota',3600);a=providers._load()['glm']['until']-__import__('time').time();"
            "providers.clear('glm');providers.mark_down('glm','rate_limit',300);providers.mark_down('glm','rate_limit',300);"
            "providers.mark_down('glm','rate_limit',300);b=providers._load()['glm'];"
            "providers.clear();providers.mark_down('gemini','quota',7000,'reset:Resets in 1h57m');providers.mark_down('gemini','quota',7000,'reset:x');"
            "print(round(a),b['fails'],round(b['until']-__import__('time').time()),round(providers._load()['gemini']['until']-__import__('time').time()))")
        a, fails, third, exact = (int(x) for x in out.split())
        self.assertEqual(a, 3600)
        self.assertEqual(fails, 3)
        self.assertEqual(third, 1200)   # 300 * 2**2, below the 1800 cap
        self.assertEqual(exact, 7000)   # provider-supplied reset is never inflated by backoff


class ClassifyTests(unittest.TestCase):
    """Provider verdicts come from provider-structured errors only, never from the model's own output."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "server"))
        import providers
        self.c = providers.classify

    def test_model_output_is_never_a_verdict(self):
        self.assertEqual(self.c("opencode", 1, '{"type":"text","part":{"text":"Implemented authentication middleware; tests failing 401 unauthorized"}}', ""), ("", 0, ""))
        self.assertEqual(self.c("opencode", 1, "commit 4290abc exit code 1 rate limit tests", ""), ("", 0, ""))
        env = json.dumps({"conversation_id": "c", "status": "OK", "response": "handle RESOURCE_EXHAUSTED grpc and 429 rate limit"})
        self.assertEqual(self.c("agy", 0, env, ""), ("", 0, ""))
        self.assertEqual(self.c("agy", 124, "", "Worker timed out after 900s. assert status == 401 unauthorized"), ("", 0, ""))

    def test_structured_provider_errors(self):
        self.assertEqual(self.c("opencode", 1, '{"type":"error","error":{"type":"provider.auth","status":401}}', "")[0], "auth")
        self.assertEqual(self.c("opencode", 1, "", "Error: rate limit reached")[0], "rate_limit")
        env = json.dumps({"conversation_id": "c", "status": "ERROR", "error": "Individual quota reached. Resets in 2h"})
        r = self.c("agy", 1, env, "")
        self.assertEqual(r[0], "quota")
        self.assertGreaterEqual(r[1], 7200)


if __name__ == "__main__":
    unittest.main()
