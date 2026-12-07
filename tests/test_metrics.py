#!/usr/bin/env python3
"""Logging policy + metrics ledger: masking, content opt-out, daily rotation/retention, the event->metric reducer,
feedback, backfill, reports/findings and multi-process safety. SQLite in temp dirs only."""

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


def fresh(env_extra=None):
    """New temp telemetry dir + freshly imported telemetry/metrics/report bound to it."""
    d = tempfile.mkdtemp(prefix="squad-metrics-test-")
    os.environ["SQUAD_TELEMETRY_DIR"] = d
    for k in ("SQUAD_TELEMETRY_DISABLED", "SQUAD_METRICS_DISABLED", "SQUAD_LOG_CONTENT", "SQUAD_LOG_RETENTION_DAYS"):
        os.environ.pop(k, None)
    os.environ.update(env_extra or {})
    for m in ("telemetry", "metrics", "report", "usage"):
        sys.modules.pop(m, None)
    import telemetry, metrics, report  # noqa: F401
    return Path(d), telemetry, metrics, report


class Base(unittest.TestCase):
    def setUp(self):
        self.d, self.tel, self.met, self.rep = fresh()
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("SQUAD_TELEMETRY_DIR", "SQUAD_LOG_CONTENT", "SQUAD_LOG_RETENTION_DAYS")])

    def emit(self, *a, **k):
        self.tel.emit_event(*a, **k)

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

    def a_turn(self, repo="/r/a", tools=3, delegate=None, fail=0, units=10000, output="12 passed in 1s"):
        self.emit("chat", "user", "squad-dispatcher", repo=repo, headline="go", payload={"text": "go"})
        if delegate:
            self.emit("delegate", "squad-dispatcher", delegate, repo=repo, status="working", headline="d")
        agent = delegate or "squad-dispatcher"
        for i in range(tools):
            self.emit("tool_use", agent, "tools", repo=repo, headline=f"Bash: cmd {i}", payload={"tool_use_id": f"t{i}"})
            self.emit("tool_done", agent, "tools", repo=repo, status="fail" if i < fail else "ok", headline="Bash",
                      payload={"tool_use_id": f"t{i}", "duration_ms": 40, "output": output})
        if delegate:
            self.emit("chat", delegate, "squad-dispatcher", repo=repo, status="ok", headline="done", payload={"text": "done"})
        self.emit("chat", "squad-dispatcher", "user", repo=repo, status="ok", headline="ok", payload={"text": "answer"})
        self.emit("usage", "squad-dispatcher", "", repo=repo, model="claude-sonnet-5-5", headline="u",
                  payload={"in": 10, "cw": 100, "cr": 900, "out": 50, "units": units, "ctx": 5000, "source": "transcript"})


class MaskingAndContentTests(Base):
    def test_secrets_are_masked_before_anything_is_written(self):
        secret = "sk-abcdefghijklmnopqrstuvwx1234"
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline=f"use {secret}",
                  payload={"text": f"password=hunter2hunter2 token: ghp_abcdefghijklmnopqrstuv0123 Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.abcdefghij {secret}",
                           "output": "postgres://admin:s3cr3tpw@db/x"})
        raw = (self.d / "events.jsonl").read_text()
        for leaked in (secret, "hunter2hunter2", "ghp_abcdefghijklmnopqrstuv0123", "s3cr3tpw", "eyJhbGciOiJIUzI1NiJ9"):
            self.assertNotIn(leaked, raw)
        self.assertIn("[REDACTED", raw)

    def test_content_off_stores_no_prompts_replies_or_tool_arguments(self):
        os.environ["SQUAD_LOG_CONTENT"] = "0"
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="my private prompt", payload={"text": "my private prompt"})
        self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline="Bash: cat /secret/file", payload={"tool_use_id": "x"})
        self.emit("tool_done", "squad-dispatcher", "tools", repo="/r", headline="Bash", payload={"tool_use_id": "x", "output": "file contents"})
        raw = (self.d / "events.jsonl").read_text()
        for leaked in ("my private prompt", "/secret/file", "file contents"):
            self.assertNotIn(leaked, raw)
        evs = self.lines()
        self.assertEqual(evs[1]["headline"], "Bash")          # tool name only
        self.assertEqual(evs[0]["headline"], "[chat, 17 chars]")
        self.assertIn("turn", evs[0]["payload"])               # ledger linkage still works

    def test_long_fields_are_capped(self):
        self.emit("chat", "squad-dispatcher", "user", repo="/r", payload={"text": "x" * 9000})
        self.assertLessEqual(len(self.lines()[0]["payload"]["text"]), 4000)


