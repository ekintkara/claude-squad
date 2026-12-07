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

Usage attribution: subagent transcripts (<session>/subagents/agent-<id>.jsonl) are labelled with their agentType and carry
agent_id, so the ledger books the tokens on the right run; assistant usage is de-duplicated by message id. A recap that
Claude Code writes while the user is away (system/away_summary) tags its usage idle="away_summary" (idle-cost bucket).

Only active inside claude-squad sessions (SQUAD_ACTIVE_PERSONA set). Always exits 0.

Reply cap (`telemetry_hook.py --reply-cap`, a separate SYNCHRONOUS SubagentStop hook; the telemetry hook itself is async
and an async hook cannot block): a squad subagent whose final reply exceeds SQUAD_REPLY_CAP_BYTES (default 4096, 0 = off)
is sent back once to write the details to a file and answer in <= 5 lines (path, verdict, open questions).
"""

from __future__ import annotations

import json
import re
import os
import pathlib
import sys

GUARDED = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Bash"}  # reported by guardrail.py
MAX_TEXT = 8000
LEADS = ("squad-dispatcher", "architect-lead")
DEFAULT_REPLY_CAP = 4096
_ITEM_HINT = re.compile(r"\bAB#(\d{2,})\b|\bitem[ #:-]*(\d{3,})\b", re.I)
_PHASE_HINT = re.compile(r"\b(?:phase|faz)[ #:-]*(\d{1,2})\b", re.I)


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


def _agent_id_of(path: str) -> str:
    m = re.fullmatch(r"agent-([\w-]{1,64})\.jsonl", pathlib.Path(path).name)
    return m.group(1) if m else ""


def is_sub_rec(agent_id: str, rec: dict) -> bool:
    return bool(agent_id) or bool(rec.get("sidechain"))


def _is_away_summary(payload: dict, persona: str) -> bool:
    """Claude Code's idle recap ("away summary", system/away_summary in the transcript) runs as a forked agent of the
    lead's OWN agent type: a SubagentStop whose agent_type equals the active persona. Another lead type (the dispatcher
    delegating to @architect-lead) is a real delegation, never idle."""
    sub = str(payload.get("agent_type") or "")
    return payload.get("hook_event_name") == "SubagentStop" and bool(sub) and sub == persona


def _work_hint(meta: dict) -> tuple[str, str]:
    """(item, phase) from a subagent's spawn description (e.g. "Phase 4 code review AB#1234"), else ("", "")."""
    desc = str(meta.get("description") or "")[:300]
    m = _ITEM_HINT.search(desc)
    item = (m.group(1) or m.group(2)) if m else ""
    p = _PHASE_HINT.search(desc)
    return item, (f"phase{p.group(1)}" if p else "")


