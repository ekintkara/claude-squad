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
  outcome   test run result, reviewer/QA verdict, user feedback, item-level delivery events (CLI below)

Attribution (schema v3): runs / usage / outcomes carry item_id and phase (env SQUAD_ITEM / SQUAD_PHASE when the emitter
sets them, else the numeric prefix of the task slug: "2727-t1--a" -> item 2727). Every closed run carries a reason from
RUN_REASONS. Identical lifecycle events repeated within 1 s (double hooks, retried emits) are folded into one.

CLI
  python3 server/metrics.py --backfill                     import old detail logs once, then recompute ok/reason/item_id
                                                           of historical runs and outcomes from the worker exit codes
  python3 server/metrics.py --event KIND --item ID [--phase P] [--ok 0|1] [--value N] [--first-push] [--detail TEXT]
                                                           record an item-level outcome (item_start, plan_verdict,
                                                           review_verdict, pr_created, pipeline_result, item_done)
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
from typing import Any, Optional

SCHEMA_VERSION = 3
LEADS = ("squad-dispatcher", "architect-lead")
STALE_RUN_S = 2 * 3600            # an open run older than this is considered lost (missing stop event)
STALE_TURN_OTHER_SESSION_S = 600  # open turn of ANOTHER session in the same repo older than this = orphaned by /clear etc.
GRACE_S = 180                     # usage is read from the transcript when a turn/run stops, i.e. just AFTER the close event
SCRATCH_MAX_KEYS = 150
DEDUP_WINDOW_S = 1.0              # identical lifecycle events closer than this are one event
DEDUP_TYPES = {"worker_start", "worker_end", "result", "failover", "provider", "delegate", "ext_start", "ext_end", "compact",
               "dispatch", "contract", "session_start", "outcome"}  # chat: a repeated prompt is a real turn
RUN_REASONS = ("ok", "timeout", "stalled", "failed", "quota", "auth", "orphaned", "interrupted")
ITEM_KINDS = ("item_start", "plan_verdict", "review_verdict", "pr_created", "pipeline_result", "item_done")
COLD_CACHE_MIN_CW = 50000         # a lead call writing at least this much cache after an idle gap = cold-cache rebuild
RESULT_RUN_WINDOW_S = 300         # a worker `result` belongs to the worker run of the same task that ended this recently
_ITEM_RX = re.compile(r"^(?:ab[-#]?)?(\d{3,})(?=[-_.]|$)", re.I)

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
CREATE TABLE IF NOT EXISTS recent_events(fp TEXT PRIMARY KEY, ts REAL);
"""

V3_COLUMNS = {  # table -> [(column, ddl)]  (v2 -> v3: item / phase attribution, closing reasons, idle-cost bucket)
    "runs": [("item_id", "TEXT DEFAULT ''"), ("phase", "TEXT DEFAULT ''")],
    "usage": [("item_id", "TEXT DEFAULT ''"), ("phase", "TEXT DEFAULT ''"), ("reason", "TEXT DEFAULT ''"),
              ("session", "TEXT DEFAULT ''"), ("run_key", "TEXT DEFAULT ''")],
    "outcomes": [("item_id", "TEXT DEFAULT ''"), ("phase", "TEXT DEFAULT ''"), ("reason", "TEXT DEFAULT ''"),
                 ("first_push", "INTEGER DEFAULT 0")],
}


def _migrate(con: sqlite3.Connection) -> None:
    """Ordered, idempotent schema upgrades (v1 -> v2: session on turns, run_key on runs)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(turns)")}
    if "session" not in cols:
        con.execute("ALTER TABLE turns ADD COLUMN session TEXT DEFAULT ''")
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    if "run_key" not in cols:
        con.execute("ALTER TABLE runs ADD COLUMN run_key TEXT DEFAULT ''")
    for table, columns in V3_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, ddl in columns:
            if col not in have:
                try:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError:  # another process added it between PRAGMA and ALTER
                    pass
    for ddl in ("CREATE INDEX IF NOT EXISTS ix_runs_item ON runs(item_id)", "CREATE INDEX IF NOT EXISTS ix_out_item ON outcomes(item_id)",
                "CREATE INDEX IF NOT EXISTS ix_usage_item ON usage(item_id)", "CREATE INDEX IF NOT EXISTS ix_runs_key ON runs(run_key)"):
        con.execute(ddl)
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


