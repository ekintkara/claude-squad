#!/usr/bin/env python3
"""
squad-orchestrator-mcp: Zero-dependency stdio MCP server bridging:
- Lead Architect & Reviewer: Claude Opus 5.5 (Claude Max 5x)
- Core Implementer & QA Engineer: GLM 5.4 via OpenCode v2.4.1 (Z.ai Coding Plan 5x)
- Repo Cartographer & UI Specialist: Gemini 4 via Antigravity CLI (Gemini Pro)

Enforces:
- Local-only .ai/ state via .git/info/exclude
- Hindsight Single-Writer Principle (HINDSIGHT_DISABLED=true on noisy subagent runs)
- Pre- and Post-run deterministic file scope & negative-constraint enforcement
- Circuit breaker (max fix iterations between Implementer and QA)
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

def _resolve_bin(name: str, extra_candidates: list[str]) -> str:
    found = shutil.which(name)
    if found:
        return found
    for cand in extra_candidates:
        expanded = os.path.expanduser(cand)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return name


ORCH_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ORCH_ROOT / "hooks"))
import guardrail  # type: ignore  # noqa: E402
import telemetry  # type: ignore  # noqa: E402  (server/ is already on sys.path as this file's dir)
import usage as usage_mod  # type: ignore  # noqa: E402
import providers  # type: ignore  # noqa: E402
import codex_pool  # type: ignore  # noqa: E402


def _compute_server_sha() -> str:
    """Code version of THIS process, fixed at start: the git HEAD of the orchestrator checkout (+"-dirty" when
    server/*.py has uncommitted edits), or "h-<content hash of server/*.py>" when git is unavailable. Reported in the
    MCP initialize serverInfo and in every dispatch / worker_start telemetry event, so a server that predates a fix
    can be told apart from one that runs it."""
    try:
        head = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=str(ORCH_ROOT), capture_output=True,
                              text=True, timeout=5)
        if head.returncode == 0 and head.stdout.strip():
            dirty = subprocess.run(["git", "status", "--porcelain", "--", "server"], cwd=str(ORCH_ROOT),
                                   capture_output=True, text=True, timeout=5)
            return head.stdout.strip() + ("-dirty" if dirty.returncode == 0 and dirty.stdout.strip() else "")
    except (OSError, subprocess.SubprocessError):
        pass
    import hashlib
    h = hashlib.sha256()
    for p in sorted((ORCH_ROOT / "server").glob("*.py")):
        try:
            h.update(p.name.encode() + b"\0" + p.read_bytes())
        except OSError:
            continue
    return "h-" + h.hexdigest()[:12]


SERVER_SHA = _compute_server_sha()
SERVER_VERSION = "1.0.0"


def _emit_event(event_type: str, *args: Any, **kw: Any) -> None:
    """telemetry.emit_event with payload.server_sha on every event this server emits: a run can always be tied to
    the code that produced it (stale-server diagnosis without correlating with dispatch rows)."""
    payload = dict(kw.get("payload") or {})
    payload.setdefault("server_sha", SERVER_SHA)
    kw["payload"] = payload
    telemetry.emit_event(event_type, *args, **kw)


def _lead_name() -> str:
    return os.environ.get("SQUAD_ACTIVE_PERSONA", "").strip() or "squad-dispatcher"


def _assignment_snippet(cmd: list[str]) -> tuple[str, str]:
    """Returns (short headline, full prompt) of what the lead told the worker."""
    for item in reversed(cmd):
        if "<assignment>" in item:
            body = item.split("<assignment>", 1)[1].split("</assignment>", 1)[0].strip()
            return body[:280].replace("\n", " "), item[:6000]
    last = cmd[-1] if cmd else ""
    return last[:280].replace("\n", " "), last[:6000]


def _worker_kind(cmd: list[str]) -> str:
    base = pathlib.Path(cmd[0]).name.lower() if cmd else ""
    if base.startswith("opencode"):
        return "opencode"
    if base.startswith("agy"):
        return "agy"
    if base.startswith("codex"):
        return "codex"
    return "claude" if base.startswith("claude") else "other"


PERSONA_PREAMBLE = {
    "core-implementer": "ROLE: core-implementer. Surgical backend/core implementer. Edit ONLY files inside allowed_paths; never touch tests unless the contract says so; no refactors beyond the contract; run quiet build/tests before finishing.",
    "qa-engineer": "ROLE: qa-engineer. You write and run tests and report results. You must NOT modify application code (src/**) under any circumstance; never add skips or weaken assertions.",
    "ui-specialist": "ROLE: ui-specialist. Frontend work only (components, styles, state). Never touch backend files (.cs, .sql, .tf, server code); stay inside allowed_paths.",
    "repo-cartographer": "ROLE: repo-cartographer. Read-mostly structural mapping: write only the requested context documents under .ai/context/ (or the stated target); never modify source code.",
}
_KIND_PROVIDER = {"opencode": "glm", "agy": "gemini"}
_KIND_SLOT = {"opencode": "glm", "agy": "gemini", "codex": "codex", "claude": "claude"}   # provider concurrency slot of a worker kind


def _fallback_prompt(cmd: list[str]) -> tuple[str, str] | None:
    """Prompt (+ schema + persona preamble) and model arg of a GLM/Gemini worker command, for any fallback tier."""
    kind = _worker_kind(cmd)
    if kind == "agy" and "-p" in cmd and cmd.index("-p") + 1 < len(cmd):
        prompt = cmd[cmd.index("-p") + 1]
    elif kind == "opencode" and cmd:
        prompt = cmd[-1]
    else:
        return None
    if "--json-schema" in cmd and cmd.index("--json-schema") + 1 < len(cmd):
        try:
            schema = pathlib.Path(cmd[cmd.index("--json-schema") + 1]).read_text(encoding="utf-8")
            prompt += f"\n\nReturn ONLY valid JSON matching:\n```json\n{schema}\n```"
        except Exception:
            pass
    persona = cmd[cmd.index("--agent") + 1] if "--agent" in cmd and cmd.index("--agent") + 1 < len(cmd) else ""
    if persona in PERSONA_PREAMBLE:
        prompt = PERSONA_PREAMBLE[persona] + "\n\n" + prompt
    model_arg = cmd[cmd.index("--model") + 1] if "--model" in cmd and cmd.index("--model") + 1 < len(cmd) else ""
    return prompt, model_arg


def _claude_fallback_cmd(cmd: list[str]) -> tuple[list[str], str] | None:
    """Build a headless Claude worker command from a GLM/Gemini worker command (same prompt + schema).
    Returns (cmd, effort) or None when Claude is unavailable / the command carries no prompt."""
    if not (shutil.which(CLAUDE_BIN) or os.path.isfile(CLAUDE_BIN)):
        return None
    if providers.is_down("claude"):   # circuit breaker: a Claude quota/auth failure is not retried per slice
        return None
    fp = _fallback_prompt(cmd)
    if fp is None:
        return None
    prompt, model_arg = fp
    effort = "high" if model_arg.endswith(("-high", "-xhigh")) or "carbon" in model_arg else "medium"
    model = os.environ.get("SQUAD_FALLBACK_MODEL", "sonnet")
    return (
        [CLAUDE_BIN, "-p", prompt, "--output-format", "json", "--model", model, "--effort", effort, "--max-turns", "60",
         "--permission-mode", "acceptEdits", "--allowedTools", "Read", "Edit", "Write", "MultiEdit", "Glob", "Grep", "Bash",
         "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
        effort,
    )


def _codex_fallback_cmd(cmd: list[str]) -> list[str] | None:
    """Headless Codex worker command (same prompt + schema + persona preamble). Codex has no hook system, so the
    scope guard is the sandbox (workspace-write) plus the lead's diff review; the persona preamble states the rules."""
    if not codex_pool.enabled():
        return None
    fp = _fallback_prompt(cmd)
    if fp is None:
        return None
    c = [codex_pool.codex_bin(), "exec", "--json", "-s", "workspace-write", "--skip-git-repo-check", "--ephemeral"]
    if codex_pool.codex_model():
        c += ["-m", codex_pool.codex_model()]
    return c + ["--", fp[0]]


def _codex_postprocess(res: dict[str, Any]) -> None:
    """`codex exec --json` prints JSONL events: keep them (usage) and expose the final agent message as stdout so the
    result parser sees plain worker output like for every other provider."""
    raw = res.get("stdout") or ""
    last = ""
    for ln in raw.splitlines():
        ln = ln.strip()
        if ln.startswith("{") and '"agent_message"' in ln:
            try:
                ev = json.loads(ln)
            except Exception:
                continue
            item = ev.get("item") if isinstance(ev, dict) else None
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last = item["text"]
    res["events_raw"] = raw
    if last:
        res["stdout"] = last


def _emit_worker_usage(res: dict[str, Any], cmd: list[str], persona: str, cwd: pathlib.Path, slug: str, model: str) -> None:
    """Token usage of one worker run (real numbers when the CLI reports them, else a flagged estimate)."""
    try:
        rec, source = usage_mod.worker_usage(res.get("events_raw") or res.get("stdout") or "", res.get("stderr") or "", " ".join(cmd), _worker_kind(cmd))
        p = {k: rec.get(k, 0) for k in usage_mod.FIELDS}
        p.update({"units": usage_mod.units(rec), "source": source, "turns": 1})
        _emit_event(
            "usage", sender=persona, recipient="", repo=str(cwd), task_slug=slug, model=model, status="info",
            headline=f"in {usage_mod.fmt_tokens(rec.get('in', 0) + rec.get('cr', 0))} · out {usage_mod.fmt_tokens(rec.get('out', 0))}"
            + (" (est.)" if source == "estimated" else ""),
            payload=p,
        )
    except Exception:
        pass


def _budget_note(slug: str, workspace_dir: str = "") -> dict[str, Any] | None:
    """Per-task budget warning at 80 % (relative units). The limit is the contract's budget_units when the task has a
    state.json, else SQUAD_TASK_BUDGET_UNITS (unset = the measured default, 0 = off). Costs ~0 tokens."""
    try:
        if not slug:
            return None
        limit = -1.0
        if workspace_dir:
            sf = pathlib.Path(workspace_dir) / ".ai" / "specs" / re.sub(r"[^a-zA-Z0-9._-]+", "-", slug.strip()).strip("-") / "state.json"
            if sf.is_file():
                limit = float(_task_limits(json.loads(sf.read_text(encoding="utf-8"))).get("budget_units") or 0)
        if limit < 0:
            limit = _default_budget_units()[0]
        if limit <= 0:
            return None
        spent = usage_mod.summarize(usage_mod.load_events(telemetry.TELEMETRY_DIR), task=slug)["total"]["units"]
        if spent >= limit * 0.8:
            return {"spent_units": spent, "limit_units": limit, "note": "task token budget " + ("EXCEEDED" if spent >= limit else "at 80%") + " - prefer cheaper options, avoid re-reads"}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Team board: shared, append-only awareness across agents that otherwise work in isolation
# ---------------------------------------------------------------------------
_BOARD_LOCK = threading.Lock()
_BOARD_REPOS: dict[str, pathlib.Path] = {}  # base task slug -> base repo (workers may run in a git worktree)
BOARD_MAX_LINES = 30
_BOARD_REPOS_LOCK = threading.Lock()


def _set_board_repo(slug: str, repo: pathlib.Path) -> None:
    with _BOARD_REPOS_LOCK:
        _BOARD_REPOS[(slug or "").split("--")[0]] = repo


def _base_slug(slug: str) -> str:
    return (slug or "").split("--")[0]


def _board_file(repo: pathlib.Path, slug: str) -> pathlib.Path:
    return repo / ".ai" / "specs" / _base_slug(slug) / "BOARD.md"


def _clean(text: Any, limit: int) -> str:
    """Board text comes from worker output and is re-injected into other agents' prompts: collapse every kind of
    whitespace/line separator, drop control chars, neutralise angle brackets (no tag break-out), cap length."""
    t = " ".join(str(text or "").split())
    t = "".join(ch for ch in t if ch.isprintable()).replace("<", "(").replace(">", ")")
    return t[:limit]


def _board_append(repo: pathlib.Path, slug: str, persona: str, model: str, parsed: dict[str, Any], failover: bool) -> None:
    """One compact line per finished worker: who, status, what, which files, open issues. Pull-based: later agents
    receive the tail in their prompt (<= ~1.4k chars) or can Read the file; nothing is pushed into anyone's context."""
    try:
        _set_board_repo(slug, repo)
        f = _board_file(repo, slug)
        f.parent.mkdir(parents=True, exist_ok=True)
        status_val = _clean(parsed.get("status") or parsed.get("verdict") or "done", 24)
        summary = _clean(parsed.get("summary"), 170)
        raw_files = parsed.get("changed_files") or []
        files = ", ".join(_clean(x, 80) for x in (raw_files if isinstance(raw_files, list) else [raw_files])[:6])
        risks = parsed.get("risks_or_blockers") or parsed.get("failures") or []
        first_risk = risks[0] if isinstance(risks, list) and risks else (risks if risks and not isinstance(risks, list) else "")
        risk_txt = _clean(first_risk, 110)
        line = f"- [{time.strftime('%H:%M')}] {_clean(persona, 32)} ({_clean(model, 48)}{', via failover' if failover else ''}): {status_val} — {summary}"
        if files:
            line += f" | files: {files}"
        if risk_txt:
            line += f" | open: {risk_txt}"
        line = line[:420]
        with _BOARD_LOCK:
            header = "# Team board — what each agent has done on this task (auto-generated, append-only; read before starting)\n"
            old = f.read_text(encoding="utf-8").split("\n") if f.is_file() else []
            body = [ln for ln in old if ln.startswith("- [")]
            body.append(line)
            tmp = f.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(header + "\n".join(body[-BOARD_MAX_LINES:]) + "\n", encoding="utf-8")
            os.replace(tmp, f)
    except Exception:
        pass


def _board_digest(slug: str, repo: pathlib.Path | None = None, limit: int = 1400) -> str:
    try:
        cands = [c for c in (repo, _BOARD_REPOS.get(_base_slug(slug))) if c is not None]  # explicit repo first
        f = next((p for p in (_board_file(c, slug) for c in cands) if p.is_file()), None)
        if f is None:
            return ""
        lines = [ln for ln in f.read_text(encoding="utf-8").split("\n") if ln.startswith("- [")]
        out: list[str] = []
        size = 0
        for ln in reversed(lines):
            ln = ln[:420]
            if size + len(ln) > limit:
                if not out:  # never return nothing because the newest line is long
                    out.append(ln[:limit])
                break
            out.append(ln)
            size += len(ln) + 1
        return "\n".join(reversed(out))
    except Exception:
        return ""


def _emit_result(persona: str, repo: pathlib.Path, slug: str, model: str, parsed: dict[str, Any], failover: bool = False,
                 rc: int | None = None) -> None:
    # an empty / status-less result means the worker produced nothing usable: that is a failure, never "done"
    status_val = str(parsed.get("status") or parsed.get("verdict") or ("done" if parsed else "failed"))
    if rc is not None and int(rc) != 0:
        # the exit code is the truth: the live event says failed / timeout / stalled like the ledger, whatever was parsed
        live = status_val if status_val in ("timeout", "stalled") else ("timeout" if int(rc) == 124 else "failed")
    elif status_val == "unverified":
        live = "warn"   # finished, but the contract test command is not on record
    else:
        live = "ok" if status_val in ("completed", "pass", "done") else ("blocked" if status_val in ("blocked",) else "fail")
    summary = parsed.get("summary")
    if not summary and parsed.get("verdict"):
        summary = (
            f"verdict={parsed.get('verdict')} tests {parsed.get('tests_passed')}/{parsed.get('tests_total')} "
            f"failed={parsed.get('tests_failed')}"
        )
    _board_append(repo, slug, persona, model, parsed, failover)
    _emit_event(
        "result",
        sender=persona,
        recipient=_lead_name(),
        repo=str(repo),
        task_slug=slug,
        model=model,
        status=live,
        headline=str(summary or status_val)[:300],
        payload={
            "changed_files": parsed.get("changed_files"),
            "failures": parsed.get("failures"),
            "risks": parsed.get("risks_or_blockers"),
            "failover": failover,
            **({"exit": int(rc)} if rc is not None else {}),
        },
    )

CLAUDE_BIN = _resolve_bin(
    "claude",
    [
        "~/.local/bin/claude",
        "~/.local/bin/claude.exe",
        "~/AppData/Roaming/npm/claude.cmd",
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ],
)
OPENCODE_BIN = _resolve_bin(
    "opencode",
    [
        "~/.opencode/bin/opencode",
        "~/.opencode/bin/opencode.exe",
        "~/AppData/Local/Programs/opencode/opencode.exe",
        "~/AppData/Roaming/npm/opencode.cmd",
        "/opt/homebrew/bin/opencode",
        "/usr/local/bin/opencode",
    ],
)
AGY_BIN = _resolve_bin(
    "agy",
    [
        "~/.local/bin/agy",
        "~/.local/bin/agy.exe",
        "~/AppData/Local/agy/bin/agy.exe",
        "~/AppData/Local/agy/bin/agy.cmd",
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ],
)
SCHEMAS_DIR = ORCH_ROOT / "schemas"
TEMPLATES_DIR = ORCH_ROOT / "templates"

# Persona x Complexity -> Exact Gemini 4 Tier (Hydrogen / Neon / Carbon) & Effort (low / medium / high / xhigh)
GEMINI_MODEL_MATRIX: dict[str, dict[str, str]] = {
    # Fast 1M+ context scanning uses Hydrogen-Low/High; deep architectural/domain mapping uses Neon
    "repo-cartographer": {
        "fast": "gemini-4-hydrogen-low",
        "standard": "gemini-4-hydrogen-high",
        "deep": "gemini-4-neon-high",
    },
    # Domain context enrichment (/context-enrich) needs code comprehension + synthesis
    "context-enricher": {
        "fast": "gemini-4-hydrogen-medium",
        "standard": "gemini-4-neon-high",
        "deep": "gemini-4-carbon-medium",
    },
    # Frontend/UI craft benefits directly from Carbon's layout/design/state precision
    "ui-specialist": {
        "fast": "gemini-4-neon-low",
        "standard": "gemini-4-carbon-medium",
        "deep": "gemini-4-carbon-high",
    },
    # Contract-locked implementation (01-plan.md already designed by Opus 5.5):
    # Hydrogen-Medium throttles thinking tokens on trivial DTO/config slices; Neon-High for standard; Carbon-High for deep
    "core-implementer": {
        "fast": "gemini-4-hydrogen-medium",
        "standard": "gemini-4-neon-high",
        "deep": "gemini-4-carbon-high",
    },
    # QA test authoring & verification: Hydrogen-Low for pure test runs, Neon-High standard, Neon-XHigh on deep/retry triage
    "qa-engineer": {
        "fast": "gemini-4-hydrogen-low",
        "standard": "gemini-4-neon-high",
        "deep": "gemini-4-neon-xhigh",
    },
}


DIFF_NOISE_EXCLUDES = [
    ":(exclude)*package-lock.json",
    ":(exclude)*pnpm-lock.yaml",
    ":(exclude)*yarn.lock",
    ":(exclude)*.lock",
    ":(exclude)*.min.js",
    ":(exclude)*.min.css",
    ":(exclude)*.map",
    ":(exclude)*.designer.cs",
    ":(exclude)*.g.cs",
    ":(exclude)*__snapshots__*",
    ":(exclude)*.snap",
]

TOKEN_DISCIPLINE_RULES = (
    "[TOKEN & SPEED DISCIPLINE — MANDATORY]\n"
    "- Context, Negative Constraints, and 01-plan.md are ALREADY embedded above. DO NOT call Read on `.ai/` files!\n"
    "- For files >250 lines, locate symbols with Grep/search first and Read ONLY the target line range (±50 lines).\n"
    "- Run QUIET build/test flags ONLY (`dotnet build/test --nologo -v q`, `pytest -q --tb=short --no-header`, `python3 -m unittest -q`, `npm test -- --silent`, `vitest run --reporter=dot`).\n"
    "- Output TELEGRAPHIC JSON only: `summary` <= 200 chars, zero filler prose, record only command + exit_code + <=80-char outcome."
)


def _read_capped(path: pathlib.Path, max_chars: int) -> str:
    if not path.is_file():
        return ""
    txt = path.read_text(encoding="utf-8", errors="ignore").strip()
    if len(txt) <= max_chars:
        return txt
    return txt[:max_chars] + "\n...[truncated]..."


def _build_cached_worker_prompt(
    repo_root: pathlib.Path,
    plan_path: pathlib.Path,
    scope_allowed: list[str],
    scope_forbidden: list[str],
    assignment: str,
    inline_schema_json: str | None = None,
    context_pack: str = "",
) -> str:
    """Orders prompt from most-static (repo context) -> task-static (context pack, 01-plan) -> slice-dynamic for maximum
    Prompt Cache hits. `context_pack` is the same text for every sibling slice of a task, so it sits in the shared prefix."""
    ctx_txt = _read_capped(repo_root / ".ai" / "context" / "PROJECT_CONTEXT.md", 3200)
    neg_txt = _read_capped(repo_root / ".ai" / "context" / "NEGATIVE_CONSTRAINTS.md", 2400)
    plan_txt = _read_capped(plan_path, 4200)

    parts = [
        f"<project_context>\n{ctx_txt}\n</project_context>",
        f"<negative_constraints>\n{neg_txt}\n</negative_constraints>",
        TOKEN_DISCIPLINE_RULES,
        *([context_pack] if context_pack else []),
        f"<task_contract>\n{plan_txt}\n</task_contract>",
        f"<slice_scope>\nallowed_paths: {json.dumps(scope_allowed)}\nforbidden_paths: {json.dumps(scope_forbidden)}\n</slice_scope>",
        f"<assignment>\n{assignment}\n</assignment>",
    ]
    if inline_schema_json:
        parts.append(f"Return ONLY valid JSON matching:\n```json\n{inline_schema_json}\n```")
    else:
        parts.append("Return ONLY a single valid JSON object matching the enforced output schema (no duplicate blocks, no prose).")
    board = _board_digest(plan_path.parent.name, repo_root)
    if board:  # last in the prompt: it changes every call, so it must not break the cacheable prefix above
        parts.append(f"<team_board>\nOther agents on this task so far (do not redo or contradict their work; stay in your scope):\n{board}\n</team_board>")
    return "\n\n".join(parts)


def resolve_gemini_model(
    persona: str,
    complexity: str = "standard",
    explicit_model: str | None = None,
    retry_attempt: int = 0,
) -> str:
    if explicit_model and explicit_model.strip():
        return explicit_model.strip()
    comp = (complexity or "standard").strip().lower()
    if comp not in ("fast", "standard", "deep"):
        comp = "standard"
    # Automatically escalate effort from standard -> deep when retrying after a failed test cycle!
    if retry_attempt >= 1 and comp == "standard":
        comp = "deep"
    persona_map = GEMINI_MODEL_MATRIX.get(persona, GEMINI_MODEL_MATRIX["core-implementer"])
    return persona_map[comp]


def ensure_git_exclude(repo_root: pathlib.Path) -> None:
    """Keep .ai/ strictly local via .git/info/exclude without polluting tracked .gitignore."""
    git_dir = repo_root / ".git"
    if git_dir.is_file():
        # git worktree pointer file: "gitdir: /path/to/.git/worktrees/..."
        raw = git_dir.read_text(encoding="utf-8").strip()
        if raw.startswith("gitdir:"):
            git_dir = (repo_root / raw.split("gitdir:", 1)[1].strip()).resolve()
    info_dir = git_dir / "info"
    if git_dir.is_dir():
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_file = info_dir / "exclude"
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        if ".ai/" not in lines and ".ai" not in lines:
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            exclude_file.write_text(
                existing + f"{prefix}# Local multi-agent orchestrator state\n.ai/\n",
                encoding="utf-8",
            )


EXISTING_DOC_CANDIDATES = [
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "README.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
    "CONTRIBUTING.md",
]


def discover_existing_repo_context(repo_root: pathlib.Path) -> dict[str, Any]:
    """Discovers existing context docs (AGENTS.md, CLAUDE.md, docs/, etc.) in <50ms without overwriting them."""
    found_files: list[str] = []
    extracted_negatives: list[str] = []

    for rel in EXISTING_DOC_CANDIDATES:
        p = repo_root / rel
        if p.is_file():
            found_files.append(rel)
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
                for line in text.splitlines():
                    s = line.strip()
                    if re.search(r"\b(NEVER|DO NOT|DON'T|FORBIDDEN|ASLA|YASAK|No Blazor|must not)\b", s, re.IGNORECASE):
                        if len(s) <= 240 and s not in extracted_negatives:
                            extracted_negatives.append(f"[{rel}] {s}")
            except Exception:
                pass

    for doc_dir_name in ("context", ".context", "docs", "thoughts", ".agents/rules", ".claude/rules"):
        d = repo_root / doc_dir_name
        if d.is_dir():
            md_files = sorted(str(p.relative_to(repo_root)) for p in d.rglob("*.md"))[:25]
            found_files.extend(md_files)

    return {
        "has_existing_context": len(found_files) > 0,
        "discovered_files": found_files,
        "extracted_negatives": extracted_negatives[:40],
    }


_AI_DIRS_LOCK = threading.RLock()   # tool calls run concurrently: .git/info/exclude and the context files are edited by one at a time


def ensure_ai_dirs(repo_root: pathlib.Path) -> pathlib.Path:
    with _AI_DIRS_LOCK:
        return _ensure_ai_dirs_impl(repo_root)


def _ensure_ai_dirs_impl(repo_root: pathlib.Path) -> pathlib.Path:
    ai_dir = repo_root / ".ai"
    (ai_dir / "context").mkdir(parents=True, exist_ok=True)
    (ai_dir / "specs").mkdir(parents=True, exist_ok=True)
    ensure_git_exclude(repo_root)

    proj_name = repo_root.name
    discovered = discover_existing_repo_context(repo_root)
    ctx_file = ai_dir / "context" / "PROJECT_CONTEXT.md"
    neg_file = ai_dir / "context" / "NEGATIVE_CONSTRAINTS.md"
    map_file = ai_dir / "context" / "TECH_MAP.json"

    if not ctx_file.is_file():
        if discovered["has_existing_context"]:
            refs = "\n".join(f"- `{f}`" for f in discovered["discovered_files"])
            ctx_file.write_text(
                f"# Project Context ({proj_name})\n\n"
                "## Authoritative Existing Project Context (Read Directly — Do Not Duplicate)\n"
                "This repository ALREADY contains authoritative context documents. Read the relevant files below first:\n"
                f"{refs}\n",
                encoding="utf-8",
            )
        else:
            tpl = (TEMPLATES_DIR / "PROJECT_CONTEXT.template.md").read_text(encoding="utf-8")
            ctx_file.write_text(
                tpl.replace("{{PROJECT_NAME}}", proj_name)
                .replace("{{PRIMARY_STACK}}", "Auto-detect pending")
                .replace("{{ARCH_PATTERN}}", "See repository docs")
                .replace("{{BUILD_CMD}}", "TBD")
                .replace("{{TEST_CMD}}", "TBD")
                .replace("{{LINT_CMD}}", "TBD")
                .replace("{{E2E_CMD}}", "TBD"),
                encoding="utf-8",
            )

    if not neg_file.is_file():
        if discovered["extracted_negatives"]:
            extra_rules = "\n".join(f"- {item}" for item in discovered["extracted_negatives"])
        else:
            extra_rules = "- Respect all instructions in repository `AGENTS.md` / `CLAUDE.md`."
        tpl = (TEMPLATES_DIR / "NEGATIVE_CONSTRAINTS.template.md").read_text(encoding="utf-8")
        neg_file.write_text(
            tpl.replace("{{PROJECT_NAME}}", proj_name).replace("{{PROJECT_SPECIFIC_NEGATIVES}}", extra_rules),
            encoding="utf-8",
        )

    if not map_file.is_file():
        tpl = (TEMPLATES_DIR / "TECH_MAP.template.json").read_text(encoding="utf-8")
        map_file.write_text(tpl.replace("{{PROJECT_NAME}}", proj_name), encoding="utf-8")

    return ai_dir


# ---------------------------------------------------------------------------
# Tool-call deadline: every tool call must return before the MCP client gives up (default 1800 s). Without this a worker
# chain (GLM -> Gemini -> Codex accounts -> Claude, 900 s each) could run for hours and the lead never got a result.
# ---------------------------------------------------------------------------
TOOL_DEADLINE_SEC = int(os.environ.get("SQUAD_TOOL_DEADLINE_SEC", "1500") or 1500)
WAVE_DEADLINE_SEC = int(os.environ.get("SQUAD_WAVE_DEADLINE_SEC", "1200") or 1200)   # default wall-clock cap of one wave
CLIENT_IDLE_LIMIT_SEC = int(os.environ.get("SQUAD_CLIENT_IDLE_LIMIT_SEC", "1800") or 1800)   # the MCP client gives up after this
WAVE_DEADLINE_MAX_SEC = CLIENT_IDLE_LIMIT_SEC - 100   # a wave_timeout_sec above this could not return before the client gives up
SLICE_TIMEOUT_DEFAULT_SEC = int(os.environ.get("SQUAD_SLICE_TIMEOUT_SEC", "1200") or 1200)
PROGRESS_INTERVAL_SEC = float(os.environ.get("SQUAD_PROGRESS_INTERVAL_SEC", "30") or 30)
MAX_CONCURRENT_CALLS = 8
_MIN_WORKER_SEC = 20
_DL = threading.local()


class Deadline:
    """Mutable absolute deadline of one tool call. A wave deadline has the call's deadline as parent, so cancelling the
    call (or its client going away) also stops every slice that is still to start."""

    def __init__(self, at: float, parent: "Deadline | None" = None):
        self._at = at
        self.parent = parent
        self.cancelled = False

    @property
    def at(self) -> float:
        return self._at if self.parent is None else min(self._at, self.parent.at)

    def expire(self) -> None:
        self._at = 0.0


def _set_deadline(deadline: "float | Deadline | None") -> None:
    _DL.deadline = Deadline(float(deadline)) if isinstance(deadline, (int, float)) else deadline


def _remaining_sec() -> float | None:
    d = getattr(_DL, "deadline", None)
    return None if d is None else d.at - time.time()


def _cap_timeout(timeout_sec: int) -> int:
    """Worker timeout limited by what is left of the tool-call deadline (0 = no time left)."""
    rem = _remaining_sec()
    if rem is None:
        return timeout_sec
    return 0 if rem < _MIN_WORKER_SEC else int(min(timeout_sec, rem))


def _deadline_result(started: float) -> dict[str, Any]:
    return {"returncode": 124, "stdout": "", "stderr": "Tool-call deadline reached before this worker could start.",
            "duration_sec": round(time.time() - started, 2)}


def _with_deadline(fn, deadline: "float | Deadline | None"):
    def run(*a, **kw):
        _set_deadline(deadline)
        return fn(*a, **kw)
    return run


class _SliceLog:
    """Append-only worker log (.ai/specs/<slug>/<slice>.log), flushed per line so the lead can tail a running worker."""

    def __init__(self, path: pathlib.Path):
        self._lock = threading.Lock()
        self._f = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._f = open(path, "a", encoding="utf-8", errors="replace")
        except OSError:
            self._f = None

    def write(self, text: str, prefix: str = "") -> None:
        if self._f is None or not text:
            return
        with self._lock:
            try:
                self._f.write(prefix + text if text.endswith("\n") else prefix + text + "\n")
                self._f.flush()
            except (OSError, ValueError):
                pass

    def close(self) -> None:
        with self._lock:
            if self._f is not None:
                try:
                    self._f.close()
                except OSError:
                    pass
                self._f = None


def _current_log() -> "_SliceLog | None":
    return getattr(_DL, "slice_log", None)


_GLM_TIMEOUTS = 0   # consecutive GLM worker timeouts (reset by a GLM success)
_GLM_LAST_TIMEOUT = 0.0   # time.time() of the last GLM timeout/stall; the demotion expires SQUAD_GLM_DEMOTE_SEC later
_GLM_TIMEOUT_LOCK = threading.Lock()
GLM_TIMEOUT_ALERT_AFTER = 2
GLM_ROUTING_HINT = ("GLM hit its timeout repeatedly: auto-routed slices now go to Gemini until a GLM run succeeds "
                    "or SQUAD_GLM_DEMOTE_SEC (default 1800 s) passes; "
                    "split the slice smaller before forcing engine=glm.")


def _note_glm_timeout(cwd: pathlib.Path, persona: str, task_slug: str, timeout_sec: int) -> str:
    """Counts consecutive GLM timeouts; from the second on emits an alert event and returns a routing hint."""
    global _GLM_TIMEOUTS, _GLM_LAST_TIMEOUT
    with _GLM_TIMEOUT_LOCK:
        _GLM_TIMEOUTS += 1
        _GLM_LAST_TIMEOUT = time.time()
        n = _GLM_TIMEOUTS
    if n < GLM_TIMEOUT_ALERT_AFTER:
        return ""
    _emit_event("alert", sender="squad-mcp", recipient=_lead_name(), repo=str(cwd), task_slug=task_slug, model="glm",
                         status="warn", headline=f"GLM worker timed out {n}x in a row (limit {timeout_sec}s). {GLM_ROUTING_HINT}"[:300])
    return GLM_ROUTING_HINT


def _note_glm_ok() -> None:
    global _GLM_TIMEOUTS
    with _GLM_TIMEOUT_LOCK:
        _GLM_TIMEOUTS = 0


# ---------------------------------------------------------------------------
# Silence watchdog: a worker that shows no sign of life for SQUAD_WORKER_SILENCE_SEC is killed and reported as
# "stalled" instead of burning its whole timeout. Signs of life: a stdout/stderr line, growth of a watched log file
# (agy --log-file), or CPU time spent by the worker's process group (a silent `dotnet test` run is busy, not stalled).
# Measured (agy logs, 10 healthy runs of 5-15 min): the longest gap between agy log lines was 162 s. agy and claude
# print their JSON answer only at the end, so both get a 300 s floor when the env var is not set. A hung CLI blocked
# on a dead socket spends ~0 CPU; one that streams a model reply or runs a build spends more than the threshold.
# Windows has no cheap process-group CPU probe: there the watchdog is off unless SQUAD_WORKER_SILENCE_SEC is set.
# ---------------------------------------------------------------------------
WORKER_SILENCE_DEFAULT_SEC = 180.0
AGY_SILENCE_FLOOR_SEC = 300.0
_CPU_ACTIVE_DELTA_SEC = 0.05  # process-group CPU growth between two probes that counts as "working" (Linux ps: 1 s steps)
STALL_EXIT = 124              # a stalled worker is reported like a timeout (exit 124) plus "stalled": True


def _silence_limit(cmd: list[str]) -> float:
    raw = (os.environ.get("SQUAD_WORKER_SILENCE_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    if os.name == "nt":
        return 0.0
    quiet_until_done = _worker_kind(cmd) in ("agy", "claude")
    return max(WORKER_SILENCE_DEFAULT_SEC, AGY_SILENCE_FLOOR_SEC) if quiet_until_done else WORKER_SILENCE_DEFAULT_SEC


def _watch_files(cmd: list[str]) -> list[str]:
    return [cmd[cmd.index("--log-file") + 1]] if "--log-file" in cmd and cmd.index("--log-file") + 1 < len(cmd) else []


def _parse_cputime(s: str) -> float:
    """ps TIME column: [DD-][HH:]MM:SS[.cc] (Linux has whole seconds, macOS hundredths)."""
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d or 0)
    total = 0.0
    for part in s.split(":"):
        total = total * 60 + float(part or 0)
    return days * 86400 + total


def _group_cpu_sec(pgid: int) -> float | None:
    """Total CPU seconds of every process in a process group (POSIX, via ps). None = cannot tell."""
    if os.name == "nt":
        return None
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,time="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    total, seen = 0.0, False
    for ln in out.stdout.splitlines():
        parts = ln.split()
        if len(parts) != 2:
            continue
        try:
            if int(parts[0]) != pgid:
                continue
            total += _parse_cputime(parts[1])
            seen = True
        except ValueError:
            continue
    return total if seen else None


class _Activity:
    def __init__(self) -> None:
        self.last = time.time()

    def touch(self) -> None:
        self.last = time.time()


def _wait_worker(proc: "subprocess.Popen[str]", timeout_sec: float, activity: _Activity, silence_sec: float,
                 watch_files: list[str] | None = None) -> str:
    """Wait for a worker: "exited" | "timeout" | "stalled" (no sign of life for silence_sec)."""
    if silence_sec <= 0 or silence_sec >= timeout_sec:
        try:
            proc.wait(timeout=timeout_sec)
            return "exited"
        except subprocess.TimeoutExpired:
            return "timeout"
    deadline = time.time() + timeout_sec
    poll = max(0.05, min(5.0, silence_sec / 6))
    cpu_every = max(poll, min(30.0, silence_sec / 4))
    seen_files: dict[str, tuple[int, float]] = {}
    last_cpu: float | None = None
    next_cpu = 0.0
    while True:
        rem = deadline - time.time()
        if rem <= 0:
            return "timeout"
        try:
            proc.wait(timeout=min(poll, rem))
            return "exited"
        except subprocess.TimeoutExpired:
            pass
        now = time.time()
        for f in watch_files or []:
            try:
                st = os.stat(f)
            except OSError:
                seen_files.setdefault(f, (0, 0.0))   # missing now: its later appearance counts as a sign of life
                continue
            sig = (st.st_size, st.st_mtime)
            if f in seen_files and seen_files[f] != sig:
                activity.touch()
            seen_files[f] = sig
        if now >= next_cpu:
            next_cpu = now + cpu_every
            cpu = _group_cpu_sec(proc.pid)
            if cpu is not None:
                if last_cpu is not None and cpu - last_cpu >= _CPU_ACTIVE_DELTA_SEC:
                    activity.touch()
                last_cpu = cpu
        if time.time() - activity.last > silence_sec:
            return "stalled"


def _stalled_result(stdout: str, silence_sec: float, started: float, label: str = "Worker") -> dict[str, Any]:
    return {"returncode": STALL_EXIT, "stalled": True, "stdout": stdout,
            "stderr": f"{label} stalled: no output, log growth or CPU activity for {int(silence_sec)}s; killed.",
            "duration_sec": round(time.time() - started, 2)}


def _kill_group(proc: "subprocess.Popen[str]", grace: float = 3.0) -> None:
    """SIGTERM the whole process group, then SIGKILL what is still alive: grandchildren holding the pipes must die too."""
    _terminate_process_tree(proc)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
        else:
            proc.kill()


def git_changed_paths(repo_root: pathlib.Path) -> set[str]:
    if not (repo_root / ".git").exists():
        return set()
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return set()
    paths: set[str] = set()
    for line in proc.stdout.splitlines():
        if len(line) > 3:
            entry = line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1].strip()
            entry = entry.strip('"')
            if (
                not entry.startswith(".ai/")
                and "__pycache__/" not in entry
                and not entry.endswith(".pyc")
                and not entry.endswith(".DS_Store")
            ):
                paths.add(entry)
    return paths


_SCOPE_LOCK = threading.RLock()


def enforce_post_run_scope(
    repo_root: pathlib.Path,
    before_paths: set[str],
    persona: str,
    task_slug: str,
    sibling_allowed: list[str] | None = None,
    own_allowed: list[str] | None = None,
) -> list[str]:
    """Reverts any unauthorized newly touched files if a worker bypassed prompt rules.

    In a shared worktree, files that sibling slices were allowed to edit show up as "newly touched" too; they are
    the siblings' work, not this worker's, so they are skipped (never reverted) unless this slice may touch them."""
    after_paths = git_changed_paths(repo_root)
    newly_touched = sorted(after_paths - before_paths)
    if sibling_allowed:
        newly_touched = [r for r in newly_touched
                         if not (guardrail.glob_matches(r, sibling_allowed) and not guardrail.glob_matches(r, own_allowed or []))]
    violations: list[str] = []

    _SCOPE_LOCK.acquire()   # os.environ is process-wide: concurrent slices/waves must not see each other's persona
    old_persona = os.environ.get("SQUAD_ACTIVE_PERSONA")
    old_slug = os.environ.get("SQUAD_TASK_SLUG")
    os.environ["SQUAD_ACTIVE_PERSONA"] = persona
    if task_slug:
        os.environ["SQUAD_TASK_SLUG"] = task_slug
    try:
        for rel in newly_touched:
            full = repo_root / rel
            content = ""
            if full.is_file():
                try:
                    content = full.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    content = ""
            allowed, reason = guardrail.evaluate_tool_call(
                "Edit",
                {"file_path": rel, "new_string": content},
                str(repo_root),
                persona=persona,
            )
            if not allowed:
                violations.append(f"{rel}: {reason}")
                # Revert tracked file or delete newly created untracked file
                tracked = subprocess.run(
                    ["git", "ls-files", "--error-unmatch", rel],
                    cwd=str(repo_root),
                    capture_output=True,
                ).returncode == 0
                if tracked:
                    subprocess.run(["git", "checkout", "--", rel], cwd=str(repo_root), capture_output=True)
                elif full.is_file():
                    full.unlink(missing_ok=True)
    finally:
        if old_persona is None:
            os.environ.pop("SQUAD_ACTIVE_PERSONA", None)
        else:
            os.environ["SQUAD_ACTIVE_PERSONA"] = old_persona
        if old_slug is None:
            os.environ.pop("SQUAD_TASK_SLUG", None)
        else:
            os.environ["SQUAD_TASK_SLUG"] = old_slug
        _SCOPE_LOCK.release()

    return violations


_NOISE_EVENTS = ("step_start", "step-start", "step_finish", "step-finish")


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extracts the final JSON object from CLI stdout or OpenCode JSON event stream.

    OpenCode step_start/step_finish events are bookkeeping, never a result; when the stream carries text parts the
    LAST part is tried first (the final answer), then all parts joined."""
    text = raw_text.strip()
    if not text:
        return {}

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    parts: list[str] = []
    jsonl_detected = False
    kept: list[str] = []
    for ln in lines:
        if ln.startswith("{") and ln.endswith("}"):
            try:
                ev = json.loads(ln)
                if isinstance(ev, dict) and ("type" in ev or "part" in ev):
                    jsonl_detected = True
                    if str(ev.get("type") or "") in _NOISE_EVENTS:
                        continue
                    part = ev.get("part") or {}
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parts.append(part["text"])
                    elif isinstance(ev.get("text"), str):
                        parts.append(ev["text"])
            except Exception:
                pass
        kept.append(ln)

    if jsonl_detected and parts:
        candidates = [parts[-1]] + (["\n".join(parts)] if len(parts) > 1 else [])
    elif jsonl_detected and not kept:
        return {"raw_output": text[-1500:]}   # only bookkeeping events: no worker answer at all
    else:
        candidates = ["\n".join(kept) if jsonl_detected else text]
    res: dict[str, Any] = {}
    for blob in candidates:
        res = _parse_json_blob(blob)
        if set(res) != {"raw_output"}:
            return res
    return res


def _parse_json_blob(search_blob: str) -> dict[str, Any]:
    # Try direct parse
    try:
        parsed = json.loads(search_blob)
        if isinstance(parsed, dict):
            # Unwrap Antigravity CLI --output-format json envelope if present
            if ("num_turns" in parsed or "session_id" in parsed) and parsed.get("type") == "result":  # `claude -p` envelope
                if parsed.get("is_error"):
                    return {"status": "failed", "summary": f"claude worker failed ({parsed.get('subtype', 'error')})", "raw_output": str(parsed.get("result", ""))[-1500:]}
                if isinstance(parsed.get("result"), str):
                    inner = extract_json_object(parsed["result"])
                    if inner and "raw_output" not in inner:
                        return inner
            if "response" in parsed and isinstance(parsed["response"], str) and "conversation_id" in parsed:
                inner = extract_json_object(parsed["response"])
                if inner and "raw_output" not in inner:
                    return inner
            return parsed
    except Exception:
        pass

    # Try fenced ```json blocks (last one wins)
    fenced = re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", search_blob)
    for candidate in reversed(fenced):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue

    # Try balanced braces from end
    last_close = search_blob.rfind("}")
    while last_close != -1:
        idx = search_blob.rfind("{", 0, last_close)
        while idx != -1:
            snippet = search_blob[idx : last_close + 1]
            try:
                parsed = json.loads(snippet)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
            idx = search_blob.rfind("{", 0, idx)
        last_close = search_blob.rfind("}", 0, last_close)

    return {"raw_output": search_blob[-4000:]}


def find_repo_root_real(path_str: str) -> pathlib.Path:
    return guardrail.find_repo_root(os.path.realpath(path_str))


def _exit_fields(res: dict[str, Any]) -> dict[str, Any]:
    """worker_end payload fields the ledger reads first: the exit code and whether the run hit its time limit."""
    rc = int(res.get("returncode") if res.get("returncode") is not None else 1)
    return {"exit": rc, "timed_out": rc == 124 and not res.get("stalled"), **({"stalled": True} if res.get("stalled") else {})}


def _take_slot(engine: str) -> bool:
    """Wait for a free concurrency slot of `engine` within what is left of the tool-call deadline."""
    if not engine:
        return True
    rem = _remaining_sec()
    dl = getattr(_DL, "deadline", None)
    wait = None if rem is None else max(0.0, rem - _MIN_WORKER_SEC)
    slog = _current_log()
    if slog is not None and providers.slots().get(engine, {}).get("free") == 0:
        slog.write(f"--- waiting for a free {engine} slot (SQUAD_SLOTS_{engine.upper()}={providers.slot_limit(engine)})")
    return providers.acquire_slot(engine, wait, cancelled=(lambda: bool(dl.cancelled)) if dl is not None else None)


def _slot_busy_result(engine: str, started: float) -> dict[str, Any]:
    return {"returncode": 1, "stdout": "", "slot_busy": engine, "duration_sec": round(time.time() - started, 2),
            "stderr": f"No free {engine} slot before the deadline (SQUAD_SLOTS_{engine.upper()}={providers.slot_limit(engine)}): not started."}


def _run_in_slot(engine: str, fn) -> dict[str, Any]:
    started = time.time()
    if not _take_slot(engine):
        return _slot_busy_result(engine, started)
    try:
        return fn()
    finally:
        providers.release_slot(engine)


def run_worker_subprocess(
    cmd: list[str],
    cwd: pathlib.Path,
    persona: str,
    task_slug: str = "",
    timeout_sec: int = 900,
    extra_env: dict[str, str] | None = None,
    allow_claude_fallback: bool = True,
    skip_primary: str = "",
) -> TupleResult:
    """Run one worker. GLM/Gemini quota, auth or rate-limit failures (remembered per provider) fall back to a Claude
    worker with the same contract + guardrails, so work never stalls on a dead subscription.
    skip_primary="<why>": do not run cmd's own engine at all, go straight to the next tier (Codex accounts, then Claude);
    used by the slice retry ladder after the primary engine timed out / stalled / crashed."""
    kind = _worker_kind(cmd)
    prov = _KIND_PROVIDER.get(kind)
    head, full = _assignment_snippet(cmd)
    model = cmd[cmd.index("--model") + 1] if "--model" in cmd and cmd.index("--model") + 1 < len(cmd) else ""

    def codex_fallback(reason: str, detail: str) -> TupleResult | None:
        """Tier between the primary provider and Claude: try the Codex accounts best-first; a quota / rate-limit /
        auth failure sleeps that one account and moves on. None = no account could take the job (-> Claude)."""
        ccmd = _codex_fallback_cmd(cmd)
        if ccmd is None:
            return None
        emitted = False
        for acct in codex_pool.candidates():
            why = f"{prov} {reason} ({detail[:100]}) -> Codex {acct['label']}" if detail else f"{prov} {reason} -> Codex {acct['label']}"
            if not emitted:
                _emit_event("failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
                                     model="codex", status="warn", headline=why[:300])
                emitted = True
            try:
                env = dict(codex_pool.env_for(acct))   # ONLY the account's CODEX_HOME: never the GLM path's extra_env (it can carry API keys)
            except OSError:
                continue  # cannot prepare this account's home: skip it
            env["SQUAD_WORKER"] = "1"
            for attempt in (0, 1):
                codex_pool.begin(acct)
                try:
                    res_cx = run_worker_subprocess(ccmd, cwd, persona, task_slug, timeout_sec, env, allow_claude_fallback=False)
                except OSError:  # binary vanished between the check and the run
                    return None
                finally:
                    codex_pool.end(acct)
                r2, s2, d2 = res_cx.get("provider_verdict") or ("", 0, "")
                if r2 == "auth" and attempt == 0 and codex_pool.refresh_if_newer(acct):
                    continue  # the Switcher store has a newer login: retry this account once with it
                break
            if r2:
                codex_pool.mark_down(acct, r2, s2, d2)
                continue
            if int(res_cx.get("returncode") or 0) == 0:
                codex_pool.mark_ok(acct)
            res_cx["failover_used"] = True
            res_cx["failover_emitted"] = True
            res_cx["actual_model"] = "codex" + (f"-{codex_pool.codex_model()}" if codex_pool.codex_model() else "")
            res_cx["failover_reason"] = why
            return res_cx
        return None

    def fallback(reason: str, detail: str) -> TupleResult | None:
        if allow_claude_fallback:
            cx = codex_fallback(reason, detail)
            if cx is not None:
                return cx
        built = _claude_fallback_cmd(cmd) if allow_claude_fallback else None
        if built is None:
            return None
        ccmd, _effort = built
        cmodel = ccmd[ccmd.index("--model") + 1]
        why = f"{prov} {reason} ({detail[:120]}) -> Claude {cmodel}" if detail else f"{prov} {reason} -> Claude {cmodel}"
        _emit_event(
            "failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
            model=f"claude-{cmodel}", status="warn", headline=why[:300],
        )
        env = dict(extra_env or {})
        env["SQUAD_WORKER"] = "1"
        try:
            res_fb = run_worker_subprocess(ccmd, cwd, persona, task_slug, timeout_sec, env, allow_claude_fallback=False)
        except OSError:  # claude disappeared between the check and the run: keep the original (failed) result
            return None
        res_fb["failover_used"] = True
        res_fb["failover_emitted"] = True
        res_fb["actual_model"] = f"claude-{cmodel}"
        res_fb["failover_reason"] = why
        return res_fb

    if skip_primary:   # retry ladder: the primary engine already failed this slice -> start at the next tier
        fb = fallback("retry", skip_primary) if prov else None
        return fb if fb is not None else {"returncode": 1, "stdout": "", "stderr": f"no fallback engine available ({skip_primary})",
                                          "duration_sec": 0.0, "no_engine": True}

    if prov:
        down = providers.is_down(prov)
        if down:  # known-dead provider: skip it entirely (no wasted call, no waiting)
            fb = fallback(str(down.get("reason")), "cooldown, skipping")
            if fb is not None:
                return fb

    _emit_event(
        "worker_start", sender="squad-mcp", recipient=persona, repo=str(cwd), task_slug=task_slug,
        model=model or kind, status="working", headline=head, payload={"prompt": full, "server_sha": SERVER_SHA},
    )
    res = _run_in_slot(_KIND_SLOT.get(kind, ""), lambda: _run_worker_subprocess_impl(cmd, cwd, persona, task_slug, timeout_sec, extra_env))
    reason, secs, detail = providers.classify(kind, int(res.get("returncode") or 0), res.get("stdout") or "", res.get("stderr") or "") if (prov or kind in ("codex", "claude")) else ("", 0, "")
    if kind == "codex":
        res["provider_verdict"] = (reason, secs, detail)   # the per-account loop in codex_fallback decides, not the provider table
        _codex_postprocess(res)
    _emit_event(
        "worker_end", sender=persona, recipient="squad-mcp", repo=str(cwd), task_slug=task_slug, model=model or kind,
        status="ok" if res.get("returncode") == 0 and not reason else "fail",
        headline=(f"{prov or kind} {reason}: " if reason else "") + f"exit={res.get('returncode')} in {res.get('duration_sec')}s",
        payload={"stdout_tail": (res.get("stdout") or "")[-1500:], "stderr_tail": (res.get("stderr") or "")[-600:], **_exit_fields(res)},
    )
    if reason:
        res["provider_reason"] = reason   # quota / auth / rate_limit: an infrastructure failure for the retry ladder
    if reason and kind == "claude":
        providers.mark_down("claude", reason, secs, detail)   # skipped by every later fallback until it resets
    if reason and prov:
        providers.mark_down(prov, reason, secs, detail)
        fb = fallback(reason, detail)
        if fb is not None:
            return fb
    elif not reason and kind in ("opencode", "agy", "codex"):
        if prov and int(res.get("returncode") or 0) == 0:
            providers.mark_ok(prov)  # recovered: later workers use this provider again, no leftover cooldown/backoff
        _emit_worker_usage(res, cmd, persona, cwd, task_slug, model or kind)
    return res


def _run_worker_subprocess_impl(
    cmd: list[str],
    cwd: pathlib.Path,
    persona: str,
    task_slug: str = "",
    timeout_sec: int = 900,
    extra_env: dict[str, str] | None = None,
) -> TupleResult:
    env = os.environ.copy()
    env["PWD"] = str(cwd)
    env["SQUAD_ACTIVE_PERSONA"] = persona
    env["HINDSIGHT_DISABLED"] = "true"
    if task_slug:
        env["SQUAD_TASK_SLUG"] = task_slug
    if extra_env:
        env.update(extra_env)
    started = time.time()
    timeout_sec = _cap_timeout(timeout_sec)
    if timeout_sec <= 0:
        return _deadline_result(started)
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True  # own process group: a timeout can kill grandchildren that hold the pipes
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **popen_kwargs,
    )
    slog = _current_log()
    if slog is not None:
        slog.write(f"--- worker start {time.strftime('%H:%M:%S')} persona={persona} timeout={timeout_sec}s", "")
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    activity = _Activity()
    silence = _silence_limit(cmd)

    def _pump(stream, chunks: list[str], prefix: str) -> None:
        try:
            for line in stream:
                chunks.append(line)
                activity.touch()
                if slog is not None:
                    slog.write(line, prefix)
        except (OSError, ValueError):
            pass

    t_out = threading.Thread(target=_pump, args=(proc.stdout, out_chunks, ""), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, err_chunks, "[stderr] "), daemon=True)
    t_out.start()
    t_err.start()
    outcome = _wait_worker(proc, timeout_sec, activity, silence, _watch_files(cmd))
    if outcome != "exited":
        _kill_group(proc)
        t_out.join(timeout=5)   # a grandchild may still hold the pipe: never wait for it
        t_err.join(timeout=5)
        _close_pipes(proc)
        if outcome == "stalled":
            if slog is not None:
                slog.write(f"--- worker stalled: no sign of life for {int(silence)}s, killed")
            return _stalled_result("".join(out_chunks), silence, started)
        if slog is not None:
            slog.write(f"--- worker timed out after {timeout_sec}s")
        return {"returncode": 124, "stdout": "".join(out_chunks), "stderr": f"Worker timed out after {timeout_sec}s.",
                "duration_sec": round(time.time() - started, 2)}
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    _close_pipes(proc)
    return {"returncode": proc.returncode, "stdout": "".join(out_chunks), "stderr": "".join(err_chunks),
            "duration_sec": round(time.time() - started, 2)}


def _close_pipes(proc: "subprocess.Popen[str]") -> None:
    for st in (proc.stdout, proc.stderr):
        try:
            if st is not None:
                st.close()
        except Exception:
            pass


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminates a subprocess and all its children cleanly on Windows, macOS, and Linux."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            proc.terminate()


def run_opencode_with_gemini_failover(
    opencode_cmd: list[str],
    gemini_fallback_cmd: list[str],
    cwd: pathlib.Path,
    persona: str,
    task_slug: str,
    opencode_extra_env: dict[str, str],
    fallback_model: str = "gemini-4-carbon-high",
    timeout_sec: int = 900,
) -> TupleResult:
    head, full = _assignment_snippet(opencode_cmd)
    model = opencode_cmd[opencode_cmd.index("--model") + 1] if "--model" in opencode_cmd else "glm"
    down = providers.is_down("glm")
    if down:  # GLM known-dead: go straight to Gemini (which itself falls back to Claude if needed)
        why = f"GLM {down.get('reason')} (cooldown) -> {fallback_model}"
        _emit_event("failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
                             model=fallback_model, status="warn", headline=why)
        res = run_worker_subprocess(gemini_fallback_cmd, cwd=cwd, persona=persona, task_slug=task_slug, timeout_sec=timeout_sec)
        res["failover_used"] = True
        res["glm_failover_emitted"] = True
        res.setdefault("actual_model", fallback_model)
        res.setdefault("failover_reason", why)
        return res
    _emit_event(
        "worker_start", sender="squad-mcp", recipient=persona, repo=str(cwd), task_slug=task_slug,
        model=model, status="working", headline=head, payload={"prompt": full, "server_sha": SERVER_SHA},
    )
    res = _run_opencode_with_gemini_failover_impl(
        opencode_cmd, gemini_fallback_cmd, cwd, persona, task_slug, opencode_extra_env, fallback_model, timeout_sec
    )
    if res.get("failover_used") and not res.get("glm_failover_emitted"):
        _emit_event(  # the GLM -> Gemini hop (a Gemini -> Claude hop emitted its own event already)
            "failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
            model=fallback_model, status="warn", headline=str(res.get("glm_failover_reason") or res.get("failover_reason", "GLM unavailable -> Gemini")),
        )
    if res.get("failover_used"):
        # The Gemini (or Codex / Claude) run reported its own worker_start + worker_end already. Re-emitting its
        # result here logged the same slice twice (identical worker_end rows); this event closes the GLM attempt.
        _emit_event(
            "worker_end", sender=persona, recipient="squad-mcp", repo=str(cwd), task_slug=task_slug,
            model=model, status="fail",
            headline=str(res.get("glm_failover_reason") or res.get("failover_reason") or "GLM unavailable -> failover")[:300],
            payload={"failover_to": res.get("actual_model", ""),
                     "exit": int(res.get("glm_returncode") if res.get("glm_returncode") is not None else 1), "timed_out": False},
        )
    else:
        _emit_event(
            "worker_end", sender=persona, recipient="squad-mcp", repo=str(cwd), task_slug=task_slug,
            model=res.get("actual_model", model), status="ok" if res.get("returncode") == 0 else "fail",
            headline=f"exit={res.get('returncode')} in {res.get('duration_sec')}s",
            payload={"stdout_tail": (res.get("stdout") or "")[-1500:], "stderr_tail": (res.get("stderr") or "")[-600:], **_exit_fields(res)},
        )
    if not res.get("failover_used"):  # the Gemini fallback run already reported its own usage
        _emit_worker_usage(res, opencode_cmd, persona, cwd, task_slug, model)
    return res


def _run_opencode_with_gemini_failover_impl(
    opencode_cmd: list[str],
    gemini_fallback_cmd: list[str],
    cwd: pathlib.Path,
    persona: str,
    task_slug: str,
    opencode_extra_env: dict[str, str],
    fallback_model: str = "gemini-4-carbon-high",
    timeout_sec: int = 900,
) -> TupleResult:
    """Runs OpenCode (GLM 5.4) first; if Z.ai hits 429 rate-limit retries, fails over cleanly to Gemini 4."""
    env = os.environ.copy()
    env["PWD"] = str(cwd)
    env["SQUAD_ACTIVE_PERSONA"] = persona
    env["HINDSIGHT_DISABLED"] = "true"
    if task_slug:
        env["SQUAD_TASK_SLUG"] = task_slug
    env.update(opencode_extra_env)

    # Add --print-logs after 'run' so rate-limit retry lines appear promptly on stderr
    cmd_with_logs = list(opencode_cmd)
    if "--print-logs" not in cmd_with_logs and len(cmd_with_logs) >= 2 and cmd_with_logs[1] == "run":
        cmd_with_logs.insert(2, "--print-logs")

    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    started = time.time()
    if not _take_slot("glm"):
        return {**_slot_busy_result("glm", started), "failover_used": False}
    try:
        res = _run_glm_process(cmd_with_logs, cwd, env, popen_kwargs, persona, task_slug, timeout_sec, started)
    finally:
        providers.release_slot("glm")
    if "proc_returncode" not in res:   # timeout / stall / deadline: final
        return res
    oc_stdout, oc_stderr, rc = res["stdout"], res["stderr"], res.pop("proc_returncode")
    rate_limited = res.pop("rate_limited", False)
    rate_limit_hits = res.pop("rate_limit_hits", 0)
    if rc == 0 and not rate_limited:
        providers.mark_ok("glm")
        _note_glm_ok()
    reason, secs, detail = providers.classify("opencode", int(rc or 0), oc_stdout, oc_stderr)
    if rate_limited or reason:
        providers.mark_down("glm", reason or "rate_limit", secs or providers.COOLDOWN["rate_limit"], detail)
        fb_res = run_worker_subprocess(
            gemini_fallback_cmd,
            cwd=cwd,
            persona=persona,
            task_slug=task_slug,
            timeout_sec=timeout_sec,
        )
        fb_res["failover_used"] = True
        fb_res["glm_returncode"] = int(rc) if rc is not None and not rate_limited else 1
        glm_why = f"Z.ai GLM {reason or 'rate-limit'} ({detail[:100] or str(rate_limit_hits) + 'x'}) -> automatic failover to {fallback_model}"
        fb_res["glm_failover_reason"] = glm_why
        fb_res.setdefault("actual_model", fallback_model)  # Claude fallback inside keeps its own model label
        fb_res.setdefault("failover_reason", glm_why)
        return fb_res
    return res


def _run_glm_process(cmd_with_logs: list[str], cwd: pathlib.Path, env: dict[str, str], popen_kwargs: dict[str, Any],
                     persona: str, task_slug: str, timeout_sec: int, started: float) -> TupleResult:
    """The OpenCode process itself (inside a GLM slot). A finished process returns proc_returncode (+ rate-limit
    flags) for the caller's provider verdict; a timeout / stall / missed deadline is a final result."""
    timeout_sec = _cap_timeout(timeout_sec)
    if timeout_sec <= 0:
        return {**_deadline_result(started), "failover_used": False}
    proc = subprocess.Popen(
        cmd_with_logs,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_kwargs,
    )

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    rate_limit_hits = 0
    rate_limited_abort = threading.Event()

    slog = _current_log()
    if slog is not None:
        slog.write(f"--- opencode worker start {time.strftime('%H:%M:%S')} persona={persona} timeout={timeout_sec}s")

    activity = _Activity()
    silence = _silence_limit(cmd_with_logs)

    def _read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            stdout_chunks.append(line)
            activity.touch()
            if slog is not None:
                slog.write(line)

    def _read_stderr() -> None:
        nonlocal rate_limit_hits
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_chunks.append(line)
            activity.touch()
            if slog is not None:
                slog.write(line, "[stderr] ")
            if "rate limit reached" in line.lower() or "429" in line:
                rate_limit_hits += 1
                if rate_limit_hits >= 2:
                    rate_limited_abort.set()
                    _terminate_process_tree(proc)
                    break

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    outcome = _wait_worker(proc, timeout_sec, activity, silence)
    if outcome != "exited":
        _kill_group(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        _close_pipes(proc)
        if outcome == "stalled":
            if slog is not None:
                slog.write(f"--- opencode worker stalled: no sign of life for {int(silence)}s, killed")
            res_to = {**_stalled_result("".join(stdout_chunks), silence, started, "OpenCode worker"), "failover_used": False}
        else:
            if slog is not None:
                slog.write(f"--- opencode worker timed out after {timeout_sec}s")
            res_to = {
                "returncode": 124,
                "stdout": "".join(stdout_chunks),
                "stderr": f"OpenCode worker timed out after {timeout_sec}s.",
                "duration_sec": round(time.time() - started, 2),
                "failover_used": False,
            }
        hint = _note_glm_timeout(cwd, persona, task_slug, timeout_sec)
        if hint:
            res_to["routing_hint"] = hint
        return res_to

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    _close_pipes(proc)
    return {
        "returncode": proc.returncode,
        "proc_returncode": proc.returncode,
        "rate_limited": rate_limited_abort.is_set(),
        "rate_limit_hits": rate_limit_hits,
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
        "duration_sec": round(time.time() - started, 2),
        "failover_used": False,
    }


TupleResult = dict[str, Any]


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------

_RESULT_ALIASES = {"files_changed": "changed_files", "modified_files": "changed_files"}


def _result_from_run(res: dict[str, Any], qa: bool = False) -> dict[str, Any]:
    """One place that turns a worker run into its result object. A non-zero exit (timeout, stall, crash) is never
    parsed as an answer: its stdout is a half reply or an event stream, and a timed-out run used to be logged as
    'done'. Common field aliases are mapped to the schema names."""
    rc = int(res.get("returncode") or 0)
    if rc != 0:
        kind = "stalled" if res.get("stalled") else ("timeout" if rc == 124 else "failed")
        out: dict[str, Any] = {"status": kind, "summary": (res.get("stderr") or "")[-600:] or f"worker exited with code {rc}",
                               "stdout_tail": (res.get("stdout") or "")[-1500:]}
        if qa:
            out["verdict"] = "error"   # an infrastructure failure is not a test verdict (and must not count as a fix round)
        return out
    parsed = extract_json_object(res.get("stdout") or "")
    if isinstance(parsed, dict):
        for alias, name in _RESULT_ALIASES.items():
            if alias in parsed and name not in parsed:
                parsed[name] = parsed.pop(alias)
    return parsed


def tool_inspect_project_context(args: dict[str, Any]) -> dict[str, Any]:
    """Zero-setup context check: uses existing AGENTS.md/CLAUDE.md/docs immediately if present."""
    repo_root = find_repo_root_real(args["workspace_dir"])
    discovered = discover_existing_repo_context(repo_root)
    ai_dir = ensure_ai_dirs(repo_root)
    return {
        "workspace_dir": str(repo_root),
        "has_existing_context": discovered["has_existing_context"],
        "discovered_files": discovered["discovered_files"],
        "extracted_negatives_count": len(discovered["extracted_negatives"]),
        "ai_context_dir": str(ai_dir / "context"),
        "recommendation": (
            "Existing project docs found and indexed into .ai/context/ instantly (<50ms). "
            "Read the listed files directly — DO NOT run bootstrap_project_context unless deep unseen module mapping is needed."
            if discovered["has_existing_context"]
            else "No AGENTS.md/CLAUDE.md/docs found. Call bootstrap_project_context (Gemini 4) to map the repo."
        ),
    }


def _disk_state(work_dir: pathlib.Path, allowed_paths: list[str]) -> dict[str, str]:
    """What a failed worker left on disk, limited to its own allowed_paths: `git status --short` + `git diff --stat`."""
    if not (work_dir / ".git").exists():
        return {"git_status": "", "git_diff_stat": "", "note": "not a git repository"}
    spec = _pathspec(allowed_paths)
    out: dict[str, str] = {}
    for key, cmd in (("git_status", ["git", "status", "--short", "-uall"]), ("git_diff_stat", ["git", "diff", "--stat"])):
        try:
            r = subprocess.run(cmd + (["--"] + spec if spec else []), cwd=str(work_dir), text=True, capture_output=True, timeout=30)
            out[key] = (r.stdout if r.returncode == 0 else r.stderr)[-2000:]
        except Exception as exc:   # never let diagnostics break the result
            out[key] = f"unavailable: {type(exc).__name__}"
    return out


def _pathspec(allowed_paths: list[str]) -> list[str]:
    return [f":(glob){p.replace(chr(92), '/').lstrip('/')}" if "*" in p else p.replace(chr(92), "/") for p in allowed_paths]


# ---------------------------------------------------------------------------
# Slice budget (G6): one size rule, enforced here instead of in prompt prose.
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _slice_limits() -> tuple[int, int]:
    """(max files of any slice, max files of a GLM slice)."""
    return max(1, _env_int("SQUAD_SLICE_MAX_FILES", 6)), max(1, _env_int("SQUAD_SLICE_MAX_FILES_GLM", 4))


def _slice_file_count(spec: dict[str, Any]) -> int:
    """Files a slice plans to touch: its planned_files when given, else its allowed_paths entries (a glob counts once)."""
    return max(len(spec.get("planned_files") or []), len(spec.get("allowed_paths") or []))


def _choose_engine(idx: int, spec: dict[str, Any], repo: pathlib.Path | None = None,
                   assigned: dict[str, int] | None = None) -> str:
    """Explicit engine > persona pinning > measured choice (engine='auto' with >= 3 runs of history for this persona
    and repo) > the static spread. `assigned`: engines already given to earlier slices of the same wave (the
    measured choice spreads a wave over near-best engines up to their slot limits instead of queueing on one)."""
    persona = str(spec.get("persona") or "").strip()
    pref = str(spec.get("engine") or "auto").lower()
    if persona in ("ui-specialist", "repo-cartographer"):
        return "gemini"
    if pref in ("glm", "gemini", "codex"):
        return pref
    if repo is not None:
        ranking, _src = _auto_ranking(persona, repo)
        if ranking:
            return _pick_with_slots(ranking, assigned)
    if _glm_demoted():
        return "gemini"
    return "glm" if idx % 2 == 0 else "gemini"   # spread concurrent slices across both subscriptions


# ---------------------------------------------------------------------------
# Measured engine choice (G7): success rate and units per success of the last runs of each engine for this persona
# in this repo (metrics.db). Engines with fewer than AUTO_MIN_SAMPLES runs are not scored; with no scored engine the
# static order above applies. Unhealthy engines (cooldown, GLM demotion, no usable Codex account) never win.
# ---------------------------------------------------------------------------
AUTO_MIN_SAMPLES = 3
AUTO_EXPLORE_BELOW = 0.5      # best measured success rate below this: an unmeasured healthy engine gets the slice
AUTO_NEAR_BEST = 0.15         # engines within this success-rate distance of the best share a wave (slot spreading)
_STATS_CACHE: dict[tuple[str, str], tuple[float, dict[str, dict[str, float]]]] = {}
_STATS_LOCK = threading.Lock()


def _auto_engines() -> list[str]:
    raw = os.environ.get("SQUAD_AUTO_ENGINES") or "glm,gemini"
    out = [e.strip().lower() for e in raw.split(",") if e.strip().lower() in ("glm", "gemini", "codex")]
    return list(dict.fromkeys(out)) or ["glm", "gemini"]


def _engine_stats(persona: str, repo: pathlib.Path) -> dict[str, dict[str, float]]:
    """{engine: {n, ok, rate, units_per_success}} over the last SQUAD_AUTO_WINDOW (default 20) worker runs of each
    engine for this persona + repo in the last 30 days. {} when the ledger cannot be read."""
    key = (persona, str(repo))
    with _STATS_LOCK:
        hit = _STATS_CACHE.get(key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
    window = max(1, _env_int("SQUAD_AUTO_WINDOW", 20))
    stats: dict[str, dict[str, float]] = {}
    db = _metrics_db_path()
    if db.is_file():
        try:
            import sqlite3
            con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                rows = list(con.execute(
                    "SELECT model, status, units FROM runs WHERE kind='worker' AND agent=? AND repo_path=? AND start_ts > ? "
                    "AND end_ts IS NOT NULL AND status IN ('ok','fail') ORDER BY start_ts DESC LIMIT 500",
                    (persona, str(repo), time.time() - 30 * 86400)))
            finally:
                con.close()
            per: dict[str, list[tuple[str, float]]] = {}
            for model, status, units in rows:
                eng = _engine_of(str(model or ""))
                if eng in ("glm", "gemini", "codex") and len(per.setdefault(eng, [])) < window:
                    per[eng].append((str(status), float(units or 0)))
            for eng, runs in per.items():
                ok = sum(1 for st, _u in runs if st == "ok")
                total_units = sum(u for _st, u in runs)
                stats[eng] = {"n": len(runs), "ok": ok, "rate": ok / len(runs),
                              "units_per_success": (total_units / ok) if ok else float("inf")}
        except Exception:
            stats = {}
    with _STATS_LOCK:
        _STATS_CACHE[key] = (time.time(), stats)
    return stats


def _engine_healthy(engine: str) -> bool:
    if engine == "glm":
        return not providers.is_down("glm") and not _glm_demoted()
    if engine == "gemini":
        return not providers.is_down("gemini")
    if engine == "codex":
        try:
            return bool(codex_pool.candidates())
        except Exception:
            return False
    return False


def _auto_ranking(persona: str, repo: pathlib.Path) -> tuple[list[str], str]:
    """(healthy engines best first, 'metrics') or ([], 'static') when the history is too thin to decide."""
    if (os.environ.get("SQUAD_AUTO_METRICS", "1").strip() or "1") in ("0", "false", "off", "no"):
        return [], "static"
    stats = _engine_stats(persona, repo)
    healthy = [e for e in _auto_engines() if _engine_healthy(e)]
    scored = [e for e in healthy if stats.get(e, {}).get("n", 0) >= AUTO_MIN_SAMPLES]
    if not scored:
        return [], "static"
    scored.sort(key=lambda e: (-round(stats[e]["rate"], 1), stats[e]["units_per_success"]))
    unscored = [e for e in healthy if e not in scored]
    if stats[scored[0]]["rate"] < AUTO_EXPLORE_BELOW and unscored:
        return [], "static"   # the measured engines are all bad: give the unmeasured one a chance
    best = stats[scored[0]]["rate"]
    near = [e for e in scored if best - stats[e]["rate"] <= AUTO_NEAR_BEST]
    return near, "metrics"


def _pick_with_slots(ranking: list[str], assigned: dict[str, int] | None) -> str:
    """First engine of the ranking that still has a free slot in this wave; all full -> the best (it queues)."""
    choice = ranking[0]
    if assigned is not None:
        for e in ranking:
            lim = providers.slot_limit(e)
            if lim == 0 or assigned.get(e, 0) < lim:
                choice = e
                break
        assigned[choice] = assigned.get(choice, 0) + 1
    return choice


def _glm_demoted() -> bool:
    """GLM timed out / stalled GLM_TIMEOUT_ALERT_AFTER times in a row (no success since): auto-routed slices go to
    Gemini until a GLM run succeeds again or SQUAD_GLM_DEMOTE_SEC passes, unless Gemini itself is down. Explicit engine='glm' is still honoured."""
    with _GLM_TIMEOUT_LOCK:
        n = _GLM_TIMEOUTS
        last = _GLM_LAST_TIMEOUT
    if n < GLM_TIMEOUT_ALERT_AFTER or providers.is_down("gemini"):
        return False
    # the demotion expires: after the TTL the next auto slice probes GLM again (one more timeout re-demotes at once)
    return time.time() - last < _glm_demote_sec()


def _glm_demote_sec() -> float:
    try:
        return max(0.0, float(os.environ.get("SQUAD_GLM_DEMOTE_SEC", "1800") or 1800))
    except ValueError:
        return 1800.0


def _check_slice_sizes(slices: list[dict[str, Any]], repo: pathlib.Path | None = None
                       ) -> tuple[list[dict[str, Any]], list[str], dict[int, str]]:
    """Returns (oversized slices, notes, engine per slice index). An auto-routed slice that is too big for GLM but fits
    the general limit is routed to Gemini instead of being rejected."""
    max_any, max_glm = _slice_limits()
    bad: list[dict[str, Any]] = []
    notes: list[str] = []
    engines: dict[int, str] = {}
    assigned: dict[str, int] = {}
    for i, s in enumerate(slices):
        n = _slice_file_count(s)
        eng = _choose_engine(i, s, repo, assigned)
        pref = str(s.get("engine") or "auto").lower()
        if repo is not None and pref not in ("glm", "gemini", "codex") \
                and str(s.get("persona") or "") not in ("ui-specialist", "repo-cartographer"):
            ranking, src = _auto_ranking(str(s.get("persona") or ""), repo)
            if src == "metrics":
                st = _engine_stats(str(s.get("persona") or ""), repo).get(eng) or {}
                notes.append(f"slice '{_clean_slice_id(s)}': engine {eng} chosen from measured history "
                             f"({int(st.get('ok', 0))}/{int(st.get('n', 0))} ok)")
        if (pref not in ("glm", "gemini", "codex") and eng == "gemini" and i % 2 == 0 and _glm_demoted()
                and str(s.get("persona") or "") not in ("ui-specialist", "repo-cartographer")):
            notes.append(f"slice '{_clean_slice_id(s)}': GLM timed out repeatedly, routed to gemini")
        if eng == "glm" and n > max_glm and n <= max_any and pref != "glm":
            eng = "gemini"
            notes.append(f"slice '{_clean_slice_id(s)}' has {n} files (> GLM limit {max_glm}): routed to gemini")
        engines[i] = eng
        limit = max_glm if eng == "glm" else max_any
        if n > limit:
            bad.append({"slice_id": _clean_slice_id(s), "n_files": n, "limit": limit, "engine": eng})
    return bad, notes, engines


# ---------------------------------------------------------------------------
# Default slice timeout from measured durations (G6c).
# ---------------------------------------------------------------------------
TIMEOUT_FLOOR_SEC, TIMEOUT_CEIL_SEC = 600, 1500
_P95_CACHE: dict[str, tuple[float, int | None]] = {}
_P95_LOCK = threading.Lock()
_ENGINE_MODEL_LIKE = {"glm": "%glm%", "gemini": "gemini%"}


def _metrics_db_path() -> pathlib.Path:
    return pathlib.Path(telemetry.TELEMETRY_DIR) / "metrics.db"


def _engine_p95_timeout(engine: str) -> int | None:
    """2 x p95 duration of successful worker runs of this engine over the last 30 days (metrics.db), bounded to
    600..1500 s. None when there are fewer than 5 samples or the ledger cannot be read."""
    like = _ENGINE_MODEL_LIKE.get(engine)
    if not like:
        return None
    with _P95_LOCK:
        hit = _P95_CACHE.get(engine)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
    value: int | None = None
    db = _metrics_db_path()
    if db.is_file():
        try:
            import sqlite3
            con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                rows = [float(r[0]) for r in con.execute(
                    "SELECT duration_s FROM runs WHERE kind='worker' AND status='ok' AND duration_s > 0 AND model LIKE ? "
                    "AND start_ts > ? ORDER BY duration_s", (like, time.time() - 30 * 86400))]
            finally:
                con.close()
            if len(rows) >= 5:
                p95 = rows[max(0, -(-95 * len(rows) // 100) - 1)]   # nearest-rank
                value = int(min(TIMEOUT_CEIL_SEC, max(TIMEOUT_FLOOR_SEC, 2 * p95)))
        except Exception:
            value = None
    with _P95_LOCK:
        _P95_CACHE[engine] = (time.time(), value)
    return value


def _slice_timeout(spec: dict[str, Any], engine: str) -> tuple[int, str]:
    """(timeout, source). Explicit timeout_sec > SQUAD_SLICE_TIMEOUT_SEC > 2 x p95 of the engine > built-in default."""
    raw = spec.get("timeout_sec")
    if raw:
        try:
            return max(60, int(raw)), "slice"
        except (TypeError, ValueError):
            pass
    if (os.environ.get("SQUAD_SLICE_TIMEOUT_SEC") or "").strip():
        return max(60, SLICE_TIMEOUT_DEFAULT_SEC), "env"
    p = _engine_p95_timeout(engine)
    if p:
        return p, "p95x2"
    return max(60, SLICE_TIMEOUT_DEFAULT_SEC), "default"


# ---------------------------------------------------------------------------
# Resume (G6d) and retry ladder (G8).
# ---------------------------------------------------------------------------

def _resume_context(base_repo: pathlib.Path, slug: str, prev_id: str, work_dir: pathlib.Path,
                    allowed_paths: list[str], max_chars: int = 6000, previous: dict[str, Any] | None = None) -> str:
    """What an earlier attempt of this slice left behind: its result record (02-slice-<prev_id>.json, or `previous`
    for an in-call retry) + the current diff of the slice's paths."""
    prev_clean = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(prev_id).strip())
    rec: dict[str, Any] = dict(previous or {})
    f = base_repo / ".ai" / "specs" / slug / f"02-slice-{prev_clean}.json"
    if previous is None and f.is_file():
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = {}
    out = rec.get("output") if isinstance(rec.get("output"), dict) else {}
    status = str(rec.get("status") or out.get("status") or "unknown")
    summary = _clean(out.get("summary") or rec.get("error") or "", 600)
    diff = ""
    if (work_dir / ".git").exists():
        spec = _pathspec(allowed_paths)
        try:
            st = subprocess.run(["git", "status", "--short", "-uall", "--"] + spec, cwd=str(work_dir), text=True,
                                capture_output=True, timeout=30).stdout
            df = subprocess.run(["git", "diff", "--"] + spec, cwd=str(work_dir), text=True,
                                capture_output=True, timeout=30).stdout
            diff = (st + "\n" + df).strip()
        except Exception:
            diff = ""
    if len(diff) > max_chars:
        diff = diff[:max_chars] + f"\n... [diff truncated at {max_chars} chars; read the files themselves]"
    return (f"RESUME OF SLICE `{prev_clean}`: an earlier attempt ended with status '{status}'. Its partial work is ALREADY ON "
            "DISK. Do not start over and do not revert it: read the current files, finish what is missing, then verify.\n"
            f"Earlier attempt summary: {summary or '(none)'}\n"
            f"Current state of your allowed_paths (git status + diff):\n```\n{diff or '(no changes on disk)'}\n```\n")


_CRASH_EXIT_CODES = {134, 137, 139}


def _infra_failure(res: dict[str, Any]) -> str:
    """Why a worker result is an infrastructure failure worth one automatic retry on another engine ('' = not one)."""
    rc = int(res.get("returncode") or 0)
    if rc == 0 or res.get("no_engine"):
        return ""
    if "deadline reached before this worker could start" in str(res.get("stderr") or ""):
        return ""
    if res.get("stalled"):
        return "stalled"
    if res.get("slot_busy"):
        return f"no free {res['slot_busy']} slot"
    if rc == 124:
        return "timeout"
    if res.get("provider_reason"):
        return f"provider {res['provider_reason']}"
    if rc < 0 or rc in _CRASH_EXIT_CODES:
        return f"cli crashed (exit {rc})"
    if not str(res.get("stdout") or "").strip():
        return f"cli failed without output (exit {rc})"
    return ""


def _engine_of(model: str) -> str:
    m = (model or "").lower()
    if "glm" in m:
        return "glm"
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith("codex"):
        return "codex"
    if m.startswith("claude"):
        return "claude"
    return m or "?"


def _retry_enabled() -> bool:
    return (os.environ.get("SQUAD_INFRA_RETRY", "1").strip() or "1") not in ("0", "false", "no", "off")


def _slice_status(res: dict[str, Any], parsed: Any) -> str:
    rc = int(res.get("returncode") or 0)
    if rc != 0:
        return "stalled" if res.get("stalled") else ("timeout" if rc == 124 else "failed")
    if isinstance(parsed, dict) and (parsed.get("status") or parsed.get("verdict")):
        # QA reports carry a verdict (pass/fail/error) and no status: surface it, never mask a failed QA as "done"
        return str(parsed.get("status") or parsed.get("verdict"))[:40]
    return "done"


def _run_single_slice(
    idx: int,
    slice_spec: dict[str, Any],
    base_repo: pathlib.Path,
    slug: str,
    use_worktree: bool,
    sibling_allowed: Any = None,   # list of patterns, or a callable returning one (evaluated at enforcement time)
) -> dict[str, Any]:
    slice_id = re.sub(r"[^a-zA-Z0-9._-]+", "-", slice_spec["slice_id"].strip())
    persona = slice_spec["persona"].strip()
    allowed_paths = slice_spec.get("allowed_paths") or []
    forbidden_paths = slice_spec.get("forbidden_paths") or []
    instruction = slice_spec["instruction"]
    chosen_engine = str(slice_spec.get("_engine") or "") or _choose_engine(idx, slice_spec)
    slice_timeout, timeout_source = _slice_timeout(slice_spec, chosen_engine)   # the wave deadline (_cap_timeout) is the hard upper limit
    spec_dir = base_repo / ".ai" / "specs" / slug
    spec_dir.mkdir(parents=True, exist_ok=True)
    slog = _SliceLog(spec_dir / f"{slice_id}.log")
    _DL.slice_log = slog

    # Determine execution directory (shared repo for disjoint file edits, or isolated git worktree)
    work_dir = base_repo
    wt_dir: pathlib.Path | None = None
    if use_worktree and (base_repo / ".git").exists():
        wt_dir = pathlib.Path(tempfile.gettempdir()).resolve() / f"squad-wt-{slug}-{slice_id}-{os.getpid()}"
        shutil.rmtree(wt_dir, ignore_errors=True)
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
            cwd=str(base_repo),
            capture_output=True,
            check=False,
        )
        if wt_dir.is_dir():
            shutil.copytree(base_repo / ".ai", wt_dir / ".ai", dirs_exist_ok=True)
            work_dir = wt_dir

    # Write per-slice scope file so guardrail + post-run audit lock this worker strictly to its own slice!
    slice_slug = f"{slug}--{slice_id}"
    slice_dir = work_dir / ".ai" / "specs" / slice_slug
    slice_dir.mkdir(parents=True, exist_ok=True)
    main_plan = (base_repo / ".ai" / "specs" / slug / "01-plan.md").read_text(encoding="utf-8")
    (slice_dir / "01-plan.md").write_text(main_plan, encoding="utf-8")
    pack_block = _context_pack_block(base_repo, spec_dir, slice_spec.get("_context_pack"), slice_spec.get("_plan_path"),
                                     plan_text=main_plan)
    test_command = str(slice_spec.get("_test_command") or slice_spec.get("test_command")
                       or _load_task_state(spec_dir).get("test_command") or "")
    (slice_dir / "01-scope.json").write_text(
        json.dumps(
            {
                "task_slug": slice_slug,
                "allowed_paths": allowed_paths,
                "forbidden_paths": forbidden_paths,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    schema_file = "qa-report.schema.json" if persona == "qa-engineer" else "impl-result.schema.json"
    schema_path = str(SCHEMAS_DIR / schema_file)
    schema_text = (SCHEMAS_DIR / schema_file).read_text(encoding="utf-8")
    complexity = slice_spec.get("complexity") or "standard"
    gemini_model = resolve_gemini_model(persona, complexity, slice_spec.get("gemini_model"))
    glm_model = slice_spec.get("glm_model") or "zai-coding-plan/glm-5.4"

    def build_cmds(resume_text: str) -> tuple[list[str], list[str]]:
        slice_assignment = (
            f"PARALLEL SLICE `{slice_id}` OF TASK `{slug}`.\n"
            f"Sibling agents are editing other files concurrently — stay strictly inside `allowed_paths`.\n"
            f"{resume_text}{instruction}"
        )
        prompt_opencode = _build_cached_worker_prompt(
            work_dir, slice_dir / "01-plan.md", allowed_paths, forbidden_paths, slice_assignment, inline_schema_json=schema_text,
            context_pack=pack_block,
        )
        prompt_gemini = _build_cached_worker_prompt(
            work_dir, slice_dir / "01-plan.md", allowed_paths, forbidden_paths, slice_assignment, inline_schema_json=None,
            context_pack=pack_block,
        )
        g_cmd = [
            AGY_BIN,
            "--agent", persona,
            "--model", gemini_model,
            "--dangerously-skip-permissions",
            "--output-format", "json",
            "--json-schema", schema_path,
            "--log-file", str(spec_dir / f"{slice_id}.agy.log"),   # its growth is a sign of life for the silence watchdog
            "-p", prompt_gemini,
        ]
        o_cmd = [
            OPENCODE_BIN, "run",
            "--format", "json",  # JSONL events: carries token counts (step_finish) for usage tracking
            "--standalone",
            "--agent", persona,
            "--model", glm_model,
            "--auto",
            "--archived",
            "--title", f"squad:{slug}:{slice_id}",
            prompt_opencode,
        ]
        return g_cmd, o_cmd

    before = git_changed_paths(work_dir)
    resume_text = ""
    if slice_spec.get("resume_from"):
        resume_text = _resume_context(base_repo, slug, str(slice_spec["resume_from"]), work_dir, allowed_paths)
    gemini_cmd, opencode_cmd = build_cmds(resume_text)
    opencode_mcp_override = json.dumps(
        {
            "mcp": {
                "Playwright": {"enabled": bool(slice_spec.get("run_e2e", False))},
                "sequentialthinking": {"enabled": complexity != "fast"},
                "sonarqube": {"enabled": False},
                "azure": {"enabled": False},
                "postman": {"enabled": False},
                "yargi-mcp": {"enabled": False},
                "hindsight": {"enabled": False},
            }
        }
    )

    def run_primary() -> dict[str, Any]:
        if chosen_engine == "codex":   # Codex accounts first (same prompt + schema), Claude only when none can take it
            r = run_worker_subprocess(gemini_cmd, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout,
                                      skip_primary="engine codex selected")
            if r.get("no_engine"):
                r = run_worker_subprocess(gemini_cmd, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout)
                r.setdefault("actual_model", gemini_model)
            return r
        if chosen_engine == "gemini":
            r = run_worker_subprocess(gemini_cmd, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout)
            r.setdefault("actual_model", gemini_model)
            return r
        r = run_opencode_with_gemini_failover(
            opencode_cmd=opencode_cmd,
            gemini_fallback_cmd=gemini_cmd,
            cwd=work_dir,
            persona=persona,
            task_slug=slice_slug,
            opencode_extra_env={"OPENCODE_CONFIG_CONTENT": opencode_mcp_override},
            fallback_model=gemini_model,
            timeout_sec=slice_timeout,
        )
        r.setdefault("actual_model", glm_model)
        return r

    def run_retry(prev_model: str, why: str) -> tuple[dict[str, Any] | None, str]:
        """One more attempt on the next engine of the chain (glm -> gemini -> codex -> claude), same contract, told
        what the failed attempt left on disk. None = no engine left / no time left."""
        prev_engine = _engine_of(prev_model)
        if prev_engine == "claude":
            return None, ""
        rem = _remaining_sec()
        if rem is not None and rem < _env_int("SQUAD_RETRY_MIN_SEC", 240):
            return None, ""
        r_gemini, _ = build_cmds(_resume_context(base_repo, slug, slice_id, work_dir, allowed_paths,
                                                 previous={"status": f"{why} on {prev_model}",
                                                           "error": "killed before it could report; see the disk state below"}))
        if prev_engine == "glm" and not providers.is_down("gemini"):
            nxt = "gemini"
            _emit_event("failover", sender=persona, recipient=persona, repo=str(work_dir), task_slug=slice_slug,
                                 model=gemini_model, status="warn", headline=f"retry ladder: {prev_model} {why} -> {gemini_model}"[:300])
            r = run_worker_subprocess(r_gemini, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout)
            r.setdefault("actual_model", gemini_model)
            return r, nxt
        if prev_engine == "codex":
            built = _claude_fallback_cmd(r_gemini)
            if built is None:
                return None, ""
            ccmd = built[0]
            cmodel = ccmd[ccmd.index("--model") + 1]
            _emit_event("failover", sender=persona, recipient=persona, repo=str(work_dir), task_slug=slice_slug,
                                 model=f"claude-{cmodel}", status="warn", headline=f"retry ladder: {prev_model} {why} -> Claude {cmodel}"[:300])
            r = run_worker_subprocess(ccmd, work_dir, persona, slice_slug, slice_timeout, {"SQUAD_WORKER": "1"}, allow_claude_fallback=False)
            r.setdefault("actual_model", f"claude-{cmodel}")
            return r, "claude"
        r = run_worker_subprocess(r_gemini, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout,
                                  skip_primary=f"{prev_model} {why}")
        if r.get("no_engine"):
            return None, ""
        return r, _engine_of(str(r.get("actual_model") or ""))

    try:
        attempts: list[dict[str, Any]] = []
        try:
            res = run_primary()
        except OSError as exc:   # the engine's CLI is missing / not executable: a crash for the retry ladder
            res = {"returncode": 127, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}", "duration_sec": 0.0,
                   "actual_model": gemini_model if chosen_engine == "gemini" else glm_model}
        attempts.append({"engine": chosen_engine, "model": res.get("actual_model"), "rc": res.get("returncode"),
                         "status": _slice_status(res, None), "duration_sec": res.get("duration_sec"),
                         "failover_used": bool(res.get("failover_used"))})
        why = _infra_failure(res)
        if why and _retry_enabled():
            attempts[-1]["reason"] = why
            try:
                retry, nxt = run_retry(str(res.get("actual_model") or ""), why)
            except OSError:
                retry, nxt = None, ""
            if retry is not None:
                attempts.append({"engine": nxt, "model": retry.get("actual_model"), "rc": retry.get("returncode"),
                                 "status": _slice_status(retry, None), "duration_sec": retry.get("duration_sec"),
                                 "failover_used": bool(retry.get("failover_used")), "retry_of": why})
                retry["duration_sec"] = round(float(res.get("duration_sec") or 0) + float(retry.get("duration_sec") or 0), 2)
                retry["failover_used"] = True
                res = retry
        effective_model = str(res.get("actual_model") or (gemini_model if chosen_engine == "gemini" else glm_model))
        failover_used = bool(res.get("failover_used"))

        # evaluated NOW (not at submit time): waves that started after this one still count as siblings
        sib_now = sibling_allowed() if callable(sibling_allowed) else sibling_allowed
        shared = sib_now if work_dir == base_repo else None  # isolated worktrees cannot see sibling edits
        violations = enforce_post_run_scope(work_dir, before, persona, slice_slug,
                                            sibling_allowed=shared, own_allowed=allowed_paths)
        after = git_changed_paths(work_dir)
        touched_all = sorted(after - before)
        if shared:
            touched_all = [r for r in touched_all
                           if not (guardrail.glob_matches(r, shared) and not guardrail.glob_matches(r, allowed_paths))]

        failed_run = int(res.get("returncode") or 0) != 0
        disk_state = _disk_state(work_dir, allowed_paths) if failed_run else None

        # If isolated worktree was used, copy authorized touched files back to base_repo
        if wt_dir and work_dir == wt_dir:
            for rel in touched_all:
                src_f = wt_dir / rel
                dst_f = base_repo / rel
                if src_f.is_file():
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_f, dst_f)
                elif not src_f.exists() and dst_f.is_file():
                    dst_f.unlink(missing_ok=True)

        # touched_files = only what lies inside this slice's own allowed_paths; the rest is reported separately
        if allowed_paths:
            touched_in_slice = [r for r in touched_all if guardrail.glob_matches(r, allowed_paths)]
        else:
            touched_in_slice = list(touched_all)
        foreign = [r for r in touched_all if r not in touched_in_slice]

        error = ""
        if failed_run:
            # A failed/timed-out worker has no trustworthy answer: never parse its stdout (it is a step_start event or half a reply)
            rc = int(res.get("returncode") or 0)
            stdout_tail = (res.get("stdout") or "")[-1500:]
            stderr_tail = (res.get("stderr") or "")[-600:]
            kind = _slice_status(res, None)
            parsed = {"status": kind, "summary": stderr_tail or f"worker exited with code {rc}",
                      "stdout_tail": stdout_tail}
            error = f"worker {'stalled' if kind == 'stalled' else 'timed out' if rc == 124 else 'failed'} (exit {rc}): {stderr_tail[-300:]}".strip()
        else:
            parsed = _result_from_run(res)
        status = _slice_status(res, parsed)
        verification = None
        if not failed_run and persona in ("core-implementer", "ui-specialist"):
            status, verification = _verify_done(status, parsed, test_command)
            if status == "unverified" and isinstance(parsed, dict):
                parsed = {**parsed, "status": "unverified"}
        out_record = {
            "slice_id": slice_id,
            "persona": persona,
            "engine_selected": chosen_engine,
            "model": effective_model,
            "status": status,
            "failover_used": failover_used,
            "duration_sec": res["duration_sec"],
            "returncode": res["returncode"],
            "timeout_sec": slice_timeout,
            "timeout_source": timeout_source,
            "attempts": attempts,
            "changed_files": touched_in_slice,   # from git, never from the worker's own claim
            "touched_files": touched_in_slice,
            "foreign_touched": foreign,
            "scope_violations_reverted": violations,
            "output": parsed,
            "log_file": f".ai/specs/{slug}/{slice_id}.log",
        }
        if slice_spec.get("resume_from"):
            out_record["resumed_from"] = str(slice_spec["resume_from"])
        if verification is not None:
            out_record["verification"] = verification
        if pack_block:
            out_record["context_pack"] = True
        if error:
            out_record["error"] = error
            out_record["disk_state"] = disk_state
            if touched_in_slice or (disk_state or {}).get("git_status", "").strip():
                out_record["resume_hint"] = (f"Partial work is on disk (disk_state). Re-dispatch with slices[].resume_from='{slice_id}' "
                                             "(same allowed_paths, the remaining scope only) to continue from it instead of starting over.")
        if res.get("routing_hint"):
            out_record["routing_hint"] = res["routing_hint"]
        emitted = dict(parsed) if isinstance(parsed, dict) else {}
        if emitted:
            emitted["changed_files"] = touched_in_slice   # what git saw, not what the worker claimed (often null)
        _emit_result(persona, base_repo, slug, effective_model, emitted, failover_used, rc=res.get("returncode"))
        (base_repo / ".ai" / "specs" / slug / f"02-slice-{slice_id}.json").write_text(
            json.dumps(out_record, indent=2), encoding="utf-8"
        )
        return out_record
    finally:
        _DL.slice_log = None
        slog.close()
        if wt_dir and wt_dir.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(base_repo),
                capture_output=True,
                check=False,
            )
            shutil.rmtree(wt_dir, ignore_errors=True)


_SLUG_LOCKS: dict[str, threading.Lock] = {}
_SLUG_LOCKS_GUARD = threading.Lock()
_ACTIVE_WAVES: dict[tuple[str, str], list[str]] = {}   # (repo, slug) -> every allowed path of the wave that is running now
_ACTIVE_GUARD = threading.Lock()
WAVE_RESULT_FILE = "02-parallel-wave.json"
WAVE_STATUS_FILE = "02-wave-status.json"
WAVE_HEARTBEAT_SEC = 30
WAVE_LOST_AFTER_SEC = 150   # a "running" status not refreshed for this long belongs to a dead server process


def _slug_lock(repo: pathlib.Path, slug: str) -> threading.Lock:
    with _SLUG_LOCKS_GUARD:
        return _SLUG_LOCKS.setdefault(f"{repo}::{slug}", threading.Lock())


def _write_json_atomic(path: pathlib.Path, data: Any) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _clean_slice_id(spec: dict[str, Any]) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", str(spec.get("slice_id", "?")).strip())


def tool_dispatch_parallel_wave(args: dict[str, Any]) -> dict[str, Any]:
    """Executes multiple independent persona slices concurrently across GLM 5.4 and Gemini 4.

    Several waves may run at once (the server handles tool calls concurrently); two waves on the SAME task_slug are
    serialized. The result file .ai/specs/<slug>/02-parallel-wave.json is ALWAYS written (also on timeout, cancel, crash)
    and a live 02-wave-status.json says running / finished, so the lead can tell "still running" from "lost"."""
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", args["task_slug"].strip()).strip("-")
    task_dir = ai_dir / "specs" / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    _set_board_repo(slug, repo_root)

    slices = [dict(s) for s in args["slices"]]   # private copies: the engine decision is stored on them

    # Slice budget: too many files per slice is the main cause of worker timeouts. Reject before any worker runs
    # (SQUAD_SLICE_SIZE_POLICY=warn: run anyway and flag it).
    oversized, size_notes, engines = _check_slice_sizes(slices, repo_root)
    for i, s in enumerate(slices):
        s["_engine"] = engines[i]
        s["_context_pack"] = s.get("context_pack") or args.get("context_pack")
        s["_plan_path"] = args.get("plan_path")
        s["_test_command"] = s.get("test_command") or args.get("test_command")
    size_policy = (os.environ.get("SQUAD_SLICE_SIZE_POLICY") or "reject").strip().lower()
    if oversized and size_policy != "warn":
        max_any, max_glm = _slice_limits()
        return {"status": "error", "error_code": "slice_too_large", "task_slug": slug, "oversized_slices": oversized,
                "error": (f"{len(oversized)} slice(s) exceed the slice budget (max {max_any} files per slice, {max_glm} on GLM; "
                          "counted from planned_files or allowed_paths). Nothing was started. Split each listed slice into "
                          "smaller slices (or later waves) and dispatch again.")}

    use_worktree = bool(args.get("isolate_worktrees", False))
    if use_worktree:
        # Isolated worktrees copy results back to the shared tree: two slices owning the same exact file would race
        seen_exact: dict[str, str] = {}
        for s in slices:
            sid = s["slice_id"]
            for pat in s.get("allowed_paths") or []:
                if "*" not in pat:
                    norm = pat.lstrip("./")
                    if norm in seen_exact:
                        return {
                            "status": "error",
                            "error": f"Parallel slice collision: exact file '{norm}' is claimed by both '{seen_exact[norm]}' and '{sid}'. Keep parallel slices disjoint!",
                        }
                    seen_exact[norm] = sid

    parent_dl = getattr(_DL, "deadline", None)
    base_t = getattr(_DL, "received", None) or time.time()
    try:
        wave_cap = int(args.get("wave_timeout_sec") or WAVE_DEADLINE_SEC)
    except (TypeError, ValueError):
        wave_cap = WAVE_DEADLINE_SEC
    wave_cap = max(_MIN_WORKER_SEC, min(wave_cap, WAVE_DEADLINE_MAX_SEC))
    wave_dl = Deadline(base_t + wave_cap, parent_dl)   # counted from when the request was READ, so queueing is not free

    lock = _slug_lock(repo_root, slug)
    wait = max(0.0, wave_dl.at - time.time())
    if not lock.acquire(timeout=wait):
        return {"status": "error", "task_slug": slug,
                "error": f"Another wave on task_slug '{slug}' is still running and did not finish within this call's time budget. "
                         f"Poll wave_result {{task_slug: '{slug}'}} instead of dispatching again."}
    key = (str(repo_root), slug)
    try:
        # Allow inline contract creation in the same call to save an extra round-trip!
        if args.get("plan_markdown"):
            all_allowed: list[str] = []
            for s in slices:
                for p in s.get("allowed_paths") or []:
                    if p not in all_allowed:
                        all_allowed.append(p)
            tool_init_task_contract(
                {
                    "workspace_dir": str(repo_root),
                    "task_slug": slug,
                    "plan_markdown": args["plan_markdown"],
                    "allowed_paths": all_allowed,
                    "forbidden_paths": args.get("forbidden_paths") or [],
                }
            )
        elif not (task_dir / "01-plan.md").is_file():
            return {"status": "error", "error": f"Missing .ai/specs/{slug}/01-plan.md. Pass plan_markdown or call init_task_contract first."}
        gate = _round_gate(task_dir, slug, "wave", args, repo_root)
        if gate is not None:
            return gate
        notes = list(size_notes)
        if oversized:   # policy "warn"
            notes += [f"slice '{o['slice_id']}' has {o['n_files']} files (limit {o['limit']} on {o['engine']}): split it next time"
                      for o in oversized]
        summary = _run_wave({**args, "_notes": notes}, repo_root, slug, task_dir, slices, wave_dl, key)
        for r in summary.get("results") or []:
            out = r.get("output") if isinstance(r.get("output"), dict) else {}
            if r.get("persona") == "qa-engineer" and out.get("verdict"):
                _record_verdict(task_dir, f"wave:{r.get('slice_id')}", str(out["verdict"]), str(out.get("summary") or ""))
        st = _load_task_state(task_dir)
        summary["counts"] = _task_counts(st)
        summary["limits"] = {k: v for k, v in _task_limits(st).items() if k in ("max_fix_rounds", "max_waves", "budget_units")}
        return summary
    finally:
        with _ACTIVE_GUARD:
            _ACTIVE_WAVES.pop(key, None)
        lock.release()


def _norm_glob(p: str) -> str:
    p = str(p).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _has_wild(p: str) -> bool:
    return any(c in p for c in "*?[")


def _glob_overlap(a: str, b: str) -> bool:
    """Could some path match both allowed_paths patterns? Conservative: True unless provably disjoint (different
    literal directory prefix, or incompatible literal suffix such as *.cs vs *.ts)."""
    a, b = _norm_glob(a), _norm_glob(b)
    if not _has_wild(a) and not _has_wild(b):
        ad, bd = a.rstrip("/"), b.rstrip("/")
        return ad == bd or ad.startswith(bd + "/") or bd.startswith(ad + "/")
    if not _has_wild(a):
        return guardrail.glob_matches(a, [b])
    if not _has_wild(b):
        return guardrail.glob_matches(b, [a])

    def prefix(p: str) -> str:
        return p[:min(p.index(c) for c in "*?[" if c in p)]

    def suffix(p: str) -> str:
        return p[max(p.rindex(c) for c in "*?]" if c in p) + 1:]

    pa, pb = prefix(a), prefix(b)
    if not (pa.startswith(pb) or pb.startswith(pa)):
        return False
    sa, sb = suffix(a), suffix(b)
    return sa.endswith(sb) or sb.endswith(sa)


def _overlap_groups(slices: list[dict[str, Any]]) -> list[list[int]]:
    """Connected components of slices whose allowed_paths overlap (slice order kept inside a component)."""
    parent = list(range(len(slices)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    paths = [s.get("allowed_paths") or [] for s in slices]
    for i in range(len(slices)):
        for j in range(i + 1, len(slices)):
            if find(i) != find(j) and any(_glob_overlap(x, y) for x in paths[i] for y in paths[j]):
                parent[find(j)] = find(i)
    groups: dict[int, list[int]] = {}
    for i in range(len(slices)):
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values(), key=lambda g: g[0])


def _run_wave(args: dict[str, Any], repo_root: pathlib.Path, slug: str, task_dir: pathlib.Path,
              slices: list[dict[str, Any]], wave_dl: Deadline, key: tuple[str, str]) -> dict[str, Any]:
    use_worktree = bool(args.get("isolate_worktrees", False))
    wall_start = time.time()
    max_workers = max(1, min(len(slices), 6))
    results: list[dict[str, Any]] = []
    own_all = [p for o in slices for p in (o.get("allowed_paths") or [])]
    with _ACTIVE_GUARD:
        _ACTIVE_WAVES[key] = own_all

    result_path = task_dir / WAVE_RESULT_FILE
    if result_path.is_file():   # a new wave supersedes the old result, but keep it readable
        try:
            os.replace(result_path, task_dir / "02-parallel-wave.prev.json")
        except OSError:
            pass
    status_path = task_dir / WAVE_STATUS_FILE

    def _status(state: str, **extra: Any) -> None:
        try:
            _write_json_atomic(status_path, {
                "state": state, "task_slug": slug, "pid": os.getpid(), "started_at": round(wall_start, 3),
                "updated_at": round(time.time(), 3), "deadline_at": round(wave_dl.at, 3),
                "slices": [_clean_slice_id(sp) for sp in slices],
                "done": [r["slice_id"] for r in list(results)], **extra})
        except OSError:
            pass

    _status("running")

    def _siblings(i: int) -> list[str]:
        own = [p for j, o in enumerate(slices) if j != i for p in (o.get("allowed_paths") or [])]
        with _ACTIVE_GUARD:   # other waves editing this same working tree are siblings too (shared worktree only)
            other = [p for k, v in _ACTIVE_WAVES.items() if k[0] == key[0] and k != key for p in v]
        return own + other

    def _failed(spec: dict[str, Any], exc: BaseException) -> dict[str, Any]:
        return {"slice_id": _clean_slice_id(spec),
                "persona": spec.get("persona", ""), "engine_selected": "", "model": "", "failover_used": False,
                "duration_sec": 0, "returncode": 1, "touched_files": [], "foreign_touched": [], "scope_violations_reverted": [],
                "output": {"status": "failed", "summary": f"{type(exc).__name__}: {exc}"[:600]},
                "error": f"{type(exc).__name__}: {exc}"}

    # Slices sharing one worktree must own disjoint paths: overlapping ones run one after another (never rejected),
    # disjoint groups still run in parallel.
    groups = [[i] for i in range(len(slices))] if use_worktree else _overlap_groups(slices)
    seq_groups = [[_clean_slice_id(slices[i]) for i in g] for g in groups if len(g) > 1]
    res_lock = threading.Lock()

    def _run_group(group: list[int]) -> None:
        for i in group:
            spec = slices[i]
            try:  # one crashed slice must not lose the results of the others
                r = _with_deadline(_run_single_slice, wave_dl)(i, spec, repo_root, slug, use_worktree,
                                                               (lambda i=i: _siblings(i)) if not use_worktree else None)
            except Exception as exc:
                r = _failed(spec, exc)
            with res_lock:
                results.append(r)

    crashed: BaseException | None = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(len(groups), max_workers))) as pool:
            pending = {pool.submit(_run_group, g) for g in groups}
            while pending:
                done, pending = concurrent.futures.wait(pending, timeout=WAVE_HEARTBEAT_SEC,
                                                        return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done:
                    fut.result()
                _status("running")
    except BaseException as exc:   # noqa: BLE001 - whatever happened, the result file below must still be written
        crashed = exc

    # Sort back into original slice order
    order = {_clean_slice_id(s): i for i, s in enumerate(slices)}
    results.sort(key=lambda r: order.get(r["slice_id"], 999))
    missing = [_clean_slice_id(s) for s in slices if _clean_slice_id(s) not in {r["slice_id"] for r in results}]
    wall_sec = round(time.time() - wall_start, 2)
    sum_individual_sec = round(sum(r["duration_sec"] for r in results), 2)
    timed_out = [r["slice_id"] for r in results if r.get("returncode") == 124]
    clean = all(r["returncode"] == 0 and not r["scope_violations_reverted"] for r in results) and not missing and crashed is None

    wave_summary = {
        "status": "error" if crashed is not None else ("completed" if clean else "partial_issues"),
        "task_slug": slug,
        "slices_count": len(results),
        "wall_clock_sec": wall_sec,
        "sequential_equivalent_sec": sum_individual_sec,
        "speedup_factor": round(sum_individual_sec / max(wall_sec, 0.1), 2),
        "results": results,
    }
    if timed_out:
        wave_summary["timed_out_slices"] = timed_out
    if missing:
        wave_summary["slices_without_result"] = missing
    if crashed is not None:
        wave_summary["error"] = f"{type(crashed).__name__}: {crashed}"
    hints = sorted({r["routing_hint"] for r in results if r.get("routing_hint")})
    if hints:
        wave_summary["routing_hint"] = " ".join(hints)
    stalled = [r["slice_id"] for r in results if r.get("status") == "stalled"]
    if stalled:
        wave_summary["stalled_slices"] = stalled
    retried = [r["slice_id"] for r in results if len(r.get("attempts") or []) > 1]
    if retried:
        wave_summary["retried_slices"] = retried
    notes = list(args.get("_notes") or [])
    if seq_groups:
        wave_summary["sequential_groups"] = seq_groups
        notes += [f"slices {', '.join(g)} have overlapping allowed_paths in one worktree: ran them one after another, not in parallel"
                  for g in seq_groups]
    if notes:
        wave_summary["notes"] = notes
    wave_summary["server_sha"] = SERVER_SHA
    try:
        _write_json_atomic(result_path, wave_summary)
    finally:
        _status("finished" if crashed is None else "crashed", status=wave_summary["status"])
    if isinstance(crashed, (KeyboardInterrupt, SystemExit)):
        raise crashed
    return wave_summary


def tool_wave_result(args: dict[str, Any]) -> dict[str, Any]:
    """Result (or live state) of a dispatch_parallel_wave: running / lost / the final 02-parallel-wave.json."""
    repo_root = find_repo_root_real(args["workspace_dir"])
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(args["task_slug"]).strip()).strip("-")
    task_dir = repo_root / ".ai" / "specs" / slug
    status: dict[str, Any] = {}
    sp = task_dir / WAVE_STATUS_FILE
    if sp.is_file():
        try:
            status = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = {}
    rp = task_dir / WAVE_RESULT_FILE
    if status.get("state") == "running":
        age = time.time() - float(status.get("updated_at") or 0)
        partial = []
        for f in sorted(task_dir.glob("02-slice-*.json")):
            try:
                if f.stat().st_mtime >= float(status.get("started_at") or 0):
                    partial.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        if age <= WAVE_LOST_AFTER_SEC:
            return {"status": "running", "task_slug": slug, "wave": status, "finished_slices": partial,
                    "hint": "Wave still running. Call wave_result again later; do not dispatch the same slices again."}
        return {"status": "lost", "task_slug": slug, "wave": status, "finished_slices": partial,
                "hint": f"No heartbeat for {int(age)}s: the server process that ran this wave is gone. Check git status / the slice logs "
                        f"(.ai/specs/{slug}/<slice>.log) for what is on disk before retrying with narrower slices."}
    if rp.is_file():
        try:
            return json.loads(rp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"status": "error", "task_slug": slug, "error": f"{WAVE_RESULT_FILE} unreadable: {exc}"}
    return {"status": "none", "task_slug": slug, "hint": "No wave has been dispatched for this task_slug (or its result was removed)."}


# ---------------------------------------------------------------------------
# Compact wave view (G19): what the lead gets back by default. The full record stays in 02-parallel-wave.json and
# behind wave_result {detail: true}.
# ---------------------------------------------------------------------------
_COMPACT_TOOLS = ("dispatch_parallel_wave", "wave_result")


def _compact_slice(r: dict[str, Any]) -> dict[str, Any]:
    out = r.get("output") if isinstance(r.get("output"), dict) else {}
    viol = r.get("scope_violations_reverted") or []
    changed = r.get("changed_files")
    if changed is None:
        changed = r.get("touched_files") or []
    status = (r.get("status") or out.get("status") or out.get("verdict")
              or ("ok" if r.get("returncode") == 0 else "failed"))
    c: dict[str, Any] = {
        "id": r.get("slice_id"),
        "rc": r.get("returncode"),
        "status": status,
        "engine": r.get("engine_selected") or "",
        "model": r.get("model") or "",
        "attempts": max(1, len(r.get("attempts") or [])),
        "changed_files": list(changed),
        "n_touched": len(changed) + len(r.get("foreign_touched") or []),
        "summary": _clean(out.get("summary"), 200),
        "violations": {"count": len(viol), "sample": [_clean(v, 160) for v in viol[:3]]},
    }
    if out.get("verdict"):
        c["verdict"] = out.get("verdict")
        c["tests_failed"] = out.get("tests_failed")
        c["tests_total"] = out.get("tests_total")
        fails = out.get("failures") if isinstance(out.get("failures"), list) else []
        c["failures"] = {"count": len(fails), "sample": [_clean(f if isinstance(f, str) else json.dumps(f), 160)
                                                         for f in fails[:3]]}
        if not c["summary"]:
            c["summary"] = _clean(f"verdict={out.get('verdict')} tests {out.get('tests_passed')}/{out.get('tests_total')} "
                                  f"failed={out.get('tests_failed')}", 200)
    if r.get("error"):
        c["error"] = _clean(r["error"], 200)
    if r.get("resume_hint"):
        c["resume_from"] = r.get("slice_id")
    return c


def _compact_wave_view(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    out = dict(data)
    slug = out.get("task_slug") or ""
    touched = False
    for key in ("results", "finished_slices"):
        if isinstance(out.get(key), list):
            out[key] = [_compact_slice(r) if isinstance(r, dict) else r for r in out[key]]
            touched = True
    if touched:
        out.pop("sequential_equivalent_sec", None)
        out.pop("speedup_factor", None)
        out["detail"] = (f"compact view; full per-slice records (output, disk_state, violations, verification): "
                         f"wave_result {{task_slug: '{slug}', detail: true}} or .ai/specs/{slug}/{WAVE_RESULT_FILE}")
    return out


def tool_enrich_context_directory(args: dict[str, Any]) -> dict[str, Any]:
    """Reads existing structural context files in target_dir and dispatches parallel Gemini 4 cartographers to generate project/domain context docs inside it."""
    repo_root = find_repo_root_real(args["workspace_dir"])
    ensure_ai_dirs(repo_root)

    raw_target = args["target_dir"].strip()
    abs_target = (repo_root / raw_target).resolve() if not os.path.isabs(raw_target) else pathlib.Path(raw_target).resolve()
    try:
        rel_target = abs_target.relative_to(repo_root).as_posix()
    except ValueError:
        return {"status": "error", "error": f"target_dir '{raw_target}' must be inside workspace '{repo_root}'."}

    abs_target.mkdir(parents=True, exist_ok=True)
    existing_structural = sorted(
        str(p.relative_to(repo_root)) for p in abs_target.rglob("*") if p.is_file()
    )
    topics: list[dict[str, Any]] = args["topics"]
    complexity = args.get("complexity") or "standard"
    gemini_model = resolve_gemini_model("context-enricher", complexity, args.get("gemini_model"))
    hindsight_notes = args.get("hindsight_notes") or ""

    def _generate_topic(topic: dict[str, Any]) -> dict[str, Any]:
        filename = topic["filename"].lstrip("/")
        out_rel = f"{rel_target}/{filename}"
        focus = topic["focus"]
        source_hints = topic.get("source_paths") or ["src/**", "tests/**"]
        prompt = (
            f"You are enriching the project's context directory `{rel_target}/`.\n"
            f"1. FIRST read the existing structural context files in `{rel_target}/`: {existing_structural}. "
            "Preserve their terminology, conventions, and formatting style — DO NOT modify or overwrite existing structural files unless `{out_rel}` is explicitly one of them.\n"
            f"2. Scan the codebase focusing on {source_hints} to author `{repo_root}/{out_rel}` covering:\n{focus}\n"
            f"{('3. Incorporate these verified Hindsight project memories/decisions:\n' + hindsight_notes) if hindsight_notes else ''}\n"
            f"4. Write ONLY `{repo_root}/{out_rel}` with concrete file paths, real class/type names, data flows, invariants, and domain edge cases (zero generic filler)."
        )
        cmd = [
            AGY_BIN,
            "--agent", "repo-cartographer",
            "--model", gemini_model,
            "--dangerously-skip-permissions",
            "-p", prompt,
        ]
        res = run_worker_subprocess(
            cmd,
            repo_root,
            persona="repo-cartographer",
            extra_env={"SQUAD_CONTEXT_DIR": rel_target},
        )
        return {
            "file": out_rel,
            "returncode": res["returncode"],
            "duration_sec": res["duration_sec"],
            "exists": (repo_root / out_rel).is_file(),
        }

    wall_start = time.time()
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(topics), 5)) as pool:
        _dl = _remaining_sec()
        _abs = None if _dl is None else time.time() + _dl
        futs = [pool.submit(_with_deadline(_generate_topic, _abs), t) for t in topics]
        for f in concurrent.futures.as_completed(futs):
            results.append(f.result())

    # Re-index .ai/context/PROJECT_CONTEXT.md so all future GLM 5.4 & Gemini 4 workers see the new files!
    discovered = discover_existing_repo_context(repo_root)
    refs = "\n".join(f"- `{f}`" for f in discovered["discovered_files"])
    (repo_root / ".ai" / "context" / "PROJECT_CONTEXT.md").write_text(
        f"# Project Context ({repo_root.name})\n\n"
        f"## Authoritative Context Directory (`{rel_target}/`) & Repo Docs\n"
        f"{refs}\n",
        encoding="utf-8",
    )

    return {
        "status": "completed" if all(r["returncode"] == 0 and r["exists"] for r in results) else "partial",
        "target_dir": rel_target,
        "existing_structural_files_preserved": existing_structural,
        "wall_clock_sec": round(time.time() - wall_start, 2),
        "generated_files": results,
    }


def tool_bootstrap_project_context(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    complexity = args.get("complexity") or "standard"
    gemini_model = resolve_gemini_model("repo-cartographer", complexity, args.get("gemini_model"))
    focus_notes = args.get("focus_notes") or ""

    before = git_changed_paths(repo_root)
    prompt = (
        "Scan this repository using your context-cartographer skill and overwrite these 3 files with real, accurate project details:\n"
        f"1. `{repo_root}/.ai/context/PROJECT_CONTEXT.md` (stack, architecture layers, real build/test/lint/e2e commands, key conventions)\n"
        f"2. `{repo_root}/.ai/context/NEGATIVE_CONSTRAINTS.md` (keep universal + role sections, populate Section 3 with every project-specific rule from README.md, AGENTS.md, CLAUDE.md, or CI workflows)\n"
        f"3. `{repo_root}/.ai/context/TECH_MAP.json` (accurate backend_paths, frontend_paths, test_paths, protected_paths, commands, and project-specific forbidden_content_patterns)\n"
        f"{('Extra focus notes: ' + focus_notes) if focus_notes else ''}\n"
        "Use write_file/edit_file to update those 3 files now. Do NOT touch any file outside `.ai/context/`. Return a concise summary."
    )

    cmd = [
        AGY_BIN,
        "--agent", "repo-cartographer",
        "--model", gemini_model,
        "--dangerously-skip-permissions",
        "-p", prompt,
    ]
    res = run_worker_subprocess(cmd, repo_root, persona="repo-cartographer", timeout_sec=600)
    violations = enforce_post_run_scope(repo_root, before, "repo-cartographer", "")

    return {
        "status": "ok" if res["returncode"] == 0 and not violations else "warning",
        "model_used": res.get("actual_model", gemini_model),
        "duration_sec": res["duration_sec"],
        "context_files": [
            str(ai_dir / "context" / "PROJECT_CONTEXT.md"),
            str(ai_dir / "context" / "NEGATIVE_CONSTRAINTS.md"),
            str(ai_dir / "context" / "TECH_MAP.json"),
        ],
        "scope_violations_reverted": violations,
        "summary": res["stdout"][-3000:] if res["stdout"] else res["stderr"][-1500:],
    }


# ---------------------------------------------------------------------------
# Task limits in code (G2): rounds and budget are counted by the tools themselves, per task_slug, in state.json.
# ---------------------------------------------------------------------------
DEFAULT_MAX_FIX_ROUNDS = 3
DEFAULT_MAX_WAVES = 12
BUDGET_FALLBACK_UNITS = 3_000_000.0   # no usable history: generous, about 2x the largest task seen so far
BUDGET_FLOOR_UNITS = 1_000_000.0
_FAIL_VERDICTS = ("fail", "failed", "changes_requested", "reject", "rejected")
_STATE_LOCK = threading.RLock()       # state.json read-modify-write (waves, delegate_* and the scheduler run concurrently)
_BUDGET_CACHE: list[Any] = []


def _default_budget_units() -> tuple[float, str]:
    """(units, source). SQUAD_TASK_BUDGET_UNITS when set (0 = off); else 2 x p90 of the units one task used
    (all its slices) over the last 90 days of metrics.db, at least BUDGET_FLOOR_UNITS; else BUDGET_FALLBACK_UNITS."""
    raw = (os.environ.get("SQUAD_TASK_BUDGET_UNITS") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw)), "env"
        except ValueError:
            pass
    if _BUDGET_CACHE and time.time() - _BUDGET_CACHE[0] < 600:
        return _BUDGET_CACHE[1], _BUDGET_CACHE[2]
    value, source = BUDGET_FALLBACK_UNITS, "default"
    db = _metrics_db_path()
    if db.is_file():
        try:
            import sqlite3
            con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                rows = list(con.execute("SELECT task, units FROM usage WHERE task != '' AND ts > ?", (time.time() - 90 * 86400,)))
            finally:
                con.close()
            per: dict[str, float] = {}
            for task, units in rows:
                b = _base_slug(str(task))
                per[b] = per.get(b, 0.0) + float(units or 0)
            vals = sorted(v for v in per.values() if v > 0)
            if len(vals) >= 5:
                p90 = vals[max(0, -(-90 * len(vals) // 100) - 1)]
                value, source = max(BUDGET_FLOOR_UNITS, round(2 * p90, -3)), "p90x2"
        except Exception:
            pass
    _BUDGET_CACHE[:] = [time.time(), value, source]
    return value, source


def _task_limits(state: dict[str, Any]) -> dict[str, Any]:
    lim = dict(state.get("limits") or {})
    if "max_fix_rounds" not in lim:   # a contract from before the limits keeps its max_fix_iterations
        legacy = state.get("max_fix_iterations")
        lim["max_fix_rounds"] = int(legacy) if isinstance(legacy, int) and not isinstance(legacy, bool) else DEFAULT_MAX_FIX_ROUNDS
    lim.setdefault("max_waves", DEFAULT_MAX_WAVES)
    # Only a budget the contract set explicitly is sticky. The env / measured default is worked out on every call, so
    # SQUAD_TASK_BUDGET_UNITS=0 (or a new value) also applies to existing tasks after a restart.
    if lim.get("budget_source") != "contract" or "budget_units" not in lim:
        lim["budget_units"], lim["budget_source"] = _default_budget_units()
    return lim


def _stored_limits(lim: dict[str, Any]) -> dict[str, Any]:
    """Limits as persisted in state.json: the budget only when the contract set it (budget_source 'contract')."""
    out = dict(lim)
    if out.get("budget_source") != "contract":
        out.pop("budget_units", None)
        out.pop("budget_source", None)
    return out


def _task_spent_units(slug: str) -> float:
    try:
        return float(usage_mod.summarize(usage_mod.load_events(telemetry.TELEMETRY_DIR), task=slug)["total"]["units"])
    except Exception:
        return 0.0


def _task_counts(state: dict[str, Any]) -> dict[str, Any]:
    c = state.get("counters") or {}
    return {"waves": int(c.get("waves", 0)), "fix_rounds": int(state.get("fix_attempts", 0)),
            "worker_calls": int(c.get("worker_calls", 0))}


def _round_gate(task_dir: pathlib.Path, slug: str, kind: str, args: dict[str, Any], repo: pathlib.Path | None = None) -> dict[str, Any] | None:
    """None = go (and the round is counted); else a structured refusal. kind: wave | fix | qa.
    wave: refused once max_waves waves ran; wave/fix: refused once fix_rounds (QA/review fail verdicts) exceed
    max_fix_rounds; every kind: refused once the task's units reached budget_units. force=true + force_reason runs
    anyway; the override is logged in state.json and telemetry."""
    with _STATE_LOCK:
        state = _load_task_state(task_dir)
        lim = _task_limits(state)
        counts = _task_counts(state)
        code, why = "", ""
        if kind == "wave" and counts["waves"] >= int(lim["max_waves"]):
            code, why = "round_limit", f"{counts['waves']} waves already ran on this task (max_waves {lim['max_waves']})"
        elif kind in ("wave", "fix") and counts["fix_rounds"] > int(lim["max_fix_rounds"]):
            code, why = "round_limit", (f"{counts['fix_rounds']} failed QA/review verdicts on this task "
                                        f"(max_fix_rounds {lim['max_fix_rounds']})")
        budget = float(lim.get("budget_units") or 0)
        spent = None
        if not code and budget > 0:
            spent = _task_spent_units(slug)
            if spent >= budget:
                code, why = "budget_exceeded", f"the task used {int(spent)} units (budget_units {int(budget)})"
        if code:
            force = bool(args.get("force"))
            reason = str(args.get("force_reason") or "").strip()
            if not (force and reason):
                out = {"status": "error", "error_code": code, "task_slug": slug, "counts": counts,
                       "limits": {k: lim[k] for k in ("max_fix_rounds", "max_waves", "budget_units") if k in lim},
                       "error": f"Refused: {why}. Stop and report to the user (or re-plan) instead of another round.",
                       "override": "Only on an explicit user decision: pass force=true with force_reason='<why>' (logged)."}
                if spent is not None:
                    out["counts"]["spent_units"] = int(spent)
                if force and not reason:
                    out["error"] += " force=true needs a non-empty force_reason."
                return out
            state.setdefault("overrides", []).append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": kind,
                                                      "error_code": code, "why": why, "reason": reason[:300]})
            state["overrides"] = state["overrides"][-20:]
            _emit_event("override", sender=_lead_name(), recipient="squad-mcp", repo=str(repo or ""), task_slug=slug,
                        status="warn", headline=f"{code} overridden: {reason}"[:300], payload={"kind": kind, "why": why})
        ctr = state.setdefault("counters", {})
        ctr["worker_calls"] = int(ctr.get("worker_calls", 0)) + 1
        if kind == "wave":
            ctr["waves"] = int(ctr.get("waves", 0)) + 1
        if kind in ("wave", "fix"):
            state["round_open"] = False   # work ran since the last verdict: the next fail verdict opens a new round
        state["limits"] = _stored_limits(lim)
        _save_task_state(task_dir, state)
    return None


def _record_verdict(task_dir: pathlib.Path, source: str, verdict: str, detail: str = "") -> dict[str, Any]:
    """Store a QA / review verdict; a failing one opens the next fix round (counted against max_fix_rounds)."""
    with _STATE_LOCK:
        state = _load_task_state(task_dir)
        v = str(verdict or "").strip().lower()
        # One fix round per round: the first fail verdict after a wave / implementer run opens it; further fail
        # verdicts in the same round (other QA slices of the wave, the review after a QA fail) do not add to it.
        if v in _FAIL_VERDICTS and not state.get("round_open"):
            state["fix_attempts"] = int(state.get("fix_attempts", 0)) + 1
            state["round_open"] = True
        state.setdefault("verdicts", []).append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source": source,
                                                 "verdict": v[:40], "detail": _clean(detail, 300),
                                                 "fix_rounds_now": int(state.get("fix_attempts", 0))})
        state["verdicts"] = state["verdicts"][-50:]
        _save_task_state(task_dir, state)
        return state


# ---------------------------------------------------------------------------
# Verified "done" (G2): with a contract test command, a slice is done only when its report records that command with
# an exit code; otherwise its status is "unverified".
# ---------------------------------------------------------------------------
_DONE_STATUSES = ("done", "completed")


def _norm_cmd(c: str) -> str:
    return " ".join(str(c or "").split()).lower()


def _verify_done(status: str, parsed: Any, test_command: str) -> tuple[str, dict[str, Any] | None]:
    if not test_command or status not in _DONE_STATUSES:
        return status, None
    want = _norm_cmd(test_command)
    runs = parsed.get("verification_commands_run") if isinstance(parsed, dict) else None
    for r in runs if isinstance(runs, list) else []:
        if not isinstance(r, dict):
            continue
        got = _norm_cmd(r.get("command"))
        ec = r.get("exit_code")
        if got and want in got and isinstance(ec, int) and not isinstance(ec, bool):
            info = {"test_command": test_command, "ran": True, "exit_code": ec}
            return (status if ec == 0 else "unverified"), info
    return "unverified", {"test_command": test_command, "ran": False,
                          "note": "the report does not record the contract test command with its exit code"}


# ---------------------------------------------------------------------------
# Context pack (G17): one per task, injected once at the start of every worker prompt (shared cacheable prefix).
# ---------------------------------------------------------------------------
def _context_pack_max_bytes() -> int:
    return max(1000, _env_int("SQUAD_CONTEXT_PACK_MAX_BYTES", 24000))


def _context_pack_path(repo_root: pathlib.Path, state: dict[str, Any], explicit: Any = None,
                       plan_path: Any = None) -> pathlib.Path | None:
    def resolve(x: Any) -> pathlib.Path:
        q = pathlib.Path(str(x)).expanduser()
        return q if q.is_absolute() else repo_root / q
    for c in (explicit, state.get("context_pack")):
        if c and resolve(c).is_file():
            return resolve(c)
    for pp in (plan_path, state.get("plan_path")):
        if not pp:
            continue
        plan = resolve(pp)
        stem = plan.with_suffix("") if plan.suffix else plan
        for cand in (stem.parent / f"{stem.name}.context-pack.md", plan.parent / f"{plan.name}.context-pack.md"):
            if cand.is_file():
                return cand
    return None


def _context_pack_block(repo_root: pathlib.Path, task_dir: pathlib.Path, explicit: Any = None, plan_path: Any = None,
                        plan_text: str | None = None) -> str:
    """The <context_pack> prompt block ('' = none). Capped at SQUAD_CONTEXT_PACK_MAX_BYTES with a visible note.
    Skipped when the plan text already embeds the pack (it must appear once)."""
    try:
        state = _load_task_state(task_dir)
    except (OSError, ValueError):
        state = {}
    path = _context_pack_path(repo_root, state, explicit, plan_path)
    if path is None:
        return ""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    if plan_text is None:
        plan_text = _read_capped(task_dir / "01-plan.md", 200000)
    if text[:300] and text[:300] in (plan_text or ""):
        return ""
    cap = _context_pack_max_bytes()
    try:
        shown = path.relative_to(repo_root).as_posix()
    except ValueError:
        shown = path.name
    note = ""
    if len(raw) > cap:
        text = raw[:cap].decode("utf-8", errors="ignore").rstrip()
        note = (f"\n[context pack truncated at {cap} of {len(raw)} bytes (SQUAD_CONTEXT_PACK_MAX_BYTES); "
                f"read {shown} for the rest]")
    return (f"<context_pack source=\"{_clean(shown, 200)}\">\nTask context pack (target files, symbols, commands): use it "
            f"instead of exploring the repo from scratch.\n{text}{note}\n</context_pack>")


def tool_init_task_contract(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", args["task_slug"].strip()).strip("-")
    task_dir = ai_dir / "specs" / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    _set_board_repo(slug, repo_root)

    plan_file = task_dir / "01-plan.md"
    scope_file = task_dir / "01-scope.json"
    state_file = task_dir / "state.json"

    plan_file.write_text(args["plan_markdown"], encoding="utf-8")
    scope_payload = {
        "task_slug": slug,
        "allowed_paths": args["allowed_paths"],
        "forbidden_paths": args.get("forbidden_paths") or [],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    scope_file.write_text(json.dumps(scope_payload, indent=2), encoding="utf-8")

    with _STATE_LOCK:
        new = not state_file.is_file()
        state = {"task_slug": slug, "fix_attempts": 0, "history": []} if new else _load_task_state(task_dir)
        limits = dict(state.get("limits") or {})
        if args.get("max_fix_rounds") is not None:
            limits["max_fix_rounds"] = max(0, int(args["max_fix_rounds"]))
        elif args.get("max_fix_iterations") is not None:   # older name of the same limit
            limits["max_fix_rounds"] = max(0, int(args["max_fix_iterations"]))
        if args.get("max_waves") is not None:
            limits["max_waves"] = max(1, int(args["max_waves"]))
        if args.get("budget_units") is not None:
            limits["budget_units"], limits["budget_source"] = max(0.0, float(args["budget_units"])), "contract"
        state["limits"] = limits
        state["limits"] = _stored_limits(_task_limits(state))
        state["max_fix_iterations"] = state["limits"]["max_fix_rounds"]
        for k in ("test_command", "context_pack", "plan_path"):
            if args.get(k):
                state[k] = str(args[k])
        state.setdefault("counters", {"waves": 0, "worker_calls": 0})
        _save_task_state(task_dir, state)

    (ai_dir / "specs" / "ACTIVE_TASK").write_text(slug, encoding="utf-8")
    _emit_event(
        "contract", sender=_lead_name(), recipient="squad-mcp", repo=str(repo_root), task_slug=slug,
        status="ok", headline=f"Contract locked: {slug}",
        payload={"plan": args["plan_markdown"][:3500], "allowed_paths": args["allowed_paths"], "forbidden_paths": args.get("forbidden_paths") or []},
    )

    out = {
        "status": "initialized",
        "task_slug": slug,
        "plan_path": str(plan_file),
        "scope_path": str(scope_file),
        "git_excluded": True,
        "limits": {k: v for k, v in _task_limits(state).items() if k in ("max_fix_rounds", "max_waves", "budget_units")},
        "counts": _task_counts(state),
    }
    pack = _context_pack_path(repo_root, state)
    if pack is not None:
        out["context_pack"] = str(pack)
    return out


def _load_task_state(task_dir: pathlib.Path) -> dict[str, Any]:
    state_file = task_dir / "state.json"
    if state_file.is_file():
        return json.loads(state_file.read_text(encoding="utf-8"))
    return {"fix_attempts": 0, "max_fix_iterations": DEFAULT_MAX_FIX_ROUNDS, "history": []}


def _save_task_state(task_dir: pathlib.Path, state: dict[str, Any]) -> None:
    _write_json_atomic(task_dir / "state.json", state)


def _append_history(task_dir: pathlib.Path, entry: dict[str, Any]) -> dict[str, Any]:
    with _STATE_LOCK:
        state = _load_task_state(task_dir)
        state.setdefault("history", []).append(entry)
        _save_task_state(task_dir, state)
        return state


def _apply_verification(parsed: dict[str, Any], res: dict[str, Any], test_command: str) -> None:
    """delegate_* results: the same verified-done rule as wave slices."""
    if int(res.get("returncode") or 0) != 0 or not isinstance(parsed, dict):
        return
    status = str(parsed.get("status") or "")
    new, info = _verify_done(status, parsed, str(test_command or ""))
    if info is not None:
        parsed["verification"] = info
        parsed["status"] = new


def tool_delegate_implementer(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = args["task_slug"].strip()
    task_dir = ai_dir / "specs" / slug
    if not (task_dir / "01-plan.md").is_file():
        return {"status": "error", "error": f"Missing .ai/specs/{slug}/01-plan.md. Call init_task_contract first."}

    gate = _round_gate(task_dir, slug, "fix", args, repo_root)
    if gate is not None:
        if gate.get("error_code") == "round_limit":
            gate["message"] = "Circuit breaker tripped: maximum implementer<->QA fix cycles exceeded. Escalate root cause to user."
        return gate
    state = _load_task_state(task_dir)
    pack_block = _context_pack_block(repo_root, task_dir, args.get("context_pack"))

    glm_model = args.get("glm_model") or "zai-coding-plan/glm-5.4"
    instruction = args["instruction"]
    complexity = args.get("complexity") or "standard"
    scope_data = guardrail.load_json_safe(task_dir / "01-scope.json")
    schema_text = (SCHEMAS_DIR / "impl-result.schema.json").read_text(encoding="utf-8")

    prompt_opencode = _build_cached_worker_prompt(
        repo_root,
        task_dir / "01-plan.md",
        scope_data.get("allowed_paths") or [],
        scope_data.get("forbidden_paths") or [],
        f"ACTIVE TASK `{slug}`:\n{instruction}\nRun quiet build/compile verification before finishing.",
        inline_schema_json=schema_text,
        context_pack=pack_block,
    )
    prompt_gemini = _build_cached_worker_prompt(
        repo_root,
        task_dir / "01-plan.md",
        scope_data.get("allowed_paths") or [],
        scope_data.get("forbidden_paths") or [],
        f"ACTIVE TASK `{slug}`:\n{instruction}\nRun quiet build/compile verification before finishing.",
        inline_schema_json=None,
        context_pack=pack_block,
    )

    before = git_changed_paths(repo_root)
    cmd = [
        OPENCODE_BIN, "run",
        "--format", "json",
        "--standalone",
        "--agent", "core-implementer",
        "--model", glm_model,
        "--auto",
        "--archived",
        "--title", f"squad:{slug}:impl",
        prompt_opencode,
    ]
    # Process-level MCP isolation: do not even boot Playwright/SonarQube/Azure/Postman for core-implementer!
    opencode_mcp_override = json.dumps({
        "mcp": {
            "Playwright": {"enabled": False},
            "sequentialthinking": {"enabled": complexity != "fast"},
            "sonarqube": {"enabled": False},
            "azure": {"enabled": False},
            "postman": {"enabled": False},
            "yargi-mcp": {"enabled": False},
            "hindsight": {"enabled": False},
        }
    })
    gemini_fallback_model = resolve_gemini_model(
        "core-implementer",
        complexity,
        args.get("fallback_gemini_model"),
        retry_attempt=state.get("fix_attempts", 0),
    )
    schema_path = str(SCHEMAS_DIR / "impl-result.schema.json")
    gemini_fallback_cmd = [
        AGY_BIN,
        "--agent", "core-implementer",
        "--model", gemini_fallback_model,
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--json-schema", schema_path,
        "-p", prompt_gemini,
    ]
    res = run_opencode_with_gemini_failover(
        opencode_cmd=cmd,
        gemini_fallback_cmd=gemini_fallback_cmd,
        cwd=repo_root,
        persona="core-implementer",
        task_slug=slug,
        opencode_extra_env={"OPENCODE_CONFIG_CONTENT": opencode_mcp_override},
        fallback_model=gemini_fallback_model,
    )
    effective_model = res.get("actual_model", glm_model)
    violations = enforce_post_run_scope(repo_root, before, "core-implementer", slug)
    parsed = _result_from_run(res)
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["status"] = "blocked"
    _apply_verification(parsed, res, args.get("test_command") or state.get("test_command") or "")

    (task_dir / "02-impl-summary.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    _emit_result("core-implementer", repo_root, slug, effective_model, parsed, bool(res.get("failover_used")), rc=res.get("returncode"))
    _append_history(task_dir, {
        "step": "core-implementer",
        "model": effective_model,
        "failover": bool(res.get("failover_used")),
        "duration_sec": res["duration_sec"],
        "rc": res["returncode"],
    })
    return {
        "worker": "core-implementer",
        "model": effective_model,
        "failover_used": bool(res.get("failover_used")),
        "failover_reason": res.get("failover_reason", ""),
        "returncode": res["returncode"],
        "duration_sec": res["duration_sec"],
        "scope_violations_reverted": violations,
        "result": parsed,
        "stderr_tail": res["stderr"][-1000:] if res["returncode"] != 0 else "",
    }


def tool_delegate_ui_specialist(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = args["task_slug"].strip()
    task_dir = ai_dir / "specs" / slug
    if not (task_dir / "01-plan.md").is_file():
        return {"status": "error", "error": f"Missing .ai/specs/{slug}/01-plan.md. Call init_task_contract first."}

    gate = _round_gate(task_dir, slug, "fix", args, repo_root)
    if gate is not None:
        return gate
    state = _load_task_state(task_dir)
    complexity = args.get("complexity") or "standard"
    gemini_model = resolve_gemini_model(
        "ui-specialist",
        complexity,
        args.get("gemini_model"),
        retry_attempt=state.get("fix_attempts", 0),
    )
    instruction = args["instruction"]
    scope_data = guardrail.load_json_safe(task_dir / "01-scope.json")
    schema_path = str(SCHEMAS_DIR / "impl-result.schema.json")

    prompt = _build_cached_worker_prompt(
        repo_root,
        task_dir / "01-plan.md",
        scope_data.get("allowed_paths") or [],
        scope_data.get("forbidden_paths") or [],
        f"ACTIVE UI TASK `{slug}`:\n{instruction}\nStay inside frontend `allowed_paths` and run quiet frontend typecheck/build.",
        inline_schema_json=None,
        context_pack=_context_pack_block(repo_root, task_dir, args.get("context_pack")),
    )

    before = git_changed_paths(repo_root)
    cmd = [
        AGY_BIN,
        "--agent", "ui-specialist",
        "--model", gemini_model,
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--json-schema", schema_path,
        "-p", prompt,
    ]
    res = run_worker_subprocess(cmd, repo_root, persona="ui-specialist", task_slug=slug)
    violations = enforce_post_run_scope(repo_root, before, "ui-specialist", slug)
    parsed = _result_from_run(res)
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["status"] = "blocked"
    _apply_verification(parsed, res, args.get("test_command") or state.get("test_command") or "")

    (task_dir / "02-ui-summary.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    ui_model = res.get("actual_model", gemini_model)
    _emit_result("ui-specialist", repo_root, slug, ui_model, parsed, bool(res.get("failover_used")), rc=res.get("returncode"))
    _append_history(task_dir, {"step": "ui-specialist", "model": ui_model, "duration_sec": res["duration_sec"], "rc": res["returncode"]})
    return {
        "worker": "ui-specialist",
        "model": ui_model,
        "failover_used": bool(res.get("failover_used")),
        "returncode": res["returncode"],
        "duration_sec": res["duration_sec"],
        "scope_violations_reverted": violations,
        "result": parsed,
        "stderr_tail": res["stderr"][-1000:] if res["returncode"] != 0 else "",
    }


def tool_delegate_qa(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = args["task_slug"].strip()
    task_dir = ai_dir / "specs" / slug
    if not (task_dir / "01-plan.md").is_file():
        return {"status": "error", "error": f"Missing .ai/specs/{slug}/01-plan.md. Call init_task_contract first."}

    gate = _round_gate(task_dir, slug, "qa", args, repo_root)
    if gate is not None:
        return gate
    glm_model = args.get("glm_model") or "zai-coding-plan/glm-5.4"
    test_command = args.get("test_command") or _load_task_state(task_dir).get("test_command") or ""
    run_e2e = bool(args.get("run_e2e", False))
    pack_block = _context_pack_block(repo_root, task_dir, args.get("context_pack"))
    instruction = args.get("instruction") or "Write/verify regression tests for 01-plan.md and execute test suite."
    schema_text = (SCHEMAS_DIR / "qa-report.schema.json").read_text(encoding="utf-8")

    qa_assignment = (
        f"ACTIVE QA TASK `{slug}` (DO NOT edit production `src/**`; tests only!):\n"
        f"{instruction}\n"
        f"{('Canonical quiet test command: `' + test_command + '`') if test_command else ''}\n"
        f"{'E2E browser verification requested: use Playwright MCP or playwright-cli skill.' if run_e2e else ''}"
    )
    prompt_opencode = _build_cached_worker_prompt(
        repo_root, task_dir / "01-plan.md", ["tests/**", "test/**", "*Tests/**"], ["src/**"], qa_assignment, inline_schema_json=schema_text,
        context_pack=pack_block,
    )
    prompt_gemini = _build_cached_worker_prompt(
        repo_root, task_dir / "01-plan.md", ["tests/**", "test/**", "*Tests/**"], ["src/**"], qa_assignment, inline_schema_json=None,
        context_pack=pack_block,
    )

    before = git_changed_paths(repo_root)
    cmd = [
        OPENCODE_BIN, "run",
        "--format", "json",
        "--standalone",
        "--agent", "qa-engineer",
        "--model", glm_model,
        "--auto",
        "--archived",
        "--title", f"squad:{slug}:qa",
        prompt_opencode,
    ]
    opencode_qa_mcp_override = json.dumps({
        "mcp": {
            "Playwright": {"enabled": bool(run_e2e)},
            "sequentialthinking": {"enabled": False},
            "sonarqube": {"enabled": False},
            "azure": {"enabled": False},
            "postman": {"enabled": False},
            "yargi-mcp": {"enabled": False},
            "hindsight": {"enabled": False},
        }
    })
    state = _load_task_state(task_dir)
    complexity = args.get("complexity") or "standard"
    gemini_fallback_model = resolve_gemini_model(
        "qa-engineer",
        complexity,
        args.get("fallback_gemini_model"),
        retry_attempt=state.get("fix_attempts", 0),
    )
    qa_schema_path = str(SCHEMAS_DIR / "qa-report.schema.json")
    gemini_qa_fallback_cmd = [
        AGY_BIN,
        "--agent", "qa-engineer",
        "--model", gemini_fallback_model,
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--json-schema", qa_schema_path,
        "-p", prompt_gemini,
    ]
    res = run_opencode_with_gemini_failover(
        opencode_cmd=cmd,
        gemini_fallback_cmd=gemini_qa_fallback_cmd,
        cwd=repo_root,
        persona="qa-engineer",
        task_slug=slug,
        opencode_extra_env={"OPENCODE_CONFIG_CONTENT": opencode_qa_mcp_override},
        fallback_model=gemini_fallback_model,
    )
    effective_qa_model = res.get("actual_model", glm_model)
    violations = enforce_post_run_scope(repo_root, before, "qa-engineer", slug)
    parsed = _result_from_run(res, qa=True)
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["verdict"] = "blocked"

    (task_dir / "03-qa-report.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    _emit_result("qa-engineer", repo_root, slug, effective_qa_model, parsed, bool(res.get("failover_used")), rc=res.get("returncode"))

    with _STATE_LOCK:
        state = _record_verdict(task_dir, "delegate_qa", str(parsed.get("verdict") or ""), str(parsed.get("summary") or ""))
        state = _append_history(task_dir, {
            "step": "qa-engineer",
            "model": effective_qa_model,
            "failover": bool(res.get("failover_used")),
            "verdict": parsed.get("verdict", "unknown"),
            "fix_attempts_now": int(state.get("fix_attempts", 0)),
            "duration_sec": res["duration_sec"],
        })

    return {
        "worker": "qa-engineer",
        "model": effective_qa_model,
        "failover_used": bool(res.get("failover_used")),
        "failover_reason": res.get("failover_reason", ""),
        "returncode": res["returncode"],
        "duration_sec": res["duration_sec"],
        "fix_attempts": int(state.get("fix_attempts", 0)),
        "max_fix_iterations": _task_limits(state)["max_fix_rounds"],
        "scope_violations_reverted": violations,
        "qa_report": parsed,
    }


def tool_collect_review_bundle(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    slug = args["task_slug"].strip()
    task_dir = repo_root / ".ai" / "specs" / slug

    status_out = subprocess.run(
        ["git", "status", "--short"], cwd=str(repo_root), text=True, encoding="utf-8", errors="replace", capture_output=True
    ).stdout
    diff_stat = subprocess.run(
        ["git", "diff", "--stat"], cwd=str(repo_root), text=True, encoding="utf-8", errors="replace", capture_output=True
    ).stdout
    # Exclude noisy lockfiles, sourcemaps, snapshots, and generated designer files; use -U2 to save ~25% diff tokens!
    diff_filtered = subprocess.run(
        ["git", "diff", "-U2", "--", ".", *DIFF_NOISE_EXCLUDES],
        cwd=str(repo_root),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    ).stdout

    max_diff_chars = int(args.get("max_diff_chars", 12000))
    truncated = len(diff_filtered) > max_diff_chars
    verdict = str(args.get("verdict") or "").strip().lower()
    if verdict and task_dir.is_dir():
        _record_verdict(task_dir, "review", verdict, str(args.get("verdict_notes") or ""))
    st = _load_task_state(task_dir) if (task_dir / "state.json").is_file() else {}
    return {
        "task_slug": slug,
        "git_status": status_out,
        "git_diff_stat": diff_stat,
        "git_diff_filtered": diff_filtered[:max_diff_chars] + ("\n...[diff capped; inspect individual files with Read line-range if needed]..." if truncated else ""),
        "scope": guardrail.load_json_safe(task_dir / "01-scope.json"),
        "impl_summary": guardrail.load_json_safe(task_dir / "02-impl-summary.json"),
        "ui_summary": guardrail.load_json_safe(task_dir / "02-ui-summary.json"),
        "qa_report": guardrail.load_json_safe(task_dir / "03-qa-report.json"),
        "state": guardrail.load_json_safe(task_dir / "state.json"),
        "team_board": _board_digest(slug, repo_root, limit=2400),
        **({"counts": _task_counts(st), "limits": {k: v for k, v in _task_limits(st).items()
                                                   if k in ("max_fix_rounds", "max_waves", "budget_units")}} if st else {}),
        **({"verdict_recorded": verdict} if verdict else {}),
    }


# ---------------------------------------------------------------------------
# MCP JSON-RPC 2.0 Server Definition
# ---------------------------------------------------------------------------


def tool_submit_idle_task(args: dict[str, Any]) -> dict[str, Any]:
    """Queue a task on ZCode's free idle-time (off-peak) lane. Asynchronous: runs minutes to hours later, no normal quota used."""
    import zcode_idle
    if not args.get("workspace_dir"):
        return {"status": "error", "error": "workspace_dir is required"}
    if args.get("mode") not in (None, "", "ask", "guarded", "plan", "full"):
        return {"status": "error", "error": "mode must be one of ask, guarded, plan, full"}
    try:
        r = zcode_idle.submit(str(args.get("title", "")), str(args.get("instructions", "")), str(args["workspace_dir"]),
                              str(args.get("mode", "")), template=str(args.get("template", "")))
    except zcode_idle.ZCodeIdleError as exc:
        return {"status": "error", "error": str(exc)}
    r["next"] = "Tell the user the task is queued. Check later with idle_task_status (include_result=true once completed); do not wait or poll in a loop."
    return r


def tool_idle_task_status(args: dict[str, Any]) -> dict[str, Any]:
    import zcode_idle
    try:
        if not args.get("task_id"):
            return {"status": "error", "error": "task_id is required"}
        return zcode_idle.status(str(args["task_id"]), bool(args.get("include_result", True)), max(200, min(int(args.get("max_chars", 12000)), 100000)))
    except zcode_idle.ZCodeIdleError as exc:
        return {"status": "error", "error": str(exc)}


def tool_list_idle_tasks(args: dict[str, Any]) -> dict[str, Any]:
    import zcode_idle
    try:
        return {"tasks": zcode_idle.list_tasks(max(1, min(int(args.get("limit", 10)), 50)))}
    except zcode_idle.ZCodeIdleError as exc:
        return {"status": "error", "error": str(exc)}

# ---------------------------------------------------------------------------
# Server-side scheduler (G10, opt-in MVP). schedule_tasks persists a task graph to <repo>/.ai/schedule.json; a
# background runner in this server process dispatches ready tasks (all depends_on done) as dispatch_parallel_wave
# calls, at most SQUAD_MAX_LANES at once and one active wave per worktree. A task is done when every slice of every
# wave reports done (and its gate_command, if any, exits 0); otherwise it becomes needs_lead and only its dependents
# wait. The lead wakes by polling schedule_status (optionally long-polling with wait_sec).
# ---------------------------------------------------------------------------
SCHEDULE_FILE = "schedule.json"
_SCHED_COND = threading.Condition(threading.RLock())
_SCHEDULES: dict[str, dict[str, Any]] = {}      # schedule file path -> schedule
_SCHED_STATE: dict[str, Any] = {"runner": None}
_SCHED_OK_SLICE = ("done", "completed", "pass")
_SCHED_FINAL = ("done", "needs_lead", "cancelled")
# gate_command runs with shell=True outside the hook guard, so it is only taken from a schedule_tasks call made in this
# server process: (schedule key, task_slug) -> command. A gate_command read back from .ai/schedule.json (which a
# worker could have written) is never run; such a task needs the lead to re-submit it.
_TRUSTED_GATES: dict[tuple[str, str], str] = {}
_UNTRUSTED_GATE_NOTE = "gate_command was not submitted to this server process (read from schedule.json): re-submit the task"


def _sched_gate_trusted(key: str, t: dict[str, Any]) -> bool:
    gate = str(t.get("gate_command") or "").strip()
    return not gate or _TRUSTED_GATES.get((key, t["task_slug"])) == gate


def _max_lanes() -> int:
    return max(1, _env_int("SQUAD_MAX_LANES", 4))


def _sched_path(repo: pathlib.Path) -> pathlib.Path:
    return repo / ".ai" / SCHEDULE_FILE


def _sched_save(key: str) -> None:
    sch = _SCHEDULES.get(key)
    if sch is None:
        return
    sch["version"] = int(sch.get("version", 0)) + 1
    sch["updated_at"] = round(time.time(), 3)
    try:
        _write_json_atomic(pathlib.Path(key), sch)
    except OSError:
        pass
    _SCHED_COND.notify_all()


def _sched_load(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("tasks"), list) else None
    except (OSError, ValueError):
        return None


def _sched_task_view(sch: dict[str, Any], t: dict[str, Any]) -> str:
    """Display state: a pending task whose dependency needs the lead is 'blocked'."""
    st = t.get("state", "pending")
    if st == "pending":
        by = {x["task_slug"]: x for x in sch["tasks"]}
        if any(by.get(d, {}).get("state") in ("needs_lead", "cancelled") for d in t.get("depends_on") or []):
            return "blocked"
        if any(by.get(d, {}).get("state") != "done" for d in t.get("depends_on") or []):
            return "waiting"
        return "ready"
    return st


def _sched_free_slots() -> bool:
    sl = providers.slots()
    return any(v["free"] != 0 for k, v in sl.items() if k in ("glm", "gemini"))


def _sched_tick() -> bool:
    """Start every ready task that fits (caller holds _SCHED_COND). False = nothing is running or startable."""
    alive = False
    # SQUAD_MAX_LANES caps the whole server process (all repositories); a schedule's max_lanes can only lower it.
    total = sum(1 for sch in _SCHEDULES.values() for t in sch["tasks"] if t.get("state") == "running")
    cap = _max_lanes()
    for key, sch in list(_SCHEDULES.items()):
        running = [t for t in sch["tasks"] if t.get("state") == "running"]
        busy_repos = {t["workspace_dir"] for t in running}
        with _ACTIVE_GUARD:
            busy_repos |= {k[0] for k in _ACTIVE_WAVES}
        lanes = int(sch.get("max_lanes") or _max_lanes())
        for t in sch["tasks"]:
            if len(running) >= lanes or total >= cap:
                break
            if _sched_task_view(sch, t) != "ready" or t["workspace_dir"] in busy_repos:
                continue
            if running and not _sched_free_slots():
                break   # every GLM/Gemini slot is taken: a new lane would only queue
            if not _sched_gate_trusted(key, t):
                t.update(state="needs_lead", error=_UNTRUSTED_GATE_NOTE)
                _sched_save(key)
                continue
            t.update(state="running", started_at=round(time.time(), 3), error="")
            total += 1
            running.append(t)
            busy_repos.add(t["workspace_dir"])
            threading.Thread(target=_sched_run_task, args=(key, t["task_slug"]), daemon=True,
                             name=f"sched-{t['task_slug']}").start()
            _emit_event("schedule", sender="squad-mcp", recipient=_lead_name(), repo=t["workspace_dir"], task_slug=t["task_slug"],
                        status="working", headline=f"scheduler started {t['task_slug']}")
            _sched_save(key)
        if running or any(_sched_task_view(sch, t) in ("ready",) for t in sch["tasks"]):
            alive = True
    return alive


def _sched_runner() -> None:
    with _SCHED_COND:
        try:
            while _sched_tick():
                _SCHED_COND.wait(timeout=2.0)
        finally:
            _SCHED_STATE["runner"] = None


def _sched_ensure_runner() -> None:
    with _SCHED_COND:
        r = _SCHED_STATE.get("runner")
        if r is None or not r.is_alive():
            r = threading.Thread(target=_sched_runner, daemon=True, name="squad-scheduler")
            _SCHED_STATE["runner"] = r
            r.start()
        _SCHED_COND.notify_all()


def _sched_finish(key: str, slug: str, state: str, **extra: Any) -> None:
    with _SCHED_COND:
        sch = _SCHEDULES.get(key)
        t = next((x for x in (sch or {}).get("tasks", []) if x["task_slug"] == slug), None)
        if t is None:
            return
        t.update(state=state, finished_at=round(time.time(), 3), **extra)
        _emit_event("schedule", sender="squad-mcp", recipient=_lead_name(), repo=t["workspace_dir"], task_slug=slug,
                    status="ok" if state == "done" else "warn",
                    headline=f"scheduler: {slug} {state}" + (f" ({extra.get('error')})" if extra.get("error") else ""))
        _sched_save(key)


def _sched_run_task(key: str, slug: str) -> None:
    with _SCHED_COND:
        t = dict(next(x for x in _SCHEDULES[key]["tasks"] if x["task_slug"] == slug))
    try:
        waves = t.get("waves") or []
        for wi in range(int(t.get("wave_index") or 0), len(waves)):
            args: dict[str, Any] = {"workspace_dir": t["workspace_dir"], "task_slug": slug, "slices": waves[wi], "detail": True}
            for k in ("plan_markdown", "context_pack", "plan_path", "test_command", "wave_timeout_sec", "isolate_worktrees",
                      "forbidden_paths"):
                if t.get(k) not in (None, ""):
                    args[k] = t[k]
            _set_deadline(None)
            _DL.received = time.time()
            res = tool_dispatch_parallel_wave(args)
            results = res.get("results") if isinstance(res, dict) else None
            ok_states = _SCHED_OK_SLICE + (("unverified",) if t.get("gate_command") else ())
            compact = [{"id": r.get("slice_id"), "status": r.get("status") or (r.get("output") or {}).get("status")}
                       for r in results or [] if isinstance(r, dict)]
            bad = [c for c in compact if str(c["status"]) not in ok_states]
            with _SCHED_COND:
                live = next(x for x in _SCHEDULES[key]["tasks"] if x["task_slug"] == slug)
                live.setdefault("waves_run", []).append({"wave": wi, "status": (res or {}).get("status"), "slices": compact})
                live["wave_index"] = wi + 1
                _sched_save(key)
            if not isinstance(res, dict) or res.get("status") == "error" or results is None:
                err = (res or {}).get("error_code") or _clean((res or {}).get("error") or "wave error", 200)
                return _sched_finish(key, slug, "needs_lead", error=f"wave {wi + 1}: {err}")
            if bad or res.get("slices_without_result"):
                return _sched_finish(key, slug, "needs_lead",
                                     error=f"wave {wi + 1}: " + ", ".join(f"{c['id']}={c['status']}" for c in bad)[:300]
                                     or f"wave {wi + 1}: slices without result")
        gate = str(t.get("gate_command") or "").strip()
        if gate and not _sched_gate_trusted(key, t):
            return _sched_finish(key, slug, "needs_lead", error=_UNTRUSTED_GATE_NOTE)
        if gate:
            try:
                g = subprocess.run(gate, shell=True, cwd=t["workspace_dir"], text=True, capture_output=True,
                                   timeout=max(30, _env_int("SQUAD_GATE_TIMEOUT_SEC", 900)), encoding="utf-8", errors="replace")
                rc, tail = g.returncode, (g.stdout + g.stderr)[-600:]
            except subprocess.TimeoutExpired:
                rc, tail = 124, "gate command timed out"
            if rc != 0:
                return _sched_finish(key, slug, "needs_lead", error=f"gate exit {rc}", gate={"exit": rc, "tail": _clean(tail, 600)})
            return _sched_finish(key, slug, "done", gate={"exit": 0})
        return _sched_finish(key, slug, "done")
    except Exception as exc:   # noqa: BLE001 - a crashed task must free its lane
        return _sched_finish(key, slug, "needs_lead", error=f"{type(exc).__name__}: {exc}"[:300])


def _sched_validate(tasks: list[dict[str, Any]], existing: dict[str, dict[str, Any]]) -> str:
    seen: set[str] = set()
    for t in tasks:
        slug = t["task_slug"]
        if slug in seen:
            return f"duplicate task_slug '{slug}'"
        seen.add(slug)
        if not t["waves"]:
            return f"task '{slug}' has no slices"
    known = set(existing) | seen
    for t in tasks:
        for d in t["depends_on"]:
            if d not in known:
                return f"task '{t['task_slug']}' depends on unknown task '{d}'"
    graph = {**{k: list(v.get("depends_on") or []) for k, v in existing.items()}, **{t["task_slug"]: t["depends_on"] for t in tasks}}
    state: dict[str, int] = {}

    def cyclic(n: str) -> bool:
        if state.get(n) == 1:
            return True
        if state.get(n) == 2:
            return False
        state[n] = 1
        if any(cyclic(m) for m in graph.get(n, [])):
            return True
        state[n] = 2
        return False
    for n in graph:
        if cyclic(n):
            return f"dependency cycle through '{n}'"
    return ""


def tool_schedule_tasks(args: dict[str, Any]) -> dict[str, Any]:
    repo = find_repo_root_real(args["workspace_dir"])
    ensure_ai_dirs(repo)
    path = _sched_path(repo)
    key = str(path)
    tasks_in: list[dict[str, Any]] = []
    for raw in args.get("tasks") or []:
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(raw.get("task_slug") or "").strip()).strip("-")
        if not slug:
            return {"status": "error", "error": "every task needs a task_slug"}
        waves = raw.get("waves") or ([raw["slices"]] if raw.get("slices") else [])
        if not all(isinstance(w, list) and w for w in waves):
            return {"status": "error", "error": f"task '{slug}': waves must be non-empty lists of slices"}
        ws = str(find_repo_root_real(str(raw.get("workspace_dir") or repo)))
        rec = {"task_slug": slug, "workspace_dir": ws, "depends_on": [str(d) for d in raw.get("depends_on") or []],
               "waves": waves, "state": "pending", "wave_index": 0}
        for k in ("plan_markdown", "context_pack", "plan_path", "test_command", "gate_command", "wave_timeout_sec",
                  "isolate_worktrees", "forbidden_paths"):
            if raw.get(k) not in (None, ""):
                rec[k] = raw[k]
        tasks_in.append(rec)
    with _SCHED_COND:
        sch = _SCHEDULES.get(key)
        if sch is None:
            sch = _sched_load(path) or {"tasks": []}
            for t in sch["tasks"]:   # a task that was running in a server process that is gone: the lead decides
                if t.get("state") == "running":
                    t.update(state="needs_lead", error="server restarted while this task ran: check wave_result / git status")
            _SCHEDULES[key] = sch
        existing = {t["task_slug"]: t for t in sch["tasks"]}
        for slug in args.get("cancel") or []:
            t = existing.get(str(slug))
            if t is not None and t.get("state") == "pending":
                t["state"] = "cancelled"
        replace = [t for t in tasks_in if t["task_slug"] in existing]
        for t in replace:
            if existing[t["task_slug"]].get("state") == "running":
                return {"status": "error", "error": f"task '{t['task_slug']}' is running; wait for it or use another task_slug"}
        keep = {k: v for k, v in existing.items() if k not in {t["task_slug"] for t in tasks_in}}
        err = _sched_validate(tasks_in, keep)
        if err:
            return {"status": "error", "error": err}
        sch["tasks"] = list(keep.values()) + tasks_in
        for t in tasks_in:
            gate = str(t.get("gate_command") or "").strip()
            if gate:
                _TRUSTED_GATES[(key, t["task_slug"])] = gate
            else:
                _TRUSTED_GATES.pop((key, t["task_slug"]), None)
        if args.get("max_lanes"):
            sch["max_lanes"] = max(1, int(args["max_lanes"]))
        sch.setdefault("created_at", round(time.time(), 3))
        sch["pid"] = os.getpid()
        _sched_save(key)
    _sched_ensure_runner()
    return tool_schedule_status({"workspace_dir": str(repo)})


def tool_schedule_status(args: dict[str, Any]) -> dict[str, Any]:
    repo = find_repo_root_real(args["workspace_dir"])
    path = _sched_path(repo)
    key = str(path)
    try:
        wait = max(0.0, float(args.get("wait_sec") or 0))
    except (TypeError, ValueError):
        wait = 0.0
    rem = _remaining_sec()
    if rem is not None:
        wait = min(wait, max(0.0, rem - 5))
    with _SCHED_COND:
        sch = _SCHEDULES.get(key)
        loaded = sch is not None
        if sch is not None and wait > 0:
            v0, end = sch.get("version"), time.time() + wait
            while sch.get("version") == v0 and time.time() < end and any(t.get("state") not in _SCHED_FINAL for t in sch["tasks"]):
                _SCHED_COND.wait(timeout=min(1.0, end - time.time()))
        if sch is None:
            sch = _sched_load(path)
        if sch is None:
            return {"status": "none", "hint": "No schedule in this repo. Create one with schedule_tasks."}
        rows, counts = [], {}
        now = time.time()
        for t in sch["tasks"]:
            view = _sched_task_view(sch, t)
            counts[view] = counts.get(view, 0) + 1
            dur = ""
            if t.get("started_at"):
                dur = f"{int((t.get('finished_at') or now) - t['started_at'])}s"
            rows.append({"task": t["task_slug"], "state": view, "wave": f"{t.get('wave_index', 0)}/{len(t.get('waves') or [])}",
                         "deps": ",".join(t.get("depends_on") or []), "dur": dur, "note": _clean(t.get("error") or "", 160)})
        table = ["task | state | wave | deps | dur | note"] + [
            f"{r['task']} | {r['state']} | {r['wave']} | {r['deps'] or '-'} | {r['dur'] or '-'} | {r['note'] or '-'}" for r in rows]
        running = counts.get("running", 0)
        out = {"status": "finished" if all(t.get("state") in _SCHED_FINAL for t in sch["tasks"]) else "active",
               "counts": counts, "lanes": {"running": running, "max": int(sch.get("max_lanes") or _max_lanes())},
               "table": "\n".join(table), "version": sch.get("version", 0)}
        if not loaded and out["status"] == "active":
            out["status"] = "paused"
            out["hint"] = "This server process is not running the schedule (restart?). Resume with schedule_tasks {workspace_dir, tasks: []}."
        elif counts.get("needs_lead") or counts.get("blocked"):
            out["hint"] = ("Tasks in needs_lead failed (see note; slice details via wave_result). Fix and re-submit them with "
                           "schedule_tasks (same task_slug); their blocked dependents start afterwards.")
        return out


TOOLS_SPEC = [
    {
        "name": "inspect_project_context",
        "description": "Instant (<50ms) zero-setup check: discovers existing AGENTS.md, CLAUDE.md, README.md, docs/, thoughts/ and wires them into .ai/context/ without manual setup or overwriting.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir"],
            "properties": {
                "workspace_dir": {"type": "string", "description": "Absolute path to the project repository."},
            },
        },
    },
    {
        "name": "dispatch_parallel_wave",
        "description": "PRIMARY HIGH-SPEED EXECUTION TOOL: Launches multiple disjoint persona slices (Backend, Frontend, Contract/Unit Tests, Docs) SIMULTANEOUSLY in parallel across GLM 5.4 (Z.ai) and Gemini 4 (Gemini Pro), cutting wall-clock time by 2x-4x. Slices over the size budget are rejected (split them). Slices whose allowed_paths overlap run one after another. A slice that times out, stalls or hits a dead provider is retried once on the next engine automatically. Returns a compact per-slice view (detail=true for full records).",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug", "slices"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
                "plan_markdown": {"type": "string", "description": "Shared architectural contract (interfaces, DTOs, acceptance criteria) saved automatically to 01-plan.md."},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                "wave_timeout_sec": {"type": "integer", "default": 1200, "description": "Hard wall-clock cap for the whole wave, counted from when the request was read (max 1700); workers still running are killed and reported as status 'timeout' (exit 124) so the call always returns before the client's own 1800 s timeout. The result is always saved to .ai/specs/<slug>/02-parallel-wave.json (read it with wave_result)."},
                "isolate_worktrees": {"type": "boolean", "default": False, "description": "Set true when parallel slices run concurrent compiler builds that lock shared obj/target folders."},
                "detail": {"type": "boolean", "default": False, "description": "Return the full per-slice records instead of the compact view (they are always in 02-parallel-wave.json)."},
                "context_pack": {"type": "string", "description": "Path of the task's context pack (target files, symbols, commands). Injected once at the start of every worker prompt (shared cacheable prefix, max SQUAD_CONTEXT_PACK_MAX_BYTES). Default: the contract's context_pack, or <plan stem>.context-pack.md next to plan_path."},
                "plan_path": {"type": "string", "description": "Plan file of the task; its sibling <stem>.context-pack.md is used as the context pack."},
                "test_command": {"type": "string", "description": "Contract test command (default: the contract's). An implementer/UI slice is 'done' only when its report records this command with exit code 0; otherwise its status is 'unverified'."},
                "force": {"type": "boolean", "default": False, "description": "Run although a task limit (round_limit / budget_exceeded) refused it. Only on an explicit user decision; needs force_reason; logged."},
                "force_reason": {"type": "string"},
                "slices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["slice_id", "persona", "allowed_paths", "instruction"],
                        "properties": {
                            "slice_id": {"type": "string"},
                            "persona": {"type": "string", "enum": ["core-implementer", "ui-specialist", "qa-engineer", "repo-cartographer"]},
                            "allowed_paths": {"type": "array", "items": {"type": "string"}},
                            "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                            "instruction": {"type": "string"},
                            "engine": {"type": "string", "enum": ["auto", "glm", "gemini", "codex"], "default": "auto",
                                       "description": "auto = the healthy engine with the best measured success rate (then fewest units per success) for this persona in this repo once it has >= 3 runs; otherwise GLM/Gemini spread. An explicit engine is always honoured."},
                            "complexity": {
                                "type": "string",
                                "enum": ["fast", "standard", "deep"],
                                "default": "standard",
                                "description": "Selects optimal Gemini 4 tier & effort (Hydrogen / Neon / Carbon + medium/high/xhigh) for this slice.",
                            },
                            "gemini_model": {"type": "string", "description": "Optional explicit override; omit to use persona x complexity matrix."},
                            "run_e2e": {"type": "boolean", "default": False},
                            "timeout_sec": {"type": "integer", "description": "Per-worker timeout for this slice (min 60); the wave deadline is the hard cap. Omit it: the default is 2x the engine's measured p95 duration (600-1500 s). Worker output is streamed to .ai/specs/<slug>/<slice_id>.log; a worker with no sign of life for SQUAD_WORKER_SILENCE_SEC is killed as 'stalled'."},
                            "planned_files": {"type": "array", "items": {"type": "string"}, "description": "Files this slice expects to touch. With allowed_paths it is counted against the slice budget (max 6 files, 4 on GLM): bigger slices are rejected, split them."},
                            "resume_from": {"type": "string", "description": "slice_id of an earlier attempt that timed out / stalled: the worker gets that attempt's result and the current diff of its paths and continues instead of starting over."},
                            "test_command": {"type": "string", "description": "Overrides the wave/contract test command for this slice."},
                            "context_pack": {"type": "string", "description": "Overrides the wave context pack for this slice."},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "wave_result",
        "description": "Result or live state of a dispatch_parallel_wave for a task_slug: status running (still working, poll again), lost (server died, check disk), or the final per-slice results incl. disk_state of failed slices. Use this instead of re-dispatching when a wave call timed out or was cancelled.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug"],
            "properties": {"workspace_dir": {"type": "string"}, "task_slug": {"type": "string"},
                           "detail": {"type": "boolean", "default": False, "description": "Full per-slice records instead of the compact view."}},
        },
    },
    {
        "name": "enrich_context_directory",
        "description": "Reads an existing structural context folder (e.g. 'context/', 'docs/context/') without overwriting its structural files, and runs parallel Gemini 4 (1M+ context) cartographers to generate project/domain-specific context docs inside that folder.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "target_dir", "topics"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "target_dir": {"type": "string", "description": "Relative or absolute path to the user's context folder inside the repo (e.g. 'context' or 'docs/architecture')."},
                "hindsight_notes": {"type": "string", "description": "Key historical decisions retrieved by Opus 5.5 from Hindsight memory to embed into domain docs."},
                "complexity": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
                "gemini_model": {"type": "string", "description": "Optional override (defaults to gemini-4-neon-high for standard, gemini-4-carbon-medium for deep)."},
                "topics": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["filename", "focus"],
                        "properties": {
                            "filename": {"type": "string", "description": "e.g. 'domain-model.md' or 'api-flows.md'"},
                            "focus": {"type": "string", "description": "What project/domain knowledge to extract and document."},
                            "source_paths": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "bootstrap_project_context",
        "description": "Runs Gemini 4 (repo-cartographer, 1M+ context) to scan the repository and generate/update .ai/context/PROJECT_CONTEXT.md, NEGATIVE_CONSTRAINTS.md, and TECH_MAP.json (auto-hidden via .git/info/exclude).",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir"],
            "properties": {
                "workspace_dir": {"type": "string", "description": "Absolute path to the project repository."},
                "focus_notes": {"type": "string", "description": "Optional areas or rules to emphasize."},
                "complexity": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
                "gemini_model": {"type": "string", "description": "Optional override (defaults to gemini-4-hydrogen-high for fast 1M+ scanning)."},
            },
        },
    },
    {
        "name": "init_task_contract",
        "description": "Creates the locked contract (.ai/specs/<task_slug>/01-plan.md + 01-scope.json + state.json) before delegating to GLM 5.4 or Gemini 4 workers. The contract carries the task limits that the worker tools enforce themselves: waves (max_waves), fix rounds = failed QA/review verdicts (max_fix_rounds) and units (budget_units); a refused call returns error_code round_limit or budget_exceeded with the counts. Calling it again updates only the limits/fields you pass; counters are kept.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug", "plan_markdown", "allowed_paths"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string", "description": "Short kebab-case slug, e.g. '20261204-fix-token-refresh'."},
                "plan_markdown": {"type": "string", "description": "Exact step-by-step specification, acceptance criteria, and required tests."},
                "allowed_paths": {"type": "array", "items": {"type": "string"}, "description": "Glob patterns of files workers are allowed to create/modify."},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}, "description": "Glob patterns explicitly off-limits."},
                "max_fix_iterations": {"type": "integer", "description": "Older name of max_fix_rounds."},
                "max_fix_rounds": {"type": "integer", "default": 3, "description": "Fix rounds allowed after failed QA/review verdicts; the next wave/implementer call after that is refused (round_limit)."},
                "max_waves": {"type": "integer", "default": 12, "description": "dispatch_parallel_wave calls allowed on this task_slug."},
                "budget_units": {"type": "number", "description": "Unit budget of the task (all its workers). Default SQUAD_TASK_BUDGET_UNITS, else 2 x p90 of measured tasks; 0 = off."},
                "test_command": {"type": "string", "description": "Contract test command: an implementer/UI result is 'done' only when it records this command with exit 0, else 'unverified'."},
                "plan_path": {"type": "string", "description": "Plan file (e.g. thoughts/plans/<stem>.md); <stem>.context-pack.md next to it becomes the context pack."},
                "context_pack": {"type": "string", "description": "Explicit context pack file, injected once at the start of every worker prompt of this task."},
            },
        },
    },
    {
        "name": "delegate_implementer",
        "description": "Delegates backend, core logic, CLI, or refactoring implementation to GLM 5.4 (core-implementer via OpenCode + Context7 MCP) with hard scope enforcement.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug", "instruction"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
                "instruction": {"type": "string", "description": "Focused slice instruction referencing 01-plan.md."},
                "force": {"type": "boolean", "default": False, "description": "Run although a task limit (round_limit / budget_exceeded) refused it. Only on an explicit user decision; needs force_reason; logged."},
                "force_reason": {"type": "string"},
                "context_pack": {"type": "string"},
                "test_command": {"type": "string"},
                "complexity": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
                "glm_model": {"type": "string", "default": "zai-coding-plan/glm-5.4"},
            },
        },
    },
    {
        "name": "delegate_ui_specialist",
        "description": "Delegates frontend, React/TypeScript, CSS, or UI implementation to Gemini 4 (ui-specialist via Antigravity CLI) with backend files blocked.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug", "instruction"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
                "instruction": {"type": "string"},
                "force": {"type": "boolean", "default": False, "description": "Run although a task limit (round_limit / budget_exceeded) refused it. Only on an explicit user decision; needs force_reason; logged."},
                "force_reason": {"type": "string"},
                "context_pack": {"type": "string"},
                "test_command": {"type": "string"},
                "complexity": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
                "gemini_model": {"type": "string", "description": "Optional override (defaults to gemini-4-carbon-medium for standard UI, gemini-4-carbon-high for deep)."},
            },
        },
    },
    {
        "name": "delegate_qa",
        "description": "Delegates unit, integration, and optional Playwright E2E test authoring & execution to GLM 5.4 (qa-engineer). Production src/ edits are strictly blocked.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
                "instruction": {"type": "string"},
                "test_command": {"type": "string", "description": "Exact test runner command (e.g. 'dotnet test', 'pytest', 'npm test'). Default: the contract's test_command."},
                "force": {"type": "boolean", "default": False, "description": "Run although a task limit (round_limit / budget_exceeded) refused it. Only on an explicit user decision; needs force_reason; logged."},
                "force_reason": {"type": "string"},
                "context_pack": {"type": "string"},
                "run_e2e": {"type": "boolean", "default": False},
                "complexity": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
                "glm_model": {"type": "string", "default": "zai-coding-plan/glm-5.4"},
            },
        },
    },
    {
        "name": "submit_idle_task",
        "description": "Queues a NON-URGENT task on ZCode's free idle-time lane (GLM-5.3, no normal quota used). Asynchronous: it starts minutes to hours later; do not wait. Use for batch/background work (doc-sync checks, CI-failure reports, weekly summaries, read-only audits). Do not use for interactive or urgent work. Needs the ZCode desktop app installed and signed in.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir"],
            "properties": {
                "workspace_dir": {"type": "string", "description": "Project folder the task runs in."},
                "title": {"type": "string", "description": "Short title (<=60 chars). Optional with a template."},
                "instructions": {"type": "string", "description": "Self-contained prompt: goal, constraints, expected result. The task runs unattended. Optional with a template (then it is added as extra context)."},
                "template": {"type": "string", "enum": ["standup", "ci-failures", "docs-sync"], "description": "ZCode's built-in idle use cases: standup = weekly git standup summary, ci-failures = failing/flaky test report, docs-sync = docs-vs-code consistency check."},
                "mode": {"type": "string", "enum": ["ask", "guarded", "plan", "full"],
                         "description": "ask = pauses before file changes (safe for read-only analysis); full = no confirmations (only when the user explicitly wants unattended changes)."},
            },
        },
    },
    {
        "name": "idle_task_status",
        "description": "Status of an idle-time task (queued -> running -> completed/failed) and, once finished, its result text.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {"task_id": {"type": "string"}, "include_result": {"type": "boolean", "default": True}, "max_chars": {"type": "integer", "default": 12000}},
        },
    },
    {
        "name": "list_idle_tasks",
        "description": "Recent idle-time tasks with their status.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}}},
    },
    {
        "name": "collect_review_bundle",
        "description": "Collects git diff, scope contract, implementer summary, and QA report for Opus 5.5 final architectural & security review. Pass verdict to record the review decision: changes_requested / reject / fail opens a fix round (counted against max_fix_rounds).",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
                "verdict": {"type": "string", "enum": ["approve", "pass", "changes_requested", "reject", "fail"]},
                "verdict_notes": {"type": "string"},
            },
        },
    },
    {
        "name": "schedule_tasks",
        "description": ("OPT-IN server-side scheduler. Persists a task graph to <repo>/.ai/schedule.json and runs it in the background: "
                        "each task (task_slug, own workspace_dir/worktree, depends_on[], slices[] or waves[[slices]]) is dispatched as "
                        "dispatch_parallel_wave once all its dependencies are done, at most SQUAD_MAX_LANES (default 4) tasks at once, "
                        "one active wave per worktree, workers queued on the provider slots. A task is done when every slice reports "
                        "done (and gate_command exits 0); otherwise it becomes needs_lead and only its dependents wait. Returns at once: "
                        "the lead is NOT called back. Poll schedule_status (wait_sec long-polls until something changes; progress "
                        "notifications keep that call alive) and act only on needs_lead or finished. Re-submitting a task_slug replaces "
                        "it (not while running); tasks=[] resumes a schedule after a server restart; cancel=[slugs] drops pending tasks."),
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir"],
            "properties": {
                "workspace_dir": {"type": "string", "description": "Repo that holds .ai/schedule.json (and the default worktree of the tasks)."},
                "max_lanes": {"type": "integer", "description": "Concurrent tasks of this schedule. SQUAD_MAX_LANES (default 4) caps all schedules of the server together."},
                "cancel": {"type": "array", "items": {"type": "string"}},
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["task_slug"],
                        "properties": {
                            "task_slug": {"type": "string"},
                            "workspace_dir": {"type": "string", "description": "Worktree of this task (default: the schedule's repo). Tasks in the same worktree never run at the same time."},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "slices": {"type": "array", "items": {"type": "object"}, "description": "One wave, same slice objects as dispatch_parallel_wave."},
                            "waves": {"type": "array", "items": {"type": "array", "items": {"type": "object"}}, "description": "Several waves run in order; the next starts only when every slice of the previous one is done."},
                            "plan_markdown": {"type": "string"},
                            "plan_path": {"type": "string"},
                            "context_pack": {"type": "string"},
                            "test_command": {"type": "string"},
                            "gate_command": {"type": "string", "description": "Shell command run in the worktree after the last wave; non-zero exit = needs_lead (SQUAD_GATE_TIMEOUT_SEC, default 900). Only run when submitted in this server process: after a restart, re-submit tasks that have a gate."},
                            "wave_timeout_sec": {"type": "integer"},
                            "isolate_worktrees": {"type": "boolean"},
                            "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "schedule_status",
        "description": "Compact table of a schedule_tasks run (task | state | wave | deps | dur | note). States: ready, waiting, running, done, needs_lead, blocked (a dependency needs the lead), cancelled. wait_sec (max ~1500) blocks until any task changes state, so one call replaces a polling loop.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir"],
            "properties": {"workspace_dir": {"type": "string"}, "wait_sec": {"type": "integer", "default": 0}},
        },
    },
]

TOOL_HANDLERS = {
    "inspect_project_context": tool_inspect_project_context,
    "enrich_context_directory": tool_enrich_context_directory,
    "dispatch_parallel_wave": tool_dispatch_parallel_wave,
    "wave_result": tool_wave_result,
    "bootstrap_project_context": tool_bootstrap_project_context,
    "init_task_contract": tool_init_task_contract,
    "delegate_implementer": tool_delegate_implementer,
    "delegate_ui_specialist": tool_delegate_ui_specialist,
    "delegate_qa": tool_delegate_qa,
    "collect_review_bundle": tool_collect_review_bundle,
    "submit_idle_task": tool_submit_idle_task,
    "idle_task_status": tool_idle_task_status,
    "list_idle_tasks": tool_list_idle_tasks,
    "schedule_tasks": tool_schedule_tasks,
    "schedule_status": tool_schedule_status,
}


_INFLIGHT: dict[Any, Deadline] = {}   # request id -> deadline of a tools/call that was read and is not answered yet
_INFLIGHT_LOCK = threading.Lock()


def _cancel_request(request_id: Any) -> None:
    with _INFLIGHT_LOCK:
        dl = _INFLIGHT.get(request_id)
    if dl is not None:
        dl.cancelled = True
        dl.expire()   # a running call starts no further worker; a queued one is skipped


def handle_rpc(msg: dict[str, Any], received_ts: float | None = None, deadline: Deadline | None = None) -> dict[str, Any] | None:
    """received_ts / deadline: when the request was READ (and the deadline stamped then), not when this handler got a thread."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no response
    if req_id is None:
        if method == "notifications/cancelled" and "requestId" in params:
            _cancel_request(params["requestId"])
        return None

    if method == "initialize":
        client_proto = params.get("protocolVersion", "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                # build metadata carries the code version: a client (or launch_squad.py) can compare it with HEAD
                "serverInfo": {"name": "squad-orchestrator", "version": f"{SERVER_VERSION}+{SERVER_SHA}"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}

    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        handler = TOOL_HANDLERS.get(name)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }
        received = received_ts or time.time()
        dl = deadline or Deadline(received + TOOL_DEADLINE_SEC)
        if dl.cancelled:
            return None   # the client withdrew this request while it was queued: nobody waits for an answer, run no worker
        if time.time() - received > CLIENT_IDLE_LIMIT_SEC:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32000, "message": f"Request waited {int(time.time() - received)}s in the server queue (client limit {CLIENT_IDLE_LIMIT_SEC}s): not started. Retry it."}}
        if name in _WORKER_TOOLS and _stale_policy() == "fail" and _is_stale():
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps({"status": "error", "error_code": "stale_server",
                                                                                "server_sha": SERVER_SHA, "error": _STALE_FAIL_MSG})}],
                               "isError": True}}
        try:
            _emit_event(
                "dispatch", sender=_lead_name(), recipient="squad-mcp",
                repo=str(arguments.get("workspace_dir", "")), task_slug=str(arguments.get("task_slug", "")),
                status="working", headline=f"{name}",
                payload={**{k: v for k, v in arguments.items() if k not in ("plan_markdown", "instructions")}, "server_sha": SERVER_SHA},
            )
            _set_deadline(dl)
            _DL.received = received
            data = handler(arguments)
            if name in _COMPACT_TOOLS and not arguments.get("detail"):
                data = _compact_wave_view(data)
            if isinstance(data, dict):
                note = _budget_note(str(arguments.get("task_slug", "")), str(arguments.get("workspace_dir", "") or ""))
                if note:
                    data["token_budget"] = note
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    # compact separators: no indentation whitespace in tool results the lead model must re-read every turn
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"status": "error", "error": str(exc)})}],
                    "isError": True,
                },
            }
        finally:
            _set_deadline(None)
            _DL.received = None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _write_msg(stdout, obj: dict[str, Any], framed: bool, lock: threading.Lock) -> None:
    """One whole frame per call under a lock: concurrent tool calls must never interleave their bytes."""
    data = json.dumps(obj).encode("utf-8")
    frame = (f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data) if framed else data + b"\n"
    with lock:
        try:
            stdout.write(frame)
            stdout.flush()
        except (OSError, ValueError):
            pass   # the client is gone; the wave result files are on disk anyway


def _run_tool_request(msg: dict[str, Any], received: float, dl: Deadline, framed: bool, stdout, lock: threading.Lock) -> None:
    req_id = msg.get("id")
    stop = threading.Event()
    token = ((msg.get("params") or {}).get("_meta") or {}).get("progressToken")
    beat: threading.Thread | None = None
    if token is not None and PROGRESS_INTERVAL_SEC > 0:
        def _beat() -> None:   # notifications/progress resets the client's idle timer while a long tool runs
            n = 0
            while not stop.wait(PROGRESS_INTERVAL_SEC):
                n += 1
                _write_msg(stdout, {"jsonrpc": "2.0", "method": "notifications/progress",
                                    "params": {"progressToken": token, "progress": n,
                                               "message": f"{(msg.get('params') or {}).get('name', 'tool')} running {int(time.time() - received)}s"}},
                           framed, lock)
        beat = threading.Thread(target=_beat, daemon=True)
        beat.start()
    try:
        try:
            resp = handle_rpc(msg, received, dl)
        except Exception as exc:   # handle_rpc answers tool errors itself; this is the last line of defence against a silent hang
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
    finally:
        stop.set()
        if beat is not None:
            beat.join(timeout=2)
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(req_id, None)
    if resp is not None and not dl.cancelled:
        _flag_stale(resp)
        _write_msg(stdout, resp, framed, lock)


def _source_mtime() -> float:
    try:
        return max(p.stat().st_mtime for p in pathlib.Path(__file__).resolve().parent.glob("*.py"))
    except OSError:
        return 0.0


_STARTED_AT = time.time()
_STALE_NOTICE = ("WARNING: this squad-orchestrator server started before its code on disk changed; it still runs the OLD code "
                 "(fixes, timeouts, scope rules). Restart the squad session / MCP server before trusting results.")


_STALE_FAIL_MSG = ("This squad-orchestrator server process started before its code on disk changed, so it would run OLD code. "
                   "New work is refused (SQUAD_STALE_POLICY=fail). Restart the squad session (or the squad-orchestrator MCP "
                   "server) and dispatch again; `python3 server/squad_mcp.py --reap-orphans` lists leftover server processes.")
# tools that start workers: these are refused by a stale server under SQUAD_STALE_POLICY=fail (reads stay allowed)
_WORKER_TOOLS = ("dispatch_parallel_wave", "delegate_implementer", "delegate_ui_specialist", "delegate_qa",
                 "bootstrap_project_context", "enrich_context_directory", "submit_idle_task", "schedule_tasks")


def _stale_policy() -> str:
    return "fail" if (os.environ.get("SQUAD_STALE_POLICY") or "warn").strip().lower() == "fail" else "warn"


def _is_stale() -> bool:
    return _source_mtime() > _STARTED_AT + 1


def _flag_stale(resp: dict[str, Any]) -> None:
    """Append a visible notice to a tool result when server/*.py changed after this process started."""
    try:
        if not _is_stale():
            return
        content = (resp.get("result") or {}).get("content")
        if isinstance(content, list):
            content.append({"type": "text", "text": _STALE_NOTICE})
    except Exception:
        pass


def serve_stdio(stdin=None, stdout=None) -> None:
    """Reads requests; tools/call runs on a small thread pool (a slow wave must not block pings or other tools),
    everything else is answered inline. Each response is one atomic frame."""
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    out_lock = threading.Lock()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_CALLS, thread_name_prefix="mcp-call")

    try:
        while True:
            first_line = stdin.readline()
            if not first_line:
                break

            stripped = first_line.strip()
            if not stripped:
                continue

            # Support both Content-Length framed stdio and newline-delimited JSON stdio
            framed = stripped.lower().startswith(b"content-length:")
            try:
                if framed:
                    length = int(stripped.split(b":", 1)[1].strip())
                    while True:
                        hdr = stdin.readline()
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    body = stdin.read(length)
                    msg = json.loads(body.decode("utf-8"))
                else:
                    msg = json.loads(stripped.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue   # garbage on the wire must not kill the server
            received = time.time()   # the deadline starts NOW, not when a pool thread gets to it
            if not isinstance(msg, dict):
                continue

            if msg.get("method") == "tools/call" and msg.get("id") is not None:
                dl = Deadline(received + TOOL_DEADLINE_SEC)
                with _INFLIGHT_LOCK:
                    _INFLIGHT[msg["id"]] = dl
                pool.submit(_run_tool_request, msg, received, dl, framed, stdout, out_lock)
                continue
            resp = handle_rpc(msg, received)
            if resp is not None:
                _write_msg(stdout, resp, framed, out_lock)
    finally:
        pool.shutdown(wait=True)   # client closed stdin: running calls finish normally under their own deadlines (one-shot callers rely on it)


# ---------------------------------------------------------------------------
# CLI: --version / --reap-orphans [--yes]
# ---------------------------------------------------------------------------
_REAPER_PARENTS = ("launchd", "init", "systemd")


def _process_table() -> list[tuple[int, int, str]]:
    """(pid, ppid, command line) of every process; best effort on Windows (PowerShell CIM)."""
    if os.name == "nt":
        try:
            ps = subprocess.run(["powershell", "-NoProfile", "-Command",
                                 "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"],
                                capture_output=True, text=True, timeout=60)
            data = json.loads(ps.stdout or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        data = [data] if isinstance(data, dict) else data
        return [(int(d.get("ProcessId") or 0), int(d.get("ParentProcessId") or 0), str(d.get("CommandLine") or "")) for d in data]
    try:
        ps = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,command="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return _parse_ps_rows(ps.stdout)


def _parse_ps_rows(text: str) -> list[tuple[int, int, str]]:
    rows = []
    for ln in text.splitlines():
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        except ValueError:
            continue
    return rows


def _cmd_exe(cmd: str) -> str:
    """Basename of the program a command line runs: quote-aware (a "C:\\Program Files\\..." path keeps its spaces),
    and '/usr/bin/env [-opts] [VAR=x] python3 ...' resolves to the interpreter env starts."""
    toks = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', cmd or "")
    toks = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in toks]
    if not toks:
        return ""

    def base(t: str) -> str:
        return re.split(r"[\\/]", t)[-1]

    exe = base(toks[0])
    if exe.lower() in ("env", "env.exe"):
        for t in toks[1:]:
            if t.startswith("-") or ("=" in t and not t.startswith(("/", "\\"))):
                continue
            return base(t)
    return exe


def _find_server_processes(rows: list[tuple[int, int, str]], self_pid: int) -> list[dict[str, Any]]:
    """squad_mcp.py server processes other than self; orphan = its parent is gone (re-parented to init/launchd/systemd
    or missing from the table), i.e. the Claude session that started it has ended."""
    by_pid = {pid: cmd for pid, _, cmd in rows}
    found = []
    for pid, ppid, cmd in rows:
        if pid == self_pid or "squad_mcp.py" not in cmd or "--reap-orphans" in cmd or "--version" in cmd:
            continue
        exe = _cmd_exe(cmd)
        if not re.search(r"python|py(\.exe)?$", exe, re.I):
            continue   # e.g. a grep or an editor that mentions the file name
        parent = by_pid.get(ppid)
        parent_exe = _cmd_exe(parent) if parent else ""
        orphan = ppid in (0, 1) or parent is None or parent_exe in _REAPER_PARENTS
        found.append({"pid": pid, "ppid": ppid, "orphan": orphan, "children": [c for c, pp, _ in rows if pp == pid],
                      "cmd": cmd[:160]})
    return found


def _kill_pid_tree(pid: int, children: list[int]) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
        return
    for c in children:   # workers run in their own process group (start_new_session): end those groups too
        try:
            os.killpg(c, signal.SIGTERM)
        except OSError:
            pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def reap_orphans(yes: bool = False, out=None) -> int:
    out = out or sys.stdout
    procs = _find_server_processes(_process_table(), os.getpid())
    orphans = [p for p in procs if p["orphan"]]
    out.write(f"squad_mcp.py processes: {len(procs)} running, {len(orphans)} orphaned (parent session gone)\n")
    for p in procs:
        out.write(f"  pid {p['pid']:>7}  ppid {p['ppid']:>7}  {'ORPHAN' if p['orphan'] else 'live  '}  workers {len(p['children'])}  {p['cmd']}\n")
    if not orphans:
        return 0
    if not yes:
        out.write("Nothing killed. Re-run with --reap-orphans --yes to stop the orphaned servers (and their workers).\n")
        return 0
    for p in orphans:
        _kill_pid_tree(p["pid"], p["children"])
        out.write(f"  stopped pid {p['pid']}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--version" in argv:
        print(f"squad-orchestrator {SERVER_VERSION}+{SERVER_SHA}")
        return 0
    if "--reap-orphans" in argv:
        return reap_orphans(yes="--yes" in argv)
    try:   # Codex login pre-check at pool load: accounts that need a re-login are skipped, not retried per slice
        threading.Thread(target=codex_pool.precheck, daemon=True, name="codex-precheck").start()
    except Exception:
        pass
    serve_stdio()
    return 0


if __name__ == "__main__":
    sys.exit(main())