def _read_meta(payload: dict) -> dict:
    tpath, sid, aid = str(payload.get("transcript_path") or ""), str(payload.get("session_id") or ""), str(payload.get("agent_id") or "")
    if not (tpath and sid and re.fullmatch(r"[\w-]{1,64}", aid or "")):
        return {}
    try:
        return json.loads((pathlib.Path(tpath).parent / sid / "subagents" / f"agent-{aid}.meta.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _emit_usage(telemetry, payload: dict, agent: str, cwd: str, slug: str, sub_agent: str = "", idle: bool = False) -> None:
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

    aid = str(payload.get("agent_id") or "")
    files: list[tuple[str, bool, str, str]] = [(tpath, False, agent, "")]
    atp = str(payload.get("agent_transcript_path") or "")
    if atp:
        files.append((atp, True, sub_agent or _meta_agent_type(pathlib.Path(atp)) or "subagent", aid or _agent_id_of(atp)))
    subdir = pathlib.Path(tpath).parent / sid / "subagents"
    if subdir.is_dir():
        known = {f[0] for f in files}
        for f in sorted(subdir.glob("agent-*.jsonl")):
            if str(f) not in known:
                label = (sub_agent or "subagent") if (aid and aid in f.name) else (_meta_agent_type(f) or "subagent")
                files.append((str(f), True, label, _agent_id_of(str(f))))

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
        for fpath, is_sub, who, agent_id in files:
            recs, new_off = usage.read_transcript_delta(fpath, int(offsets.get(fpath, 0)), ids, force_sidechain=is_sub)
            offsets[fpath] = new_off
            for r in recs:
                name = (who if is_sub else agent) if not r["sidechain"] else (who if is_sub else (sub_agent or "subagent"))
                if r["ctx"]:
                    last_ctx = r["ctx"]
                out_events.append((name, r, agent_id if is_sub else ""))
        usage.atomic_write_json(idf, usage.prune_ids(ids))
        usage.atomic_write_json(sf, {"offsets": offsets, "last_ctx": last_ctx})
    for name, r, agent_id in out_events:
        p = {k: r[k] for k in ("in", "cw", "cr", "out", "think", "turns")}
        p["units"] = usage.units(r)
        p["source"] = "transcript"
        if agent_id:
            p["agent_id"] = agent_id
        if idle and (agent_id == aid if aid else not is_sub_rec(agent_id, r)):
            p["idle"] = "away_summary"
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


# --------------------------------------------------------------------------- SubagentStop reply cap (sync hook)
AGENTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "claude-agents"


def reply_cap_bytes() -> int:
    try:
        return max(0, int(os.environ.get("SQUAD_REPLY_CAP_BYTES") or DEFAULT_REPLY_CAP))
    except ValueError:
        return DEFAULT_REPLY_CAP


def _agent_frontmatter(agent: str) -> str:
    try:
        text = (AGENTS_DIR / f"{agent}.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[3:end] if end > 0 else ""


def _capped_agent(agent: str, persona: str) -> bool:
    """Squad subagents only (claude-agents/<name>.md, or SQUAD_REPLY_CAP_AGENTS=a,b), never a lead. An agent that can
    write no file at all (Write and Bash both disallowed) is left alone: it could not comply."""
    if not agent or agent in LEADS or agent == persona or not re.fullmatch(r"[\w.-]{1,64}", agent):
        return False
    listed = os.environ.get("SQUAD_REPLY_CAP_AGENTS", "").strip()
    if listed:
        return agent in {a.strip() for a in listed.split(",")}
    fm = _agent_frontmatter(agent)
    if not fm:
        return False
    m = re.search(r"(?ms)^disallowedTools:\s*(.*?)(?=^\w|\Z)", fm)
    denied = set(re.findall(r"[\w-]+", m.group(1))) if m else set()
    return not {"Write", "Bash"} <= denied


def _last_reply(payload: dict) -> str:
    text = payload.get("last_assistant_message")
    if isinstance(text, str):
        return text
    atp = str(payload.get("agent_transcript_path") or "")
    if not atp:
        return ""
    try:  # fallback for older Claude Code: last assistant text in the subagent transcript (bounded tail read)
        with open(atp, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 512 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for ln in reversed(lines):
        try:
            m = json.loads(ln).get("message")
        except Exception:
            continue
        if isinstance(m, dict) and m.get("role") == "assistant":
            c = m.get("content")
            if isinstance(c, str):
                return c
            parts = [b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text"]
            if parts:
                return "\n".join(parts)
    return ""


def _once(agent_id: str) -> bool:
    """True the first time an agent id is capped (a second block is never sent, even if stop_hook_active is missing)."""
    if not agent_id:
        return True
    try:
        base = pathlib.Path(os.environ.get("SQUAD_TELEMETRY_DIR") or (pathlib.Path.home() / ".claude" / "squad-telemetry")) / "reply-cap"
        base.mkdir(parents=True, exist_ok=True)
        os.close(os.open(str(base / re.sub(r"[^\w-]", "_", agent_id)[:64]), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False
    except OSError:
        return True


def reply_cap_decision(payload: dict) -> dict | None:
    """SubagentStop output that sends an over-long squad subagent reply back, or None to let it stop."""
    persona = os.environ.get("SQUAD_ACTIVE_PERSONA", "").strip()
    cap = reply_cap_bytes()
    if not persona or cap <= 0 or os.environ.get("SQUAD_WORKER") == "1":
        return None
    if payload.get("hook_event_name") not in (None, "SubagentStop") or payload.get("stop_hook_active"):
        return None
    agent = str(payload.get("agent_type") or "")
    if not _capped_agent(agent, persona):
        return None
    size = len(_last_reply(payload).encode("utf-8"))
    if size <= cap:
        return None
    if _is_external_session(payload) or not _once(str(payload.get("agent_id") or "")):
        return None
    return {
        "decision": "block",
        "reason": (
            f"Your final reply is {size} bytes; the squad hand-back limit is {cap} bytes (pass references, not payloads). "
            "Write the full details to a file you may write (the artifact path your brief names, .ai/** for plans, or a "
            "scratch dir <tmp>/squad-scratch-<task>/), then reply again with at most 5 lines: the file path, the "
            "KARAR/verdict, and open questions (or 'none'). Do not repeat the details in the reply."
        ),
    }


def reply_cap_main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        decision = reply_cap_decision(payload if isinstance(payload, dict) else {})
        if decision:
            sys.stdout.write(json.dumps(decision))
    except Exception:
        pass
    return 0


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    if "--reply-cap" in sys.argv[1:]:
        return reply_cap_main()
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
            item, phase = _work_hint(_read_meta(payload))
            telemetry.emit_event("delegate", persona, sub, repo=cwd, task_slug=slug, status="working",
                                 headline=f"delegated to {sub}", payload={"agent_id": payload.get("agent_id", "")},
                                 item=os.environ.get("SQUAD_ITEM") or item or None, phase=os.environ.get("SQUAD_PHASE") or phase or None)
        elif event == "SubagentStop":
            text = str(payload.get("last_assistant_message") or "")
            sub = str(payload.get("agent_type") or "subagent")
            telemetry.emit_event("chat", sub, persona, repo=cwd, task_slug=slug, status="ok",
                                 headline=(text.strip()[:300] or "(finished)"),
                                 payload={"text": text[:MAX_TEXT], "agent_id": payload.get("agent_id", "")})
            _emit_usage(telemetry, payload, persona, cwd, slug, sub_agent=sub, idle=_is_away_summary(payload, persona))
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
