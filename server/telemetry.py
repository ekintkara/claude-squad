#!/usr/bin/env python3
"""
Zero-dependency, cross-platform telemetry emitter for Squad Live Mission Control Web UI.
Writes newline-delimited JSON events to ~/.claude/squad-telemetry/events.jsonl (<0.5ms, zero LLM token cost).
"""

from __future__ import annotations

import json
import os
import pathlib
import time
import uuid
from typing import Any

TELEMETRY_DIR = pathlib.Path(
    os.environ.get("SQUAD_TELEMETRY_DIR") or (pathlib.Path.home() / ".claude" / "squad-telemetry")
)
EVENTS_FILE = TELEMETRY_DIR / "events.jsonl"
MAX_FILE_BYTES = 5 * 1024 * 1024  # Auto-rotate at 5 MB
USAGE_MAX_BYTES = 20 * 1024 * 1024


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
    """Best-effort, non-blocking append to events.jsonl. Never raises."""
    if os.environ.get("SQUAD_TELEMETRY_DISABLED") == "1":
        return
    try:
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        if EVENTS_FILE.is_file() and EVENTS_FILE.stat().st_size > MAX_FILE_BYTES:
            bak = TELEMETRY_DIR / "events.prev.jsonl"
            bak.unlink(missing_ok=True)
            EVENTS_FILE.replace(bak)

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
            "headline": headline[:300],
            "payload": payload or {},
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(line)
        if event_type in ("usage", "compact"):  # small dedicated log: survives the 5 MB chat/event rotation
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
