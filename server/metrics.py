#!/usr/bin/env python3
"""
Metrics ledger for claude-squad: a small, permanent, content-free SQLite database fed by the telemetry events.

Two logging layers
  * events.jsonl (telemetry.py)  detail log: tool rows, chat text, outputs. Short retention, secrets masked.
  * metrics.db   (this module)   one row per turn / agent run / worker run / incident / outcome. No prompts, no outputs,
                                 no file contents. Kept for months; this is what reports and the Metrics tab read.

The ledger is built by a stateful reducer (`ingest`) that telemetry.emit_event calls for every event, so every hook /
server process feeds it. Open turns and runs live in the database itself (end_ts IS NULL), which is what lets separate
short-lived hook processes cooperate. Stdlib only, WAL mode, never raises into the caller.

Vocabulary
  turn      one user prompt to a lead (squad-dispatcher / architect-lead) until its reply (Stop)
  run       one agent/worker/external-session execution (delegate->stop, worker_start->worker_end, ext_start->ext_end)
  incident  guardrail block, failover, provider up/down, compaction
  outcome   test run result, reviewer/QA verdict, user feedback
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import time
from typing import Any, Optional

SCHEMA_VERSION = 1
LEADS = ("squad-dispatcher", "architect-lead")
TEST_PATTERNS = [
    (re.compile(r"(\d+)\s+passed"), re.compile(r"(\d+)\s+failed")),                 # pytest
    (re.compile(r"Passed!.*?Passed:\s*(\d+)"), re.compile(r"Failed!.*?Failed:\s*(\d+)")),  # dotnet test
    (re.compile(r"Tests:\s+(?:\d+\s+failed,\s+)?(\d+)\s+passed"), re.compile(r"Tests:\s+(\d+)\s+failed")),  # jest / vitest
    (re.compile(r"Ran\s+(\d+)\s+tests?"), re.compile(r"FAILED\s+\((?:failures|errors)=(\d+)")),  # unittest
]
TEST_OK_UNITTEST = re.compile(r"^OK\b", re.M)


def db_path() -> pathlib.Path:
    base = os.environ.get("SQUAD_TELEMETRY_DIR") or str(pathlib.Path.home() / ".claude" / "squad-telemetry")
    return pathlib.Path(base) / "metrics.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY, repo TEXT, repo_path TEXT, lead TEXT, task TEXT,
  start_ts REAL, end_ts REAL, duration_s REAL, status TEXT,
  prompt_chars INTEGER DEFAULT 0, reply_chars INTEGER DEFAULT 0,
  tools INTEGER DEFAULT 0, tools_inline INTEGER DEFAULT 0, tool_fail INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0,
  delegations INTEGER DEFAULT 0, failovers INTEGER DEFAULT 0, compacts INTEGER DEFAULT 0,
  rereads INTEGER DEFAULT 0, repeat_fail INTEGER DEFAULT 0,
  units REAL DEFAULT 0, tok_in INTEGER DEFAULT 0, tok_cw INTEGER DEFAULT 0, tok_cr INTEGER DEFAULT 0, tok_out INTEGER DEFAULT 0,
  ctx_max INTEGER DEFAULT 0, scratch TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_turns_start ON turns(start_ts);
CREATE INDEX IF NOT EXISTS ix_turns_open ON turns(repo_path, end_ts);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, turn_id INTEGER, kind TEXT, agent TEXT, model TEXT, parent TEXT, repo TEXT, repo_path TEXT, task TEXT,
  start_ts REAL, end_ts REAL, duration_s REAL, status TEXT,
  tools INTEGER DEFAULT 0, tool_fail INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0,
  units REAL DEFAULT 0, tok_out INTEGER DEFAULT 0, failover INTEGER DEFAULT 0, provider TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_start ON runs(start_ts);
CREATE INDEX IF NOT EXISTS ix_runs_open ON runs(repo_path, agent, kind, end_ts);
CREATE TABLE IF NOT EXISTS tool_daily(
  day TEXT, repo TEXT, agent TEXT, tool TEXT,
  calls INTEGER DEFAULT 0, fails INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0, total_ms INTEGER DEFAULT 0,
  PRIMARY KEY(day, repo, agent, tool)
);
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY, ts REAL, repo TEXT, task TEXT, agent TEXT, model TEXT, source TEXT,
  tok_in INTEGER, tok_cw INTEGER, tok_cr INTEGER, tok_out INTEGER, tok_think INTEGER, units REAL, ctx INTEGER
);
CREATE INDEX IF NOT EXISTS ix_usage_ts ON usage(ts);
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY, ts REAL, kind TEXT, repo TEXT, agent TEXT, tool TEXT, value REAL, detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_inc_ts ON incidents(ts);
CREATE TABLE IF NOT EXISTS outcomes(
  id INTEGER PRIMARY KEY, ts REAL, kind TEXT, repo TEXT, task TEXT, agent TEXT, ok INTEGER, value REAL, detail TEXT
);
CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY, ts REAL, turn_id INTEGER, rating INTEGER, note TEXT
);
"""


def connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=2.5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    con.execute("PRAGMA busy_timeout=2500")
    con.executescript(SCHEMA)
    return con


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/").rstrip("/")


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _tool_name(headline: str) -> str:
    return (headline or "").split(":", 1)[0].strip()[:60] or "?"


def _parse_tests(output: str) -> Optional[tuple[bool, str]]:
    """(ok, detail) when the text looks like a test-runner summary, else None."""
    if not output:
        return None
    passed = failed = None
    for ok_rx, bad_rx in TEST_PATTERNS:
        a, b = ok_rx.search(output), bad_rx.search(output)
        if a or b:
            passed = int(a.group(1)) if a else 0
            failed = int(b.group(1)) if b else 0
            break
    if passed is None and TEST_OK_UNITTEST.search(output) and "Ran " in output:
        m = re.search(r"Ran\s+(\d+)\s+tests?", output)
        passed, failed = (int(m.group(1)) if m else 0), 0
    if passed is None:
        return None
    return failed == 0, f"{passed} passed, {failed} failed"


# --------------------------------------------------------------------------- reducer
def ingest(ev: dict[str, Any], backfill: bool = False) -> dict[str, Any]:
    """Fold one telemetry event into the ledger. Best-effort: never raises. Returns extra payload fields the caller
    should attach to the event (currently {"turn": <id>} on chat events, so the UI can link feedback to a turn)."""
    if os.environ.get("SQUAD_METRICS_DISABLED") == "1":
        return {}
    extras: dict[str, Any] = {}
    try:
        con = connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            if not backfill:  # remember when live feeding began, so a later backfill replays only OLDER events
                con.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('first_live_ts', ?)", (str(float(ev.get("ts") or time.time())),))
            extras = _reduce(con, ev) or {}
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            con.close()
    except Exception:
        return {}
    return extras


def _open_turn(con: sqlite3.Connection, repo_path: str) -> Optional[sqlite3.Row]:
    return con.execute("SELECT * FROM turns WHERE repo_path=? AND end_ts IS NULL ORDER BY start_ts DESC LIMIT 1", (repo_path,)).fetchone()


def _open_run(con: sqlite3.Connection, repo_path: str, agent: str, kind: Optional[str] = None) -> Optional[sqlite3.Row]:
    q = "SELECT * FROM runs WHERE repo_path=? AND agent=? AND end_ts IS NULL"
    args: list[Any] = [repo_path, agent]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    return con.execute(q + " ORDER BY start_ts DESC LIMIT 1", args).fetchone()


GRACE_S = 180  # usage is read from the transcript when the turn/run stops, i.e. just AFTER the close event


def _turn_for_usage(con: sqlite3.Connection, repo_path: str, ts: float) -> Optional[sqlite3.Row]:
    t = _open_turn(con, repo_path)
    if t:
        return t
    return con.execute("SELECT * FROM turns WHERE repo_path=? AND end_ts IS NOT NULL AND end_ts>=? ORDER BY end_ts DESC LIMIT 1",
                       (repo_path, ts - GRACE_S)).fetchone()


def _run_for_usage(con: sqlite3.Connection, repo_path: str, agent: str, ts: float) -> Optional[sqlite3.Row]:
    r = _open_run(con, repo_path, agent)
    if r:
        return r
    return con.execute("SELECT * FROM runs WHERE repo_path=? AND agent=? AND end_ts IS NOT NULL AND end_ts>=? ORDER BY end_ts DESC LIMIT 1",
                       (repo_path, agent, ts - GRACE_S)).fetchone()