class RotationTests(Base):
    def test_daily_rotation_and_retention(self):
        f = self.d / "events.jsonl"
        f.write_text('{"id":"old","ts":1,"type":"chat"}\n')
        yesterday = time.time() - 86400 * 1.2
        os.utime(f, (yesterday, yesterday))
        old_archive = self.d / "events-2000-01-01-1.jsonl"
        old_archive.write_text("{}\n")
        os.utime(old_archive, (time.time() - 30 * 86400,) * 2)
        self.emit("note", "squad-mcp", "", repo="/r", headline="today")
        archives = sorted(p.name for p in self.d.glob("events-*.jsonl"))
        self.assertTrue(any(a.startswith("events-") and "2000-01-01" not in a for a in archives))  # yesterday's file was archived
        self.assertFalse(old_archive.exists())                                                    # 30-day-old archive pruned (7-day default)
        self.assertEqual(len(self.lines()), 1)                                                    # fresh file holds only today's event
        files = [p.name for p in self.tel.log_files()]
        self.assertEqual(files[-1], "events.jsonl")


class ReducerTests(Base):
    def test_turn_lifecycle_and_usage_attribution_after_stop(self):
        self.a_turn(tools=4, units=12345)
        t = self.rows("SELECT * FROM turns")[0]
        self.assertEqual((t["status"], t["tools"], t["tools_inline"], t["delegations"]), ("ok", 4, 4, 0))
        self.assertAlmostEqual(t["units"], 12345)           # usage is emitted right AFTER the reply: still attributed
        self.assertEqual(t["ctx_max"], 5000)
        self.assertGreater(t["duration_s"], -1)

    def test_interrupted_turn_is_closed_by_the_next_prompt(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="a", payload={"text": "a"})
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="b", payload={"text": "b"})
        st = [r["status"] for r in self.rows("SELECT status FROM turns ORDER BY id")]
        self.assertEqual(st, ["interrupted", None])

    def test_delegation_creates_a_run_with_its_own_tools(self):
        self.a_turn(tools=3, delegate="researcher", fail=1)
        run = self.rows("SELECT * FROM runs WHERE agent='researcher'")[0]
        self.assertEqual((run["kind"], run["status"], run["tools"], run["tool_fail"]), ("agent", "ok", 3, 1))
        t = self.rows("SELECT * FROM turns")[0]
        self.assertEqual((t["delegations"], t["tools_inline"]), (1, 0))   # the specialist's tools are not the lead's inline work

    def test_worker_failover_and_blocks_and_provider_incidents(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        self.emit("worker_start", "squad-mcp", "core-implementer", repo="/r", model="glm-5.4", status="working", headline="w")
        self.emit("failover", "core-implementer", "core-implementer", repo="/r", model="claude-sonnet", status="warn", headline="glm quota -> claude")
        self.emit("worker_end", "core-implementer", "squad-mcp", repo="/r", model="claude-sonnet", status="ok", headline="exit=0")
        self.emit("tool_use", "adversarial-reviewer", "tools", repo="/r", status="blocked", headline="Write: src/x.py", payload={"reason": "read-only"})
        self.emit("provider", "squad-mcp", "", status="warn", headline="glm quota", payload={"provider": "glm", "seconds": 3600})
        self.emit("compact", "squad-dispatcher", "", repo="/r", headline="compacted", payload={"ctx_before": 450000})
        run = self.rows("SELECT * FROM runs WHERE kind='worker'")[0]
        self.assertEqual((run["failover"], run["status"], run["model"]), (1, "ok", "claude-sonnet"))
        kinds = sorted(r["kind"] for r in self.rows("SELECT kind FROM incidents"))
        self.assertEqual(kinds, ["blocked", "compact", "failover", "provider_down"])
        t = self.rows("SELECT * FROM turns")[0]
        self.assertEqual((t["blocked"], t["failovers"], t["compacts"]), (1, 1, 1))

    def test_rereads_and_repeated_failures_are_counted(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        for i in range(3):
            self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline="Read: src/a.py", payload={"tool_use_id": f"r{i}"})
        for i in range(3):
            self.emit("tool_done", "squad-dispatcher", "tools", repo="/r", status="fail", headline="Bash", payload={"tool_use_id": f"f{i}", "output": "boom"})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="r", payload={"text": "r"})
        t = self.rows("SELECT * FROM turns")[0]
        self.assertEqual((t["rereads"], t["repeat_fail"]), (2, 2))

    def test_test_outcomes_are_detected(self):
        for out, ok in (("== 12 passed in 1.2s ==", 1), ("2 failed, 10 passed in 3s", 0), ("Ran 5 tests in 0.1s\n\nOK", 1), ("Ran 5 tests in 0.1s\n\nFAILED (failures=2)", 0)):
            self.emit("tool_done", "squad-dispatcher", "tools", repo="/r", headline="Bash", payload={"tool_use_id": out[:4], "output": out})
        got = [r["ok"] for r in self.rows("SELECT ok FROM outcomes WHERE kind='tests' ORDER BY id")]
        self.assertEqual(got, [1, 0, 1, 0])

    def test_ledger_holds_no_content(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="TOPSECRET prompt", payload={"text": "TOPSECRET prompt"})
        self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline="Bash: cat TOPSECRET", payload={"tool_use_id": "x"})
        self.emit("tool_done", "squad-dispatcher", "tools", repo="/r", headline="Bash", payload={"tool_use_id": "x", "output": "TOPSECRET output"})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="TOPSECRET reply", payload={"text": "TOPSECRET reply"})
        raw = b"".join(p.read_bytes() for p in self.d.glob("metrics.db*"))
        self.assertNotIn(b"TOPSECRET", raw)

    def test_concurrent_processes_do_not_lose_or_corrupt_rows(self):
        code = ("import sys;sys.path.insert(0,%r);import telemetry as t;"
                "[t.emit_event('tool_use','squad-dispatcher','tools',repo='/r',headline='Bash: x %%d' %% i,payload={'tool_use_id':str(i)}) for i in range(25)]") % str(ROOT / "server")
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        env = {**os.environ, "SQUAD_TELEMETRY_DIR": str(self.d)}
        procs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(4)]
        for p in procs:
            self.assertEqual(p.wait(), 0)
        t = self.rows("SELECT tools FROM turns")[0]
        self.assertEqual(t["tools"], 100)
        self.assertEqual(self.rows("SELECT SUM(calls) c FROM tool_daily")[0]["c"], 100)


