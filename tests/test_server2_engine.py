#!/usr/bin/env python3
"""G7 rest + telemetry fixes: provider concurrency slots, measured engine choice, circuit breaker (Claude included,
reset hints), Codex login pre-check, worker_end exit fields, live result status from the exit code, server_sha on
every event. Fake workers and a temp metrics.db only: no network, no LLM."""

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
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="server2-engine-tele-"))
os.environ["SQUAD_CODEX"] = "0"   # hermetic: never touch real Codex accounts unless a test opts in

import squad_mcp as sm  # noqa: E402
import providers  # noqa: E402
import codex_pool  # noqa: E402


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


class SlotTests(unittest.TestCase):
    def setUp(self):
        providers._SLOT_BUSY.clear()
        sm._set_deadline(None)

    def test_limit_default_env_and_unlimited(self):
        with EnvVars(SQUAD_SLOTS_GLM=None):
            self.assertEqual(providers.slot_limit("glm"), 0)              # default: unlimited, as before the slots
        with EnvVars(SQUAD_SLOTS_GEMINI="5"):
            self.assertEqual(providers.slot_limit("gemini"), 5)
        with EnvVars(SQUAD_SLOTS_CODEX="0"):
            self.assertEqual(providers.slot_limit("codex"), 0)
            self.assertTrue(all(providers.acquire_slot("codex", 0) for _ in range(10)))
            self.assertEqual(providers.slots()["codex"]["free"], -1)
        with EnvVars(SQUAD_SLOTS_CLAUDE="junk"):
            self.assertEqual(providers.slot_limit("claude"), 0)

    def test_third_worker_waits_for_a_slot(self):
        """4 concurrent GLM workers with 2 slots: never more than 2 run at once, all 4 finish (queue, no failure)."""
        live, peak, lock = [0], [0], threading.Lock()

        def work():
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.3)
            with lock:
                live[0] -= 1
            return {"returncode": 0, "stdout": "", "stderr": "", "duration_sec": 0.3}

        out = []
        with EnvVars(SQUAD_SLOTS_GLM="2"):
            ts = [threading.Thread(target=lambda: out.append(sm._run_in_slot("glm", work))) for _ in range(4)]
            [t.start() for t in ts]
            [t.join(10) for t in ts]
        self.assertEqual(len(out), 4)
        self.assertTrue(all(r["returncode"] == 0 for r in out))
        self.assertEqual(peak[0], 2)
        self.assertEqual(providers.slots()["glm"]["busy"], 0)

    def test_no_slot_before_deadline_is_an_infra_failure(self):
        with EnvVars(SQUAD_SLOTS_GEMINI="1"):
            self.assertTrue(providers.acquire_slot("gemini", 0))
            try:
                sm._set_deadline(time.time() + sm._MIN_WORKER_SEC + 0.3)
                res = sm._run_in_slot("gemini", lambda: self.fail("must not run without a slot"))
            finally:
                sm._set_deadline(None)
                providers.release_slot("gemini")
        self.assertEqual(res["slot_busy"], "gemini")
        self.assertIn("no free gemini slot", sm._infra_failure(res))

    def test_queued_worker_starts_with_at_least_min_worker_sec(self):
        """A worker that waited for a slot inside its deadline still gets >= _MIN_WORKER_SEC when it starts."""
        got = []
        with EnvVars(SQUAD_SLOTS_GLM="1"):
            self.assertTrue(providers.acquire_slot("glm", 0))
            threading.Timer(1.0, providers.release_slot, args=("glm",)).start()
            try:
                sm._set_deadline(time.time() + sm._MIN_WORKER_SEC + 3)
                res = sm._run_in_slot("glm", lambda: got.append(sm._cap_timeout(10_000)) or {"returncode": 0})
            finally:
                sm._set_deadline(None)
        self.assertEqual(res["returncode"], 0)
        self.assertGreaterEqual(got[0], sm._MIN_WORKER_SEC)
        self.assertEqual(providers.slots()["glm"]["busy"], 0)

    def test_worker_subprocess_runs_inside_its_engine_slot(self):
        seen = []
        orig = sm._run_worker_subprocess_impl
        sm._run_worker_subprocess_impl = lambda *a, **k: seen.append(providers.slots()["gemini"]["busy"]) or {
            "returncode": 0, "stdout": "{}", "stderr": "", "duration_sec": 0.0}
        try:
            sm.run_worker_subprocess([sm.AGY_BIN, "--model", "gemini-x", "-p", "hi"], Path(tempfile.gettempdir()), "ui-specialist")
        finally:
            sm._run_worker_subprocess_impl = orig
        self.assertEqual(seen, [1])
        self.assertEqual(providers.slots()["gemini"]["busy"], 0)


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.orig = sm.telemetry.emit_event
        sm.telemetry.emit_event = lambda t, *a, **k: self.events.append((t, k))
        providers._SLOT_BUSY.clear()

    def tearDown(self):
        sm.telemetry.emit_event = self.orig

    def _run(self, res):
        orig = sm._run_worker_subprocess_impl
        sm._run_worker_subprocess_impl = lambda *a, **k: dict(res)
        try:
            return sm.run_worker_subprocess([sm.AGY_BIN, "--model", "gemini-x", "-p", "hi"], Path(tempfile.gettempdir()), "ui-specialist", "t")
        finally:
            sm._run_worker_subprocess_impl = orig

    def test_worker_end_has_exit_and_timed_out(self):
        self._run({"returncode": 124, "stdout": "", "stderr": "Worker timed out after 5s.", "duration_sec": 5})
        end = [k for t, k in self.events if t == "worker_end"][-1]
        self.assertEqual(end["payload"]["exit"], 124)
        self.assertTrue(end["payload"]["timed_out"])
        self.assertEqual(end["status"], "fail")
        self.events.clear()
        self._run({"returncode": 0, "stdout": "{}", "stderr": "", "duration_sec": 1})
        end = [k for t, k in self.events if t == "worker_end"][-1]
        self.assertEqual((end["payload"]["exit"], end["payload"]["timed_out"]), (0, False))

    def test_stalled_worker_end(self):
        self._run({"returncode": 124, "stalled": True, "stdout": "", "stderr": "no sign of life", "duration_sec": 5})
        end = [k for t, k in self.events if t == "worker_end"][-1]
        self.assertEqual((end["payload"]["exit"], end["payload"]["timed_out"], end["payload"].get("stalled")), (124, False, True))

    def test_every_event_carries_server_sha(self):
        self._run({"returncode": 0, "stdout": "{}", "stderr": "", "duration_sec": 1})
        self.assertTrue(self.events)
        for t, k in self.events:
            self.assertEqual(k["payload"].get("server_sha"), sm.SERVER_SHA, t)

    def test_live_result_status_follows_exit_code(self):
        repo = Path(tempfile.mkdtemp())
        cases = [(124, {"status": "completed", "summary": "claims done"}, "timeout"),
                 (1, {"status": "completed"}, "failed"),
                 (124, {"status": "stalled"}, "stalled"),
                 (0, {"status": "completed"}, "ok"),
                 (0, {"status": "unverified"}, "warn"),
                 (0, {"status": "failed"}, "fail")]
        for rc, parsed, want in cases:
            self.events.clear()
            sm._emit_result("core-implementer", repo, "t", "glm", parsed, rc=rc)
            res = [k for t, k in self.events if t == "result"][-1]
            self.assertEqual(res["status"], want, (rc, parsed))
            self.assertEqual(res["payload"]["exit"], rc)

    def test_glm_failover_worker_end_has_exit(self):
        orig_impl = sm._run_opencode_with_gemini_failover_impl
        sm._run_opencode_with_gemini_failover_impl = lambda *a, **k: {
            "returncode": 0, "stdout": "{}", "stderr": "", "duration_sec": 1, "failover_used": True, "glm_returncode": 1,
            "actual_model": "gemini-x", "glm_failover_reason": "GLM quota"}
        try:
            sm.run_opencode_with_gemini_failover(["opencode", "run", "--model", "glm", "x"], ["agy", "-p", "x"],
                                                 Path(tempfile.gettempdir()), "core-implementer", "t", {})
        finally:
            sm._run_opencode_with_gemini_failover_impl = orig_impl
        end = [k for t, k in self.events if t == "worker_end"][-1]
        self.assertEqual((end["status"], end["payload"]["exit"], end["payload"]["timed_out"]), ("fail", 1, False))


