#!/usr/bin/env python3
"""Regression tests for review findings on the logging policy and metrics ledger."""

import http.client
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


def fresh(env_extra=None):
    d = tempfile.mkdtemp(prefix="squad-hard-test-")
    os.environ["SQUAD_TELEMETRY_DIR"] = d
    for k in ("SQUAD_TELEMETRY_DISABLED", "SQUAD_METRICS_DISABLED", "SQUAD_LOG_CONTENT", "SQUAD_LOG_RETENTION_DAYS"):
        os.environ.pop(k, None)
    os.environ.update(env_extra or {})
    for m in ("telemetry", "metrics", "report", "usage", "ui_server"):
        sys.modules.pop(m, None)
    import telemetry, metrics, report  # noqa: F401
    return Path(d), telemetry, metrics, report


class Base(unittest.TestCase):
    def setUp(self):
        self.d, self.tel, self.met, self.rep = fresh()
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("SQUAD_TELEMETRY_DIR", "SQUAD_LOG_CONTENT")])

    def emit(self, *a, **k):
        self.tel.emit_event(*a, **k)

    def rows(self, sql, args=()):
        con = sqlite3.connect(str(self.d / "metrics.db"))
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


class RedactionTests(Base):
    LEAKY = {
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtn",
        "GITHUB_TOKEN=abcdef1234567890zzzz": "abcdef1234",
        "AZURE_CLIENT_SECRET=Abc~123456789xyzQWE": "Abc~1234",
        '{"password": "hunter2xyz"}': "hunter2xyz",
        '{"api_key": "abc123def456"}': "abc123def456",
        "//registry.npmjs.org/:_authToken=npm_abcdefghijklmnopqrst1234": "npm_abcdef",
        "Authorization: Basic dXNlcjpwYXNz": "dXNlcjpwYXNz",
        "AccountKey=abcdefABCDEF12345678901234567==;": "abcdefABCDEF",
        "PGPASSWORD=mysecretpass psql": "mysecretpass",
        "mysql -u root -pMySecret123": "MySecret123",
        "postgresql://admin:p@ssw0rd!@host/db": "p@ssw0rd",
        "docker login -u me -p dckr_pat_secretvalue": "secretvalue",
        "sk_live_abcdefghijklmnop1234": "abcdefghijkl",
        "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz'": "abcdefghijklmnopqrst",
    }

    def test_realistic_leaks_are_masked(self):
        leaked = [k for k, v in self.LEAKY.items() if v in self.tel.redact_text(k)]
        self.assertEqual(leaked, [])

    def test_dict_keys_that_name_secrets_are_masked(self):
        out = self.tel.redact_obj({"password": "hunter2xyz", "nested": {"api_key": "abc123def456"}, "ok": "hello"})
        self.assertNotIn("hunter2xyz", json.dumps(out))
        self.assertNotIn("abc123def456", json.dumps(out))
        self.assertEqual(out["ok"], "hello")

    def test_ordinary_text_is_not_damaged(self):
        s = "def tokenize(token_list): return tokens  # the password policy requires 12 chars"
        self.assertEqual(self.tel.redact_text(s), s)

    def test_huge_input_is_bounded(self):
        big = "password = " + "a" * 600000 + "-----BEGIN PRIVATE KEY-----" + "x" * 500000
        t0 = time.time()
        self.tel.redact_text(big)
        self.assertLess(time.time() - t0, 1.0)

    def test_redaction_happens_before_truncation(self):
        self.emit("chat", "squad-dispatcher", "user", repo="/r", payload={"text": "a" * 3990 + " token=SECRETSECRETSECRET1234"})
        raw = (self.d / "events.jsonl").read_text()
        self.assertNotIn("SECRETSECRET", raw)