def item_of(task: str, explicit: str = "") -> str:
    """Work-item id: explicit value (SQUAD_ITEM) wins, else the numeric slug prefix ("2727-t1--a" -> "2727")."""
    explicit = str(explicit or "").strip()
    if explicit:
        m = re.fullmatch(r"(?:ab[-#]?)?(\d+)", explicit, re.I)
        return m.group(1) if m else re.sub(r"[^\w.-]", "", explicit)[:40]
    m = _ITEM_RX.match(str(task or ""))
    return m.group(1) if m else ""


def _phase(v: Any) -> str:
    return re.sub(r"[^\w.-]", "", str(v or ""))[:30]


def _exit_code(ev: dict[str, Any]) -> Optional[int]:
    p = ev.get("payload") or {}
    for k in ("exit", "exit_code", "returncode", "rc"):
        v = p.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    m = re.search(r"\bexit[=: ](-?\d+)", str(ev.get("headline") or ""))
    return int(m.group(1)) if m else None


def classify_reason(text: str, exit_code: Optional[int] = None, timed_out: bool = False) -> str:
    """Failure text / exit code -> one of RUN_REASONS (never 'ok')."""
    t = (text or "").lower()
    if timed_out or exit_code == 124:
        return "timeout"
    if re.search(r"quota|rate[ _-]?limit|resource_exhausted|\b429\b|too many requests", t):
        return "quota"
    if re.search(r"\bauth(?:entication|orization)?\b(?:\s+(?:failed|error|required))?|unauthori[sz]ed|forbidden"
                 r"|\b(?:http|status|code|error)[ :=]*40[13]\b|\b40[13] (?:unauthori[sz]ed|forbidden)"
                 r"|refresh token|not logged in|login required|invalid api key", t):
        return "auth"
    if "stall" in t:
        return "stalled"
    if re.search(r"timed? ?out|timeout", t):
        return "timeout"
    if "interrupt" in t:
        return "interrupted"
    return "failed"


def worker_outcome(ev: dict[str, Any]) -> tuple[str, str]:
    """(status, reason) of a worker_end event. A worker is ok only when it says ok AND exited 0 AND did not time out:
    the exit code is the truth, a parsed 'done' in stdout is not."""
    p = ev.get("payload") or {}
    rc = _exit_code(ev)
    timed_out = bool(p.get("timed_out"))
    if ev.get("status") == "ok" and rc in (None, 0) and not timed_out:
        return "ok", "ok"
    text = f"{ev.get('headline') or ''} {str(p.get('stderr_tail') or '')[:600]}"
    return "fail", classify_reason(text, rc, timed_out)


def _status_reason(status: str) -> str:
    return {"ok": "ok", "fail": "failed", "orphaned": "orphaned", "interrupted": "interrupted"}.get(status or "", "failed")


def _fingerprint(ev: dict[str, Any]) -> str:
    key = [ev.get(k) for k in ("type", "from", "to", "task", "session", "status", "headline", "model")]
    key.append(json.dumps(ev.get("payload") or {}, sort_keys=True, default=str))
    return hashlib.sha1(json.dumps(key, default=str).encode("utf-8", "replace")).hexdigest()


def _is_duplicate(con: sqlite3.Connection, ev: dict[str, Any], ts: float) -> bool:
    if ev.get("type") not in DEDUP_TYPES:
        return False  # tool rows: parallel identical calls are real work, they carry their own ids
    fp = _fingerprint(ev)
    row = con.execute("SELECT ts FROM recent_events WHERE fp=?", (fp,)).fetchone()
    if row and abs(ts - float(row[0])) <= DEDUP_WINDOW_S:
        return True
    con.execute("INSERT OR REPLACE INTO recent_events(fp, ts) VALUES(?,?)", (fp, ts))
    if int(ts) % 50 == 0:
        con.execute("DELETE FROM recent_events WHERE ts < ?", (ts - 600,))
    return False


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


