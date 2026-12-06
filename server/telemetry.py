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

_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), "[REDACTED:private-key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED:key]"),
    (re.compile(r"\bgh[opurs]_[A-Za-z0-9]{16,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[REDACTED:google-key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED:jwt]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^@/\s]{3,}(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)\b((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token|client[_-]?secret)\s*[=:]\s*)(?:\"[^\"]{3,}\"|'[^']{3,}'|[^\s\"';,]{3,})"), r"\1[REDACTED]"),
]


def redact_text(s: str) -> str:
    for rx, repl in _SECRET_PATTERNS:
        s = rx.sub(repl, s)
    return s


def redact_obj(o: Any) -> Any:
    if isinstance(o, str):
        return redact_text(o)
    if isinstance(o, dict):
        return {k: redact_obj(v) for k, v in o.items()}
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


def _shape_for_log(event_type: str, headline: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Caps long strings; with SQUAD_LOG_CONTENT=0 removes prompts/replies/outputs and tool arguments."""
    p = dict(payload or {})
    if not content_enabled():
        n = len(str(p.get("text") or headline or ""))
        for k in CONTENT_KEYS:
            p.pop(k, None)
        if event_type == "chat":
            headline = f"[chat, {n} chars]"
        elif event_type in ("tool_use", "tool_done"):
            headline = (headline or "").split(":", 1)[0]
        elif event_type in ("dispatch", "worker_start", "ext_start"):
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


def _rotate_and_prune() -> None:
    try:
        if EVENTS_FILE.is_file():
            st = EVENTS_FILE.stat()
            if st.st_size > 0 and (st.st_size > MAX_FILE_BYTES or time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) != time.strftime("%Y-%m-%d")):
                day = time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))
                EVENTS_FILE.replace(TELEMETRY_DIR / f"events-{day}-{int(st.st_mtime)}.jsonl")
    except OSError:
        pass
    try:  # retention: at most one sweep every 6 h
        marker = TELEMETRY_DIR / ".pruned"
        if not marker.is_file() or time.time() - marker.stat().st_mtime > 6 * 3600:
            marker.write_text(str(time.time()), encoding="utf-8")
            cutoff = time.time() - retention_days() * 86400
            for f in list(TELEMETRY_DIR.glob("events-*.jsonl")) + [TELEMETRY_DIR / "events.prev.jsonl"]:
                try:
                    if f.is_file() and f.stat().st_mtime < cutoff:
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
) -> None:
    """Best-effort append to the detail log + metrics ledger. Never raises."""
    if os.environ.get("SQUAD_TELEMETRY_DISABLED") == "1":
        return
    try:
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_and_prune()
        headline, shaped = _shape_for_log(event_type, redact_text(headline or ""), payload or {})
        record = {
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
            "headline": headline,
            "payload": redact_obj(shaped),
        }
        try:  # content-free metrics ledger (reducer may add e.g. the turn id to chat events)
            import metrics  # type: ignore

            record["payload"].update(metrics.ingest(record))
        except Exception:
            pass
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(line)
        if event_type in ("usage", "compact"):  # small dedicated log: survives detail-log rotation
            ufile = TELEMETRY_DIR / "usage.jsonl"
            if ufile.is_file() and ufile.stat().st_size > USAGE_MAX_BYTES:
                (TELEMETRY_DIR / "usage.prev.jsonl").unlink(missing_ok=True)
                ufile.replace(TELEMETRY_DIR / "usage.prev.jsonl")
            with open(ufile, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


SESSIONS_DIR = TELEMETRY_DIR / "sessions"


def register_session(repo: str, persona: str) -> None:
    """Record a running claude-squad session (one file per PID). Best-effort; never raises.
    The launcher execv()s into claude on POSIX, so the PID stays valid for the session's lifetime;
    liveness is checked by PID in ui_server (stale files are pruned there)."""
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "pid": os.getpid(),
            "repo": pathlib.Path(repo).name,
            "repo_path": str(repo),
            "persona": persona,
            "started": round(time.time(), 3),
        }
        (SESSIONS_DIR / f"{os.getpid()}.json").write_text(json.dumps(rec), encoding="utf-8")
    except Exception:
        pass