def _close_turn(con: sqlite3.Connection, turn: sqlite3.Row, ts: float, status: str, reply_chars: int = 0) -> None:
    scratch = json.loads(turn["scratch"] or "{}")
    rereads = sum(max(0, n - 1) for n in (scratch.get("reads") or {}).values())
    repeat_fail = sum(max(0, n - 1) for n in (scratch.get("fails") or {}).values() if n >= 2)
    con.execute("UPDATE turns SET end_ts=?, duration_s=?, status=?, reply_chars=?, rereads=?, repeat_fail=?, scratch='{}' WHERE id=?",
                (ts, round(max(0.0, ts - turn["start_ts"]), 2), status, reply_chars, rereads, repeat_fail, turn["id"]))
    # runs still open inside an interrupted turn are interrupted too
    if status != "ok":
        con.execute("UPDATE runs SET end_ts=?, duration_s=?, status='interrupted' WHERE turn_id=? AND end_ts IS NULL", (ts, 0, turn["id"]))


def _close_run(con: sqlite3.Connection, run: sqlite3.Row, ts: float, status: str) -> None:
    con.execute("UPDATE runs SET end_ts=?, duration_s=?, status=? WHERE id=?", (ts, round(max(0.0, ts - run["start_ts"]), 2), status, run["id"]))


def _new_run(con: sqlite3.Connection, kind: str, agent: str, parent: str, ev: dict[str, Any], rp: str, turn: Optional[sqlite3.Row]) -> int:
    prev = _open_run(con, rp, agent, kind)
    if prev:
        _close_run(con, prev, ev["ts"], "interrupted")
    cur = con.execute(
        "INSERT INTO runs(turn_id,kind,agent,model,parent,repo,repo_path,task,start_ts) VALUES(?,?,?,?,?,?,?,?,?)",
        (turn["id"] if turn else None, kind, agent, ev.get("model") or "", parent, ev.get("repo") or "", rp, ev.get("task") or "", ev["ts"]))
    return int(cur.lastrowid)


