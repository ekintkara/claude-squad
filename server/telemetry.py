#!/usr/bin/env python3
"""
Zero-dependency, cross-platform telemetry emitter for Squad Mission Control (0 LLM tokens).

Logging policy (two layers):
  * DETAIL LOG  ~/.claude/squad-telemetry/events.jsonl   what the live dashboard shows: tool rows, chat text, outputs.
                Secrets are masked before anything is written, strings are capped, the file rotates daily (and at 5 MB)
                into events-<day>-<ts>.jsonl and archives older than SQUAD_LOG_RETENTION_DAYS (default 7) are deleted.
                SQUAD_LOG_CONTENT=0 stops storing prompts, replies, plans, tool arguments and outputs altogether.
  * METRICS     ~/.claude/squad-telemetry/metrics.db     content-free ledger (server/metrics.py), kept long term.
SQUAD_TELEMETRY_DISABLED=1 turns both off.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import time
import uuid
from typing import Any

TELEMETRY_DIR = pathlib.Path(
    os.environ.get("SQUAD_TELEMETRY_DIR") or (pathlib.Path.home() / ".claude" / "squad-telemetry")
)
EVENTS_FILE = TELEMETRY_DIR / "events.jsonl"
MAX_FILE_BYTES = 5 * 1024 * 1024  # rotate at 5 MB (or at midnight, whichever first)
USAGE_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_RETENTION_DAYS = 7

# keys whose values are content (prompts, replies, outputs); dropped when SQUAD_LOG_CONTENT=0
CONTENT_KEYS = {"text", "prompt", "plan", "stdout_tail", "stderr_tail", "output"}
FIELD_CAPS = {"text": 4000, "prompt": 3000, "plan": 3000, "stdout_tail": 1200, "stderr_tail": 500, "output": 500}

_KEYWORD = r"(?:password|passwd|pwd|secret|api[_-]?key|apikey|access[_-]?key|private[_-]?key|auth[_-]?token|access[_-]?token|client[_-]?secret|credential|token|authtoken)"
_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]{0,6000}?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"), "[REDACTED:private-key]"),
    (re.compile(r"\bsk[-_](?:live|test|ant|proj)?[-_]?[A-Za-z0-9_-]{16,}"), "[REDACTED:key]"),
    (re.compile(r"\bgh[opurs]_[A-Za-z0-9]{16,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}"), "[REDACTED:npm-token]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[REDACTED:google-key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED:jwt]"),
    (re.compile(r"(?i)\b(Authorization\s*[=:]\s*)(?:Bearer|Basic|Token|Digest)\s+[A-Za-z0-9._~+/=:-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(AccountKey|SharedAccessKey|sig|SAS)\s*=\s*[A-Za-z0-9+/%=_-]{12,}"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^\s/]+(?=@[^@\s/]*(?:[/:\s\"']|$))"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\bmysql\b[^\n]*\s-p)\S{3,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\bdocker\s+login\b[^\n]*\s(?:-p|--password)[ =])\S+"), r"\1[REDACTED]"),
    # KEY=value / "key": "value" / env-style names (AWS_SECRET_ACCESS_KEY, GITHUB_TOKEN, PGPASSWORD, _authToken=...)
    (re.compile(r"(?i)((?<![A-Za-z0-9])[A-Za-z0-9_.-]*" + _KEYWORD + r"[A-Za-z0-9_]*[\"']?\s*[=:]\s*)(?:\"[^\"]{3,}\"|'[^']{3,}'|[^\s\"';,&}]{3,})"), r"\1[REDACTED]"),
]
MAX_REDACT_CHARS = 20000  # bound regex work on huge strings (fields are capped for the log anyway)


def redact_text(s: str) -> str:
    if len(s) > MAX_REDACT_CHARS:
        s = s[:MAX_REDACT_CHARS]
    for rx, repl in _SECRET_PATTERNS:
        s = rx.sub(repl, s)
    return s


def redact_obj(o: Any) -> Any:
    if isinstance(o, str):
        return redact_text(o)
    if isinstance(o, dict):
        return {k: ("[REDACTED]" if isinstance(v, str) and len(v) >= 3 and re.search(r"(?i)" + _KEYWORD, str(k)) else redact_obj(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact_obj(v) for v in o]
    return o


def content_enabled() -> bool:
    return os.environ.get("SQUAD_LOG_CONTENT", "1") != "0"


def retention_days() -> int:
    try:
        return max(1, int(os.environ.get("SQUAD_LOG_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS))
    except ValueError:
        return DEFAULT_RETENTION_DAYS


# payload keys that carry no prompts/replies/outputs/arguments: the ONLY ones kept when SQUAD_LOG_CONTENT=0
SAFE_PAYLOAD_KEYS = {
    "tool_use_id", "agent_id", "turn", "session", "duration_ms", "provider", "reason_code", "seconds", "fails", "trigger", "ctx_before",
    "window", "compact_at", "in", "cw", "cr", "out", "think", "turns", "units", "source", "ctx", "model",
    "idle", "exit", "timed_out", "kind", "ok", "value", "first_push", "item", "phase",
}
BLANK_HEADLINE_TYPES = {"ext_end", "result", "failover", "chat", "dispatch", "worker_start", "ext_start", "contract", "worker_end"}


def _shape_for_log(event_type: str, headline: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Caps long strings; with SQUAD_LOG_CONTENT=0 keeps only an allowlist of numeric/id payload keys and replaces
    headlines that can carry prompts, replies, tool arguments or provider error text."""
    p = dict(payload or {})
    if not content_enabled():
        n = len(str(p.get("text") or headline or ""))
        p = {k: v for k, v in p.items() if k in SAFE_PAYLOAD_KEYS}
        if event_type == "chat":
            headline = f"[chat, {n} chars]"
        elif event_type in ("tool_use", "tool_done"):
            headline = (headline or "").split(":", 1)[0]
        elif event_type in BLANK_HEADLINE_TYPES:
            headline = event_type
    else:
        for k, cap in FIELD_CAPS.items():
            v = p.get(k)
            if isinstance(v, str) and len(v) > cap:
                p[k] = v[:cap]
    return headline[:300], p


