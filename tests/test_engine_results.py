#!/usr/bin/env python3
"""G12 (engine side) + G7 (GLM demotion): a timed-out / crashed worker is never recorded as a success, field aliases
are mapped, and auto routing stops sending work to GLM after repeated GLM timeouts. Fake workers only."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="engine-results-tele-"))

import squad_mcp as sm  # noqa: E402


def _repo(d):
    run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    (Path(d) / "a").mkdir()
    (Path(d) / "a" / "f.py").write_text("1")
    run("git", "add", "-A")
    run("git", "commit", "-qm", "i")
    return Path(d)


class ResultFromRunTests(unittest.TestCase):
    def test_nonzero_exit_is_never_parsed_as_success(self):
        done = json.dumps({"status": "completed", "summary": "done"})
        r = sm._result_from_run({"returncode": 124, "stdout": done, "stderr": "Worker timed out after 900s."})
        self.assertEqual(r["status"], "timeout")
        self.assertIn("timed out", r["summary"])
        self.assertEqual(sm._result_from_run({"returncode": 124, "stalled": True, "stdout": done})["status"], "stalled")
        self.assertEqual(sm._result_from_run({"returncode": 3, "stdout": done})["status"], "failed")
        q = sm._result_from_run({"returncode": 124, "stdout": ""}, qa=True)
        self.assertEqual(q["verdict"], "error")

    def test_alias_mapping(self):
        r = sm._result_from_run({"returncode": 0, "stdout": json.dumps({"status": "completed", "files_changed": ["a"]})})
        self.assertEqual(r["changed_files"], ["a"])
        self.assertNotIn("files_changed", r)
        r = sm._result_from_run({"returncode": 0, "stdout": json.dumps({"changed_files": ["b"], "files_changed": ["a"]})})
        self.assertEqual(r["changed_files"], ["b"])

    def test_result_event_status_for_timeout(self):
        events = []
        orig = sm.telemetry.emit_event
        sm.telemetry.emit_event = lambda t, *a, **k: events.append((t, k.get("status")))
        try:
            with tempfile.TemporaryDirectory() as d:
                sm._emit_result("core-implementer", Path(d), "s", "m", sm._result_from_run({"returncode": 124, "stdout": "{}"}))
        finally:
            sm.telemetry.emit_event = orig
        self.assertIn(("result", "fail"), events)


class DelegateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _repo(self.tmp.name)
        self.saved = (sm.run_opencode_with_gemini_failover, sm.run_worker_subprocess)
        sm.tool_init_task_contract({"workspace_dir": str(self.repo), "task_slug": "d1", "plan_markdown": "# p",
                                    "allowed_paths": ["a/**"], "forbidden_paths": []})

    def tearDown(self):
        sm.run_opencode_with_gemini_failover, sm.run_worker_subprocess = self.saved
        self.tmp.cleanup()

    def test_delegate_implementer_timeout_is_reported_as_timeout(self):
        sm.run_opencode_with_gemini_failover = lambda **k: {
            "returncode": 124, "stdout": json.dumps({"status": "completed", "summary": "done"}),
            "stderr": "OpenCode worker timed out after 900s.", "duration_sec": 900, "failover_used": False}
        out = sm.tool_delegate_implementer({"workspace_dir": str(self.repo), "task_slug": "d1", "instruction": "x"})
        self.assertEqual(out["result"]["status"], "timeout")

    def test_delegate_qa_infra_failure_does_not_count_as_fix_round(self):
        sm.run_opencode_with_gemini_failover = lambda **k: {"returncode": 124, "stdout": "", "stderr": "timed out",
                                                            "duration_sec": 900, "failover_used": False}
        out = sm.tool_delegate_qa({"workspace_dir": str(self.repo), "task_slug": "d1"})
        self.assertEqual(out["qa_report"]["verdict"], "error")
        self.assertEqual(out["fix_attempts"], 0)


class GlmDemotionTests(unittest.TestCase):
    def tearDown(self):
        sm._note_glm_ok()

    def test_auto_routes_to_gemini_after_repeated_glm_timeouts(self):
        spec = {"persona": "core-implementer", "engine": "auto", "slice_id": "s", "allowed_paths": ["a/**"]}
        sm._note_glm_ok()
        self.assertEqual(sm._choose_engine(0, spec), "glm")
        tmp = Path(tempfile.gettempdir())
        sm._note_glm_timeout(tmp, "core-implementer", "s", 900)
        self.assertEqual(sm._choose_engine(0, spec), "glm")       # one timeout is not a pattern
        sm._note_glm_timeout(tmp, "core-implementer", "s", 900)
        self.assertEqual(sm._choose_engine(0, spec), "gemini")
        self.assertEqual(sm._choose_engine(0, {**spec, "engine": "glm"}), "glm")   # explicit choice is honoured
        _, notes, engines = sm._check_slice_sizes([spec])
        self.assertEqual(engines[0], "gemini")
        self.assertIn("GLM timed out repeatedly", " ".join(notes))
        sm._note_glm_ok()                                          # a GLM success restores parity routing
        self.assertEqual(sm._choose_engine(0, spec), "glm")

    def test_demotion_expires_after_ttl(self):
        spec = {"persona": "core-implementer", "engine": "auto"}
        tmp = Path(tempfile.gettempdir())
        sm._note_glm_timeout(tmp, "core-implementer", "s", 900)
        sm._note_glm_timeout(tmp, "core-implementer", "s", 900)
        self.assertEqual(sm._choose_engine(0, spec), "gemini")
        real = sm.time.time
        old_env = os.environ.get("SQUAD_GLM_DEMOTE_SEC")
        os.environ["SQUAD_GLM_DEMOTE_SEC"] = "600"
        try:
            sm.time.time = lambda: real() + 599
            self.assertEqual(sm._choose_engine(0, spec), "gemini")
            sm.time.time = lambda: real() + 601                     # TTL over: probe GLM again
            self.assertEqual(sm._choose_engine(0, spec), "glm")
            sm._note_glm_timeout(tmp, "core-implementer", "s", 900)  # the probe timed out too: demoted again at once
            self.assertEqual(sm._choose_engine(0, spec), "gemini")
        finally:
            sm.time.time = real
            if old_env is None:
                os.environ.pop("SQUAD_GLM_DEMOTE_SEC", None)
            else:
                os.environ["SQUAD_GLM_DEMOTE_SEC"] = old_env

    def test_no_demotion_when_gemini_is_down(self):
        spec = {"persona": "core-implementer", "engine": "auto"}
        orig = sm.providers.is_down
        sm.providers.is_down = lambda p: {"reason": "quota"} if p == "gemini" else None
        try:
            for _ in range(3):
                sm._note_glm_timeout(Path(tempfile.gettempdir()), "core-implementer", "s", 900)
            self.assertEqual(sm._choose_engine(0, spec), "glm")
        finally:
            sm.providers.is_down = orig


if __name__ == "__main__":
    unittest.main()
