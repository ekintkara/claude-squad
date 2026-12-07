#!/usr/bin/env python3
"""G2 task limits in code, verified "done", G17 context pack and the G10 server-side scheduler. Fake workers only:
no network, no LLM."""

import json
import os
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
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="server2-flow-tele-"))
os.environ["SQUAD_CODEX"] = "0"

import squad_mcp as sm  # noqa: E402


def _git_repo(d: str) -> Path:
    repo = Path(d)
    run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    (repo / "a").mkdir()
    (repo / "a" / "f.py").write_text("1")
    run("git", "add", "-A")
    run("git", "commit", "-qm", "i")
    return repo


def _report(status="completed", verification=None):
    return {"returncode": 0, "duration_sec": 0.1, "stderr": "",
            "stdout": json.dumps({"status": status, "summary": "ok", "changed_files": [],
                                  "verification_commands_run": verification or []})}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(self.tmp.name)
        self.saved = (sm.run_worker_subprocess, sm.run_opencode_with_gemini_failover, sm._metrics_db_path, sm._task_spent_units)
        sm._metrics_db_path = lambda: Path(self.tmp.name) / "no-metrics.db"
        sm._BUDGET_CACHE.clear()
        sm._task_spent_units = lambda slug: 0.0
        self.prompts = []
        self.reply = _report()
        sm.run_worker_subprocess = lambda cmd, *a, **k: self.prompts.append(cmd[cmd.index("-p") + 1]) or dict(self.reply)

    def tearDown(self):
        sm.run_worker_subprocess, sm.run_opencode_with_gemini_failover, sm._metrics_db_path, sm._task_spent_units = self.saved
        sm._BUDGET_CACHE.clear()
        sm._set_deadline(None)
        self.tmp.cleanup()

    def init(self, slug="t", **kw):
        return sm.tool_init_task_contract({"workspace_dir": str(self.repo), "task_slug": slug, "plan_markdown": "# plan",
                                           "allowed_paths": ["a/**"], **kw})

    def wave(self, slug="t", persona="core-implementer", **kw):
        return sm.tool_dispatch_parallel_wave({"workspace_dir": str(self.repo), "task_slug": slug, "detail": True,
                                               "slices": [{"slice_id": "s1", "persona": persona, "allowed_paths": ["a/**"],
                                                           "instruction": "do", "engine": "gemini"}], **kw})

    def state(self, slug="t"):
        return json.loads((self.repo / ".ai" / "specs" / slug / "state.json").read_text())


