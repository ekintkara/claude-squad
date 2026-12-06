#!/usr/bin/env python3
"""Unit tests for server/usage.py and hooks/telemetry_hook.py (no network, no LLM)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import usage  # noqa: E402

HOOK = str(ROOT / "hooks" / "telemetry_hook.py")


def line(mid, model, i, cw, cr, o, side=False, think=0):
    return json.dumps({
        "type": "assistant", "isSidechain": side, "uuid": f"u{mid}{o}",
        "message": {"id": mid, "role": "assistant", "model": model,
                    "usage": {"input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
                              "output_tokens": o, "output_tokens_details": {"thinking_tokens": think}}},
    }) + "\n"


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Path(self.tmp.name) / "t.jsonl"

    def test_dedup_and_incremental(self):
        # one API response written as 3 lines (same id, output grows) + a second response
        self.f.write_text(line("m1", "claude-sonnet-5-5", 2, 100, 0, 10) + line("m1", "claude-sonnet-5-5", 2, 100, 0, 10)
                          + line("m1", "claude-sonnet-5-5", 2, 100, 0, 40) + line("m2", "claude-sonnet-5-5", 3, 0, 150, 20))
        ids = {}
        recs, off = usage.read_transcript_delta(str(self.f), 0, ids)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r["in"], r["cw"], r["cr"], r["out"], r["turns"], r["ctx"]), (5, 100, 150, 60, 2, 153))
        recs2, off2 = usage.read_transcript_delta(str(self.f), off, ids)
        self.assertEqual(recs2, [])
        with open(self.f, "a") as fh:
            fh.write(line("m3", "claude-opus-5-5", 1, 0, 200, 5, side=True))
        recs3, _ = usage.read_transcript_delta(str(self.f), off2, ids)
        self.assertEqual(len(recs3), 1)
        self.assertTrue(recs3[0]["sidechain"])
        self.assertEqual(recs3[0]["ctx"], 0)  # sidechain never sets the main-thread context gauge

    def test_resume_copy_not_double_counted(self):
        body = line("m1", "claude-sonnet-5-5", 1, 0, 10, 5) + line("m2", "claude-sonnet-5-5", 1, 0, 10, 5)
        self.f.write_text(body)
        ids = {}
        usage.read_transcript_delta(str(self.f), 0, ids)
        g = Path(self.tmp.name) / "resumed.jsonl"  # new session id, copied history + one new message
        g.write_text(body + line("m3", "claude-sonnet-5-5", 1, 0, 10, 5))
        recs, _ = usage.read_transcript_delta(str(g), 0, ids)
        self.assertEqual((recs[0]["in"], recs[0]["turns"]), (1, 1))

    def test_partial_last_line_not_consumed(self):
        first = line("m1", "claude-sonnet-5-5", 1, 0, 0, 1)
        self.f.write_text(first + '{"type": "assistant", "mess')
        recs, off = usage.read_transcript_delta(str(self.f), 0, {})
        self.assertEqual(len(recs), 1)
        self.assertEqual(off, len(first))

    def test_max_bytes_progresses_over_calls(self):
        self.f.write_text("".join(line(f"m{i}", "claude-sonnet-5-5", 1, 0, 0, 1) for i in range(20)))
        ids, off, turns = {}, 0, 0
        for _ in range(50):
            recs, off = usage.read_transcript_delta(str(self.f), off, ids, max_bytes=600)
            turns += sum(r["turns"] for r in recs)
            if off >= self.f.stat().st_size:
                break
        self.assertEqual(turns, 20)


class WorkerTests(unittest.TestCase):
    def test_opencode(self):
        out = "\n".join([
            json.dumps({"type": "step_start", "part": {}}),
            json.dumps({"type": "step_finish", "part": {"tokens": {"input": 10, "output": 5, "reasoning": 2, "cache": {"read": 7, "write": 3}}}}),
            json.dumps({"type": "step_finish", "part": {"tokens": {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": 1, "write": 0}}}}),
        ])
        self.assertEqual(usage.parse_opencode_jsonl(out), {"in": 11, "cw": 3, "cr": 8, "out": 6, "think": 2})
        self.assertIsNone(usage.parse_opencode_jsonl("no json here"))
        real = '{"type":"step_finish","part":{"type":"step-finish","reason":"stop","cost":0,"tokens":{"input":14190,"output":3,"reasoning":18,"cache":{"read":384,"write":0}}}}'  # captured from opencode run --format json
        self.assertEqual(usage.parse_opencode_jsonl(real), {"in": 14190, "cw": 0, "cr": 384, "out": 3, "think": 18})

    def test_agy_and_estimate(self):
        env = json.dumps({"status": "OK", "usage": {"input_tokens": 9, "output_tokens": 4, "thinking_tokens": 1, "cache_read_tokens": 5}})
        rec, src = usage.worker_usage("log line\n" + env, "", "prompt", "agy")
        self.assertEqual((rec["in"], rec["out"], rec["cr"], src), (9, 4, 5, "agy"))
        rec, src = usage.worker_usage("zero data", "", "x" * 400, "opencode")
        self.assertEqual(src, "estimated")
        self.assertEqual(rec["in"], 100)

    def test_summarize(self):
        evs = [
            {"type": "usage", "from": "squad-dispatcher", "model": "claude-sonnet-5-5", "task": "t1", "repo_path": "/r/a",
             "payload": {"in": 10, "cw": 0, "cr": 100, "out": 10, "units": usage.units({"in": 10, "cr": 100, "out": 10}), "turns": 2, "ctx": 5000, "window": 250000, "compact_at": 200000}},
            {"type": "usage", "from": "core-implementer", "model": "glm-5.4", "task": "t1", "repo_path": "/r/a",
             "payload": {"in": 50, "out": 5, "units": 75, "source": "estimated"}},
            {"type": "usage", "from": "x", "model": "claude-sonnet-5-5", "task": "t2", "repo_path": "/r/b", "payload": {"in": 1, "units": 1}},
            {"type": "compact", "repo_path": "/r/a", "ts": 1},
        ]
        rep = usage.summarize(evs, session_path="/r/a")
        self.assertEqual(rep["total"]["in"], 60)
        self.assertEqual(rep["compacts"], 1)
        self.assertEqual(rep["estimated_events"], 1)
        self.assertEqual(rep["context"]["/r/a"]["compact_at"], 200000)
        self.assertEqual(rep["by_provider"]["glm"]["quota"], 0.0)  # separate quota pool
        self.assertIn("Squad token usage", usage.render_report(rep))
        wave = [{"type": "usage", "from": "w", "model": "glm-5.4", "task": "fix-x--s1", "repo_path": "/r", "payload": {"in": 7, "units": 7}}]
        self.assertEqual(usage.summarize(wave, task="fix-x")["total"]["in"], 7)  # slice events count toward the wave task


class HookTests(unittest.TestCase):
    def run_hook(self, payload, env_extra=None):
        tmp = tempfile.mkdtemp()
        env = os.environ.copy()
        env.update({"SQUAD_TELEMETRY_DIR": tmp, "SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_CTX_WINDOW": "250000", "SQUAD_COMPACT_AT": "200000"})
        env.pop("SQUAD_TELEMETRY_DISABLED", None)
        env.update(env_extra or {})
        subprocess.run([sys.executable, HOOK], input=json.dumps(payload), text=True, env=env, check=True)
        f = Path(tmp) / "events.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def test_stop_emits_usage_and_chat(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "s.jsonl"
            t.write_text(line("m1", "claude-sonnet-5-5", 2, 50, 500, 30))
            evs = self.run_hook({"hook_event_name": "Stop", "cwd": "/tmp/p", "session_id": "sess-test-1", "transcript_path": str(t),
                                 "last_assistant_message": "hi"}, {"SQUAD_USAGE_STATE_DIR": d})
        kinds = [e["type"] for e in evs]
        self.assertIn("chat", kinds)
        u = [e for e in evs if e["type"] == "usage"][0]
        self.assertEqual(u["from"], "squad-dispatcher")
        self.assertEqual(u["payload"]["cr"], 500)
        self.assertEqual(u["payload"]["ctx"], 552)
        self.assertEqual(u["payload"]["compact_at"], 200000)

    def test_compact_reports_context_before(self):
        with tempfile.TemporaryDirectory() as d:
            tp = Path(d) / "s.jsonl"
            tp.write_text(line("m1", "claude-sonnet-5-5", 1, 0, 199000, 5))
            tel = tempfile.mkdtemp()
            env = os.environ.copy()
            env.update({"SQUAD_TELEMETRY_DIR": tel, "SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_USAGE_STATE_DIR": d})
            env.pop("SQUAD_TELEMETRY_DISABLED", None)
            for pl in ({"hook_event_name": "Stop", "session_id": "S9", "transcript_path": str(tp), "cwd": "/tmp/p"},
                       {"hook_event_name": "SessionStart", "source": "compact", "session_id": "S9", "cwd": "/tmp/p"}):
                subprocess.run([sys.executable, HOOK], input=json.dumps(pl), text=True, env=env, check=True)
            evs = [json.loads(x) for x in (Path(tel) / "events.jsonl").read_text().splitlines()]
            c = [e for e in evs if e["type"] == "compact"][0]
            self.assertEqual(c["payload"]["ctx_before"], 199001)

    def test_compact_event_on_session_start(self):
        evs = self.run_hook({"hook_event_name": "SessionStart", "source": "compact", "cwd": "/tmp/p"})
        self.assertEqual([e["type"] for e in evs], ["compact"])
        self.assertEqual([e["type"] for e in self.run_hook({"hook_event_name": "SessionStart", "source": "startup", "cwd": "/tmp/p"})], ["session_start"])  # a new chat announces itself; never a "compact"


class HookConcurrencyTests(unittest.TestCase):
    def test_concurrent_hooks_do_not_double_count_and_read_subagents(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as tel:
            proj = Path(d)
            main = proj / "S1.jsonl"
            main.write_text("".join(line(f"m{i}", "claude-sonnet-5-5", 1, 0, 100, 10) for i in range(30)))
            sub = proj / "S1" / "subagents"
            sub.mkdir(parents=True)
            (sub / "agent-abc.jsonl").write_text("".join(line(f"s{i}", "claude-opus-5-5", 1, 0, 50, 5) for i in range(10)))
            env = os.environ.copy()
            env.update({"SQUAD_TELEMETRY_DIR": tel, "SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_USAGE_STATE_DIR": str(Path(tel) / "st")})
            env.pop("SQUAD_TELEMETRY_DISABLED", None)
            pl = json.dumps({"hook_event_name": "SubagentStop", "agent_type": "oracle-architect", "agent_id": "abc", "session_id": "S1",
                             "transcript_path": str(main), "cwd": "/tmp/p", "last_assistant_message": "x"})
            procs = [subprocess.Popen([sys.executable, HOOK], stdin=subprocess.PIPE, text=True, env=env) for _ in range(4)]
            for pr in procs:
                pr.stdin.write(pl)
                pr.stdin.close()
            for pr in procs:
                pr.wait()
            evs = [json.loads(x) for x in (Path(tel) / "usage.jsonl").read_text().splitlines()]
            u = [e for e in evs if e["type"] == "usage"]
            main_in = sum(e["payload"]["cr"] for e in u if e["from"] == "squad-dispatcher")
            sub_in = sum(e["payload"]["cr"] for e in u if e["from"] == "oracle-architect")
            self.assertEqual(main_in, 3000)  # 30 x 100, counted exactly once despite 4 racing hooks
            self.assertEqual(sub_in, 500)    # subagent transcript is read and attributed to the agent type


class McpUsageTests(unittest.TestCase):
    def test_worker_usage_event_and_budget(self):
        tmp = tempfile.mkdtemp()
        fake = Path(tmp) / "opencode"
        fake.write_text("#!/bin/sh\necho '{\"type\":\"step_finish\",\"part\":{\"tokens\":{\"input\":12,\"output\":3,\"reasoning\":0,\"cache\":{\"read\":40,\"write\":0}}}}'\n")
        fake.chmod(0o755)
        env = os.environ.copy()
        env.update({"SQUAD_TELEMETRY_DIR": tmp, "SQUAD_TASK_BUDGET_UNITS": "10"})
        env.pop("SQUAD_TELEMETRY_DISABLED", None)
        code = (
            "import sys,pathlib,json;sys.path.insert(0,%r);import squad_mcp as m;"
            "m.run_worker_subprocess([%r,'run','--model','glm-5.4','x'],pathlib.Path(%r),'core-implementer','slugA');"
            "print(json.dumps(m._budget_note('slugA')))" % (str(ROOT / "server"), str(fake), tmp)
        )
        out = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, env=env, check=True).stdout.strip().splitlines()[-1]
        evs = [json.loads(x) for x in (Path(tmp) / "events.jsonl").read_text().splitlines()]
        u = [e for e in evs if e["type"] == "usage"][0]
        self.assertEqual((u["payload"]["in"], u["payload"]["cr"], u["payload"]["out"], u["payload"]["source"]), (12, 40, 3, "opencode"))
        self.assertIn("EXCEEDED", out)  # 12 + 4 + 15 = 31 units > budget 10


if __name__ == "__main__":
    unittest.main()
