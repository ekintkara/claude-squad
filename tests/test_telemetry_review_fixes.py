#!/usr/bin/env python3
"""Review fixes for the telemetry lane: a lead delegated as a real subagent is never idle cost, run-close fallbacks only
touch unkeyed runs, tighter auth classification, item outcomes reach the detail log (rebuildable), bench checks run on
this interpreter. Temp dirs only."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "bench"))
ENV_KEYS = ("SQUAD_TELEMETRY_DIR", "SQUAD_LOG_CONTENT", "SQUAD_ITEM", "SQUAD_PHASE", "SQUAD_TELEMETRY_DISABLED", "SQUAD_METRICS_DISABLED",
            "SQUAD_CACHE_TTL_S", "SQUAD_ACTIVE_PERSONA")


class Base(unittest.TestCase):
    REPO = "/r/review"

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="squad-review-test-"))
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["SQUAD_TELEMETRY_DIR"] = str(self.d)
        for m in ("telemetry", "metrics", "report", "usage"):
            sys.modules.pop(m, None)
        import telemetry, metrics  # noqa: E401
        self.tel, self.met = telemetry, metrics
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ENV_KEYS])

    def rows(self, sql, args=()):
        con = sqlite3.connect(str(self.d / "metrics.db"))
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


class AwaySummaryTests(unittest.TestCase):
    def test_only_the_active_persona_is_a_recap(self):
        import telemetry_hook as h
        stop = lambda t: {"hook_event_name": "SubagentStop", "agent_type": t}
        self.assertTrue(h._is_away_summary(stop("squad-dispatcher"), "squad-dispatcher"))
        self.assertFalse(h._is_away_summary(stop("architect-lead"), "squad-dispatcher"))  # real delegation to the other lead
        self.assertFalse(h._is_away_summary(stop("debugger"), "squad-dispatcher"))


class ColdCacheTests(Base):
    def test_lead_running_as_subagent_is_not_cold_cache(self):
        os.environ["SQUAD_CACHE_TTL_S"] = "60"
        base = time.time() - 1000
        mk = lambda ts, payload: self.met.ingest({"ts": ts, "type": "usage", "from": "architect-lead", "repo_path": self.REPO, "session": "s1",
                                                  "model": "claude-opus-5-5", "payload": payload})
        mk(base, {"cw": 80000, "units": 100000, "agent_id": "al1"})
        mk(base + 500, {"cw": 90000, "units": 112500, "agent_id": "al2"})  # first big write of a NEW delegated architect-lead
        self.assertEqual([r["reason"] for r in self.rows("SELECT reason FROM usage ORDER BY ts")], ["", ""])

    def test_usage_bucket_skips_subagent_lead_rows(self):
        import usage
        last = {}
        ev = lambda ts: {"from": "architect-lead", "ts": ts, "repo_path": self.REPO, "session": "s"}
        self.assertEqual(usage._idle_bucket(ev(0), {"cw": 90000, "agent_id": "a"}, last, 60), "")
        self.assertEqual(usage._idle_bucket(ev(500), {"cw": 90000, "agent_id": "b"}, last, 60), "")
        self.assertEqual(usage._idle_bucket(ev(600), {"cw": 90000}, last, 60), "")  # first main-lead record: nothing before it
        self.assertEqual(usage._idle_bucket(ev(1200), {"cw": 90000}, last, 60), "cold_cache")


class RunCloseFallbackTests(Base):
    def test_worker_end_for_unknown_task_closes_no_keyed_sibling(self):
        for t in ("w--a", "w--b"):
            self.tel.emit_event("worker_start", "squad-mcp", "core-implementer", repo=self.REPO, task_slug=t, status="working", headline="go")
        self.tel.emit_event("worker_end", "core-implementer", "squad-mcp", repo=self.REPO, task_slug="w--lost", status="fail",
                            headline="exit=1 in 3s")
        self.assertEqual({r["run_key"]: r["status"] for r in self.rows("SELECT run_key, status FROM runs")}, {"w--a": None, "w--b": None})

    def test_worker_end_still_closes_an_unkeyed_legacy_start(self):
        self.tel.emit_event("worker_start", "squad-mcp", "core-implementer", repo=self.REPO, status="working", headline="go")
        self.tel.emit_event("worker_end", "core-implementer", "squad-mcp", repo=self.REPO, task_slug="w--x", status="ok", headline="exit=0 in 3s")
        self.assertEqual(self.rows("SELECT status FROM runs")[0]["status"], "ok")

    def test_keyed_stop_closes_unkeyed_start_but_not_keyed_sibling(self):
        self.tel.emit_event("chat", "user", "squad-dispatcher", repo=self.REPO, headline="go", payload={"text": "go"})
        self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d",
                            payload={"agent_id": "k1"})
        self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d", payload={})
        self.tel.emit_event("chat", "oracle-architect", "squad-dispatcher", repo=self.REPO, status="ok", headline="x", payload={"agent_id": "zz"})
        runs = {r["run_key"]: r["status"] for r in self.rows("SELECT run_key, status FROM runs")}
        self.assertEqual(runs, {"k1": None, "": "ok"})


class AuthReasonTests(unittest.TestCase):
    def setUp(self):
        sys.modules.pop("metrics", None)
        import metrics
        self.c = metrics.classify_reason

    def test_auth_patterns(self):
        for t in ("codex auth: exit=1", "Authentication failed", "401 Unauthorized", "HTTP 403", "status: 401", "refresh token was already used",
                  "Error: forbidden"):
            self.assertEqual(self.c(t), "auth", t)

    def test_not_auth(self):
        for t in ("authored by x", "see author notes", "error at line 403", "listening on port 4013", "oauthlib import 403 items"):
            self.assertEqual(self.c(t), "failed", t)


class OutcomeLogTests(Base):
    def test_outcome_reaches_detail_log_and_survives_rebuild(self):
        os.makedirs(os.path.join(str(self.d), "repo", "sub"))
        sub = os.path.join(str(self.d), "repo", "sub")
        self.assertTrue(self.met.record_outcome("item_done", "AB#4242", "deliver", ok=1, repo=sub))
        logged = [json.loads(x) for x in (self.d / "events.jsonl").read_text().splitlines()]
        self.assertEqual([(e["type"], e["payload"]["kind"]) for e in logged], [("outcome", "item_done")])
        self.assertEqual(self.rows("SELECT kind, item_id, phase, ok FROM outcomes")[0],
                         {"kind": "item_done", "item_id": "4242", "phase": "deliver", "ok": 1})
        os.remove(str(self.d / "metrics.db"))
        sys.modules.pop("metrics", None)
        import metrics
        metrics.ensure_backfill()
        self.assertEqual([r["kind"] for r in self.rows("SELECT kind FROM outcomes")], ["item_done"])

    def test_disabled_telemetry_reports_failure(self):
        os.environ["SQUAD_TELEMETRY_DISABLED"] = "1"
        self.assertFalse(self.met.record_outcome("item_start", "77", repo=self.REPO))


class BenchInterpreterTests(unittest.TestCase):
    def test_check_runs_on_this_interpreter(self):
        import run_bench
        self.assertEqual(run_bench.check_cmd({"check": ["python3", "-m", "unittest"]})[0], sys.executable)
        self.assertEqual(run_bench.check_cmd({"check": ["python", "x.py"]})[0], sys.executable)
        self.assertEqual(run_bench.check_cmd({"check": ["node", "x.js"]})[0], "node")


if __name__ == "__main__":
    unittest.main()