class ContentOffTests(Base):
    def test_allowlist_blocks_unknown_payload_keys_and_blanks_headlines(self):
        os.environ["SQUAD_LOG_CONTENT"] = "0"
        self.emit("dispatch", "squad-dispatcher", "squad-mcp", repo="/r", headline="delegate_implementer",
                  payload={"instruction": "SECRET design xyz", "task_description": "SECRET", "slices": [{"instruction": "SECRET"}]})
        self.emit("ext_end", "external-claude", "", repo="/r", headline="SECRET final reply", payload={"text": "SECRET", "session": "ab"})
        self.emit("failover", "ui-specialist", "ui-specialist", repo="/r", model="m", status="warn", headline="gemini said SECRET stderr")
        self.emit("result", "core-implementer", "squad-dispatcher", repo="/r", headline="SECRET summary", payload={"changed_files": ["secret/path.py"]})
        raw = (self.d / "events.jsonl").read_text()
        self.assertNotIn("SECRET", raw)

    def test_ledger_is_not_skewed_by_content_off(self):
        os.environ["SQUAD_LOG_CONTENT"] = "0"
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="a prompt of some length", payload={"text": "a prompt of some length"})
        for path in ("a.py", "a.py", "b.py"):
            self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline=f"Read: {path}", payload={"tool_use_id": path + str(time.time())})
        self.emit("tool_done", "squad-dispatcher", "tools", repo="/r", headline="Bash", payload={"tool_use_id": "z", "output": "== 4 passed in 0.5s =="})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="a reply", payload={"text": "a reply"})
        t = self.rows("SELECT * FROM turns")[0]
        self.assertEqual((t["rereads"], t["prompt_chars"], t["reply_chars"]), (1, len("a prompt of some length"), len("a reply")))
        self.assertEqual(self.rows("SELECT ok FROM outcomes WHERE kind='tests'")[0]["ok"], 1)


class LedgerContentTests(Base):
    def test_incident_details_hold_no_commands_or_provider_text(self):
        self.emit("tool_use", "adversarial-reviewer", "tools", repo="/r", status="blocked", headline="Bash: rm -rf /secret",
                  payload={"reason": "GUARDRAIL BLOCKED: Persona 'adversarial-reviewer': 'rm' modifies the filesystem (rm -rf /secret) token=abc123abc123"})
        self.emit("failover", "ui-specialist", "ui-specialist", repo="/r", status="warn", headline="gemini quota ({\"error\":\"SECRET body\"}) -> Claude haiku")
        raw = b"".join(p.read_bytes() for p in self.d.glob("metrics.db*"))
        for leaked in (b"rm -rf /secret", b"SECRET body", b"abc123abc123"):
            self.assertNotIn(leaked, raw)

    def test_feedback_notes_are_not_stored(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="y", payload={"text": "y"})
        self.met.add_feedback(1, 1, "my private note")
        self.assertNotIn(b"my private note", b"".join(p.read_bytes() for p in self.d.glob("metrics.db*")))