class FeedbackAndBackfillTests(Base):
    def test_feedback_links_to_turn_and_last_click_wins(self):
        self.a_turn()
        turn_id = [e for e in self.lines() if e["type"] == "chat" and e["to"] == "user"][0]["payload"]["turn"]
        self.assertTrue(self.met.add_feedback(turn_id, 1))
        self.assertTrue(self.met.add_feedback(turn_id, -1))
        self.assertEqual(self.met.feedback_map(), {turn_id: -1})
        self.assertFalse(self.met.add_feedback(9999, 1))

    def test_first_ingest_backfills_older_events_once(self):
        old = [{"id": "a", "ts": time.time() - 500, "type": "chat", "from": "user", "to": "squad-dispatcher", "repo": "r", "repo_path": "/r", "payload": {"text": "x"}},
               {"id": "b", "ts": time.time() - 490, "type": "chat", "from": "squad-dispatcher", "to": "user", "repo": "r", "repo_path": "/r", "payload": {"text": "y"}}]
        (self.d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in old))
        self.emit("chat", "user", "squad-dispatcher", repo="/r2", headline="live", payload={"text": "live"})  # first live event triggers the one-time replay
        self.assertEqual(self.rows("SELECT COUNT(*) c FROM turns")[0]["c"], 2)    # 1 replayed (closed) + 1 live (open)
        self.assertEqual(self.met.ensure_backfill(), 0)                           # idempotent
        self.assertEqual(self.rows("SELECT COUNT(*) c FROM turns")[0]["c"], 2)
        st = {r["repo_path"]: r["status"] for r in self.rows("SELECT repo_path, status FROM turns")}
        self.assertEqual(st["/r"], "ok")                                          # replay did not hijack/close the live turn of another repo
        self.assertIsNone(st["/r2"])


class ReportTests(Base):
    def test_report_numbers_and_findings(self):
        for _ in range(6):
            self.a_turn(tools=9, fail=3, output="done")               # lead does everything itself, repeated failures
        self.a_turn(tools=2, delegate="researcher")
        rep = self.rep.compute(days=7)
        ov = rep["overview"]
        self.assertEqual((ov["turns"], ov["turns_ok"]), (7, 7))
        self.assertEqual(rep["lead"]["inline_heavy_count"], 6)
        ids = {f["id"] for f in rep["findings"]}
        self.assertIn("inline-heavy", ids)
        self.assertIn("repeat-fail", ids)
        self.assertTrue(all(f["evidence"] and f["suggestion"] for f in rep["findings"]))
        text = self.rep.render(rep)
        self.assertIn("Findings:", text)
        self.assertIn("researcher", text)

    def test_gate_phase_turns_are_exempt_from_inline_heavy(self):
        for _ in range(6):
            self.a_turn(tools=9, output="12 passed in 1s")            # build/test gate loop: tests outcome inside the turn
        rep = self.rep.compute(days=7)
        self.assertEqual(rep["lead"]["inline_heavy_count"], 0)
        self.assertNotIn("inline-heavy", {f["id"] for f in rep["findings"]})
        for _ in range(6):
            self.a_turn(tools=30, output="12 passed in 1s")           # even a gate phase has a ceiling
        self.assertEqual(self.rep.compute(days=7)["lead"]["inline_heavy_count"], 6)

    def test_quiet_data_produces_no_noise(self):
        self.a_turn(tools=2)
        rep = self.rep.compute(days=7)
        self.assertEqual([f for f in rep["findings"] if f["severity"] in ("high", "medium")], [])

    def test_negative_feedback_finding(self):
        for _ in range(4):
            self.a_turn(tools=1)
        for e in [e for e in self.lines() if e["type"] == "chat" and e["to"] == "user"][:3]:
            self.met.add_feedback(e["payload"]["turn"], -1)
        self.assertIn("feedback", {f["id"] for f in self.rep.compute(7)["findings"]})

    def test_prune_removes_old_rows(self):
        self.a_turn()
        con = sqlite3.connect(str(self.d / "metrics.db"))
        con.execute("UPDATE turns SET start_ts=1"); con.commit(); con.close()
        self.assertGreaterEqual(self.met.prune(30), 1)
        self.assertEqual(self.rows("SELECT COUNT(*) c FROM turns")[0]["c"], 0)


if __name__ == "__main__":
    unittest.main()
