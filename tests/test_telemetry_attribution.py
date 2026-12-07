#!/usr/bin/env python3
"""Telemetry accuracy (audit G12/G13/G18): ok/reason from exit codes, item/phase attribution, schema v3 migration,
lifecycle-event de-duplication, keyed SubagentStop, history repair (--backfill), item outcome CLI, per-item/per-engine
report sections, idle-cost buckets and OpenTelemetry GenAI names. SQLite in temp dirs only."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
ENV_KEYS = ("SQUAD_TELEMETRY_DIR", "SQUAD_LOG_CONTENT", "SQUAD_ITEM", "SQUAD_PHASE", "SQUAD_TELEMETRY_DISABLED", "SQUAD_METRICS_DISABLED",
            "SQUAD_CACHE_TTL_S")


def fresh():
    d = tempfile.mkdtemp(prefix="squad-attr-test-")
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ["SQUAD_TELEMETRY_DIR"] = d
    for m in ("telemetry", "metrics", "report", "usage"):
        sys.modules.pop(m, None)
    import telemetry, metrics, report  # noqa: F401
    return Path(d), telemetry, metrics, report


class Base(unittest.TestCase):
    REPO = "/r/attr"

    def setUp(self):
        self.d, self.tel, self.met, self.rep = fresh()
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ENV_KEYS])

    def rows(self, sql, args=()):
        con = sqlite3.connect(str(self.d / "metrics.db"))
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()

    def lines(self):
        f = self.d / "events.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def worker(self, agent, task, status, headline, result_status="ok", result_task=None, stderr="", model="zai/glm-5.4"):
        self.tel.emit_event("worker_start", "squad-mcp", agent, repo=self.REPO, task_slug=task, model=model, status="working", headline="go")
        self.tel.emit_event("worker_end", agent, "squad-mcp", repo=self.REPO, task_slug=task, model=model, status=status, headline=headline,
                            payload={"stderr_tail": stderr})
        self.tel.emit_event("result", agent, "core-implementer", repo=self.REPO, task_slug=result_task or task, model=model,
                            status=result_status, headline="done", payload={})


class ReasonTests(Base):
    def test_timed_out_worker_is_never_ok_even_if_status_and_result_say_ok(self):
        # the bug: exit=124 logged with status ok and a parsed "done" result counted as success
        self.worker("core-implementer", "2727-t1--t1", "ok", "exit=124 in 900.0s", result_task="2727-t1")
        run = self.rows("SELECT status, reason, item_id FROM runs WHERE kind='worker'")[0]
        self.assertEqual((run["status"], run["reason"], run["item_id"]), ("fail", "timeout", "2727"))
        out = self.rows("SELECT ok, reason, item_id FROM outcomes WHERE kind='worker_result'")[0]
        self.assertEqual((out["ok"], out["reason"], out["item_id"]), (0, "timeout", "2727"))

    def test_clean_exit_is_ok(self):
        self.worker("core-implementer", "3001-a--a", "ok", "exit=0 in 12.0s", result_task="3001-a")
        self.assertEqual(self.rows("SELECT status, reason FROM runs")[0], {"status": "ok", "reason": "ok"})
        self.assertEqual(self.rows("SELECT ok, reason FROM outcomes")[0], {"ok": 1, "reason": "ok"})

    def test_quota_auth_and_generic_failures_are_classified(self):
        self.worker("ui-specialist", "t-q", "fail", "gemini quota: exit=3 in 3.2s", stderr="RESOURCE_EXHAUSTED")
        self.worker("ui-specialist", "t-a", "fail", "codex auth: exit=1 in 2.9s", stderr="refresh token was already used")
        self.worker("ui-specialist", "t-f", "fail", "exit=2 in 5.0s", stderr="SyntaxError")
        got = {r["run_key"]: r["reason"] for r in self.rows("SELECT run_key, reason FROM runs")}
        self.assertEqual(got, {"t-q": "quota", "t-a": "auth", "t-f": "failed"})
        self.assertEqual({r["reason"] for r in self.rows("SELECT reason FROM outcomes")}, {"quota", "auth", "failed"})

    def test_payload_exit_code_and_timed_out_flag_win(self):
        self.tel.emit_event("worker_start", "squad-mcp", "qa-engineer", repo=self.REPO, task_slug="x1", status="working", headline="go")
        self.tel.emit_event("worker_end", "qa-engineer", "squad-mcp", repo=self.REPO, task_slug="x1", status="ok", headline="finished",
                            payload={"timed_out": True})
        self.assertEqual(self.rows("SELECT status, reason FROM runs")[0], {"status": "fail", "reason": "timeout"})

    def test_qa_verdict_of_failed_run_is_not_a_pass(self):
        self.tel.emit_event("worker_start", "squad-mcp", "qa-engineer", repo=self.REPO, task_slug="q1", status="working", headline="go")
        self.tel.emit_event("worker_end", "qa-engineer", "squad-mcp", repo=self.REPO, task_slug="q1", status="fail", headline="exit=124 in 900s")
        self.tel.emit_event("result", "qa-engineer", "qa", repo=self.REPO, task_slug="q1", status="ok", headline="verdict=pass tests 5/5")
        self.assertEqual(self.rows("SELECT kind, ok, reason FROM outcomes")[0], {"kind": "qa_verdict", "ok": 0, "reason": "timeout"})

    def test_turn_sweep_and_stale_runs_carry_reasons(self):
        self.tel.emit_event("chat", "user", "squad-dispatcher", repo=self.REPO, headline="go", payload={"text": "go"})
        self.tel.emit_event("delegate", "squad-dispatcher", "debugger", repo=self.REPO, status="working", headline="d", payload={"agent_id": "a1"})
        self.tel.emit_event("chat", "squad-dispatcher", "user", repo=self.REPO, status="ok", headline="done", payload={"text": "done"})
        r = self.rows("SELECT status, reason FROM runs")[0]
        self.assertEqual((r["status"], r["reason"]), ("orphaned", "orphaned"))
        for r in self.rows("SELECT reason FROM runs WHERE end_ts IS NOT NULL"):
            self.assertIn(r["reason"], self.met.RUN_REASONS)


class AttributionTests(Base):
    def test_item_and_phase_from_env_win_over_slug(self):
        os.environ["SQUAD_ITEM"] = "AB#4242"
        os.environ["SQUAD_PHASE"] = "review"
        self.worker("core-implementer", "2727-t1", "ok", "exit=0 in 1s")
        self.assertEqual(self.rows("SELECT item_id, phase FROM runs")[0], {"item_id": "4242", "phase": "review"})
        self.assertEqual(self.rows("SELECT item_id, phase FROM outcomes")[0], {"item_id": "4242", "phase": "review"})
        self.assertEqual(self.lines()[0]["item"], "AB#4242")

    def test_item_from_slug_prefix(self):
        self.assertEqual(self.met.item_of("2727-t1-t2--t1"), "2727")
        self.assertEqual(self.met.item_of("ab-3753-g4"), "3753")
        self.assertEqual(self.met.item_of("feat-auth"), "")
        self.assertEqual(self.met.item_of("12-short"), "")   # 2 digits: not an item id
        self.assertEqual(self.met.item_of("", "AB#99"), "99")

    def test_no_item_keys_in_log_when_unset(self):
        self.tel.emit_event("tool_use", "debugger", "tools", repo=self.REPO, headline="Grep: x", payload={"tool_use_id": "t1"})
        self.assertNotIn("item", self.lines()[0])

    def test_subagent_usage_lands_on_its_run_by_agent_id_even_after_close(self):
        self.tel.emit_event("chat", "user", "squad-dispatcher", repo=self.REPO, headline="go", payload={"text": "go"})
        for aid in ("a1", "a2"):  # two parallel spawns of the same agent type
            self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d",
                                payload={"agent_id": aid}, item="3752", phase="phase1")
        self.tel.emit_event("chat", "oracle-architect", "squad-dispatcher", repo=self.REPO, status="ok", headline="x", payload={"agent_id": "a2"})
        runs = {r["run_key"]: r for r in self.rows("SELECT * FROM runs")}
        self.assertEqual(runs["a2"]["status"], "ok")
        self.assertIsNone(runs["a1"]["status"])  # the sibling stays open: a keyed stop never closes another run
        self.tel.emit_event("usage", "oracle-architect", "", repo=self.REPO, model="claude-opus-5-5",
                            payload={"in": 1, "cw": 0, "cr": 0, "out": 100, "units": 501, "agent_id": "a2"})
        runs = {r["run_key"]: r for r in self.rows("SELECT * FROM runs")}
        self.assertEqual((runs["a2"]["units"], runs["a1"]["units"]), (501, 0))
        u = self.rows("SELECT item_id, phase, run_key FROM usage")[0]
        self.assertEqual(u, {"item_id": "3752", "phase": "phase1", "run_key": "a2"})

    def test_background_stop_after_turn_revives_orphaned_run(self):
        self.tel.emit_event("chat", "user", "squad-dispatcher", repo=self.REPO, headline="go", payload={"text": "go"})
        self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d", payload={"agent_id": "b1"})
        self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d", payload={"agent_id": "b2"})
        self.tel.emit_event("chat", "squad-dispatcher", "user", repo=self.REPO, status="ok", headline="waiting", payload={"text": "w"})
        self.tel.emit_event("chat", "user", "squad-dispatcher", repo=self.REPO, headline="next", payload={"text": "next"})
        self.tel.emit_event("delegate", "squad-dispatcher", "oracle-architect", repo=self.REPO, status="working", headline="d", payload={"agent_id": "b3"})
        self.tel.emit_event("chat", "oracle-architect", "squad-dispatcher", repo=self.REPO, status="ok", headline="x", payload={"agent_id": "b1"})
        runs = {r["run_key"]: r for r in self.rows("SELECT run_key, status, reason FROM runs")}
        self.assertEqual((runs["b1"]["status"], runs["b1"]["reason"]), ("ok", "ok"))
        self.assertEqual(runs["b2"]["status"], "orphaned")
        self.assertIsNone(runs["b3"]["status"])  # before the fix the unkeyed fallback closed this newer sibling


class DedupTests(Base):
    def test_identical_worker_end_within_a_second_counts_once(self):
        self.tel.emit_event("worker_start", "squad-mcp", "core-implementer", repo=self.REPO, task_slug="d1", status="working", headline="go")
        for _ in range(2):
            self.tel.emit_event("worker_end", "core-implementer", "squad-mcp", repo=self.REPO, task_slug="d1", status="ok", headline="exit=0 in 4s")
            self.tel.emit_event("result", "core-implementer", "x", repo=self.REPO, task_slug="d1", status="ok", headline="done")
        self.assertEqual(len([e for e in self.lines() if e["type"] == "worker_end"]), 1)
        self.assertEqual(len(self.rows("SELECT * FROM outcomes")), 1)

    def test_same_event_later_is_a_new_event(self):
        ev = {"type": "result", "from": "a", "to": "b", "task": "t", "status": "ok", "headline": "done", "payload": {}, "repo_path": self.REPO}
        self.met.ingest({**ev, "ts": 1000.0})
        self.met.ingest({**ev, "ts": 1000.5})
        self.met.ingest({**ev, "ts": 1003.0})
        self.assertEqual(len(self.rows("SELECT * FROM outcomes")), 2)

    def test_tool_rows_are_never_folded(self):
        for _ in range(3):
            self.tel.emit_event("tool_use", "debugger", "tools", repo=self.REPO, headline="Read: same.py", payload={})
        self.assertEqual(len(self.lines()), 3)


class MigrationTests(Base):
    def test_v2_database_upgrades_idempotently(self):
        db = self.d / "metrics.db"
        con = sqlite3.connect(str(db))
        con.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES('schema','2'); INSERT INTO meta VALUES('backfilled','1');
            CREATE TABLE runs(id INTEGER PRIMARY KEY, turn_id INTEGER, kind TEXT, agent TEXT, run_key TEXT DEFAULT '', model TEXT, parent TEXT,
              repo TEXT, repo_path TEXT, task TEXT, start_ts REAL, end_ts REAL, duration_s REAL, status TEXT, tools INTEGER DEFAULT 0,
              tool_fail INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0, units REAL DEFAULT 0, tok_out INTEGER DEFAULT 0, failover INTEGER DEFAULT 0,
              provider TEXT, reason TEXT);
            CREATE TABLE usage(id INTEGER PRIMARY KEY, ts REAL, repo TEXT, task TEXT, agent TEXT, model TEXT, source TEXT,
              tok_in INTEGER, tok_cw INTEGER, tok_cr INTEGER, tok_out INTEGER, tok_think INTEGER, units REAL, ctx INTEGER);
            CREATE TABLE outcomes(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, repo TEXT, task TEXT, agent TEXT, ok INTEGER, value REAL, detail TEXT);
            INSERT INTO runs(kind, agent, run_key, task, start_ts, end_ts, status) VALUES('worker','x','2727-a','2727-a',1,2,'ok');
        """)
        con.commit()
        con.close()
        for _ in range(2):
            self.met.connect().close()
        cols = {t: {r["name"] for r in self.rows(f"PRAGMA table_info({t})")} for t in ("runs", "usage", "outcomes")}
        self.assertTrue({"item_id", "phase", "reason"} <= cols["runs"])
        self.assertTrue({"item_id", "phase", "reason", "session"} <= cols["usage"])
        self.assertTrue({"item_id", "phase", "reason", "first_push"} <= cols["outcomes"])
        self.assertEqual(self.rows("SELECT value FROM meta WHERE key='schema'")[0]["value"], "3")
        self.assertEqual(self.rows("SELECT run_key FROM runs")[0]["run_key"], "2727-a")  # data survives


