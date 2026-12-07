#!/usr/bin/env python3
"""G6 / G8 / G11 / G19 and the duplicate worker_end fix: slice budget, measured default timeout, resume, retry ladder,
sequential runs for overlapping slices, compact wave view. Fake workers only: no network, no LLM."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="engine-slices-tele-"))

import squad_mcp as sm  # noqa: E402


def _git_repo(d: str) -> Path:
    repo = Path(d)
    run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    for sub in ("a", "b", "c", "zz"):
        (repo / sub).mkdir()
        (repo / sub / "f.py").write_text("1")
    run("git", "add", "-A")
    run("git", "commit", "-qm", "i")
    return repo


def _ok(summary="done", status="completed"):
    return {"returncode": 0, "stdout": json.dumps({"status": status, "summary": summary, "changed_files": None}),
            "stderr": "", "duration_sec": 0.1}


def _prompt(cmd):
    return cmd[cmd.index("-p") + 1] if "-p" in cmd else cmd[-1]


class EnvVars:
    def __init__(self, **kv):
        self.kv = kv

    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in self.kv}
        for k, v in self.kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(self.tmp.name)
        self.saved = (sm.run_worker_subprocess, sm.run_opencode_with_gemini_failover, sm._metrics_db_path)
        self.calls = []
        sm._P95_CACHE.clear()
        sm._metrics_db_path = lambda: Path(self.tmp.name) / "no-metrics.db"

    def tearDown(self):
        sm.run_worker_subprocess, sm.run_opencode_with_gemini_failover, sm._metrics_db_path = self.saved
        sm._P95_CACHE.clear()
        sm._set_deadline(None)
        self.tmp.cleanup()

    def args(self, slices, slug="t1", **kw):
        return {"workspace_dir": str(self.repo), "task_slug": slug, "plan_markdown": "# plan", "slices": slices, **kw}

    @staticmethod
    def sl(sid, paths, engine="gemini", **kw):
        return {"slice_id": sid, "persona": "core-implementer", "allowed_paths": paths, "instruction": "do it", "engine": engine, **kw}


class SliceBudgetTests(Base):
    def test_oversized_slice_rejected_before_any_worker(self):
        sm.run_worker_subprocess = lambda *a, **k: self.calls.append(a) or _ok()
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("big", [f"a/f{i}.py" for i in range(7)])]))
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["error_code"], "slice_too_large")
        self.assertEqual(out["oversized_slices"][0]["slice_id"], "big")
        self.assertIn("Split", out["error"])
        self.assertEqual(self.calls, [])

    def test_glm_limit_and_auto_reroute(self):
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.calls.append(cmd) or _ok()
        sm.run_opencode_with_gemini_failover = lambda **k: self.fail("auto slice must not go to GLM")
        five = [f"a/f{i}.py" for i in range(5)]
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("x", five, engine="glm")]))
        self.assertEqual(out["error_code"], "slice_too_large")            # explicit GLM over its 4-file limit
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("x", five, engine="auto")], slug="t2"))
        self.assertEqual(out["status"], "completed")                      # auto: routed to Gemini instead
        self.assertIn("routed to gemini", " ".join(out["notes"]))
        self.assertTrue(Path(self.calls[0][0]).name.startswith("agy"))

    def test_planned_files_count_and_warn_policy(self):
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.calls.append(cmd) or _ok()
        s = self.sl("p", ["a/**"], planned_files=[f"a/f{i}.py" for i in range(8)])
        self.assertEqual(sm.tool_dispatch_parallel_wave(self.args([s]))["error_code"], "slice_too_large")
        with EnvVars(SQUAD_SLICE_SIZE_POLICY="warn"):
            out = sm.tool_dispatch_parallel_wave(self.args([s], slug="t3"))
        self.assertEqual(out["status"], "completed")
        self.assertIn("split it", " ".join(out["notes"]))
        with EnvVars(SQUAD_SLICE_MAX_FILES="10"):
            self.assertEqual(sm.tool_dispatch_parallel_wave(self.args([s], slug="t4"))["status"], "completed")


class TimeoutDefaultTests(Base):
    def _db(self, rows):
        db = Path(self.tmp.name) / "metrics.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE runs(kind TEXT, model TEXT, status TEXT, duration_s REAL, start_ts REAL)")
        con.executemany("INSERT INTO runs VALUES(?,?,?,?,?)", rows)
        con.commit()
        con.close()
        sm._metrics_db_path = lambda: db

    def test_p95_x2_bounded(self):
        now = time.time()
        self._db([("worker", "zai-coding-plan/glm-5.4", "ok", d, now) for d in (172, 227, 346, 406, 806, 881, 886)]
                 + [("worker", "zai-coding-plan/glm-5.4", "fail", 900, now)]
                 + [("worker", "gemini-4-carbon-medium", "ok", d, now) for d in (214, 316, 452, 484, 534, 624)]
                 + [("worker", "codex", "ok", 9000, now)])
        with EnvVars(SQUAD_SLICE_TIMEOUT_SEC=None):
            self.assertEqual(sm._slice_timeout({}, "glm"), (1500, "p95x2"))        # 2 x 886 capped at 1500
            self.assertEqual(sm._slice_timeout({}, "gemini"), (1248, "p95x2"))     # 2 x 624
            self.assertEqual(sm._slice_timeout({"timeout_sec": 333}, "glm"), (333, "slice"))
        with EnvVars(SQUAD_SLICE_TIMEOUT_SEC="700"):
            self.assertEqual(sm._slice_timeout({}, "glm")[1], "env")

    def test_floor_and_too_few_samples(self):
        now = time.time()
        self._db([("worker", "gemini-x", "ok", 50, now)] * 6 + [("worker", "glm", "ok", 100, now)] * 3)
        with EnvVars(SQUAD_SLICE_TIMEOUT_SEC=None):
            self.assertEqual(sm._slice_timeout({}, "gemini"), (600, "p95x2"))
            self.assertEqual(sm._slice_timeout({}, "glm"), (sm.SLICE_TIMEOUT_DEFAULT_SEC, "default"))

    def test_wave_uses_measured_timeout(self):
        now = time.time()
        self._db([("worker", "gemini-4", "ok", 400, now)] * 5)
        seen = {}
        sm.run_worker_subprocess = lambda cmd, cwd, persona="", task_slug="", timeout_sec=0, **k: seen.update(t=timeout_sec) or _ok()
        with EnvVars(SQUAD_SLICE_TIMEOUT_SEC=None):
            out = sm.tool_dispatch_parallel_wave(self.args([self.sl("s", ["a/**"])]), )
        self.assertEqual(seen["t"], 800)
        self.assertEqual(sm._compact_wave_view(out)["results"][0]["status"], "completed")


class ResumeAndRetryTests(Base):
    def test_timeout_gives_resume_hint_and_resume_passes_disk_state(self):
        def first(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            (Path(cwd) / "a" / "f.py").write_text("HALF_DONE_MARKER\n")
            return {"returncode": 124, "stalled": True, "stdout": "", "stderr": "Worker stalled: no output", "duration_sec": 3}

        sm.run_worker_subprocess = first
        with EnvVars(SQUAD_INFRA_RETRY="0"):
            out = sm.tool_dispatch_parallel_wave(self.args([self.sl("s1", ["a/**"])]))
        r = out["results"][0]
        self.assertEqual(r["status"], "stalled")
        self.assertEqual(out["stalled_slices"], ["s1"])
        self.assertIn("a/f.py", r["disk_state"]["git_status"])
        self.assertIn("resume_from='s1'", r["resume_hint"])
        self.assertEqual(sm._compact_wave_view(out)["results"][0]["resume_from"], "s1")

        prompts = []
        sm.run_worker_subprocess = lambda cmd, *a, **k: prompts.append(_prompt(cmd)) or _ok()
        out2 = sm.tool_dispatch_parallel_wave(self.args([self.sl("s1b", ["a/**"], resume_from="s1")], slug="t1"))
        self.assertEqual(out2["status"], "completed")
        self.assertIn("RESUME OF SLICE `s1`", prompts[0])
        self.assertIn("stalled", prompts[0])
        self.assertIn("HALF_DONE_MARKER", prompts[0])
        self.assertEqual(out2["results"][0]["resumed_from"], "s1")

    def test_gemini_timeout_retried_once_on_next_tier(self):
        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            self.calls.append(kw.get("skip_primary", ""))
            if not kw.get("skip_primary"):
                (Path(cwd) / "a" / "f.py").write_text("partial")
                return {"returncode": 124, "stdout": "", "stderr": "Worker timed out after 5s.", "duration_sec": 5}
            self.assertIn("RESUME OF SLICE", _prompt(cmd))
            return {**_ok("finished on codex"), "actual_model": "codex-x", "failover_used": True}

        sm.run_worker_subprocess = fake
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("s", ["a/**"])]))
        r = out["results"][0]
        self.assertEqual(r["returncode"], 0)
        self.assertEqual(r["model"], "codex-x")
        self.assertEqual([a["engine"] for a in r["attempts"]], ["gemini", "codex"])
        self.assertEqual(r["attempts"][0]["reason"], "timeout")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("timeout", self.calls[1])
        self.assertEqual(out["retried_slices"], ["s"])
        self.assertEqual(out["status"], "completed")
        c = sm._compact_wave_view(out)["results"][0]
        self.assertEqual((c["attempts"], c["changed_files"]), (2, ["a/f.py"]))

    def test_glm_stall_retried_on_gemini(self):
        sm.run_opencode_with_gemini_failover = lambda **k: {"returncode": 124, "stalled": True, "stdout": "", "stderr": "stalled",
                                                            "duration_sec": 2, "failover_used": False}
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.calls.append((Path(cmd[0]).name, k.get("skip_primary"))) or _ok()
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("g", ["a/**"], engine="glm")]))
        r = out["results"][0]
        self.assertEqual(r["returncode"], 0)
        self.assertEqual([a["engine"] for a in r["attempts"]], ["glm", "gemini"])
        self.assertTrue(self.calls[0][0].startswith("agy"))
        self.assertIsNone(self.calls[0][1])

    def test_no_retry_for_real_task_failure_or_when_disabled_or_late(self):
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.calls.append(1) or {
            "returncode": 1, "stdout": '{"status":"failed","summary":"tests red"}', "stderr": "", "duration_sec": 1}
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("s", ["a/**"])]))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(out["results"][0]["attempts"]), 1)

        self.calls.clear()
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.calls.append(1) or {
            "returncode": 124, "stdout": "", "stderr": "timed out", "duration_sec": 1}
        with EnvVars(SQUAD_INFRA_RETRY="0"):
            sm.tool_dispatch_parallel_wave(self.args([self.sl("s", ["a/**"])], slug="t2"))
        self.assertEqual(len(self.calls), 1)

        self.calls.clear()
        with EnvVars(SQUAD_RETRY_MIN_SEC="5000"):   # less wave time left than a retry needs
            sm.tool_dispatch_parallel_wave(self.args([self.sl("s", ["a/**"])], slug="t3"))
        self.assertEqual(len(self.calls), 1)

    def test_infra_failure_classification(self):
        f = sm._infra_failure
        self.assertEqual(f({"returncode": 0}), "")
        self.assertEqual(f({"returncode": 124}), "timeout")
        self.assertEqual(f({"returncode": 124, "stalled": True}), "stalled")
        self.assertEqual(f({"returncode": -9, "stdout": "x"}), "cli crashed (exit -9)")
        self.assertEqual(f({"returncode": 1, "stdout": "x", "provider_reason": "quota"}), "provider quota")
        self.assertIn("without output", f({"returncode": 2, "stdout": ""}))
        self.assertEqual(f({"returncode": 1, "stdout": "{...}"}), "")
        self.assertEqual(f({"returncode": 124, "stderr": "Tool-call deadline reached before this worker could start."}), "")


class OverlapTests(Base):
    def test_overlap_detection(self):
        o = sm._glob_overlap
        self.assertTrue(o("a/**", "a/f.py"))
        self.assertTrue(o("src/**", "**/*.cs"))
        self.assertTrue(o("./a/x.py", "a\\x.py"))
        self.assertFalse(o("a/**", "b/**"))
        self.assertFalse(o("src/**/*.cs", "src/**/*.ts"))
        self.assertFalse(o("a/x.py", "a/y.py"))
        self.assertEqual(sm._overlap_groups([{"allowed_paths": ["a/**"]}, {"allowed_paths": ["b/**"]},
                                             {"allowed_paths": ["a/f.py"]}]), [[0, 2], [1]])

    def test_overlapping_slices_run_sequentially_disjoint_in_parallel(self):
        active, lock, order = {}, threading.Lock(), []

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            sid = task_slug.split("--")[-1]
            with lock:
                active[sid] = True
                order.append(("start", sid, sorted(k for k, v in active.items() if v)))
            time.sleep(0.4)
            with lock:
                active[sid] = False
            return _ok()

        sm.run_worker_subprocess = fake
        out = sm.tool_dispatch_parallel_wave(self.args([
            self.sl("s1", ["a/**"]), self.sl("s2", ["b/**"]), self.sl("s3", ["a/f.py"])]))
        self.assertEqual(out["status"], "completed")              # overlap is not an error any more
        self.assertEqual(out["sequential_groups"], [["s1", "s3"]])
        self.assertIn("one after another", " ".join(out["notes"]))
        for _, sid, running in order:
            self.assertFalse({"s1", "s3"} <= set(running), order)  # never at the same time
        self.assertTrue(any({"s1", "s2"} <= set(r) or {"s2", "s3"} <= set(r) for _, _, r in order), order)  # s2 overlapped

    def test_exact_duplicate_file_runs_sequentially(self):
        sm.run_worker_subprocess = lambda *a, **k: _ok()
        out = sm.tool_dispatch_parallel_wave(self.args([self.sl("x1", ["a/f.py"]), self.sl("x2", ["a/f.py"])]))
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["sequential_groups"], [["x1", "x2"]])


class CompactViewTests(Base):
    def test_default_compact_and_detail_full(self):
        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            (Path(cwd) / "a" / "f.py").write_text("edit")
            for i in range(5):
                (Path(cwd) / "zz" / f"stray{i}.py").write_text("x")
            return _ok("S" * 500)

        sm.run_worker_subprocess = fake
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "dispatch_parallel_wave", "arguments": self.args([self.sl("s", ["a/**"])])}}
        body = json.loads(sm.handle_rpc(call)["result"]["content"][0]["text"])
        c = body["results"][0]
        self.assertEqual(set(c) - {"error", "resume_from"},
                         {"id", "rc", "status", "engine", "model", "attempts", "changed_files", "n_touched", "summary", "violations"})
        self.assertEqual(c["changed_files"], ["a/f.py"])         # from git, although the worker said changed_files: null
        self.assertEqual(c["violations"]["count"], 5)
        self.assertEqual(len(c["violations"]["sample"]), 3)
        self.assertLessEqual(len(c["summary"]), 200)
        self.assertIn("detail: true", body["detail"])
        full_disk = json.loads((self.repo / ".ai/specs/t1/02-parallel-wave.json").read_text())
        self.assertIn("output", full_disk["results"][0])
        self.assertEqual(len(full_disk["results"][0]["scope_violations_reverted"]), 5)
        q = {"workspace_dir": str(self.repo), "task_slug": "t1"}
        compact = json.loads(sm.handle_rpc({**call, "params": {"name": "wave_result", "arguments": q}})["result"]["content"][0]["text"])
        self.assertNotIn("output", compact["results"][0])
        full = json.loads(sm.handle_rpc({**call, "params": {"name": "wave_result", "arguments": {**q, "detail": True}}})["result"]["content"][0]["text"])
        self.assertIn("output", full["results"][0])
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)))


    def test_failed_qa_verdict_is_visible_in_compact_and_full_record(self):
        report = {"verdict": "fail", "tests_total": 4, "tests_passed": 3, "tests_failed": 1,
                  "failures": ["boom one", "boom two", "boom three", "boom four"]}

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            return {"returncode": 0, "stdout": json.dumps(report), "stderr": "", "duration_sec": 1.0}

        sm.run_worker_subprocess = fake
        sl = {**self.sl("q", ["a/**"]), "persona": "qa-engineer"}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "dispatch_parallel_wave", "arguments": self.args([sl])}}
        body = json.loads(sm.handle_rpc(call)["result"]["content"][0]["text"])
        c = body["results"][0]
        self.assertEqual(c["status"], "fail")
        self.assertEqual(c["verdict"], "fail")
        self.assertEqual((c["tests_failed"], c["tests_total"]), (1, 4))
        self.assertEqual(c["failures"]["count"], 4)
        self.assertEqual(c["failures"]["sample"], ["boom one", "boom two", "boom three"])
        self.assertIn("verdict=fail", c["summary"])
        full_disk = json.loads((self.repo / ".ai/specs/t1/02-parallel-wave.json").read_text())
        self.assertEqual(full_disk["results"][0]["status"], "fail")

    def test_compact_slice_without_status_uses_verdict(self):
        c = sm._compact_slice({"slice_id": "q", "returncode": 0, "output": {"verdict": "fail", "failures": ["boom"]}})
        self.assertEqual(c["status"], "fail")
        self.assertTrue(c["summary"].startswith("verdict=fail"))
        self.assertEqual(sm._slice_status({"returncode": 0}, {"verdict": "pass"}), "pass")
        self.assertEqual(sm._slice_status({"returncode": 0}, {"status": "completed", "verdict": "fail"}), "completed")

class DuplicateEmitTests(unittest.TestCase):
    def test_glm_to_gemini_failover_logs_each_attempt_once(self):
        events = []
        orig_emit, orig_impl = sm.telemetry.emit_event, sm._run_opencode_with_gemini_failover_impl

        def rec(event_type, sender, recipient="", repo="", task_slug="", model="", status="info", headline="", payload=None, session=None):
            events.append((event_type, model, status))

        def impl(*a, **k):   # what the real impl returns after GLM hit a rate limit and the Gemini run (with its own events) finished
            sm.telemetry.emit_event("worker_start", "squad-mcp", model="gemini-4-carbon-high")
            sm.telemetry.emit_event("worker_end", "p", model="gemini-4-carbon-high", status="ok")
            return {"returncode": 0, "stdout": "{}", "stderr": "", "duration_sec": 1, "failover_used": True,
                    "actual_model": "gemini-4-carbon-high", "glm_failover_reason": "Z.ai GLM rate-limit -> gemini"}

        sm.telemetry.emit_event, sm._run_opencode_with_gemini_failover_impl = rec, impl
        try:
            sm.run_opencode_with_gemini_failover(["opencode", "run", "--model", "zai/glm-5.4", "x"], ["agy", "-p", "x"],
                                                 Path(tempfile.gettempdir()), "core-implementer", "s", {})
        finally:
            sm.telemetry.emit_event, sm._run_opencode_with_gemini_failover_impl = orig_emit, orig_impl
        ends = [e for e in events if e[0] == "worker_end"]
        starts = [e for e in events if e[0] == "worker_start"]
        self.assertEqual(len(ends), len(starts))
        self.assertEqual(ends.count(("worker_end", "gemini-4-carbon-high", "ok")), 1)
        self.assertIn(("worker_end", "zai/glm-5.4", "fail"), ends)


if __name__ == "__main__":
    unittest.main()
