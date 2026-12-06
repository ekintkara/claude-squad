#!/usr/bin/env python3
"""
Squad Mission Control telemetry hook (observe-only, never blocks, 0 LLM tokens).

Registered by install.py for: UserPromptSubmit, PreToolUse (tools the guardrail does not already
report), PostToolUse, PostToolUseFailure, Stop, SubagentStop. Emits events to the live dashboard:

  chat       user -> persona (prompt)  /  persona -> user (final assistant message)
  tool_use   unguarded tools (Grep, Glob, Task, MCP...) so the operations view is complete
  tool_done  completion / failure / duration of any tool call (matched by payload.tool_use_id)

Only active inside claude-squad sessions (SQUAD_ACTIVE_PERSONA set). Always exits 0.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

GUARDED = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Bash"}  # reported by guardrail.py
MAX_TEXT = 8000


def _short(tool_input: dict) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "path", "pattern", "command", "url", "query", "description", "prompt", "subagent_type"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().replace("\n", " ")[:120]
    return ""


def _preview(resp) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp[:600]
    if isinstance(resp, dict):
        for key in ("stdout", "content", "output", "filePath", "file_path"):
            val = resp.get(key)
            if isinstance(val, str) and val:
                return val[:600]
    try:
        return json.dumps(resp, ensure_ascii=False)[:600]
    except Exception:
        return str(resp)[:600]


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    persona = os.environ.get("SQUAD_ACTIVE_PERSONA", "").strip()
    if not persona or os.environ.get("SQUAD_TELEMETRY_DISABLED") == "1":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "server"))
        import telemetry  # type: ignore

        event = payload.get("hook_event_name", "")
        cwd = payload.get("cwd") or os.getcwd()
        agent = str(payload.get("agent_type") or "") or persona
        slug = os.environ.get("SQUAD_TASK_SLUG", "")

        if event == "UserPromptSubmit":
            text = str(payload.get("prompt") or "")
            if text.strip():
                telemetry.emit_event("chat", "user", persona, repo=cwd, task_slug=slug, status="info",
                                     headline=text.strip()[:300], payload={"text": text[:MAX_TEXT]})
        elif event == "Stop":
            text = str(payload.get("last_assistant_message") or "")
            if text.strip():
                telemetry.emit_event("chat", persona, "user", repo=cwd, task_slug=slug, status="ok",
                                     headline=text.strip()[:300], payload={"text": text[:MAX_TEXT]})
        elif event == "SubagentStop":
            text = str(payload.get("last_assistant_message") or "")
            sub = str(payload.get("agent_type") or "subagent")
            telemetry.emit_event("chat", sub, persona, repo=cwd, task_slug=slug, status="ok",
                                 headline=(text.strip()[:300] or "(finished)"), payload={"text": text[:MAX_TEXT]})
        elif event == "PreToolUse":
            name = str(payload.get("tool_name") or "")
            if name and name not in GUARDED:
                short = _short(payload.get("tool_input") or {})
                telemetry.emit_event("tool_use", agent, "tools", repo=cwd, task_slug=slug, status="ok",
                                     headline=f"{name}: {short}" if short else name,
                                     payload={"tool_use_id": payload.get("tool_use_id", "")})
        elif event in ("PostToolUse", "PostToolUseFailure"):
            failed = event == "PostToolUseFailure"
            resp = payload.get("tool_response")
            if not failed and isinstance(resp, dict) and (resp.get("is_error") or resp.get("error")):
                failed = True
            out = str(payload.get("error") or "")[:600] if failed and payload.get("error") else _preview(resp)
            telemetry.emit_event("tool_done", agent, "tools", repo=cwd, task_slug=slug,
                                 status="fail" if failed else "ok", headline=str(payload.get("tool_name") or ""),
                                 payload={"tool_use_id": payload.get("tool_use_id", ""),
                                          "duration_ms": payload.get("duration_ms"), "output": out})
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