class BackfillTests(Base):
    def test_backfill_repairs_history_from_exit_codes(self):
        # history written by the old reducer: timed-out worker marked ok, its result ok, orphaned agent with a real stop
        con = self.met.connect()
        con.execute("INSERT INTO meta(key,value) VALUES('backfilled','1')")
        con.execute("INSERT INTO runs(kind,agent,run_key,repo_path,task,start_ts,end_ts,status,reason) VALUES('worker','core-implementer','2925-t1--t1','/r/x','2925-t1--t1',100,1000,'ok','')")
        con.execute("INSERT INTO runs(kind,agent,run_key,repo_path,task,start_ts,end_ts,status,reason) VALUES('worker','ui-specialist','u1','/r/x','u1',100,200,'fail','gemini quota')")
        con.execute("INSERT INTO runs(kind,agent,run_key,repo_path,task,start_ts,end_ts,status) VALUES('agent','oracle-architect','ag1','/r/x','',100,110,'orphaned')")
        con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(1000.2,'worker_result','x','2925-t1','core-implementer',1,0,'')")
        con.execute("INSERT INTO usage(ts,repo,task,agent,model,source,tok_in,tok_cw,tok_cr,tok_out,tok_think,units,ctx) VALUES(1500,'x','','squad-dispatcher','s','t',0,0,1000,10,0,150,0)")
        con.close()
        evs = [
            {"ts": 1000.0, "type": "worker_end", "from": "core-implementer", "to": "squad-mcp", "repo_path": "/r/x", "task": "2925-t1--t1",
             "status": "ok", "headline": "exit=124 in 900s", "payload": {}},
            {"ts": 1000.2, "type": "result", "from": "core-implementer", "to": "core-implementer", "repo_path": "/r/x", "task": "2925-t1",
             "status": "ok", "headline": "done", "payload": {}},
            {"ts": 900.0, "type": "chat", "from": "oracle-architect", "to": "squad-dispatcher", "repo_path": "/r/x", "status": "ok",
             "headline": "plan", "payload": {"agent_id": "ag1"}},
            {"ts": 1500.0, "type": "chat", "from": "squad-dispatcher", "to": "squad-dispatcher", "repo_path": "/r/x", "status": "ok",
             "headline": "Goal: ...", "payload": {"agent_id": "rc1"}},
        ]
        (self.d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))
        env = {**os.environ, "SQUAD_TELEMETRY_DIR": str(self.d)}
        out = subprocess.run([sys.executable, str(ROOT / "server" / "metrics.py"), "--backfill"], env=env, text=True, capture_output=True, check=True).stdout
        self.assertIn("repaired worker runs 1", out)
        runs = {r["run_key"]: r for r in self.rows("SELECT run_key, status, reason, item_id FROM runs")}
        self.assertEqual((runs["2925-t1--t1"]["status"], runs["2925-t1--t1"]["reason"], runs["2925-t1--t1"]["item_id"]), ("fail", "timeout", "2925"))
        self.assertEqual(runs["u1"]["reason"], "quota")
        self.assertEqual((runs["ag1"]["status"], runs["ag1"]["reason"]), ("ok", "ok"))
        self.assertEqual(self.rows("SELECT ok, reason FROM outcomes")[0], {"ok": 0, "reason": "timeout"})
        self.assertEqual(self.rows("SELECT reason FROM usage")[0]["reason"], "away_summary")
        out2 = subprocess.run([sys.executable, str(ROOT / "server" / "metrics.py"), "--backfill"], env=env, text=True, capture_output=True, check=True).stdout
        self.assertIn("repaired worker runs 0, agent runs 0, results 0, run reasons 0, item ids 0, idle-cost usage rows 0", out2)  # idempotent