class LimitTests(Base):
    def test_contract_defaults_and_budget_default(self):
        with_env = {"SQUAD_TASK_BUDGET_UNITS": None}
        old = {k: os.environ.pop(k, None) for k in with_env}
        try:
            out = self.init()
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v
        self.assertEqual(out["limits"]["max_fix_rounds"], 3)
        self.assertEqual(out["limits"]["max_waves"], 12)
        self.assertEqual(out["limits"]["budget_units"], sm.BUDGET_FALLBACK_UNITS)   # no history: generous fallback
        self.assertEqual(out["counts"], {"waves": 0, "fix_rounds": 0, "worker_calls": 0})

    def test_budget_default_from_measured_tasks(self):
        import sqlite3
        db = Path(self.tmp.name) / "m.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE usage(task TEXT, units REAL, ts REAL)")
        now = time.time()
        rows = [(f"task{i}--s1", 100000.0 * (i + 1), now) for i in range(10)] + [(f"task{i}--s2", 100000.0 * (i + 1), now) for i in range(10)]
        con.executemany("INSERT INTO usage VALUES(?,?,?)", rows)
        con.commit()
        con.close()
        sm._metrics_db_path = lambda: db
        old = os.environ.pop("SQUAD_TASK_BUDGET_UNITS", None)
        try:
            self.assertEqual(sm._default_budget_units(), (3600000.0, "p90x2"))   # p90 per task = 1.8M (2 slices x 900k)
            os.environ["SQUAD_TASK_BUDGET_UNITS"] = "0"
            self.assertEqual(sm._default_budget_units(), (0.0, "env"))
        finally:
            os.environ.pop("SQUAD_TASK_BUDGET_UNITS", None)
            if old is not None:
                os.environ["SQUAD_TASK_BUDGET_UNITS"] = old

    def test_max_waves_refuses_then_force_with_reason(self):
        self.init(max_waves=2)
        self.assertEqual(self.wave()["counts"]["waves"], 1)
        self.wave()
        out = self.wave()
        self.assertEqual((out["status"], out["error_code"]), ("error", "round_limit"))
        self.assertEqual(out["counts"]["waves"], 2)
        self.assertEqual(out["limits"]["max_waves"], 2)
        n = len(self.prompts)
        self.assertEqual(self.wave(force=True)["error_code"], "round_limit")       # force needs a reason
        self.assertEqual(len(self.prompts), n)
        ok = self.wave(force=True, force_reason="user asked for one more wave")
        self.assertNotIn("error_code", ok)
        self.assertEqual(self.state()["overrides"][-1]["reason"], "user asked for one more wave")

    def test_fix_rounds_from_qa_and_review_verdicts(self):
        self.init(max_fix_rounds=1)
        self.reply = {"returncode": 0, "duration_sec": 0.1, "stderr": "",
                      "stdout": json.dumps({"verdict": "fail", "tests_total": 2, "tests_failed": 1, "failures": ["x"]})}
        self.wave(persona="qa-engineer")                              # QA slice fail verdict: fix round 1
        self.assertEqual(self.state()["fix_attempts"], 1)
        self.reply = _report()
        self.assertNotIn("error_code", self.wave())                  # fix round 1 is allowed
        b = sm.tool_collect_review_bundle({"workspace_dir": str(self.repo), "task_slug": "t", "verdict": "changes_requested"})
        self.assertEqual(b["counts"]["fix_rounds"], 2)
        out = self.wave()
        self.assertEqual(out["error_code"], "round_limit")
        self.assertIn("max_fix_rounds 1", out["error"])
        self.assertEqual(sm.tool_delegate_implementer({"workspace_dir": str(self.repo), "task_slug": "t", "instruction": "x"})["error_code"],
                         "round_limit")
        sm.tool_collect_review_bundle({"workspace_dir": str(self.repo), "task_slug": "t", "verdict": "approve"})
        self.assertEqual([v["verdict"] for v in self.state()["verdicts"]], ["fail", "changes_requested", "approve"])

    def test_multi_qa_slice_wave_is_one_fix_round(self):
        self.init(max_fix_rounds=3)
        self.reply = {"returncode": 0, "duration_sec": 0.1, "stderr": "",
                      "stdout": json.dumps({"verdict": "fail", "tests_total": 2, "tests_failed": 1, "failures": ["x"]})}
        out = sm.tool_dispatch_parallel_wave({"workspace_dir": str(self.repo), "task_slug": "t", "detail": True, "slices": [
            {"slice_id": f"q{i}", "persona": "qa-engineer", "allowed_paths": ["a/**"], "instruction": "test", "engine": "gemini"}
            for i in range(4)]})
        self.assertEqual(len(out["results"]), 4)
        self.assertEqual(self.state()["fix_attempts"], 1)               # 4 failing QA slices, one round
        self.assertEqual(out["counts"]["fix_rounds"], 1)
        self.reply = _report()
        self.assertNotIn("error_code", self.wave())                     # the next wave is still allowed

    def test_qa_fail_then_review_changes_requested_is_one_round(self):
        self.init(max_fix_rounds=1)
        self.reply = {"returncode": 0, "duration_sec": 0.1, "stderr": "",
                      "stdout": json.dumps({"verdict": "fail", "tests_total": 1, "tests_failed": 1, "failures": ["x"]})}
        self.wave(persona="qa-engineer")
        b = sm.tool_collect_review_bundle({"workspace_dir": str(self.repo), "task_slug": "t", "verdict": "changes_requested"})
        self.assertEqual(b["counts"]["fix_rounds"], 1)                  # same round: no double count
        self.reply = _report()
        self.assertNotIn("error_code", self.wave())                     # the fix for round 1 runs
        sm.tool_collect_review_bundle({"workspace_dir": str(self.repo), "task_slug": "t", "verdict": "reject"})
        self.assertEqual(self.state()["fix_attempts"], 2)               # a fail after new work opens round 2
        self.assertEqual(self.wave()["error_code"], "round_limit")

    def test_env_budget_is_not_frozen_into_state(self):
        old = os.environ.get("SQUAD_TASK_BUDGET_UNITS")
        sm._task_spent_units = lambda slug: 1500.0
        try:
            os.environ["SQUAD_TASK_BUDGET_UNITS"] = "1000"
            self.assertEqual(self.init()["limits"]["budget_units"], 1000.0)
            self.assertNotIn("budget_units", self.state()["limits"])
            self.assertEqual(self.wave()["error_code"], "budget_exceeded")
            self.assertNotIn("budget_units", self.state()["limits"])
            os.environ["SQUAD_TASK_BUDGET_UNITS"] = "0"                 # turned off after a "restart": applies at once
            self.assertNotIn("error_code", self.wave())
            self.init(budget_units=1000)                                # an explicit contract budget is sticky
            self.assertEqual(self.state()["limits"]["budget_source"], "contract")
            self.assertEqual(self.wave()["error_code"], "budget_exceeded")
        finally:
            if old is None:
                os.environ.pop("SQUAD_TASK_BUDGET_UNITS", None)
            else:
                os.environ["SQUAD_TASK_BUDGET_UNITS"] = old

    def test_infra_failed_qa_is_not_a_fix_round(self):
        self.init()
        self.reply = {"returncode": 124, "stdout": "", "stderr": "timed out", "duration_sec": 1}
        os.environ["SQUAD_INFRA_RETRY"] = "0"
        try:
            self.wave(persona="qa-engineer")
        finally:
            os.environ.pop("SQUAD_INFRA_RETRY", None)
        self.assertEqual(self.state().get("fix_attempts", 0), 0)

    def test_budget_exceeded(self):
        self.init(budget_units=1000)
        sm._task_spent_units = lambda slug: 1500.0
        out = self.wave()
        self.assertEqual(out["error_code"], "budget_exceeded")
        self.assertEqual(out["counts"]["spent_units"], 1500)
        self.assertEqual(self.prompts, [])
        self.init(budget_units=0)                                     # 0 = off
        self.assertNotIn("error_code", self.wave())

    def test_legacy_state_keeps_its_fix_limit(self):
        d = self.repo / ".ai" / "specs" / "old"
        d.mkdir(parents=True)
        (d / "01-plan.md").write_text("# p")
        (d / "state.json").write_text(json.dumps({"fix_attempts": 3, "max_fix_iterations": 2, "history": []}))
        out = sm.tool_dispatch_parallel_wave({"workspace_dir": str(self.repo), "task_slug": "old",
                                              "slices": [{"slice_id": "s", "persona": "core-implementer", "allowed_paths": ["a/**"],
                                                          "instruction": "x", "engine": "gemini"}]})
        self.assertEqual(out["error_code"], "round_limit")