def log_files() -> list[pathlib.Path]:
    """Detail-log files oldest -> newest (the newest archive and the current file are enough for the live view)."""
    archives = sorted(TELEMETRY_DIR.glob("events-*.jsonl"))[-2:]
    legacy = TELEMETRY_DIR / "events.prev.jsonl"
    files = ([legacy] if legacy.is_file() and not archives else []) + archives + [EVENTS_FILE]
    return [f for f in files if f.is_file()]


def _unique_archive(prefix: str, day: str) -> pathlib.Path:
    return TELEMETRY_DIR / f"{prefix}-{day}-{int(time.time())}-{uuid.uuid4().hex[:6]}.jsonl"


class _DirLock:
    """Tiny cross-process lock (O_EXCL lockfile, stale after 10 s) so concurrent hooks never rotate the same file twice."""

    def __init__(self, name: str):
        self.path = TELEMETRY_DIR / name
        self.fd = None

    def __enter__(self):
        deadline = time.time() + 1.0
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 10:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    return None
                time.sleep(0.02)
            except OSError:
                return None

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
                self.path.unlink()
            except OSError:
                pass


def _needs_rotation() -> bool:
    try:
        st = EVENTS_FILE.stat()
    except OSError:
        return False
    return st.st_size > 0 and (st.st_size > MAX_FILE_BYTES or time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) != time.strftime("%Y-%m-%d"))


def _rotate_and_prune() -> None:
    if _needs_rotation():
        with _DirLock(".rotate.lock") as lk:
            if lk is not None and _needs_rotation():  # re-check under the lock: another process may have rotated already
                try:
                    day = time.strftime("%Y-%m-%d", time.localtime(EVENTS_FILE.stat().st_mtime))
                    os.replace(str(EVENTS_FILE), str(_unique_archive("events", day)))  # unique name: never overwrites an archive
                except OSError:
                    pass
    try:  # retention: at most one sweep every 6 h
        marker = TELEMETRY_DIR / ".pruned"
        if not marker.is_file() or time.time() - marker.stat().st_mtime > 6 * 3600:
            marker.write_text(str(time.time()), encoding="utf-8")
            cutoff = time.time() - retention_days() * 86400
            for f in (list(TELEMETRY_DIR.glob("events-*.jsonl")) + [TELEMETRY_DIR / "events.prev.jsonl"] + list(TELEMETRY_DIR.glob("usage-*.jsonl"))
                      + list(TELEMETRY_DIR.glob("reply-cap/*"))):  # reply-cap: one marker per capped subagent id
                try:
                    if f.is_file() and f.stat().st_mtime < cutoff and not f.name.startswith("usage-"):
                        f.unlink()
                except OSError:
                    pass
    except OSError:
        pass