class ItemOutcomeTests(Base):
    def cli(self, *args):
        env = {**os.environ, "SQUAD_TELEMETRY_DIR": str(self.d)}
        return subprocess.run([sys.executable, str(ROOT / "server" / "metrics.py"), *args, "--repo", self.REPO], env=env, text=True, capture_output=True)

    def test_cli_records_item_events_and_report_summarises_them(self):
        steps = [("item_start", []), ("plan_verdict", ["--ok", "0", "--value", "1"]), ("plan_verdict", ["--ok", "1", "--value", "2"]),
                 ("review_verdict", ["--ok", "1", "--value", "1"]), ("pr_created", ["--ok", "1"]),
                 ("pipeline_result", ["--ok", "0", "--first-push"]), ("pipeline_result", ["--ok", "1"]), ("item_done", ["--ok", "1"])]
        for kind, extra in steps:
            r = self.cli("--event", kind, "--item", "AB#5150", "--phase", "deliver", *extra)
            self.assertEqual(r.returncode, 0, r.stderr)
            time.sleep(0.01)
        rows = self.rows("SELECT kind, ok, value, item_id, phase, first_push FROM outcomes ORDER BY id")
        self.assertEqual([r["kind"] for r in rows], [k for k, _ in steps])
        self.assertTrue(all(r["item_id"] == "5150" and r["phase"] == "deliver" for r in rows))
        self.assertIsNone(rows[0]["ok"])
        self.assertEqual([r["first_push"] for r in rows if r["kind"] == "pipeline_result"], [1, 0])
        self.tel.emit_event("usage", "core-implementer", "", repo=self.REPO, task_slug="5150-a--a", model="glm-5.4",
                            payload={"in": 10, "out": 2, "units": 20}, phase="implement")
        rep = self.rep.compute(days=1)
        it = rep["items"]["rows"][0]
        self.assertEqual((it["item"], it["plan_rounds"], it["review_rounds"], it["pr_created"], it["first_push_ok"]), ("5150", 2, 1, True, False))
        self.assertEqual(it["units_by_phase"], {"implement": 20.0})
        self.assertIsNotNone(it["lead_time_h"])
        self.assertEqual(rep["items"]["first_push_n"], 1)
        self.assertIn("Work items: 1 (done 1)", self.rep.render(rep))

    def test_cli_rejects_missing_item_and_bad_kind(self):
        self.assertEqual(self.cli("--event", "item_start").returncode, 2)
        self.assertEqual(self.cli("--event", "Bad Kind!", "--item", "1234").returncode, 1)
        self.assertEqual(self.rows("SELECT COUNT(*) n FROM outcomes")[0]["n"], 0) if (self.d / "metrics.db").exists() else None

    def test_detail_is_scrubbed(self):
        self.cli("--event", "review_verdict", "--item", "777", "--ok", "0", "--detail", "blocked on 'secret path /x/y' token=abcdef123456")
        d = self.rows("SELECT detail FROM outcomes")[0]["detail"]
        self.assertNotIn("/x/y", d)
        self.assertNotIn("abcdef123456", d)