class VerifiedDoneTests(Base):
    def test_unverified_without_test_record(self):
        self.init(test_command="python3 -m unittest -q")
        r = self.wave()["results"][0]
        self.assertEqual(r["status"], "unverified")
        self.assertFalse(r["verification"]["ran"])
        self.reply = _report(verification=[{"command": "python3  -m unittest -q tests/x.py", "exit_code": 0, "outcome": "ok"}])
        r = self.wave()["results"][0]
        self.assertEqual((r["status"], r["verification"]["exit_code"]), ("completed", 0))
        self.reply = _report(verification=[{"command": "python3 -m unittest -q", "exit_code": 1, "outcome": "1 failed"}])
        self.assertEqual(self.wave()["results"][0]["status"], "unverified")

    def test_shorter_reported_command_is_unverified(self):
        self.init(test_command="pytest tests/integration -q")
        self.reply = _report(verification=[{"command": "pytest", "exit_code": 0, "outcome": "ok"}])
        r = self.wave()["results"][0]
        self.assertEqual(r["status"], "unverified")
        self.assertFalse(r["verification"]["ran"])

    def test_no_test_command_keeps_old_behaviour(self):
        self.init()
        r = self.wave()["results"][0]
        self.assertEqual(r["status"], "completed")
        self.assertNotIn("verification", r)

    def test_slice_test_command_overrides(self):
        self.init(test_command="npm test")
        out = sm.tool_dispatch_parallel_wave({"workspace_dir": str(self.repo), "task_slug": "t", "detail": True,
                                              "slices": [{"slice_id": "s1", "persona": "core-implementer", "allowed_paths": ["a/**"],
                                                          "instruction": "do", "engine": "gemini", "test_command": "pytest -q"}]})
        self.assertEqual(out["results"][0]["verification"]["test_command"], "pytest -q")