def _open_run(con: sqlite3.Connection, repo_path: str, agent: str, kind: Optional[str] = None, key: str = "", ts: float = 0.0,
              unkeyed: bool = False) -> Optional[sqlite3.Row]:
    """Newest open run of `agent`. `key` restricts to that run_key; `unkeyed` restricts to runs started without a key
    (legacy starts), so a fallback can never pick a keyed sibling."""
    q = "SELECT * FROM runs WHERE repo_path=? AND agent=? AND end_ts IS NULL AND start_ts>=?"
    args: list[Any] = [repo_path, agent, (ts or time.time()) - STALE_RUN_S]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    if unkeyed:
        q += " AND IFNULL(run_key,'')=''"
    elif key:
        q += " AND run_key=?"
        args.append(key)
    return con.execute(q + " ORDER BY start_ts DESC LIMIT 1", args).fetchone()


def _run_for_usage(con: sqlite3.Connection, repo_path: str, agent: str, key: str, ts: float) -> Optional[sqlite3.Row]:
    if key:  # agent_id (subagent transcript) or task slug (worker): exact, even long after the run closed
        r = con.execute("SELECT * FROM runs WHERE run_key=? AND agent=? AND start_ts<=? AND start_ts>=? ORDER BY start_ts DESC LIMIT 1",
                        (key, agent, ts + 1, ts - 3 * STALE_RUN_S)).fetchone()
        if r:
            return r
    r = _open_run(con, repo_path, agent, None, key, ts) or (_open_run(con, repo_path, agent, None, "", ts, unkeyed=True) if key else None)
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
    swept = "orphaned" if status == "ok" else "interrupted"
    con.execute("UPDATE runs SET end_ts=?, duration_s=?, status=?, reason=? WHERE turn_id=? AND end_ts IS NULL AND kind IN ('agent','worker')",
                (ts, round(max(0.0, ts - turn["start_ts"]), 2), swept, swept, turn["id"]))


def _close_run(con: sqlite3.Connection, run: sqlite3.Row, ts: float, status: str, reason: str = "") -> None:
    con.execute("UPDATE runs SET end_ts=?, duration_s=?, status=?, reason=? WHERE id=?",
                (ts, round(max(0.0, ts - run["start_ts"]), 2), status, reason or _status_reason(status), run["id"]))