_SESSION = ""  # Claude session id of the hook process currently emitting (set by hooks from the payload)


def set_session(session_id: str) -> None:
    """Hooks call this once with the payload's session_id; every later emit_event in the process carries it.
    Pass "" for events that must be attached to the CURRENT conversation by the dashboard (nested/external sessions)."""
    global _SESSION
    _SESSION = str(session_id or "")


def emit_event(
    event_type: str,
    sender: str,
    recipient: str = "",
    repo: str = "",
    task_slug: str = "",
    model: str = "",
    status: str = "info",
    headline: str = "",
    payload: dict[str, Any] | None = None,
    session: str | None = None,
    item: str | None = None,
    phase: str | None = None,
) -> None:
    """Best-effort append to the detail log + metrics ledger. Never raises."""
    if os.environ.get("SQUAD_TELEMETRY_DISABLED") == "1":
        return
    try:
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_and_prune()
        raw_headline = redact_text(headline or "")          # redact the FULL strings first, cap afterwards
        raw_payload = redact_obj(payload or {})
        ledger_record = {
            "id": uuid.uuid4().hex[:10],
            "ts": round(time.time(), 3),
            "iso": time.strftime("%H:%M:%S"),
            "pid": os.getpid(),
            "session": (_SESSION if session is None else str(session)),
            "type": event_type,
            "from": sender,
            "to": recipient,
            "repo": pathlib.Path(repo).name if repo else "",
            "repo_path": str(repo) if repo else "",
            "task": task_slug,
            "model": model,
            "status": status,
            "headline": raw_headline,
            "payload": raw_payload,
        }
        for key, val, cap in (("item", item if item is not None else os.environ.get("SQUAD_ITEM", ""), 40),
                              ("phase", phase if phase is not None else os.environ.get("SQUAD_PHASE", ""), 30)):
            if val:  # work-item attribution (metrics item_id / phase); absent keys keep old log lines byte-identical
                ledger_record[key] = str(val)[:cap]
        extras: dict[str, Any] = {}
        try:  # content-free metrics ledger sees the UNSHAPED (but redacted) record, so SQUAD_LOG_CONTENT=0 cannot skew it
            import metrics  # type: ignore

            extras = metrics.ingest(ledger_record) or {}
        except Exception:
            pass
        if extras.pop("_duplicate", False):
            return  # the very same lifecycle event was just recorded (double hook / retried emit): count it once
        headline_out, shaped = _shape_for_log(event_type, raw_headline, raw_payload)
        shaped.update(extras)
        record = {**ledger_record, "headline": headline_out, "payload": shaped}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(line)
        if event_type in ("usage", "compact"):  # small dedicated log: survives detail-log rotation
            ufile = TELEMETRY_DIR / "usage.jsonl"
            try:
                if ufile.is_file() and ufile.stat().st_size > USAGE_MAX_BYTES:
                    with _DirLock(".usage.lock") as lk:
                        if lk is not None and ufile.is_file() and ufile.stat().st_size > USAGE_MAX_BYTES:
                            os.replace(str(ufile), str(TELEMETRY_DIR / "usage.prev.jsonl"))
            except OSError:
                pass
            with open(ufile, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


SESSIONS_DIR = TELEMETRY_DIR / "sessions"


def register_session(repo: str, persona: str) -> None:
    """Record a running claude-squad session (one file per PID). Best-effort; never raises.
    The launcher execv()s into claude on POSIX, so the PID stays valid for the session's lifetime;
    liveness is checked by PID + process start time in server/lifecycle.py (stale files are pruned there)."""
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            import sys

            here = str(pathlib.Path(__file__).resolve().parent)
            if here not in sys.path:
                sys.path.insert(0, here)
            from lifecycle import proc_start_time  # same directory; optional
            start_time = proc_start_time(os.getpid())
        except Exception:
            start_time = None
        rec = {
            "pid": os.getpid(),
            "repo": pathlib.Path(repo).name,
            "repo_path": str(repo),
            "persona": persona,
            "started": round(time.time(), 3),
            "start_time": start_time,
        }
        (SESSIONS_DIR / f"{os.getpid()}.json").write_text(json.dumps(rec), encoding="utf-8")
    except Exception:
        pass