def _reduce(con: sqlite3.Connection, ev: dict[str, Any]) -> Optional[dict[str, Any]]:
    typ = ev.get("type")
    ts = float(ev.get("ts") or time.time())
    ev = {**ev, "ts": ts}
    rp = _norm(ev.get("repo_path", ""))
    frm, to = ev.get("from") or "", ev.get("to") or ""
    payload = ev.get("payload") or {}
    repo = ev.get("repo") or ""
    turn = _open_turn(con, rp)
    extras: dict[str, Any] = {}

    if typ == "chat":
        if frm == "user" and to in LEADS:
            if turn:  # previous turn never got its Stop (Esc / crash): close it as interrupted
                _close_turn(con, turn, ts, "interrupted")
            cur = con.execute("INSERT INTO turns(repo,repo_path,lead,task,start_ts,prompt_chars) VALUES(?,?,?,?,?,?)",
                              (repo, rp, to, ev.get("task") or "", ts, len(str(payload.get("text") or ev.get("headline") or ""))))
            extras["turn"] = int(cur.lastrowid)
        elif to == "user" and frm in LEADS:
            if turn:
                _close_turn(con, turn, ts, "ok", len(str(payload.get("text") or ev.get("headline") or "")))
                extras["turn"] = int(turn["id"])
        elif to in LEADS and frm not in ("user",):  # SubagentStop: a delegated agent finished
            run = _open_run(con, rp, frm, "agent")
            if run:
                _close_run(con, run, ts, "ok")
        return extras

    if typ == "delegate":
        if turn:
            con.execute("UPDATE turns SET delegations=delegations+1 WHERE id=?", (turn["id"],))
        _new_run(con, "agent", to, frm, ev, rp, turn)
        return

    if typ == "worker_start":
        if turn:
            con.execute("UPDATE turns SET delegations=delegations+1 WHERE id=?", (turn["id"],))
        _new_run(con, "worker", to, "squad-mcp", ev, rp, turn)
        return

    if typ == "worker_end":
        run = _open_run(con, rp, frm, "worker")
        if run:
            con.execute("UPDATE runs SET model=COALESCE(NULLIF(?,''),model) WHERE id=?", (ev.get("model") or "", run["id"]))
            _close_run(con, run, ts, "ok" if ev.get("status") == "ok" else "fail")
        return

    if typ == "ext_start":
        _new_run(con, "external", frm, "", ev, rp, turn)
        return

    if typ == "ext_end":
        run = _open_run(con, rp, frm, "external")
        if run:
            _close_run(con, run, ts, "ok")
        return

    if typ == "failover":
        if turn:
            con.execute("UPDATE turns SET failovers=failovers+1 WHERE id=?", (turn["id"],))
        run = _open_run(con, rp, frm, "worker")
        if run:
            con.execute("UPDATE runs SET failover=1, reason=? WHERE id=?", ((ev.get("headline") or "")[:200], run["id"]))
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "failover", repo, frm, 1, (ev.get("headline") or "")[:200]))
        return

    if typ == "provider":
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "provider_down" if ev.get("status") == "warn" else "provider_up", repo, payload.get("provider", ""),
                     float(payload.get("seconds") or 0), (ev.get("headline") or "")[:200]))
        return

    if typ == "compact":
        if turn:
            con.execute("UPDATE turns SET compacts=compacts+1 WHERE id=?", (turn["id"],))
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "compact", repo, frm, float(payload.get("ctx_before") or 0), (ev.get("headline") or "")[:120]))
        return

    if typ == "usage":
        u = float(payload.get("units") or 0)
        con.execute("INSERT INTO usage(ts,repo,task,agent,model,source,tok_in,tok_cw,tok_cr,tok_out,tok_think,units,ctx) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, repo, ev.get("task") or "", frm, ev.get("model") or "", payload.get("source") or "",
                     int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                     int(payload.get("think") or 0), u, int(payload.get("ctx") or 0)))
        ut = _turn_for_usage(con, rp, ts)
        if ut:
            con.execute("UPDATE turns SET units=units+?, tok_in=tok_in+?, tok_cw=tok_cw+?, tok_cr=tok_cr+?, tok_out=tok_out+?, ctx_max=MAX(ctx_max,?) WHERE id=?",
                        (u, int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                         int(payload.get("ctx") or 0), ut["id"]))
        run = _run_for_usage(con, rp, frm, ts)
        if run:
            con.execute("UPDATE runs SET units=units+?, tok_out=tok_out+?, model=COALESCE(NULLIF(model,''),?) WHERE id=?",
                        (u, int(payload.get("out") or 0), ev.get("model") or "", run["id"]))
        return

    if typ == "tool_use":
        tool = _tool_name(ev.get("headline", ""))
        blocked = 1 if ev.get("status") == "blocked" else 0
        _tool_daily(con, ts, repo, frm, tool, calls=1, blocked=blocked)
        inline = 1 if frm in LEADS else 0
        if turn:
            scratch = json.loads(turn["scratch"] or "{}")
            if tool == "Read":
                reads = scratch.setdefault("reads", {})
                key = (ev.get("headline") or "")[:200]
                reads[key] = reads.get(key, 0) + 1
            con.execute("UPDATE turns SET tools=tools+1, tools_inline=tools_inline+?, blocked=blocked+?, scratch=? WHERE id=?",
                        (inline, blocked, json.dumps(scratch)[:20000], turn["id"]))
        run = _open_run(con, rp, frm)
        if run:
            con.execute("UPDATE runs SET tools=tools+1, blocked=blocked+? WHERE id=?", (blocked, run["id"]))
        if blocked:
            con.execute("INSERT INTO incidents(ts,kind,repo,agent,tool,value,detail) VALUES(?,?,?,?,?,?,?)",
                        (ts, "blocked", repo, frm, tool, 1, ((payload.get("reason") or ev.get("headline") or ""))[:200]))
        return

    if typ == "tool_done":
        tool = _tool_name(ev.get("headline", ""))
        failed = 1 if ev.get("status") == "fail" else 0
        ms = int(payload.get("duration_ms") or 0)
        _tool_daily(con, ts, repo, frm, tool, fails=failed, total_ms=ms)
        if turn and failed:
            scratch = json.loads(turn["scratch"] or "{}")
            fails = scratch.setdefault("fails", {})
            fails[tool] = fails.get(tool, 0) + 1
            con.execute("UPDATE turns SET tool_fail=tool_fail+1, scratch=? WHERE id=?", (json.dumps(scratch)[:20000], turn["id"]))
        run = _open_run(con, rp, frm)
        if run and failed:
            con.execute("UPDATE runs SET tool_fail=tool_fail+1 WHERE id=?", (run["id"],))
        if tool == "Bash":
            parsed = _parse_tests(str(payload.get("output") or ""))
            if parsed:
                con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                            (ts, "tests", repo, ev.get("task") or "", frm, 1 if parsed[0] else 0, 0, parsed[1]))
        return

    if typ == "result":
        m = re.search(r"verdict=(\w+)\s+tests\s+(\d+)/(\d+)", ev.get("headline") or "")
        if m:
            con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                        (ts, "qa_verdict", repo, ev.get("task") or "", frm, 1 if m.group(1) == "pass" else 0, float(m.group(2)), (ev.get("headline") or "")[:120]))
        else:
            con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                        (ts, "worker_result", repo, ev.get("task") or "", frm, 1 if ev.get("status") == "ok" else 0, 0, ""))
        return