def _new_run(con: sqlite3.Connection, kind: str, agent: str, parent: str, key: str, ev: dict[str, Any], rp: str, turn: Optional[sqlite3.Row]) -> int:
    con.execute("UPDATE runs SET end_ts=?, duration_s=0, status='interrupted', reason='stalled' WHERE end_ts IS NULL AND start_ts<?",  # lost stop events
                (ev["ts"], ev["ts"] - STALE_RUN_S))
    if key:  # a re-start with the very same key replaces the previous run; siblings (parallel runs) are left alone
        prev = _open_run(con, rp, agent, kind, key, ev["ts"])
        if prev:
            _close_run(con, prev, ev["ts"], "interrupted")
    cur = con.execute(
        "INSERT INTO runs(turn_id,kind,agent,run_key,model,parent,repo,repo_path,task,start_ts,item_id,phase) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (turn["id"] if turn else None, kind, agent, key, ev.get("model") or "", parent, ev.get("repo") or "", rp, ev.get("task") or "", ev["ts"],
         ev.get("_item", ""), ev.get("_phase", "")))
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
    if _is_duplicate(con, ev, ts):
        return {"_duplicate": True}
    ev["_item"] = item_of(str(ev.get("task") or ""), str(ev.get("item") or payload.get("item") or ""))
    ev["_phase"] = _phase(ev.get("phase") or payload.get("phase") or "")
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
            if key:
                # keyed stop: only that run. Background agents stop AFTER the lead's turn closed and were swept to
                # orphaned/interrupted: their stop is the truth. Never fall back to another open run of the same agent
                # type (parallel spawns): that closed a sibling as ok and left the real run orphaned.
                run = _open_run(con, rp, frm, "agent", key, ts) or con.execute(
                    "SELECT * FROM runs WHERE kind='agent' AND run_key=? AND status IN ('orphaned','interrupted') ORDER BY start_ts DESC LIMIT 1",
                    (key,)).fetchone() or _open_run(con, rp, frm, "agent", "", ts, unkeyed=True)  # start ingested without agent_id
            else:
                run = _open_run(con, rp, frm, "agent", "", ts)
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
        key = str(ev.get("task") or "")
        run = _open_run(con, rp, frm, "worker", key, ts)
        if not run and not (key and con.execute("SELECT 1 FROM runs WHERE kind='worker' AND agent=? AND run_key=? AND start_ts>=?",
                                                 (frm, key, ts - STALE_RUN_S)).fetchone()):
            run = _open_run(con, rp, frm, "worker", "", ts, unkeyed=True)  # unkeyed legacy start only: never close a sibling slice's run
        if run:
            status, reason = worker_outcome(ev)
            con.execute("UPDATE runs SET model=COALESCE(NULLIF(?,''),model) WHERE id=?", (ev.get("model") or "", run["id"]))
            _close_run(con, run, ts, status, reason)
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
            con.execute("UPDATE runs SET failover=1, reason=? WHERE id=?", (classify_reason(ev.get("headline") or ""), run["id"]))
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
        run_key = _agent_key(ev) or str(ev.get("task") or "")
        run = _run_for_usage(con, rp, frm, run_key, ts)
        item, phase = ev["_item"], ev["_phase"]
        if run is not None:
            item = item or (run["item_id"] or "")
            phase = phase or (run["phase"] or "")
        con.execute("INSERT INTO usage(ts,repo,task,agent,model,source,tok_in,tok_cw,tok_cr,tok_out,tok_think,units,ctx,item_id,phase,reason,session,run_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, repo, ev.get("task") or "", frm, ev.get("model") or "", payload.get("source") or "",
                     int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                     int(payload.get("think") or 0), u, int(payload.get("ctx") or 0), item, phase,
                     _idle_reason(con, repo, frm, session, ts, payload), session, run_key))
        ut = _turn_for_usage(con, rp, session, ts)
        if ut:
            con.execute("UPDATE turns SET units=units+?, tok_in=tok_in+?, tok_cw=tok_cw+?, tok_cr=tok_cr+?, tok_out=tok_out+?, ctx_max=MAX(ctx_max,?) WHERE id=?",
                        (u, int(payload.get("in") or 0), int(payload.get("cw") or 0), int(payload.get("cr") or 0), int(payload.get("out") or 0),
                         int(payload.get("ctx") or 0), ut["id"]))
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
                con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail,item_id,phase,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (ts, "tests", repo, ev.get("task") or "", frm, 1 if parsed[0] else 0, 0, parsed[1], ev["_item"], ev["_phase"],
                             "ok" if parsed[0] else "failed"))
        return extras

    if typ == "result":
        kind, ok, value, detail, reason = result_outcome(con, ev, rp, ts)
        con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail,item_id,phase,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, kind, repo, ev.get("task") or "", frm, ok, value, detail, ev["_item"], ev["_phase"], reason))
        return extras

    if typ == "outcome":  # item-level delivery event (metrics.py --event ...)
        kind = str(payload.get("kind") or "")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", kind):
            return extras
        ok = payload.get("ok")
        ok = None if ok is None or ok == "" else (1 if str(ok).lower() in ("1", "true", "yes", "pass", "ok") else 0)
        try:
            value = float(payload.get("value") or 0)
        except (TypeError, ValueError):
            value = 0.0
        reason = "" if ok is None else ("ok" if ok else (str(payload.get("reason") or "") if payload.get("reason") in RUN_REASONS else "failed"))
        con.execute("INSERT INTO outcomes(ts,kind,repo,task,agent,ok,value,detail,item_id,phase,reason,first_push) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, kind, repo, ev.get("task") or "", frm, ok, value, _scrub(str(payload.get("detail") or "")), ev["_item"], ev["_phase"],
                     reason, 1 if payload.get("first_push") else 0))
        return extras
    return extras