class EngineAndIdleTests(Base):
    def test_engine_success_and_units_per_success(self):
        self.worker("core-implementer", "e1", "ok", "exit=0 in 1s", model="zai/glm-5.4")
        self.worker("core-implementer", "e2", "fail", "exit=124 in 900s", model="zai/glm-5.4")
        self.tel.emit_event("usage", "core-implementer", "", repo=self.REPO, task_slug="e1", model="zai/glm-5.4", payload={"in": 1, "units": 300})
        self.tel.emit_event("usage", "core-implementer", "", repo=self.REPO, task_slug="e2", model="zai/glm-5.4", payload={"in": 1, "units": 100})
        eng = {e["engine"]: e for e in self.rep.compute(days=1)["engines"]}["glm"]
        self.assertEqual((eng["runs"], eng["ok"], eng["success_pct"], eng["units_per_success"], eng["reasons"]), (2, 1, 50.0, 400.0, {"timeout": 1}))

    def test_idle_buckets(self):
        os.environ["SQUAD_CACHE_TTL_S"] = "60"
        base = time.time() - 1000
        mk = lambda ts, payload: self.met.ingest({"ts": ts, "type": "usage", "from": "squad-dispatcher", "repo_path": self.REPO, "session": "s1",
                                                  "model": "claude-sonnet-5-5", "payload": payload})
        mk(base, {"cw": 80000, "cr": 0, "units": 100000})                          # first call of the session: not idle
        mk(base + 10, {"cw": 100, "cr": 80000, "units": 8125, "idle": "away_summary"})
        mk(base + 500, {"cw": 90000, "cr": 400000, "units": 152500})              # after the TTL: cache rebuilt
        mk(base + 520, {"cw": 90000, "cr": 0, "units": 112500})                   # inside the TTL: real work
        got = [r["reason"] for r in self.rows("SELECT reason FROM usage ORDER BY ts")]
        self.assertEqual(got, ["", "away_summary", "cold_cache", ""])
        idle = self.rep.compute(days=1)["idle"]
        self.assertEqual((idle["away_summary_calls"], idle["cold_cache_calls"], idle["cold_cache_units"]), (1, 1, 112500.0))

    def test_usage_report_shows_idle_bucket(self):
        import usage
        os.environ["SQUAD_CACHE_TTL_S"] = "300"
        ev = lambda ts, frm, p: {"type": "usage", "ts": ts, "from": frm, "session": "s", "repo_path": "/r", "model": "claude-sonnet-5-5",
                                 "payload": {**p, "units": usage.units(p)}}
        evs = [ev(1000, "squad-dispatcher", {"cw": 60000, "cr": 0}), ev(1010, "squad-dispatcher", {"cr": 60000, "out": 50, "idle": "away_summary"}),
               ev(5000, "squad-dispatcher", {"cw": 70000, "cr": 500000}), ev(5000, "oracle-architect", {"cw": 90000})]
        rep = usage.summarize(evs)
        self.assertEqual(rep["idle"]["away_summary"]["calls"], 1)
        self.assertEqual(rep["idle"]["cold_cache"]["units"], 70000 * usage.W_CW)  # only the lead's rebuild, not the subagent's first call
        self.assertIn("idle cost:", usage.render_report(rep))

    def test_report_json_exports_otel_names(self):
        self.tel.emit_event("usage", "squad-dispatcher", "", repo=self.REPO, model="claude-opus-5-5", payload={"in": 5, "cw": 10, "cr": 100, "out": 7, "units": 50})
        o = self.rep.compute(days=1)["otel"]["claude-opus-5-5"]
        self.assertEqual((o["gen_ai.usage.input_tokens"], o["gen_ai.usage.output_tokens"], o["gen_ai.usage.cache_read.input_tokens"],
                          o["gen_ai.provider.name"]), (115, 7, 100, "anthropic"))


if __name__ == "__main__":
    unittest.main()