def _tool_daily(con: sqlite3.Connection, ts: float, repo: str, agent: str, tool: str, calls: int = 0, fails: int = 0, blocked: int = 0, total_ms: int = 0) -> None:
    con.execute(
        "INSERT INTO tool_daily(day,repo,agent,tool,calls,fails,blocked,total_ms) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(day,repo,agent,tool) DO UPDATE SET calls=calls+excluded.calls, fails=fails+excluded.fails, "
        "blocked=blocked+excluded.blocked, total_ms=total_ms+excluded.total_ms",
        (_day(ts), repo, agent, tool, calls, fails, blocked, total_ms))


# --------------------------------------------------------------------------- feedback + maintenance
def add_feedback(turn_id: int, rating: int, note: str = "") -> bool:
    rating = 1 if rating > 0 else -1
    try:
        con = connect()
        try:
            exists = con.execute("SELECT 1 FROM turns WHERE id=?", (turn_id,)).fetchone()
            if not exists:
                return False
            con.execute("DELETE FROM feedback WHERE turn_id=?", (turn_id,))  # one rating per turn: last click wins
            con.execute("INSERT INTO feedback(ts,turn_id,rating,note) VALUES(?,?,?,?)", (time.time(), turn_id, rating, note[:300]))
            con.commit()
            return True
        finally:
            con.close()
    except Exception:
        return False


def feedback_map() -> dict[int, int]:
    try:
        con = connect()
        try:
            return {int(r["turn_id"]): int(r["rating"]) for r in con.execute("SELECT turn_id, rating FROM feedback")}
        finally:
            con.close()
    except Exception:
        return {}


def backfill(events_dir: pathlib.Path) -> int:
    """One-time replay of existing detail logs into an empty ledger (idempotent via meta flag)."""
    con = connect()
    try:
        if con.execute("SELECT value FROM meta WHERE key='backfilled'").fetchone():
            return 0
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('backfilled', ?)", (str(time.time()),))
        row = con.execute("SELECT value FROM meta WHERE key='first_live_ts'").fetchone()
        limit = float(row["value"]) if row else float("inf")
        con.commit()
    finally:
        con.close()
    files = sorted(events_dir.glob("events-*.jsonl")) + [events_dir / "events.prev.jsonl", events_dir / "events.jsonl"]
    n = 0
    for f in files:
        if not f.is_file():
            continue
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if float(ev.get("ts") or 0) >= limit:
                    continue  # already ingested live
                ingest(ev, backfill=True)
                n += 1
    return n


def prune(days: int) -> int:
    """Drop ledger rows older than `days` (default policy keeps months; the ledger holds no content)."""
    cutoff = time.time() - days * 86400
    con = connect()
    try:
        n = 0
        for table, col in (("turns", "start_ts"), ("runs", "start_ts"), ("usage", "ts"), ("incidents", "ts"), ("outcomes", "ts")):
            n += con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,)).rowcount
        con.execute("DELETE FROM tool_daily WHERE day < ?", (_day(cutoff),))
        con.execute("DELETE FROM feedback WHERE ts < ?", (cutoff,))
        con.commit()
        return n
    finally:
        con.close()
