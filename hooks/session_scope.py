#!/usr/bin/env python3
"""
Is this hook firing inside the claude-squad session itself, or inside a nested Claude session that a skill/script
started from its Bash tool (e.g. an Opus planning phase via `claude -p`)?

Nested sessions inherit SQUAD_ACTIVE_PERSONA but are not squad personas, so persona rules (the dispatcher's 45-line
write limit, ...) must not apply to them and their events must not look like the dispatcher's.

Identity is the PROCESS, not the session id: the launcher registers its pid (execv keeps it as the claude pid) in
<telemetry>/sessions/<pid>.json and exports SQUAD_LAUNCH_PID. `/clear`, `/resume` and compaction change the session id
inside the same process, so a session-id comparison misclassifies the real squad session after /clear. We walk up from
the hook process: the first `claude` process we meet owns this hook; it is the squad session iff its pid is registered.
In-process subagents run in that same process; Claude fallback workers are marked with SQUAD_WORKER=1.
Windows / inconclusive chain: treated as the squad session (safe default: rules stay on).
"""

from __future__ import annotations

import os
import pathlib
import subprocess


def _sessions_dir() -> pathlib.Path:
    base = os.environ.get("SQUAD_TELEMETRY_DIR") or str(pathlib.Path.home() / ".claude" / "squad-telemetry")
    return pathlib.Path(base) / "sessions"


def registered_pids() -> set[int]:
    pids: set[int] = set()
    lp = os.environ.get("SQUAD_LAUNCH_PID", "").strip()
    if lp.isdigit():
        pids.add(int(lp))
    try:
        for f in _sessions_dir().glob("*.json"):
            if f.stem.isdigit():
                pids.add(int(f.stem))
    except OSError:
        pass
    return pids


def _proc(pid: int) -> tuple[int, str] | None:
    """(ppid, executable path) of a process, or None."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout.strip()
    except Exception:
        return None
    if not out:
        return None
    head, _, comm = out.partition(" ")
    try:
        return int(head), comm.strip()
    except ValueError:
        return None


def classify(chain: list[tuple[int, str]], registered: set[int]) -> bool:
    """chain = ancestors of the hook, nearest first, as (pid, executable). True = external (nested) session."""
    for pid, comm in chain:
        if pid in registered:
            return False
        if os.path.basename(comm.replace("\\", "/")).lower().startswith("claude"):
            return True
    return False


def is_external_session(payload: dict | None = None) -> bool:
    if os.environ.get("SQUAD_WORKER") == "1" or os.name == "nt":
        return False
    registered = registered_pids()
    if not registered:
        return False
    chain: list[tuple[int, str]] = []
    pid = os.getppid()
    for _ in range(10):
        info = _proc(pid)
        if info is None:
            break
        ppid, comm = info
        chain.append((pid, comm))
        if pid in registered or os.path.basename(comm.replace("\\", "/")).lower().startswith("claude"):
            break  # decided: no need to climb further
        if ppid <= 1:
            break
        pid = ppid
    return classify(chain, registered)
