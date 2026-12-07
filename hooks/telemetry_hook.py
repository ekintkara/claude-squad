#!/usr/bin/env python3
"""
Squad Mission Control telemetry hook (observe-only, never blocks, 0 LLM tokens).

Registered by install.py for: UserPromptSubmit, PreToolUse (tools the guardrail does not already
report), PostToolUse, PostToolUseFailure, Stop, SubagentStart, SubagentStop, SessionStart. Emits events to the live dashboard:

  chat       user -> persona (prompt)  /  persona -> user (final assistant message)
  tool_use   unguarded tools (Grep, Glob, Task, MCP...) so the operations view is complete
  tool_done  completion / failure / duration of any tool call (matched by payload.tool_use_id)
  usage      token usage delta since the last Stop (read from the Claude transcript, de-duplicated by message id),
             incl. context size vs the compaction threshold (SQUAD_CTX_WINDOW / SQUAD_COMPACT_AT set by the launcher)
  compact    emitted when a session restarts after auto/manual compaction (SessionStart source=compact)

Only active inside claude-squad sessions (SQUAD_ACTIVE_PERSONA set). Always exits 0.
"""

from __future__ import annotations

import json
import re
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


def _clip(text: str) -> str:
    """Head + tail: command output summaries (test totals, errors) are at the END."""
    return text if len(text) <= 600 else text[:150] + " ... " + text[-440:]


def _preview(resp) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return _clip(resp)
    if isinstance(resp, dict):
        for key in ("stdout", "content", "output", "filePath", "file_path"):
            val = resp.get(key)
            if isinstance(val, str) and val:
                return _clip(val)
    try:
        return _clip(json.dumps(resp, ensure_ascii=False))
    except Exception:
        return _clip(str(resp))


def _meta_agent_type(transcript: pathlib.Path) -> str:
    """Real agent name for an unlabelled subagent transcript, from its sibling agent-<id>.meta.json (agentType)."""
    try:
        m = json.loads(transcript.with_suffix(".meta.json").read_text(encoding="utf-8"))
        t = str(m.get("agentType") or "")
        return t if re.fullmatch(r"[\w.-]{1,64}", t) else ""
    except Exception:
        return ""


def _emit_usage(telemetry, payload: dict, agent: str, cwd: str, slug: str, sub_agent: str = "") -> None:
    """Emit one `usage` event per (model, thread) delta found in the main + subagent transcripts.

    Safe under concurrent async hooks: one global lock around read-modify-write, atomic state writes, message ids
    shared across sessions (resume/fork copies are not re-counted). If the lock cannot be taken we skip: whoever holds
    it consumes everything up to now and the next Stop picks up the rest."""
    import usage  # type: ignore

    tpath = str(payload.get("transcript_path") or "")
    sid = str(payload.get("session_id") or "")
    if not tpath or not sid:
        return
    state_dir = pathlib.Path(os.environ.get("SQUAD_USAGE_STATE_DIR") or (telemetry.TELEMETRY_DIR / "usage-state"))
    state_dir.mkdir(parents=True, exist_ok=True)
    sf = state_dir / (sid.replace("/", "_") + ".json")
    idf = state_dir / "ids.json"

    files: list[tuple[str, bool, str]] = [(tpath, False, agent)]
    atp = str(payload.get("agent_transcript_path") or "")
    if atp:
        files.append((atp, True, sub_agent or "subagent"))
    subdir = pathlib.Path(tpath).parent / sid / "subagents"
    if subdir.is_dir():
        known = {f[0] for f in files}
        for f in sorted(subdir.glob("agent-*.jsonl")):
            if str(f) not in known:
                aid = str(payload.get("agent_id") or "")
                label = (sub_agent or "subagent") if (aid and aid in f.name) else (_meta_agent_type(f) or "subagent")
                files.append((str(f), True, label))

    window = int(os.environ.get("SQUAD_CTX_WINDOW") or 0)
    compact_at = int(os.environ.get("SQUAD_COMPACT_AT") or 0)
    with usage.StateLock(state_dir / ".lock") as lk:
        if lk is None:
            return
        try:
            state = json.loads(sf.read_text(encoding="utf-8")) if sf.is_file() else {}
            ids = json.loads(idf.read_text(encoding="utf-8")) if idf.is_file() else {}
        except Exception:
            return  # unreadable state: never re-count history
        offsets = dict(state.get("offsets", {}))
        last_ctx = int(state.get("last_ctx", 0))
        out_events = []
        for fpath, is_sub, who in files:
            recs, new_off = usage.read_transcript_delta(fpath, int(offsets.get(fpath, 0)), ids, force_sidechain=is_sub)
            offsets[fpath] = new_off
            for r in recs:
                name = (who if is_sub else agent) if not r["sidechain"] else (who if is_sub else (sub_agent or "subagent"))
                if r["ctx"]:
                    last_ctx = r["ctx"]
                out_events.append((name, r))
        usage.atomic_write_json(idf, usage.prune_ids(ids))
        usage.atomic_write_json(sf, {"offsets": offsets, "last_ctx": last_ctx})
    for name, r in out_events:
        p = {k: r[k] for k in ("in", "cw", "cr", "out", "think", "turns")}
        p["units"] = usage.units(r)
        p["source"] = "transcript"
        if r["ctx"]:
            p.update({"ctx": r["ctx"], "window": window, "compact_at": compact_at})
        total_in = r["in"] + r["cw"] + r["cr"]
        telemetry.emit_event("usage", name, "", repo=cwd, task_slug=slug, model=r["model"], status="info",
                             headline=f"in {usage.fmt_tokens(total_in)} (cache {usage.fmt_tokens(r['cr'])}) · out {usage.fmt_tokens(r['out'])}",
                             payload=p)