def _correlated_worker_run(con: sqlite3.Connection, agent: str, task: str, rp: str, ts: float) -> Optional[sqlite3.Row]:
    """The worker run a `result` event reports on: same agent, same task (or one of its "<task>--<slice>" slices),
    ended just before. Closest end time wins (parallel slices of one wave end at different moments)."""
    if not task:
        return None
    return con.execute(
        "SELECT * FROM runs WHERE kind='worker' AND agent=? AND repo_path=? AND end_ts IS NOT NULL AND end_ts BETWEEN ? AND ? "
        "AND (run_key=? OR substr(run_key,1,?)=?) ORDER BY ABS(end_ts-?) LIMIT 1",
        (agent, rp, ts - RESULT_RUN_WINDOW_S, ts + 5, task, len(task) + 2, task + "--", ts)).fetchone()


def result_outcome(con: sqlite3.Connection, ev: dict[str, Any], rp: str, ts: float) -> tuple[str, int, float, str, str]:
    """(kind, ok, value, detail, reason) of a worker `result` event. A result whose worker run failed (non-zero exit,
    timeout, quota, auth) is never ok, whatever the parsed output says."""
    m = re.search(r"verdict=(\w+)\s+tests\s+(\d+)/(\d+)", ev.get("headline") or "")
    if m:
        kind, ok, value, detail = "qa_verdict", 1 if m.group(1) == "pass" else 0, float(m.group(2)), f"tests {m.group(2)}/{m.group(3)}"
    else:
        kind, ok, value, detail = "worker_result", 1 if ev.get("status") == "ok" else 0, 0.0, ""
    reason = "ok" if ok else "failed"
    run = _correlated_worker_run(con, str(ev.get("from") or ""), str(ev.get("task") or ""), rp, ts)
    if run is not None and run["status"] not in ("ok", None):
        ok, reason = 0, (run["reason"] if run["reason"] in RUN_REASONS and run["reason"] != "ok" else "failed")
    return kind, ok, value, detail, reason


def cache_ttl_s() -> float:
    try:
        return max(60.0, float(os.environ.get("SQUAD_CACHE_TTL_S") or 300))
    except ValueError:
        return 300.0


def _idle_reason(con: sqlite3.Connection, repo: str, agent: str, session: str, ts: float, payload: dict[str, Any]) -> str:
    """Idle-cost bucket of a usage record: 'away_summary' (tagged by the hook: the recap Claude Code writes while the
    user is away) or 'cold_cache' (a lead call that rewrites a big cache after the prompt-cache TTL expired)."""
    if payload.get("idle") == "away_summary":
        return "away_summary"
    cw = int(payload.get("cw") or 0)
    if agent not in LEADS or payload.get("agent_id") or cw < COLD_CACHE_MIN_CW:  # a lead running as a subagent is real work  # usage records aggregate a Stop's calls, so cr may dominate
        return ""
    row = con.execute("SELECT MAX(ts) FROM usage WHERE repo=? AND agent=? AND session=? AND IFNULL(run_key,'')=IFNULL(task,'') AND ts<? AND ts>=?",
                      (repo, agent, session, ts, ts - 86400)).fetchone()
    prev = row[0] if row else None
    return "cold_cache" if prev is not None and ts - float(prev) > cache_ttl_s() else ""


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
        con.execute("DELETE FROM recent_events WHERE ts < ?", (time.time() - 3600,))
        con.execute("COMMIT")
        return n
    finally:
        con.close()