class ContextPackTests(Base):
    def test_plan_sibling_pack_injected_once_in_stable_order(self):
        plans = self.repo / "thoughts" / "plans"
        plans.mkdir(parents=True)
        (plans / "item-1.md").write_text("# plan")
        (plans / "item-1.context-pack.md").write_text("PACK: target a/f.py, symbol foo() lines 1-9, test: pytest -q")
        out = self.init(plan_path="thoughts/plans/item-1.md")
        self.assertTrue(out["context_pack"].endswith("item-1.context-pack.md"))
        sm.tool_dispatch_parallel_wave({"workspace_dir": str(self.repo), "task_slug": "t",
                                        "slices": [{"slice_id": f"s{i}", "persona": "core-implementer", "allowed_paths": [f"a/f{i}.py"],
                                                    "instruction": f"do {i}", "engine": "gemini"} for i in range(2)]})
        self.assertEqual(len(self.prompts), 2)
        for p in self.prompts:
            self.assertEqual(p.count("PACK: target a/f.py"), 1)
            self.assertLess(p.index("<context_pack"), p.index("<task_contract>"))
            self.assertLess(p.index("<negative_constraints>"), p.index("<context_pack"))
        prefix = [p[:p.index("<slice_scope>")] for p in self.prompts]
        self.assertEqual(prefix[0], prefix[1])                        # siblings share the cacheable prefix

    def test_truncated_pack_says_so(self):
        (self.repo / "pack.md").write_text("x" * 5000)
        self.init(context_pack="pack.md")
        os.environ["SQUAD_CONTEXT_PACK_MAX_BYTES"] = "1000"
        try:
            self.wave()
        finally:
            os.environ.pop("SQUAD_CONTEXT_PACK_MAX_BYTES", None)
        self.assertIn("context pack truncated at 1000 of 5000 bytes", self.prompts[0])
        self.assertEqual(self.prompts[0].count("x" * 1000), 1)
        self.assertNotIn("x" * 1001, self.prompts[0])

    def test_pack_already_in_plan_is_not_repeated(self):
        (self.repo / "pack.md").write_text("PACK-LINE unique content")
        sm.tool_init_task_contract({"workspace_dir": str(self.repo), "task_slug": "t", "allowed_paths": ["a/**"],
                                    "plan_markdown": "PACK-LINE unique content\n# plan", "context_pack": "pack.md"})
        self.wave()
        self.assertEqual(self.prompts[0].count("PACK-LINE unique content"), 1)
        self.assertNotIn("<context_pack", self.prompts[0])

    def test_explicit_wave_pack(self):
        (self.repo / "p2.md").write_text("WAVE PACK")
        self.init()
        self.wave(context_pack="p2.md")
        self.assertIn("WAVE PACK", self.prompts[0])


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.main = self.base / "main"
        (self.main / ".git").mkdir(parents=True)
        self.saved = sm.tool_dispatch_parallel_wave
        self.lock = threading.Lock()
        self.live, self.peak, self.order, self.starts = 0, 0, [], []
        self.fail_slugs = set()
        sm._SCHEDULES.clear()

    def tearDown(self):
        sm.tool_dispatch_parallel_wave = self.saved
        deadline = time.time() + 5
        while sm._SCHED_STATE.get("runner") is not None and time.time() < deadline:
            time.sleep(0.05)
        sm._SCHEDULES.clear()
        self.tmp.cleanup()

    def fake_dispatch(self, args):
        slug = args["task_slug"]
        with self.lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
            self.starts.append(slug)
        time.sleep(0.25)
        with self.lock:
            self.live -= 1
            self.order.append(slug)
        st = "failed" if slug in self.fail_slugs else "done"
        return {"status": "completed" if st == "done" else "partial_issues", "task_slug": slug,
                "results": [{"slice_id": s["slice_id"], "status": st} for s in args["slices"]]}

    def wt(self, name):
        d = self.base / name
        (d / ".git").mkdir(parents=True, exist_ok=True)
        return str(d)

    def task(self, slug, deps=(), **kw):
        return {"task_slug": slug, "workspace_dir": self.wt(slug), "depends_on": list(deps),
                "slices": [{"slice_id": "s1", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x"}], **kw}

    def wait_finished(self, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            st = sm.tool_schedule_status({"workspace_dir": str(self.main), "wait_sec": 2})
            if st["status"] == "finished" or (st["counts"].get("running", 0) == 0 and not st["counts"].get("ready")):
                return st
        self.fail("schedule did not settle")

    def test_chain_order_and_max_four_lanes(self):
        sm.tool_dispatch_parallel_wave = self.fake_dispatch
        tasks = [self.task("t1"), self.task("t2", ["t1"]), self.task("t3", ["t2"]),
                 self.task("t4"), self.task("t5"), self.task("t6"), self.task("t7")]
        os.environ["SQUAD_MAX_LANES"] = "4"
        try:
            out = sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": tasks})
            self.assertIn("task | state | wave | deps", out["table"])
            st = self.wait_finished()
        finally:
            os.environ.pop("SQUAD_MAX_LANES", None)
        self.assertEqual(st["status"], "finished")
        self.assertEqual(st["counts"], {"done": 7})
        self.assertLess(self.order.index("t1"), self.starts.index("t2"))
        self.assertLess(self.order.index("t2"), self.starts.index("t3"))
        self.assertEqual(self.peak, 4)
        saved = json.loads((self.main / ".ai" / "schedule.json").read_text())
        self.assertTrue(all(t["state"] == "done" for t in saved["tasks"]))

    def test_failed_task_needs_lead_and_blocks_only_dependents(self):
        sm.tool_dispatch_parallel_wave = self.fake_dispatch
        self.fail_slugs = {"a"}
        sm.tool_schedule_tasks({"workspace_dir": str(self.main), "max_lanes": 2,
                                "tasks": [self.task("a"), self.task("b", ["a"]), self.task("c"), self.task("d", ["c"])]})
        st = self.wait_finished()
        self.assertEqual(st["counts"], {"needs_lead": 1, "blocked": 1, "done": 2})
        self.assertNotIn("b", self.starts)
        self.assertIn("a | needs_lead", st["table"])
        self.assertIn("s1=failed", st["table"])
        self.assertLessEqual(self.peak, 2)
        # the lead fixes it and re-submits: the blocked dependent runs afterwards
        self.fail_slugs = set()
        sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": [self.task("a")]})
        st = self.wait_finished()
        self.assertEqual(st["counts"], {"done": 4})

    def test_same_worktree_one_wave_at_a_time_and_gate(self):
        sm.tool_dispatch_parallel_wave = self.fake_dispatch
        shared = self.wt("shared")
        t1 = {**self.task("x1"), "workspace_dir": shared}
        t2 = {**self.task("x2"), "workspace_dir": shared, "gate_command": f'"{sys.executable}" -c "raise SystemExit(3)"'}
        sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": [t1, t2]})
        st = self.wait_finished()
        self.assertEqual(self.peak, 1)
        self.assertIn("gate exit 3", st["table"])

    def test_gate_command_read_from_disk_is_never_run(self):
        """A worker could write .ai/schedule.json: a gate_command that no schedule_tasks call submitted is not run."""
        sm.tool_dispatch_parallel_wave = self.fake_dispatch
        marker = self.base / "planted"
        ws = self.wt("g")
        (self.main / ".ai").mkdir()
        (self.main / ".ai" / "schedule.json").write_text(json.dumps({"tasks": [
            {"task_slug": "g", "workspace_dir": ws, "depends_on": [], "state": "pending", "wave_index": 0,
             "waves": [[{"slice_id": "s1", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x"}]],
             "gate_command": f'"{sys.executable}" -c "open(r\'{marker}\', \'w\').close()"'}]}))
        sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": []})
        st = self.wait_finished()
        self.assertFalse(marker.exists())
        self.assertEqual(st["counts"], {"needs_lead": 1})
        self.assertIn("re-submit", st["table"])
        self.assertEqual(self.starts, [])                                # no waves spent on it either

    def test_max_lanes_is_server_wide(self):
        sm.tool_dispatch_parallel_wave = self.fake_dispatch
        other = self.base / "other"
        (other / ".git").mkdir(parents=True)
        os.environ["SQUAD_MAX_LANES"] = "3"
        try:
            sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": [self.task(f"m{i}") for i in range(4)]})
            sm.tool_schedule_tasks({"workspace_dir": str(other), "tasks": [self.task(f"o{i}") for i in range(4)]})
            self.wait_finished()
            end = time.time() + 20
            while time.time() < end and sm.tool_schedule_status({"workspace_dir": str(other), "wait_sec": 1})["status"] != "finished":
                pass
        finally:
            os.environ.pop("SQUAD_MAX_LANES", None)
        self.assertEqual(len(self.order), 8)
        self.assertLessEqual(self.peak, 3)

    def test_validation(self):
        out = sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": [self.task("p", ["q"])]})
        self.assertIn("unknown task 'q'", out["error"])
        out = sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": [self.task("p", ["q"]), self.task("q", ["p"])]})
        self.assertIn("cycle", out["error"])
        self.assertEqual(sm.tool_schedule_status({"workspace_dir": str(self.base / "x")})["status"], "none")

    def test_restart_marks_running_task_for_the_lead(self):
        (self.main / ".ai").mkdir()
        (self.main / ".ai" / "schedule.json").write_text(json.dumps({"tasks": [
            {"task_slug": "r", "workspace_dir": str(self.main), "depends_on": [], "waves": [[{"slice_id": "s"}]], "state": "running"}]}))
        self.assertEqual(sm.tool_schedule_status({"workspace_dir": str(self.main)})["status"], "paused")
        st = sm.tool_schedule_tasks({"workspace_dir": str(self.main), "tasks": []})
        self.assertIn("server restarted", st["table"])

    def test_tools_are_listed(self):
        names = {t["name"] for t in sm.TOOLS_SPEC}
        self.assertTrue({"schedule_tasks", "schedule_status"} <= names)
        self.assertIn("schedule_status", sm.TOOL_HANDLERS)
        self.assertIn("poll schedule_status", next(t for t in sm.TOOLS_SPEC if t["name"] == "schedule_tasks")["description"].lower())


if __name__ == "__main__":
    unittest.main()