def _is_external_session(payload: dict) -> bool:
    try:
        import session_scope  # type: ignore

        return session_scope.is_external_session(payload)
    except Exception:
        return False


EXTERNAL = "external-claude"


def _handle_external(payload: dict) -> None:
    """A skill/script started its own Claude session (e.g. an Opus planning phase via `claude -p`) from the squad
    session's Bash tool. It is not a squad persona, so it must not look like one: it gets its own `external-claude`
    lane in the dashboard (start / tool calls / end, plus its tokens) instead of chat bubbles under the dispatcher."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "server"))
    import telemetry  # type: ignore

    event = payload.get("hook_event_name", "")
    cwd = payload.get("cwd") or os.getcwd()
    slug = os.environ.get("SQUAD_TASK_SLUG", "")
    sid = str(payload.get("session_id") or "")[:8]
    telemetry.set_session("")  # nested session: attach its events to the squad conversation that started it
    if event == "UserPromptSubmit":
        text = str(payload.get("prompt") or "").strip()
        first = next((ln.strip("# ").strip() for ln in text.splitlines() if ln.strip()), "external session")
        telemetry.emit_event("ext_start", EXTERNAL, "", repo=cwd, task_slug=slug, status="working", headline=first[:140],
                             payload={"text": text[:MAX_TEXT], "session": sid})
    elif event == "Stop":
        text = str(payload.get("last_assistant_message") or "").strip()
        telemetry.emit_event("ext_end", EXTERNAL, "", repo=cwd, task_slug=slug, status="ok", headline=(text[:200] or "(finished)"),
                             payload={"text": text[:MAX_TEXT], "session": sid})
        _emit_usage(telemetry, payload, EXTERNAL, cwd, slug)
    elif event == "SubagentStop":
        _emit_usage(telemetry, payload, EXTERNAL, cwd, slug, sub_agent=str(payload.get("agent_type") or ""))
    elif event == "PreToolUse":
        name = str(payload.get("tool_name") or "")
        if name:
            short = _short(payload.get("tool_input") or {})
            telemetry.emit_event("tool_use", EXTERNAL, "tools", repo=cwd, task_slug=slug, status="ok",
                                 headline=f"{name}: {short}" if short else name,
                                 payload={"tool_use_id": payload.get("tool_use_id", ""), "session": sid})
    elif event in ("PostToolUse", "PostToolUseFailure"):
        failed = event == "PostToolUseFailure"
        resp = payload.get("tool_response")
        if not failed and isinstance(resp, dict) and (resp.get("is_error") or resp.get("error")):
            failed = True
        out = str(payload.get("error") or "")[:600] if failed and payload.get("error") else _preview(resp)
        telemetry.emit_event("tool_done", EXTERNAL, "tools", repo=cwd, task_slug=slug, status="fail" if failed else "ok",
                             headline=str(payload.get("tool_name") or ""),
                             payload={"tool_use_id": payload.get("tool_use_id", ""), "duration_ms": payload.get("duration_ms"), "output": out})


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
        if _is_external_session(payload):
            _handle_external(payload)
            return 0
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "server"))
        import telemetry  # type: ignore

        telemetry.set_session(str(payload.get("session_id") or ""))  # every event of this chat carries its session id
        event = payload.get("hook_event_name", "")
        cwd = payload.get("cwd") or os.getcwd()
        agent = str(payload.get("agent_type") or "") or persona
        slug = os.environ.get("SQUAD_TASK_SLUG", "")

        worker = os.environ.get("SQUAD_WORKER") == "1"  # Claude fallback worker: keep usage/tools, skip chat bubbles
        if event == "UserPromptSubmit":
            text = str(payload.get("prompt") or "")
            if text.strip() and not worker:
                telemetry.emit_event("chat", "user", persona, repo=cwd, task_slug=slug, status="info",
                                     headline=text.strip()[:300], payload={"text": text[:MAX_TEXT]})
        elif event == "Stop":
            text = str(payload.get("last_assistant_message") or "")
            if text.strip() and not worker:
                telemetry.emit_event("chat", persona, "user", repo=cwd, task_slug=slug, status="ok",
                                     headline=text.strip()[:300], payload={"text": text[:MAX_TEXT]})
            _emit_usage(telemetry, payload, persona, cwd, slug)
        elif event == "SubagentStart":
            sub = str(payload.get("agent_type") or "subagent")
            telemetry.emit_event("delegate", persona, sub, repo=cwd, task_slug=slug, status="working",
                                 headline=f"delegated to {sub}", payload={"agent_id": payload.get("agent_id", "")})
        elif event == "SubagentStop":
            text = str(payload.get("last_assistant_message") or "")
            sub = str(payload.get("agent_type") or "subagent")
            telemetry.emit_event("chat", sub, persona, repo=cwd, task_slug=slug, status="ok",
                                 headline=(text.strip()[:300] or "(finished)"),
                                 payload={"text": text[:MAX_TEXT], "agent_id": payload.get("agent_id", "")})
            _emit_usage(telemetry, payload, persona, cwd, slug, sub_agent=sub)
        elif event == "SessionStart":
            src = str(payload.get("source") or "")
            if src in ("startup", "clear", "resume") and not worker:  # a new chat: the dashboard switches to it
                telemetry.emit_event("session_start", persona, "", repo=cwd, task_slug=slug, status="info",
                                     headline={"startup": "new session", "clear": "new chat (/clear)", "resume": "session resumed"}[src],
                                     payload={"source": src})
            if src == "compact":
                before = 0
                try:  # context size just before compaction = real trigger point (validates the configured threshold)
                    sd = pathlib.Path(os.environ.get("SQUAD_USAGE_STATE_DIR") or (telemetry.TELEMETRY_DIR / "usage-state"))
                    sf = sd / (str(payload.get("session_id") or "").replace("/", "_") + ".json")
                    before = int(json.loads(sf.read_text(encoding="utf-8")).get("last_ctx", 0)) if sf.is_file() else 0
                except Exception:
                    pass
                telemetry.emit_event("compact", persona, "", repo=cwd, task_slug=slug, status="info",
                                     headline="context compacted" + (f" (was {before // 1000}k)" if before else ""),
                                     payload={"trigger": "compact", "ctx_before": before,
                                              "window": int(os.environ.get("SQUAD_CTX_WINDOW") or 0),
                                              "compact_at": int(os.environ.get("SQUAD_COMPACT_AT") or 0)})
        elif event == "PreToolUse":
            name = str(payload.get("tool_name") or "")
            if name and name not in GUARDED:
                short = _short(payload.get("tool_input") or {})
                telemetry.emit_event("tool_use", agent, "tools", repo=cwd, task_slug=slug, status="ok",
                                     headline=f"{name}: {short}" if short else name,
                                     payload={"tool_use_id": payload.get("tool_use_id", ""), "agent_id": payload.get("agent_id", "")})
        elif event in ("PostToolUse", "PostToolUseFailure"):
            failed = event == "PostToolUseFailure"
            resp = payload.get("tool_response")
            if not failed and isinstance(resp, dict) and (resp.get("is_error") or resp.get("error")):
                failed = True
            out = str(payload.get("error") or "")[:600] if failed and payload.get("error") else _preview(resp)
            telemetry.emit_event("tool_done", agent, "tools", repo=cwd, task_slug=slug,
                                 status="fail" if failed else "ok", headline=str(payload.get("tool_name") or ""),
                                 payload={"tool_use_id": payload.get("tool_use_id", ""), "agent_id": payload.get("agent_id", ""),
                                          "duration_ms": payload.get("duration_ms"), "output": out})
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
