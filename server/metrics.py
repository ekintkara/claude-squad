#!/usr/bin/env python3
"""
Metrics ledger for claude-squad: a small, permanent, content-free SQLite database fed by the telemetry events.

Two logging layers
  * events.jsonl (telemetry.py)  detail log: tool rows, chat text, outputs. Short retention, secrets masked.
  * metrics.db   (this module)   one row per turn / agent run / worker run / incident / outcome. No prompts, no outputs,
                                 no file contents, no commands. Kept for months; reports and the Metrics tab read it.

The ledger is built by a stateful reducer (`ingest`) that telemetry.emit_event calls for every event, so every hook /
server process feeds it. Open turns and runs live in the database itself (end_ts IS NULL), which is what lets separate
short-lived hook processes cooperate. Stdlib only, WAL mode, never raises into the caller.

Vocabulary
  turn      one user prompt to a lead (squad-dispatcher / architect-lead) until its reply (Stop); keyed by Claude session
  run       one agent/worker/external-session execution; keyed by agent_id (subagents), task slug (workers) or session (external)
            so parallel runs of the same agent do not close each other
  incident  guardrail block, failover, provider up/down, compaction
  outcome   test run result, reviewer/QA verdict, user feedback
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sqlite3
import time
from typing import Any, Optional

SCHEMA_VERSION = 2
LEADS = ("squad-dispatcher", "architect-lead")
STALE_RUN_S = 2 * 3600            # an open run older than this is considered lost (missing stop event)
STALE_TURN_OTHER_SESSION_S = 600  # open turn of ANOTHER session in the same repo older than this = orphaned by /clear etc.
GRACE_S = 180                     # usage is read from the transcript when a turn/run stops, i.e. just AFTER the close event
SCRATCH_MAX_KEYS = 150

TEST_PATTERNS = [
    (re.compile(r"(\d+)\s+passed"), re.compile(r"(\d+)\s+(?:failed|errors?)\b")),                       # pytest
    (re.compile(r"Passed!.*?Passed:\s*(\d+)"), re.compile(r"Failed!.*?Failed:\s*(\d+)")),                # dotnet test
    (re.compile(r"Tests:\s+(?:\d+\s+failed,\s+)?(\d+)\s+passed"), re.compile(r"Tests:\s+(\d+)\s+failed")),  # jest / vitest
]
UNITTEST_RAN = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+[\d.]+s")
UNITTEST_FAILED = re.compile(r"FAILED\s+\((?:failures|errors)=(\d+)")
RUNNER_SIGNATURE = re.compile(r"(?:passed|failed|errors?)\b.*\bin\s+[\d.]+\s*s|={3,}|Passed!|Failed!|Tests:\s|Ran\s+\d+\s+tests?")


def db_path() -> pathlib.Path:
    base = os.environ.get("SQUAD_TELEMETRY_DIR") or str(pathlib.Path.home() / ".claude" / "squad-telemetry")
    return pathlib.Path(base) / "metrics.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY, repo TEXT, repo_path TEXT, session TEXT DEFAULT '', lead TEXT, task TEXT,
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
  id INTEGER PRIMARY KEY, turn_id INTEGER, kind TEXT, agent TEXT, run_key TEXT DEFAULT '', model TEXT, parent TEXT, repo TEXT, repo_path TEXT, task TEXT,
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


def _migrate(con: sqlite3.Connection) -> None:
    """Ordered, idempotent schema upgrades (v1 -> v2: session on turns, run_key on runs)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(turns)")}
    if "session" not in cols:
        con.execute("ALTER TABLE turns ADD COLUMN session TEXT DEFAULT ''")
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    if "run_key" not in cols:
        con.execute("ALTER TABLE runs ADD COLUMN run_key TEXT DEFAULT ''")
    row = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    if not row or int(row[0]) < SCHEMA_VERSION:
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema', ?)", (str(SCHEMA_VERSION),))


def connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=2.5, isolation_level=None)  # autocommit: transactions are explicit
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    con.execute("PRAGMA busy_timeout=2500")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