# --------------------------------------------------------------------------- item outcomes + history repair (CLI)
def record_outcome(kind: str, item: str, phase: str = "", ok: Optional[int] = None, value: float = 0.0, detail: str = "",
                   first_push: bool = False, repo: str = "", agent: str = "", task: str = "") -> bool:
    """Record one item-level outcome as an `outcome` event through telemetry.emit_event, so it lands in the ledger AND in
    the detail log (a ledger rebuilt from the logs keeps it). Returns False when the kind/item is invalid, telemetry is
    disabled or the ledger did not take the row."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", kind or "") or not item_of("", item):
        return False
    root = _repo_root(repo or os.getcwd()) or _norm(repo or os.getcwd())
    sender = agent or os.environ.get("SQUAD_ACTIVE_PERSONA") or "cli"
    since = time.time() - 1.0
    try:
        import telemetry  # type: ignore

        telemetry.emit_event("outcome", sender, "", repo=root, task_slug=task, status="info", headline=kind,
                             payload={"kind": kind, "ok": ok, "value": value, "detail": _scrub(detail), "first_push": bool(first_push)},
                             session="", item=item, phase=phase)
        con = connect()
        try:
            return con.execute("SELECT 1 FROM outcomes WHERE kind=? AND agent=? AND ts>=? LIMIT 1", (kind, sender, since)).fetchone() is not None
        finally:
            con.close()
    except Exception:
        return False


def _event_files(base: pathlib.Path) -> list[pathlib.Path]:
    files = sorted(base.glob("events-*.jsonl"), key=lambda f: f.stat().st_mtime) + [base / "events.prev.jsonl", base / "events.jsonl"]
    return [f for f in files if f.is_file()]


def recompute_history(events_dir: Optional[pathlib.Path] = None) -> dict[str, int]:
    """Repair the ledger written by older versions: worker runs get ok/reason from the exit code in the retained detail
    logs, results of failed worker runs stop counting as ok, every closed run gets a reason from RUN_REASONS and
    item_id is filled from the task slug. Idempotent."""
    base = events_dir or db_path().parent
    stats = {"worker_runs": 0, "agent_runs": 0, "results": 0, "reasons": 0, "items": 0, "idle": 0}
    evs: list[dict[str, Any]] = []
    for f in _event_files(base):
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"worker_end"' not in line and '"result"' not in line and '"chat"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("type") == "chat" and ev.get("from") in LEADS and ev.get("to") == ev.get("from"):
                    ev["_recap"] = True
                    evs.append(ev)
                elif ev.get("type") in ("worker_end", "result") or (
                        ev.get("type") == "chat" and ev.get("to") in LEADS and ev.get("from") not in ("user", ev.get("to"))
                        and (ev.get("payload") or {}).get("agent_id")):
                    evs.append(ev)
    evs.sort(key=lambda e: float(e.get("ts") or 0))
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        for ev in evs:
            if ev.get("_recap"):  # lead -> itself = Claude Code's away recap (a fork of the lead): its usage is idle cost
                ts = float(ev.get("ts") or 0)
                stats["idle"] += con.execute("UPDATE usage SET reason='away_summary' WHERE agent=? AND ts BETWEEN ? AND ? AND IFNULL(reason,'')=''",
                                             (ev.get("from") or "", ts - 3, ts + 3)).rowcount
                continue
            if ev["type"] == "chat":  # SubagentStop of a run that an older reducer left orphaned (or closed on a sibling)
                ts = float(ev.get("ts") or 0)
                stats["agent_runs"] += con.execute(
                    "UPDATE runs SET status='ok', reason='ok', end_ts=?, duration_s=ROUND(MAX(0, ?-start_ts), 2) "
                    "WHERE kind='agent' AND run_key=? AND start_ts<=? AND status IN ('orphaned','interrupted')",
                    (ts, ts, str(ev["payload"]["agent_id"]), ts)).rowcount
                continue
            if ev["type"] != "worker_end":
                continue
            status, reason = worker_outcome(ev)
            ts = float(ev.get("ts") or 0)
            stats["worker_runs"] += con.execute(
                "UPDATE runs SET status=?, reason=? WHERE kind='worker' AND agent=? AND run_key=? AND end_ts BETWEEN ? AND ? "
                "AND (IFNULL(status,'')<>? OR IFNULL(reason,'')<>?)",
                (status, reason, ev.get("from") or "", ev.get("task") or "", ts - 1.5, ts + 1.5, status, reason)).rowcount
        for r in con.execute("SELECT id, status, reason FROM runs WHERE end_ts IS NOT NULL").fetchall():
            if r["reason"] in RUN_REASONS and not (r["status"] == "ok" and r["reason"] != "ok"):
                continue
            reason = "ok" if r["status"] == "ok" else (classify_reason(r["reason"] or "") if r["reason"] and r["status"] == "fail"
                                                        else _status_reason(r["status"]))
            con.execute("UPDATE runs SET reason=? WHERE id=?", (reason, r["id"]))
            stats["reasons"] += 1
        for ev in evs:
            if ev["type"] != "result":
                continue
            ts = float(ev.get("ts") or 0)
            rp = _repo_root(ev.get("repo_path", ""))
            kind, ok, _v, _d, reason = result_outcome(con, ev, rp, ts)
            stats["results"] += con.execute(
                "UPDATE outcomes SET ok=?, reason=? WHERE kind=? AND agent=? AND task=? AND ABS(ts-?)<0.01 AND (IFNULL(ok,-1)<>? OR IFNULL(reason,'')<>?)",
                (ok, reason, kind, ev.get("from") or "", ev.get("task") or "", ts, ok, reason)).rowcount
        last: dict[tuple, float] = {}
        for r in con.execute(f"SELECT id, ts, repo, agent, session, tok_cw, reason FROM usage WHERE agent IN ({','.join('?' * len(LEADS))}) "
                             "AND IFNULL(run_key,'')=IFNULL(task,'') ORDER BY ts",  # run_key differs from task only for subagent (agent_id) rows
                             LEADS).fetchall():
            key = (r["repo"], r["agent"], r["session"] or "")
            prev = last.get(key)
            last[key] = r["ts"]
            if not r["reason"] and prev is not None and (r["tok_cw"] or 0) >= COLD_CACHE_MIN_CW and r["ts"] - prev > cache_ttl_s():
                con.execute("UPDATE usage SET reason='cold_cache' WHERE id=?", (r["id"],))
                stats["idle"] += 1
        for r in con.execute("SELECT id, ok FROM outcomes WHERE IFNULL(reason,'')='' AND ok IS NOT NULL").fetchall():
            con.execute("UPDATE outcomes SET reason=? WHERE id=?", ("ok" if r["ok"] else "failed", r["id"]))
        for table in ("runs", "usage", "outcomes"):
            for r in con.execute(f"SELECT id, task FROM {table} WHERE IFNULL(item_id,'')='' AND IFNULL(task,'')<>''").fetchall():
                item = item_of(r["task"])
                if item:
                    con.execute(f"UPDATE {table} SET item_id=? WHERE id=?", (item, r["id"]))
                    stats["items"] += 1
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    return stats


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="metrics.py", description="claude-squad metrics ledger maintenance and item outcomes")
    ap.add_argument("--backfill", action="store_true", help="import old detail logs once, then repair ok/reason/item_id of history")
    ap.add_argument("--event", metavar="KIND", help=f"record an item outcome ({', '.join(ITEM_KINDS)} or another [a-z_] kind)")
    ap.add_argument("--item", default=os.environ.get("SQUAD_ITEM", ""), help="work item id (default: $SQUAD_ITEM)")
    ap.add_argument("--phase", default=os.environ.get("SQUAD_PHASE", ""), help="phase name (default: $SQUAD_PHASE)")
    ap.add_argument("--ok", choices=("0", "1"), help="outcome passed (1) or failed (0)")
    ap.add_argument("--value", type=float, default=0.0, help="number, e.g. the plan/review round")
    ap.add_argument("--first-push", action="store_true", help="pipeline_result of the first push of the branch")
    ap.add_argument("--detail", default="", help="short note (scrubbed: quoted text, paths and secrets are dropped)")
    ap.add_argument("--repo", default="", help="repository path (default: current directory)")
    a = ap.parse_args(argv)
    if not a.backfill and not a.event:
        ap.print_help()
        return 2
    if a.backfill:
        n = ensure_backfill()
        st = recompute_history()
        print(f"imported {n} events; repaired worker runs {st['worker_runs']}, agent runs {st['agent_runs']}, results {st['results']}, run reasons {st['reasons']}, "
              f"item ids {st['items']}, idle-cost usage rows {st['idle']}")
    if a.event:
        if not item_of("", a.item):
            print("metrics.py: --item (or $SQUAD_ITEM) is required for --event", file=sys.stderr)
            return 2
        ok = None if a.ok is None else int(a.ok)
        if not record_outcome(a.event, a.item, a.phase, ok, a.value, a.detail, a.first_push, a.repo):
            print(f"metrics.py: could not record {a.event!r} (invalid kind or ledger unavailable)", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