class ReducerRobustnessTests(Base):
    def test_many_distinct_reads_do_not_wedge_the_turn(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        for i in range(500):
            self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline=f"Read: /very/long/path/to/feature{i}/index.tsx", payload={"tool_use_id": f"r{i}"})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="done", payload={"text": "done"})
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="next", payload={"text": "next"})
        st = [r["status"] for r in self.rows("SELECT status FROM turns ORDER BY id")]
        self.assertEqual(st, ["ok", None])                        # the first turn closed and the next one opened
        self.assertEqual(self.rows("SELECT tools FROM turns WHERE id=1")[0]["tools"], 500)
        self.assertEqual(self.met.ingest_errors(), 0)

    def test_parallel_runs_of_the_same_agent_do_not_close_each_other(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        for s in ("s1", "s2", "s3"):
            self.emit("worker_start", "squad-mcp", "core-implementer", repo="/r", task_slug=f"t--{s}", model="glm", status="working", headline="w")
        for s in ("s2", "s1", "s3"):
            self.emit("worker_end", "core-implementer", "squad-mcp", repo="/r", task_slug=f"t--{s}", model="glm", status="ok", headline="e")
        self.assertEqual([r["status"] for r in self.rows("SELECT status FROM runs ORDER BY id")], ["ok", "ok", "ok"])
        for aid in ("a1", "a2"):
            self.emit("delegate", "squad-dispatcher", "researcher", repo="/r", status="working", headline="d", payload={"agent_id": aid})
        self.emit("chat", "researcher", "squad-dispatcher", repo="/r", status="ok", headline="r", payload={"text": "r", "agent_id": "a2"})
        self.emit("chat", "researcher", "squad-dispatcher", repo="/r", status="ok", headline="r", payload={"text": "r", "agent_id": "a1"})
        self.assertEqual([r["status"] for r in self.rows("SELECT status FROM runs WHERE agent='researcher' ORDER BY id")], ["ok", "ok"])

    def test_two_sessions_in_one_repo_keep_separate_turns(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="a", payload={"text": "a"}, session="A")
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="b", payload={"text": "bb"}, session="B")
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="ra", payload={"text": "reply-a"}, session="A")
        turns = self.rows("SELECT session, status, reply_chars FROM turns ORDER BY id")
        self.assertEqual([(t["session"], t["status"]) for t in turns], [("A", "ok"), ("B", None)])
        self.assertEqual(turns[0]["reply_chars"], len("reply-a"))

    def test_cwd_subdirectory_maps_to_the_repo_root(self):
        root = Path(tempfile.mkdtemp())
        (root / ".git").mkdir()
        (root / "src" / "deep").mkdir(parents=True)
        self.emit("chat", "user", "squad-dispatcher", repo=str(root), headline="x", payload={"text": "x"})
        self.emit("tool_use", "squad-dispatcher", "tools", repo=str(root / "src" / "deep"), headline="Bash: ls", payload={"tool_use_id": "1"})
        self.emit("chat", "squad-dispatcher", "user", repo=str(root), status="ok", headline="y", payload={"text": "y"})
        t = self.rows("SELECT tools, status FROM turns")[0]
        self.assertEqual((t["tools"], t["status"]), (1, "ok"))

    def test_runs_left_open_when_the_turn_closes_are_orphaned(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        self.emit("delegate", "squad-dispatcher", "researcher", repo="/r", status="working", headline="d", payload={"agent_id": "z"})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="y", payload={"text": "y"})
        self.assertEqual(self.rows("SELECT status FROM runs")[0]["status"], "orphaned")

    def test_old_schema_is_migrated(self):
        db = self.d / "metrics.db"
        con = sqlite3.connect(str(db))
        con.executescript("CREATE TABLE turns(id INTEGER PRIMARY KEY, repo TEXT, repo_path TEXT, lead TEXT, task TEXT, start_ts REAL, end_ts REAL, duration_s REAL, status TEXT, prompt_chars INTEGER, reply_chars INTEGER, tools INTEGER, tools_inline INTEGER, tool_fail INTEGER, blocked INTEGER, delegations INTEGER, failovers INTEGER, compacts INTEGER, rereads INTEGER, repeat_fail INTEGER, units REAL, tok_in INTEGER, tok_cw INTEGER, tok_cr INTEGER, tok_out INTEGER, ctx_max INTEGER, scratch TEXT);"
                          "CREATE TABLE runs(id INTEGER PRIMARY KEY, turn_id INTEGER, kind TEXT, agent TEXT, model TEXT, parent TEXT, repo TEXT, repo_path TEXT, task TEXT, start_ts REAL, end_ts REAL, duration_s REAL, status TEXT, tools INTEGER, tool_fail INTEGER, blocked INTEGER, units REAL, tok_out INTEGER, failover INTEGER, provider TEXT, reason TEXT);")
        con.commit(); con.close()
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"}, session="S")
        self.assertEqual(self.rows("SELECT session FROM turns")[0]["session"], "S")
        self.assertEqual(self.met.ingest_errors(), 0)

    def test_test_outcome_parsing(self):
        P = self.met._parse_tests
        self.assertEqual(P("== 2 passed, 1 error in 0.3s =="), (False, "2 passed, 1 failed"))
        self.assertIsNone(P("we have 5 passed users in the database"))
        self.assertEqual(P("Ran 3 tests in 0.002s\n\nOK"), (True, "3 ran, 0 failed"))