# --------------------------------------------------------------------------- helpers
_ROOT_CACHE: dict[str, str] = {}


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/").rstrip("/")


def _repo_root(path: str) -> str:
    """Git toplevel of a cwd (the Bash tool changes cwd mid-turn; a subdirectory must not look like another repo)."""
    path = _norm(path)
    if not path:
        return ""
    if path in _ROOT_CACHE:
        return _ROOT_CACHE[path]
    cur = path
    root = path
    for _ in range(12):
        if os.path.exists(os.path.join(cur, ".git")) or os.path.isdir(os.path.join(cur, ".ai")):
            root = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    _ROOT_CACHE[path] = root
    return root


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _tool_name(headline: str) -> str:
    return (headline or "").split(":", 1)[0].strip()[:60] or "?"


def _scrub(text: str, limit: int = 80) -> str:
    """Free text that may reach the ledger (incident detail): no quoted/parenthesised segments (commands, paths, provider
    messages), masked, short. The ledger must stay content-free."""
    t = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`|\([^)]*\)", "", text or "")
    t = re.sub(r"\s+", " ", t).strip()[:limit]
    try:
        import telemetry  # type: ignore

        t = telemetry.redact_text(t)
    except Exception:
        pass
    return t


def _loads(s: Optional[str]) -> dict[str, Any]:
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _bump(d: dict[str, int], key: str) -> None:
    if key in d or len(d) < SCRATCH_MAX_KEYS:
        d[key] = d.get(key, 0) + 1


def _parse_tests(output: str) -> Optional[tuple[bool, str]]:
    """(ok, detail) when the text looks like a test-runner summary, else None."""
    if not output or not RUNNER_SIGNATURE.search(output):
        return None
    for ok_rx, bad_rx in TEST_PATTERNS:
        a = ok_rx.search(output)
        bads = bad_rx.findall(output)
        if a or bads:
            passed = int(a.group(1)) if a else 0
            failed = sum(int(x) for x in bads) if bads else 0
            return failed == 0, f"{passed} passed, {failed} failed"
    m = UNITTEST_RAN.search(output)
    if m:
        f = UNITTEST_FAILED.search(output)
        failed = int(f.group(1)) if f else 0
        return failed == 0, f"{m.group(1)} ran, {failed} failed"
    return None


# --------------------------------------------------------------------------- reducer
def ingest(ev: dict[str, Any], backfill: bool = False) -> dict[str, Any]:
    """Fold one telemetry event into the ledger. Never raises. Returns extra payload fields the caller should attach to
    the event (currently {"turn": <id>} on lead->user chat events, so the UI can link feedback to a turn).
    The very first ingest also imports the existing detail logs (one-time, inside the same write lock, so live events
    cannot interleave with the replay)."""
    if os.environ.get("SQUAD_METRICS_DISABLED") == "1":
        return {}
    extras: dict[str, Any] = {}
    try:
        con = connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            _backfill_locked(con, float(ev.get("ts") or time.time()))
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
        _count_error()
        return {}
    return extras


def _count_error() -> None:
    try:
        con = sqlite3.connect(str(db_path()), timeout=1.0)
        con.execute("INSERT INTO meta(key,value) VALUES('ingest_errors','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
        con.commit()
        con.close()
    except Exception:
        pass


def _backfill_locked(con: sqlite3.Connection, before_ts: float) -> int:
    """Replay the existing detail logs once (events older than `before_ts`) into a ledger that has never been fed."""
    if con.execute("SELECT 1 FROM meta WHERE key='backfilled'").fetchone():
        return 0
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('backfilled', ?)", (str(time.time()),))
    base = db_path().parent
    files = sorted(base.glob("events-*.jsonl"), key=lambda f: f.stat().st_mtime) + [base / "events.prev.jsonl", base / "events.jsonl"]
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
                if float(ev.get("ts") or 0) >= before_ts:
                    continue
                try:
                    _reduce(con, ev)
                    n += 1
                except Exception:
                    continue
    return n


def ensure_backfill() -> int:
    """Used by reports/UI so history is imported even before the first live event."""
    try:
        con = connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            n = _backfill_locked(con, time.time())
            con.execute("COMMIT")
            return n
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            return 0
        finally:
            con.close()
    except Exception:
        return 0


def _open_turn(con: sqlite3.Connection, repo_path: str, session: str) -> Optional[sqlite3.Row]:
    if session:
        row = con.execute("SELECT * FROM turns WHERE repo_path=? AND session=? AND end_ts IS NULL ORDER BY start_ts DESC LIMIT 1",
                          (repo_path, session)).fetchone()
        if row:
            return row
        return con.execute("SELECT * FROM turns WHERE repo_path=? AND session='' AND end_ts IS NULL ORDER BY start_ts DESC LIMIT 1", (repo_path,)).fetchone()
    return con.execute("SELECT * FROM turns WHERE repo_path=? AND end_ts IS NULL ORDER BY start_ts DESC LIMIT 1", (repo_path,)).fetchone()


def _turn_for_usage(con: sqlite3.Connection, repo_path: str, session: str, ts: float) -> Optional[sqlite3.Row]:
    t = _open_turn(con, repo_path, session)
    if t:
        return t
    q = "SELECT * FROM turns WHERE repo_path=? AND end_ts IS NOT NULL AND end_ts>=?"
    args: list[Any] = [repo_path, ts - GRACE_S]
    if session:
        q += " AND (session=? OR session='')"
        args.append(session)
    return con.execute(q + " ORDER BY end_ts DESC LIMIT 1", args).fetchone()


def _open_run(con: sqlite3.Connection, repo_path: str, agent: str, kind: Optional[str] = None, key: str = "", ts: float = 0.0) -> Optional[sqlite3.Row]:
    q = "SELECT * FROM runs WHERE repo_path=? AND agent=? AND end_ts IS NULL AND start_ts>=?"
    args: list[Any] = [repo_path, agent, (ts or time.time()) - STALE_RUN_S]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    if key:
        q += " AND run_key=?"
        args.append(key)
    return con.execute(q + " ORDER BY start_ts DESC LIMIT 1", args).fetchone()


def _run_for_usage(con: sqlite3.Connection, repo_path: str, agent: str, key: str, ts: float) -> Optional[sqlite3.Row]:
    r = _open_run(con, repo_path, agent, None, key, ts) or (_open_run(con, repo_path, agent, None, "", ts) if key else None)
    if r:
        return r
    return con.execute("SELECT * FROM runs WHERE repo_path=? AND agent=? AND end_ts IS NOT NULL AND end_ts>=? ORDER BY end_ts DESC LIMIT 1",
                       (repo_path, agent, ts - GRACE_S)).fetchone()


def _close_turn(con: sqlite3.Connection, turn: sqlite3.Row, ts: float, status: str, reply_chars: int = 0) -> None:
    scratch = _loads(turn["scratch"])
    rereads = sum(max(0, n - 1) for n in (scratch.get("reads") or {}).values())
    repeat_fail = sum(max(0, n - 1) for n in (scratch.get("fails") or {}).values() if n >= 2)
    con.execute("UPDATE turns SET end_ts=?, duration_s=?, status=?, reply_chars=?, rereads=?, repeat_fail=?, scratch='{}' WHERE id=?",
                (ts, round(max(0.0, ts - turn["start_ts"]), 2), status, reply_chars, rereads, repeat_fail, turn["id"]))
    # sub-agent / worker runs of this turn that never reported a stop are orphaned (external sessions may legitimately outlive a turn)
    con.execute("UPDATE runs SET end_ts=?, duration_s=?, status=? WHERE turn_id=? AND end_ts IS NULL AND kind IN ('agent','worker')",
                (ts, round(max(0.0, ts - turn["start_ts"]), 2), "orphaned" if status == "ok" else "interrupted", turn["id"]))


def _close_run(con: sqlite3.Connection, run: sqlite3.Row, ts: float, status: str) -> None:
    con.execute("UPDATE runs SET end_ts=?, duration_s=?, status=? WHERE id=?", (ts, round(max(0.0, ts - run["start_ts"]), 2), status, run["id"]))


def _new_run(con: sqlite3.Connection, kind: str, agent: str, parent: str, key: str, ev: dict[str, Any], rp: str, turn: Optional[sqlite3.Row]) -> int:
    con.execute("UPDATE runs SET end_ts=?, duration_s=0, status='interrupted' WHERE end_ts IS NULL AND start_ts<?",  # lost stop events
                (ev["ts"], ev["ts"] - STALE_RUN_S))
    if key:  # a re-start with the very same key replaces the previous run; siblings (parallel runs) are left alone
        prev = _open_run(con, rp, agent, kind, key, ev["ts"])
        if prev:
            _close_run(con, prev, ev["ts"], "interrupted")
    cur = con.execute(
        "INSERT INTO runs(turn_id,kind,agent,run_key,model,parent,repo,repo_path,task,start_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (turn["id"] if turn else None, kind, agent, key, ev.get("model") or "", parent, ev.get("repo") or "", rp, ev.get("task") or "", ev["ts"]))
    return int(cur.lastrowid)


def _agent_key(ev: dict[str, Any]) -> str:
    return str((ev.get("payload") or {}).get("agent_id") or "")


def _reduce(con: sqlite3.Connection, ev: dict[str, Any]) -> Optional[dict[str, Any]]:
    typ = ev.get("type")
    ts = float(ev.get("ts") or time.time())
    ev = {**ev, "ts": ts}
    rp = _repo_root(ev.get("repo_path", ""))
    ev["repo"] = (os.path.basename(rp) if rp else "") or ev.get("repo") or ""
    frm, to = ev.get("from") or "", ev.get("to") or ""
    payload = ev.get("payload") or {}
    repo = ev["repo"]
    session = str(ev.get("session") or "")
    turn = _open_turn(con, rp, session)
    extras: dict[str, Any] = {}

    if typ == "chat":
        if frm == "user" and to in LEADS:
            for stale in con.execute("SELECT * FROM turns WHERE repo_path=? AND end_ts IS NULL AND (session=? OR start_ts<?)",
                                     (rp, session, ts - STALE_TURN_OTHER_SESSION_S)).fetchall():
                _close_turn(con, stale, ts, "interrupted")   # same session never answered, or orphaned by /clear in another one
            cur = con.execute("INSERT INTO turns(repo,repo_path,session,lead,task,start_ts,prompt_chars) VALUES(?,?,?,?,?,?,?)",
                              (repo, rp, session, to, ev.get("task") or "", ts, len(str(payload.get("text") or ev.get("headline") or ""))))
            extras["turn"] = int(cur.lastrowid)
        elif to == "user" and frm in LEADS:
            if turn:
                _close_turn(con, turn, ts, "ok", len(str(payload.get("text") or ev.get("headline") or "")))
                extras["turn"] = int(turn["id"])
        elif to in LEADS and frm != "user":  # SubagentStop: a delegated agent finished
            key = _agent_key(ev)
            run = _open_run(con, rp, frm, "agent", key, ts) or _open_run(con, rp, frm, "agent", "", ts)
            if not run and key:
                # background agents stop AFTER the lead's turn closed and were swept to orphaned/interrupted: their stop is
                # the truth, so give the run its real end instead of leaving it as a fake failure
                run = con.execute("SELECT * FROM runs WHERE repo_path=? AND kind='agent' AND run_key=? AND status IN ('orphaned','interrupted') "
                                  "ORDER BY start_ts DESC LIMIT 1", (rp, key)).fetchone()
            if run:
                _close_run(con, run, ts, "ok")
        return extras

    if typ == "delegate":
        if turn:
            con.execute("UPDATE turns SET delegations=delegations+1 WHERE id=?", (turn["id"],))
        _new_run(con, "agent", to, frm, _agent_key(ev), ev, rp, turn)
        return extras

    if typ == "worker_start":
        if turn:
            con.execute("UPDATE turns SET delegations=delegations+1 WHERE id=?", (turn["id"],))
        _new_run(con, "worker", to, "squad-mcp", str(ev.get("task") or ""), ev, rp, turn)
        return extras

    if typ == "worker_end":
        run = _open_run(con, rp, frm, "worker", str(ev.get("task") or ""), ts) or _open_run(con, rp, frm, "worker", "", ts)
        if run:
            con.execute("UPDATE runs SET model=COALESCE(NULLIF(?,''),model) WHERE id=?", (ev.get("model") or "", run["id"]))
            _close_run(con, run, ts, "ok" if ev.get("status") == "ok" else "fail")
        return extras

    if typ == "ext_start":
        _new_run(con, "external", frm, "", str(payload.get("session") or ""), ev, rp, turn)
        return extras

    if typ == "ext_end":
        run = _open_run(con, rp, frm, "external", str(payload.get("session") or ""), ts) or _open_run(con, rp, frm, "external", "", ts)
        if run:
            _close_run(con, run, ts, "ok")
        return extras

    if typ == "failover":
        if turn:
            con.execute("UPDATE turns SET failovers=failovers+1 WHERE id=?", (turn["id"],))
        run = _open_run(con, rp, frm, "worker", str(ev.get("task") or ""), ts) or _open_run(con, rp, frm, "worker", "", ts)
        if run:
            con.execute("UPDATE runs SET failover=1, reason=? WHERE id=?", (_scrub(ev.get("headline") or ""), run["id"]))
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "failover", repo, frm, 1, _scrub(ev.get("headline") or "")))
        return extras

    if typ == "provider":
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "provider_down" if ev.get("status") == "warn" else "provider_up", repo, str(payload.get("provider", ""))[:30],
                     float(payload.get("seconds") or 0), str(payload.get("reason") or "")[:30]))
        return extras

    if typ == "compact":
        if turn:
            con.execute("UPDATE turns SET compacts=compacts+1 WHERE id=?", (turn["id"],))
        con.execute("INSERT INTO incidents(ts,kind,repo,agent,value,detail) VALUES(?,?,?,?,?,?)",
                    (ts, "compact", repo, frm, float(payload.get("ctx_before") or 0), "compact"))
        return extras

    if typ == "usage":
        u = float(payload.get("units") or 0)
        con.execute("INSERT INTO usage(ts,repo,task,agent,model,source,tok_in,tok_cw,tok_cr,tok_out,tok_think,units,ctx) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, repo, ev.get("task") or "", frm, ev.get("model") or "", payload.get("source") or "",
                     int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                     int(payload.get("think") or 0), u, int(payload.get("ctx") or 0)))
        ut = _turn_for_usage(con, rp, session, ts)
        if ut:
            con.execute("UPDATE turns SET units=units+?, tok_in=tok_in+?, tok_cw=tok_cw+?, tok_cr=tok_cr+?, tok_out=tok_out+?, ctx_max=MAX(ctx_max,?) WHERE id=?",
                        (u, int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                         int(payload.get("ctx") or 0), ut["id"]))
        run = _run_for_usage(con, rp, frm, _agent_key(ev), ts)
        if run:
            con.execute("UPDATE runs SET units=units+?, tok_out=tok_out+?, model=COALESCE(NULLIF(model,''),?) WHERE id=?",
                        (u, int(payload.get("out") or 0), ev.get("model") or "", run["id"]))
        return extras

    if typ == "tool_use":
        tool = _tool_name(ev.get("headline", ""))
        blocked = 1 if ev.get("status") == "blocked" else 0
        _tool_daily(con, ts, repo, frm, tool, calls=1, blocked=blocked)
        inline = 1 if frm in LEADS else 0
        if turn:
            scratch = _loads(turn["scratch"])
            if tool == "Read":
                reads = scratch.setdefault("reads", {})
                _bump(reads, hashlib.md5((ev.get("headline") or "").encode("utf-8", "replace")).hexdigest()[:12])  # a hash: no paths in the ledger
            con.execute("UPDATE turns SET tools=tools+1, tools_inline=tools_inline+?, blocked=blocked+?, scratch=? WHERE id=?",
                        (inline, blocked, json.dumps(scratch), turn["id"]))
        run = _open_run(con, rp, frm, None, _agent_key(ev), ts) or _open_run(con, rp, frm, None, "", ts)
        if run:
            con.execute("UPDATE runs SET tools=tools+1, blocked=blocked+? WHERE id=?", (blocked, run["id"]))
        if blocked:
            con.execute("INSERT INTO incidents(ts,kind,repo,agent,tool,value,detail) VALUES(?,?,?,?,?,?,?)",
                        (ts, "blocked", repo, frm, tool, 1, _scrub(str(payload.get("reason") or ""))))
        return extras

    if typ == "tool_done":
        tool = _tool_name(ev.get("headline", ""))
        failed = 1 if ev.get("status") == "fail" else 0
        ms = int(payload.get("duration_ms") or 0)
        _tool_daily(con, ts, repo, frm, tool, fails=failed, total_ms=ms)
        if turn and failed:
            scratch = _loads(turn["scratch"])
            _bump(scratch.setdefault("fails", {}), tool)
            con.execute("UPDATE turns SET tool_fail=tool_fail+1, scratch=? WHERE id=?", (json.dumps(scratch), turn["id"]))
        run = _open_run(con, rp, frm, None, _agent_key(ev), ts) or _open_run(con, rp, frm, None, "", ts)
        if run and failed:
            con.execute("UPDATE runs SET tool_fail=tool_fail+1 WHERE id=?", (run["id"],))
        if tool == "Bash":
            parsed = _parse_tests(str(payload.get("output") or ""))
            if parsed:
                con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                            (ts, "tests", repo, ev.get("task") or "", frm, 1 if parsed[0] else 0, 0, parsed[1]))
        return extras

    if typ == "result":
        m = re.search(r"verdict=(\w+)\s+tests\s+(\d+)/(\d+)", ev.get("headline") or "")
        if m:
            con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                        (ts, "qa_verdict", repo, ev.get("task") or "", frm, 1 if m.group(1) == "pass" else 0, float(m.group(2)), f"tests {m.group(2)}/{m.group(3)}"))
        else:
            con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                        (ts, "worker_result", repo, ev.get("task") or "", frm, 1 if ev.get("status") == "ok" else 0, 0, ""))
        return extras
    return extras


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
            if not con.execute("SELECT 1 FROM turns WHERE id=?", (turn_id,)).fetchone():
                return False
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM feedback WHERE turn_id=?", (turn_id,))  # one rating per turn: last click wins
            con.execute("INSERT INTO feedback(ts,turn_id,rating,note) VALUES(?,?,?,?)", (time.time(), turn_id, rating, ""))  # notes are not stored (content-free)
            con.execute("COMMIT")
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


def backfill(events_dir: pathlib.Path) -> int:  # kept for the CLI (--backfill): same one-time import, idempotent
    return ensure_backfill()


def ingest_errors() -> int:
    try:
        con = connect()
        try:
            row = con.execute("SELECT value FROM meta WHERE key='ingest_errors'").fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()
    except Exception:
        return 0


def prune(days: int) -> int:
    """Drop ledger rows older than `days` (the ledger holds no content; default policy keeps a year)."""
    days = max(1, int(days))
    cutoff = time.time() - days * 86400
    con = connect()
    try:
        n = 0
        con.execute("BEGIN IMMEDIATE")
        for table, col in (("turns", "start_ts"), ("runs", "start_ts"), ("usage", "ts"), ("incidents", "ts"), ("outcomes", "ts")):
            n += con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,)).rowcount
        con.execute("DELETE FROM tool_daily WHERE day < ?", (_day(cutoff),))
        con.execute("DELETE FROM feedback WHERE ts < ?", (cutoff,))
        con.execute("COMMIT")
        return n
    finally:
        con.close()