class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.tel = Path(tempfile.mkdtemp())
        self.saved_dir = providers.telemetry.TELEMETRY_DIR
        providers.telemetry.TELEMETRY_DIR = self.tel

    def tearDown(self):
        providers.telemetry.TELEMETRY_DIR = self.saved_dir

    def test_resets_in_hint_sets_cooldown(self):
        r, secs, detail = providers.classify("agy", 1, '{"status":"ERROR","error":"quota exceeded. Resets in 1h1m6s"}', "")
        self.assertEqual(r, "quota")
        self.assertEqual(secs, 3666 + 30)
        providers.mark_down("gemini", r, secs, detail)
        self.assertAlmostEqual(providers.is_down("gemini")["until"] - time.time(), 3696, delta=5)

    def test_claude_quota_is_tracked_and_skipped(self):
        r, secs, _ = providers.classify("claude", 1, json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{int(time.time()) + 600}"}), "")
        self.assertEqual(r, "quota")
        self.assertAlmostEqual(secs, 660, delta=5)
        # the answer text of a successful run is never a verdict
        self.assertEqual(providers.classify("claude", 0, json.dumps({"result": "usage limit reached"}), "")[0], "")
        providers.mark_down("claude", "quota", 600, "")
        self.assertIsNone(sm._claude_fallback_cmd(["agy", "--model", "g", "-p", "hi"]))
        self.assertIn("claude", providers.status())


class AutoEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.saved = sm._metrics_db_path
        self.tel = Path(self.tmp.name) / "tel"
        self.tel.mkdir()
        self.saved_dir = providers.telemetry.TELEMETRY_DIR
        providers.telemetry.TELEMETRY_DIR = self.tel   # empty provider-state: every engine healthy
        sm._STATS_CACHE.clear()
        with sm._GLM_TIMEOUT_LOCK:
            sm._GLM_TIMEOUTS = 0

    def tearDown(self):
        sm._metrics_db_path = self.saved
        providers.telemetry.TELEMETRY_DIR = self.saved_dir
        sm._STATS_CACHE.clear()
        self.tmp.cleanup()

    def _db(self, rows, persona="core-implementer"):
        db = Path(self.tmp.name) / "metrics.db"
        db.unlink(missing_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE runs(kind TEXT, agent TEXT, repo_path TEXT, model TEXT, status TEXT, units REAL, start_ts REAL, end_ts REAL)")
        now = time.time()
        con.executemany("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)",
                        [("worker", persona, str(self.repo), m, st, u, now - i, now - i + 1) for i, (m, st, u) in enumerate(rows)])
        con.commit()
        con.close()
        sm._metrics_db_path = lambda: db

    def spec(self, engine="auto"):
        return {"persona": "core-implementer", "engine": engine}

    def test_best_measured_engine_wins(self):
        self._db([("zai-coding-plan/glm-5.4", "fail", 800000)] * 3 + [("zai-coding-plan/glm-5.4", "ok", 400000)] * 1
                 + [("gemini-4-carbon-medium", "ok", 400000)] * 4)
        self.assertEqual(sm._auto_ranking("core-implementer", self.repo), (["gemini"], "metrics"))
        self.assertEqual(sm._choose_engine(0, self.spec(), self.repo), "gemini")
        self.assertEqual(sm._choose_engine(0, self.spec("glm"), self.repo), "glm")        # explicit choice honoured
        self.assertEqual(sm._choose_engine(0, {"persona": "ui-specialist"}, self.repo), "gemini")

    def test_units_per_success_breaks_ties_and_wave_spreads_over_slots(self):
        self._db([("zai-coding-plan/glm-5.4", "ok", 100000)] * 4 + [("gemini-4-carbon-medium", "ok", 500000)] * 4)
        ranking, src = sm._auto_ranking("core-implementer", self.repo)
        self.assertEqual((ranking, src), (["glm", "gemini"], "metrics"))
        with EnvVars(SQUAD_SLOTS_GLM="2", SQUAD_SLOTS_GEMINI="2"):
            assigned = {}
            picks = [sm._choose_engine(i, self.spec(), self.repo, assigned) for i in range(5)]
        self.assertEqual(picks, ["glm", "glm", "gemini", "gemini", "glm"])   # all full: the best engine queues

    def test_thin_history_keeps_static_order(self):
        self._db([("zai-coding-plan/glm-5.4", "ok", 1)] * 2 + [("gemini-4-carbon-medium", "ok", 1)] * 2)
        self.assertEqual(sm._auto_ranking("core-implementer", self.repo), ([], "static"))
        self.assertEqual([sm._choose_engine(i, self.spec(), self.repo) for i in range(2)], ["glm", "gemini"])

    def test_unhealthy_engine_never_wins_and_bad_history_explores(self):
        self._db([("zai-coding-plan/glm-5.4", "ok", 1)] * 5 + [("gemini-4-carbon-medium", "ok", 9)] * 5)
        providers.mark_down("glm", "quota", 600, "")
        self.assertEqual(sm._auto_ranking("core-implementer", self.repo)[0], ["gemini"])
        providers.clear()
        sm._STATS_CACHE.clear()
        self._db([("zai-coding-plan/glm-5.4", "fail", 1)] * 5)   # glm measured bad, gemini unmeasured: try gemini (static)
        self.assertEqual(sm._auto_ranking("core-implementer", self.repo), ([], "static"))

    def test_metrics_switch_off(self):
        self._db([("gemini-4-carbon-medium", "ok", 1)] * 5)
        with EnvVars(SQUAD_AUTO_METRICS="0"):
            self.assertEqual(sm._auto_ranking("core-implementer", self.repo), ([], "static"))

    def test_wave_notes_measured_choice(self):
        self._db([("gemini-4-carbon-medium", "ok", 1)] * 4 + [("zai-coding-plan/glm-5.4", "fail", 1)] * 4)
        _bad, notes, engines = sm._check_slice_sizes([{"slice_id": "a", "persona": "core-implementer", "allowed_paths": ["a.py"]}], self.repo)
        self.assertEqual(engines[0], "gemini")
        self.assertIn("measured history (4/4 ok)", " ".join(notes))


class CodexPrecheckTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.tel = self.d / "tel"
        self.tel.mkdir()
        self.saved_dir = providers.telemetry.TELEMETRY_DIR
        providers.telemetry.TELEMETRY_DIR = self.tel
        codex_pool.telemetry.TELEMETRY_DIR = self.tel
        acc = self.d / "accounts"
        acc.mkdir()
        old = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - 60 * 86400))
        (acc / "a1.auth.json").write_text(json.dumps({"tokens": {"refresh_token": "x"}, "last_refresh": old}))
        (acc / "a2.auth.json").write_text(json.dumps({"tokens": {"access_token": "y"}, "last_refresh": old}))
        fake = self.d / "codex"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        self.env = EnvVars(SQUAD_CODEX="1", SQUAD_CODEX_ACCOUNTS=str(acc), SQUAD_CODEX_BIN=str(fake))
        self.env.__enter__()
        codex_pool._LOGIN_CACHE.clear()
        codex_pool._RELOGIN_NOTIFIED.clear()

    def tearDown(self):
        self.env.__exit__()
        providers.telemetry.TELEMETRY_DIR = self.saved_dir

    def test_needs_relogin_marked_and_skipped(self):
        a1, a2 = codex_pool.accounts()
        self.assertEqual(codex_pool.login_problem(a1), "")               # old but never failed: still tried
        self.assertIn("no refresh token", codex_pool.login_problem(a2))   # cannot refresh: skipped at once
        providers.mark_down(codex_pool._key(a1), "auth", 1, "401")
        time.sleep(1.1)                                                   # cooldown over, auth failure still on record
        self.assertIn("days ago", codex_pool.login_problem(a1))
        self.assertEqual(codex_pool.candidates(), [])
        st = codex_pool.status()
        self.assertEqual(st["available"], 0)
        self.assertEqual(sorted(st["needs_relogin"]), ["codex#1", "codex#2"])
        self.assertIn("NEEDS RE-LOGIN", codex_pool.fmt_status(st))
        self.assertEqual(set(codex_pool.precheck()), {"codex#1", "codex#2"})

    def test_newer_switcher_login_clears_the_verdict(self):
        a1 = codex_pool.accounts()[0]
        codex_pool.prepare_home(a1)
        providers.mark_down(codex_pool._key(a1), "auth", 1, "401")
        time.sleep(1.1)
        self.assertTrue(codex_pool.login_problem(a1))
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime())
        a1["src"].write_text(json.dumps({"tokens": {"refresh_token": "new"}, "last_refresh": fresh}))
        os.utime(a1["src"], (time.time() + 5, time.time() + 5))
        self.assertEqual(codex_pool.login_problem(a1), "")
        self.assertEqual([a["id"] for a in codex_pool.candidates()], [a1["id"]])

    def test_age_check_can_be_disabled(self):
        a1 = codex_pool.accounts()[0]
        providers.mark_down(codex_pool._key(a1), "auth", 1, "401")
        time.sleep(1.1)
        with EnvVars(SQUAD_CODEX_LOGIN_MAX_AGE_DAYS="0"):
            codex_pool._LOGIN_CACHE.clear()
            self.assertEqual(codex_pool.login_problem(a1), "")


if __name__ == "__main__":
    unittest.main()