class RotationRaceTests(Base):
    def test_concurrent_first_emits_after_midnight_lose_nothing(self):
        for _ in range(6):
            d, *_ = fresh()
            f = d / "events.jsonl"
            f.write_text("".join(json.dumps({"id": f"old{i}", "ts": 1, "type": "note"}) + "\n" for i in range(40)))
            y = time.time() - 86400 * 1.3
            os.utime(f, (y, y))
            code = ("import sys;sys.path.insert(0,%r);import telemetry as t;"
                    "[t.emit_event('note','x','',headline='e%%d' %% i) for i in range(3)]") % str(ROOT / "server")
            env = {**os.environ, "SQUAD_TELEMETRY_DIR": str(d), "SQUAD_METRICS_DISABLED": "1"}
            procs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(10)]
            for p in procs:
                self.assertEqual(p.wait(), 0)
            total = sum(len(p.read_text().splitlines()) for p in d.glob("events*.jsonl"))
            self.assertEqual(total, 40 + 30)


class ApiTests(Base):
    def setUp(self):
        super().setUp()
        import ui_server
        self.srv = ui_server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def post(self, body: bytes, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        h = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        h.update(headers or {})
        c.request("POST", "/api/feedback", body=body, headers=h)
        r = c.getresponse()
        return r.status, r.read()

    def test_feedback_validation(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        self.assertEqual(self.post(json.dumps({"turn": 1, "rating": 1}).encode())[0], 200)
        self.assertEqual(self.post(json.dumps({"turn": 1, "rating": 7}).encode())[0], 400)   # rating must be +-1
        self.assertEqual(self.post(b"{}")[0], 400)
        self.assertEqual(self.post(b"x" * 5000)[0], 413)
        self.assertEqual(self.post(b"{}", {"Content-Length": "-1"})[0], 413)
        self.assertEqual(self.post(b"{}", {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post(b"{}", {"Host": "rebind.example:80"})[0], 403)

    def test_metrics_endpoint_serialises(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        c.request("GET", "/api/metrics?days=7")
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn("overview", json.loads(r.read()))


class ReportMathTests(Base):
    def test_percentile_is_nearest_rank(self):
        P = self.rep._percentile
        self.assertEqual(P(list(range(1, 11)), 0.9), 9)
        self.assertEqual(P([1, 2], 0.5), 1)
        self.assertEqual(P([], 0.9), 0.0)

    def test_tool_totals_do_not_depend_on_display_limit(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/r", headline="x", payload={"text": "x"})
        for i in range(25):
            self.emit("tool_use", "squad-dispatcher", "tools", repo="/r", headline=f"Tool{i}: x", payload={"tool_use_id": str(i)})
        self.emit("chat", "squad-dispatcher", "user", repo="/r", status="ok", headline="y", payload={"text": "y"})
        rep = self.rep.compute(7)
        self.assertEqual(rep["quality"]["tool_calls"], 25)

    def test_open_runs_are_not_failures_and_feedback_is_repo_scoped(self):
        self.emit("chat", "user", "squad-dispatcher", repo="/a", headline="x", payload={"text": "x"})
        self.emit("delegate", "squad-dispatcher", "researcher", repo="/a", status="working", headline="d", payload={"agent_id": "q"})
        self.emit("chat", "squad-dispatcher", "user", repo="/a", status="ok", headline="y", payload={"text": "y"})
        self.emit("chat", "user", "squad-dispatcher", repo="/b", headline="x", payload={"text": "x"})
        self.emit("chat", "squad-dispatcher", "user", repo="/b", status="ok", headline="y", payload={"text": "y"})
        self.met.add_feedback(2, -1)
        rep_a = self.rep.compute(7, "a")
        self.assertEqual(rep_a["overview"]["feedback_down"], 0)     # the thumbs-down belongs to repo b
        self.assertEqual(self.rep.compute(7, "b")["overview"]["feedback_down"], 1)
        self.assertEqual(rep_a["agents"][0]["success_pct"], 0.0)    # orphaned run: unknown, not counted as success...
        self.assertEqual(rep_a["agents"][0]["fail"], 0)             # ...and not as a failure either


if __name__ == "__main__":
    unittest.main()
