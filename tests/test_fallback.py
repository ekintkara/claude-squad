#!/usr/bin/env python3
"""Fallback chain tests with fake provider CLIs (no network, no LLM): GLM -> Gemini -> Codex pool -> Claude."""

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


CODEX_FAKE = """#!/bin/sh
echo "$CODEX_HOME" >> "$FAKE_MARK_CODEX"
echo "$@" > "$FAKE_ARGS_CODEX"
if grep -q QUOTA "$CODEX_HOME/auth.json"; then
  echo '{"type":"error","message":"You have hit your usage limit. Try again in 3 days."}'
  echo '{"type":"turn.failed","error":{"message":"You have hit your usage limit. Try again in 3 days."}}'
  exit 1
fi
if grep -q TASKFAIL "$CODEX_HOME/auth.json"; then
  echo '{"type":"item.completed","item":{"id":"i","type":"agent_message","text":"could not finish"}}'
  exit 1
fi
echo '{"type":"thread.started","thread_id":"t"}'
echo '{"type":"item.completed","item":{"id":"i","type":"agent_message","text":"{\\"status\\":\\"completed\\",\\"summary\\":\\"codex did it\\"}"}}'
echo '{"type":"turn.completed","usage":{"input_tokens":1000,"cached_input_tokens":400,"cache_write_input_tokens":0,"output_tokens":20,"reasoning_output_tokens":5}}'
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
            "FAKE_MARK_CODEX": str(self.d / "codex.mark"), "FAKE_ARGS_CODEX": str(self.d / "codex.args"),
            "SQUAD_CODEX": "0",  # hermetic: never touch the real ~/.codex accounts; Codex tests opt in via enable_codex()
        })
        self.env.pop("SQUAD_TELEMETRY_DISABLED", None)

    def enable_codex(self, *auths: str) -> None:
        acc = self.d / "accounts"
        acc.mkdir()
        for i, body in enumerate(auths, 1):
            (acc / f"a{i}.auth.json").write_text(body)
        make_bin(self.bins, "codex", CODEX_FAKE)
        self.env.update({"SQUAD_CODEX": "1", "SQUAD_CODEX_ACCOUNTS": str(acc), "SQUAD_CODEX_BIN": str(self.bins / "codex")})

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

    GEM = "c=[m.AGY_BIN,'--agent','ui-specialist','--model','gemini-4-carbon-high','-p','do it'];r=m.run_worker_subprocess(c,R,'ui-specialist','%s');"
    SHOW = "print(json.dumps({k:r.get(k) for k in ('actual_model','returncode')}), m.extract_json_object(r['stdout']).get('summary'))"

    def test_gemini_quota_goes_to_codex_before_claude(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("ONE", "TWO")
        out = self.run_py(self.GEM % "t1" + self.SHOW)
        self.assertIn("codex did it", out)
        self.assertIn('"actual_model": "codex"', out)
        self.assertEqual(self.marks("claude.mark"), 0)
        args = (self.d / "codex.args").read_text()
        self.assertIn("exec --json -s workspace-write", args)
        self.assertIn("do it", args)
        homes = (self.d / "codex.mark").read_text().split()
        self.assertTrue(homes[0].endswith(tuple("0123456789abcdef")) and "codex-homes" in homes[0])
        self.assertEqual(oct(os.stat(homes[0]).st_mode & 0o777), "0o700")
        self.assertEqual(oct(os.stat(Path(homes[0]) / "auth.json").st_mode & 0o777), "0o600")
        evs = self.events()
        self.assertTrue(any(e["type"] == "failover" and "Codex" in e["headline"] for e in evs))
        use = [e for e in evs if e["type"] == "usage" and e["model"] == "codex"]
        self.assertEqual(len(use), 1)
        self.assertEqual((use[0]["payload"]["in"], use[0]["payload"]["cr"], use[0]["payload"]["out"]), (600, 400, 20))
        # Gemini is remembered as down: the next worker goes straight to Codex
        self.run_py(self.GEM % "t2")
        self.assertEqual(self.marks("agy.mark"), 1)
        self.assertEqual(self.marks("claude.mark"), 0)

    def test_codex_account_quota_rotates_to_next_account_then_is_skipped(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("QUOTA", "TWO")
        out = self.run_py(self.GEM % "t1" + self.SHOW)
        self.assertIn("codex did it", out)
        self.assertEqual(self.marks("codex.mark"), 2)  # a1 failed on quota, a2 took the job
        st = json.loads((self.tel / "provider-state.json").read_text())
        down = [k for k in st if k.startswith("codex:") and "until" in st[k]]
        self.assertEqual(len(down), 1)
        self.assertEqual(st[down[0]]["reason"], "quota")
        self.run_py(self.GEM % "t2")
        self.assertEqual(self.marks("codex.mark"), 3)  # a1 skipped this time: only a2 ran
        self.assertEqual(self.marks("claude.mark"), 0)

    def test_all_codex_accounts_exhausted_ends_on_claude(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("QUOTA", "QUOTA")
        out = self.run_py(self.GEM % "t1" + self.SHOW)
        self.assertIn("claude did it", out)
        self.assertEqual(self.marks("codex.mark"), 2)
        self.assertEqual(self.marks("claude.mark"), 1)
        self.run_py(self.GEM % "t2")  # every account sleeps now: no codex call at all
        self.assertEqual(self.marks("codex.mark"), 2)
        self.assertEqual(self.marks("claude.mark"), 2)

    def test_codex_task_failure_is_returned_not_retried_elsewhere(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("TASKFAIL", "TWO")
        out = self.run_py(self.GEM % "t1" + "print(r['returncode'], r['stdout'])")
        self.assertIn("1 could not finish", out)
        self.assertEqual(self.marks("codex.mark"), 1)   # not a provider verdict: no other account, no Claude
        self.assertEqual(self.marks("claude.mark"), 0)

    def test_healthy_primary_never_touches_codex(self):
        make_bin(self.bins, "agy", AGY_OK)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("ONE")
        out = self.run_py(self.GEM % "t1" + self.SHOW)
        self.assertIn("gemini did it", out)
        self.assertEqual(self.marks("codex.mark"), 0)

    def test_codex_disabled_keeps_old_chain(self):
        make_bin(self.bins, "agy", AGY_QUOTA)
        make_bin(self.bins, "claude", CLAUDE_OK)
        self.enable_codex("ONE")
        self.env["SQUAD_CODEX"] = "0"
        out = self.run_py(self.GEM % "t1" + self.SHOW)
        self.assertIn("claude did it", out)
        self.assertEqual(self.marks("codex.mark"), 0)

    def test_codex_usage_limit_error_sets_exact_cooldown_until_reset_time(self):
        import time as _t
        fut = _t.localtime(_t.time() + 3 * 86400 + 3600)
        when = _t.strftime("%b %d, %Y %I:%M %p", fut).replace(" 0", " ", 1)
        blob = '{"type":"error","message":"You\u2019ve hit your usage limit. Upgrade to Plus to continue, or try again at %s."}' % when
        out = self.run_py(f"print(json.dumps(providers.classify('codex',1,{blob!r},'Reading additional input from stdin...')[:2]))")
        reason, secs = json.loads(out)
        self.assertEqual(reason, "quota")
        self.assertTrue(3 * 86400 < secs < 3 * 86400 + 7200, secs)
        # a model's own agent_message is never a verdict
        msg = '{"type":"item.completed","item":{"type":"agent_message","text":"I hit your usage limit 429 unauthorized"}}'
        self.assertEqual(self.run_py(f"print(json.dumps(providers.classify('codex',1,{msg!r},'')[:2]))"), '["", 0]')

    def test_codex_prepare_home_is_safe_under_parallel_workers(self):
        self.enable_codex("ONE")
        out = self.run_py("import codex_pool as c,threading\n"
                          "a=c.accounts()[0];errs=[]\n"
                          "def w():\n"
                          "    try:\n"
                          "        for _ in range(60):\n"
                          "            c.prepare_home(a, force=True); assert (a['home']/'auth.json').read_text()=='ONE'\n"
                          "    except BaseException as e: errs.append(repr(e))\n"
                          "ts=[threading.Thread(target=w) for _ in range(8)]\n"
                          "[t.start() for t in ts];[t.join() for t in ts];print(errs)")
        self.assertEqual(out, "[]")

    def test_codex_exit0_with_unrelated_stderr_warning_is_not_a_failure(self):
        out = self.run_py("print(providers.classify('codex',0,'{\"type\":\"turn.completed\"}','MCP client failed: Unauthorized, please log in again'))")
        self.assertEqual(out, "('', 0, '')")

    def test_codex_relative_reset_time(self):
        out = self.run_py("print(providers.classify('codex',1,'{\"type\":\"error\",\"message\":\"usage limit. try again in 3 days 2 hours.\"}','')[:2])")
        self.assertEqual(out, "('quota', 266460)")

    def test_codex_status_in_providers_cli(self):
        self.enable_codex("ONE", "TWO")
        out = subprocess.run([sys.executable, str(ROOT / "server" / "providers.py")], text=True, capture_output=True, env=self.env).stdout
        self.assertIn("codex", out)
        self.assertIn("2/2 accounts", out)
        pool = subprocess.run([sys.executable, str(ROOT / "server" / "codex_pool.py")], text=True, capture_output=True, env=self.env).stdout
        self.assertIn("2/2 accounts available", pool)
        self.assertNotIn("ONE", pool + out)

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
