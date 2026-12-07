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
        telemetry.emit_event(
            "usage", sender=persona, recipient="", repo=str(cwd), task_slug=slug, model=model, status="info",
            headline=f"in {usage_mod.fmt_tokens(rec.get('in', 0) + rec.get('cr', 0))} · out {usage_mod.fmt_tokens(rec.get('out', 0))}"
            + (" (est.)" if source == "estimated" else ""),
            payload=p,
        )
    except Exception:
        pass


def _budget_note(slug: str) -> dict[str, Any] | None:
    """Optional per-task budget (SQUAD_TASK_BUDGET_UNITS, relative units; unset/0 = off). Costs ~0 tokens."""
    try:
        limit = float(os.environ.get("SQUAD_TASK_BUDGET_UNITS") or 0)
        if limit <= 0 or not slug:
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


def _emit_result(persona: str, repo: pathlib.Path, slug: str, model: str, parsed: dict[str, Any], failover: bool = False) -> None:
    # an empty / status-less result means the worker produced nothing usable: that is a failure, never "done"
    status_val = str(parsed.get("status") or parsed.get("verdict") or ("done" if parsed else "failed"))
    summary = parsed.get("summary")
    if not summary and parsed.get("verdict"):
        summary = (
            f"verdict={parsed.get('verdict')} tests {parsed.get('tests_passed')}/{parsed.get('tests_total')} "
            f"failed={parsed.get('tests_failed')}"
        )
    _board_append(repo, slug, persona, model, parsed, failover)
    telemetry.emit_event(
        "result",
        sender=persona,
        recipient=_lead_name(),
        repo=str(repo),
        task_slug=slug,
        model=model,
        status="ok" if status_val in ("completed", "pass", "done") else ("blocked" if status_val in ("blocked",) else "fail"),
        headline=str(summary or status_val)[:300],
        payload={
            "changed_files": parsed.get("changed_files"),
            "failures": parsed.get("failures"),
            "risks": parsed.get("risks_or_blockers"),
            "failover": failover,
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
) -> str:
    """Orders prompt from most-static (repo context) -> task-static (01-plan) -> slice-dynamic for maximum Prompt Cache hits."""
    ctx_txt = _read_capped(repo_root / ".ai" / "context" / "PROJECT_CONTEXT.md", 3200)
    neg_txt = _read_capped(repo_root / ".ai" / "context" / "NEGATIVE_CONSTRAINTS.md", 2400)
    plan_txt = _read_capped(plan_path, 4200)

    parts = [
        f"<project_context>\n{ctx_txt}\n</project_context>",
        f"<negative_constraints>\n{neg_txt}\n</negative_constraints>",
        TOKEN_DISCIPLINE_RULES,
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
_GLM_TIMEOUT_LOCK = threading.Lock()
GLM_TIMEOUT_ALERT_AFTER = 2
GLM_ROUTING_HINT = "GLM hit its timeout repeatedly: split the slice smaller, or pass engine=gemini (or delegate to Codex) for this work."


def _note_glm_timeout(cwd: pathlib.Path, persona: str, task_slug: str, timeout_sec: int) -> str:
    """Counts consecutive GLM timeouts; from the second on emits an alert event and returns a routing hint."""
    global _GLM_TIMEOUTS
    with _GLM_TIMEOUT_LOCK:
        _GLM_TIMEOUTS += 1
        n = _GLM_TIMEOUTS
    if n < GLM_TIMEOUT_ALERT_AFTER:
        return ""
    telemetry.emit_event("alert", sender="squad-mcp", recipient=_lead_name(), repo=str(cwd), task_slug=task_slug, model="glm",
                         status="warn", headline=f"GLM worker timed out {n}x in a row (limit {timeout_sec}s). {GLM_ROUTING_HINT}"[:300])
    return GLM_ROUTING_HINT


def _note_glm_ok() -> None:
    global _GLM_TIMEOUTS
    with _GLM_TIMEOUT_LOCK:
        _GLM_TIMEOUTS = 0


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


def run_worker_subprocess(
    cmd: list[str],
    cwd: pathlib.Path,
    persona: str,
    task_slug: str = "",
    timeout_sec: int = 900,
    extra_env: dict[str, str] | None = None,
    allow_claude_fallback: bool = True,
) -> TupleResult:
    """Run one worker. GLM/Gemini quota, auth or rate-limit failures (remembered per provider) fall back to a Claude
    worker with the same contract + guardrails, so work never stalls on a dead subscription."""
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
                telemetry.emit_event("failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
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
        telemetry.emit_event(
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

    if prov:
        down = providers.is_down(prov)
        if down:  # known-dead provider: skip it entirely (no wasted call, no waiting)
            fb = fallback(str(down.get("reason")), "cooldown, skipping")
            if fb is not None:
                return fb

    telemetry.emit_event(
        "worker_start", sender="squad-mcp", recipient=persona, repo=str(cwd), task_slug=task_slug,
        model=model or kind, status="working", headline=head, payload={"prompt": full},
    )
    res = _run_worker_subprocess_impl(cmd, cwd, persona, task_slug, timeout_sec, extra_env)
    reason, secs, detail = providers.classify(kind, int(res.get("returncode") or 0), res.get("stdout") or "", res.get("stderr") or "") if (prov or kind == "codex") else ("", 0, "")
    if kind == "codex":
        res["provider_verdict"] = (reason, secs, detail)   # the per-account loop in codex_fallback decides, not the provider table
        _codex_postprocess(res)
    telemetry.emit_event(
        "worker_end", sender=persona, recipient="squad-mcp", repo=str(cwd), task_slug=task_slug, model=model or kind,
        status="ok" if res.get("returncode") == 0 and not reason else "fail",
        headline=(f"{prov or kind} {reason}: " if reason else "") + f"exit={res.get('returncode')} in {res.get('duration_sec')}s",
        payload={"stdout_tail": (res.get("stdout") or "")[-1500:], "stderr_tail": (res.get("stderr") or "")[-600:]},
    )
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

    def _pump(stream, chunks: list[str], prefix: str) -> None:
        try:
            for line in stream:
                chunks.append(line)
                if slog is not None:
                    slog.write(line, prefix)
        except (OSError, ValueError):
            pass

    t_out = threading.Thread(target=_pump, args=(proc.stdout, out_chunks, ""), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, err_chunks, "[stderr] "), daemon=True)
    t_out.start()
    t_err.start()
    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        t_out.join(timeout=5)   # a grandchild may still hold the pipe: never wait for it
        t_err.join(timeout=5)
        if slog is not None:
            slog.write(f"--- worker timed out after {timeout_sec}s")
        _close_pipes(proc)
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
        telemetry.emit_event("failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
                             model=fallback_model, status="warn", headline=why)
        res = run_worker_subprocess(gemini_fallback_cmd, cwd=cwd, persona=persona, task_slug=task_slug, timeout_sec=timeout_sec)
        res["failover_used"] = True
        res["glm_failover_emitted"] = True
        res.setdefault("actual_model", fallback_model)
        res.setdefault("failover_reason", why)
        return res
    telemetry.emit_event(
        "worker_start", sender="squad-mcp", recipient=persona, repo=str(cwd), task_slug=task_slug,
        model=model, status="working", headline=head, payload={"prompt": full},
    )
    res = _run_opencode_with_gemini_failover_impl(
        opencode_cmd, gemini_fallback_cmd, cwd, persona, task_slug, opencode_extra_env, fallback_model, timeout_sec
    )
    if res.get("failover_used") and not res.get("glm_failover_emitted"):
        telemetry.emit_event(  # the GLM -> Gemini hop (a Gemini -> Claude hop emitted its own event already)
            "failover", sender=persona, recipient=persona, repo=str(cwd), task_slug=task_slug,
            model=fallback_model, status="warn", headline=str(res.get("glm_failover_reason") or res.get("failover_reason", "GLM unavailable -> Gemini")),
        )
    telemetry.emit_event(
        "worker_end", sender=persona, recipient="squad-mcp", repo=str(cwd), task_slug=task_slug,
        model=res.get("actual_model", model), status="ok" if res.get("returncode") == 0 else "fail",
        headline=f"exit={res.get('returncode')} in {res.get('duration_sec')}s",
        payload={"stdout_tail": (res.get("stdout") or "")[-1500:], "stderr_tail": (res.get("stderr") or "")[-600:]},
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

    def _read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            stdout_chunks.append(line)
            if slog is not None:
                slog.write(line)

    def _read_stderr() -> None:
        nonlocal rate_limit_hits
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_chunks.append(line)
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

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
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

    oc_stdout, oc_stderr = "".join(stdout_chunks), "".join(stderr_chunks)
    if proc.returncode == 0 and not rate_limited_abort.is_set():
        providers.mark_ok("glm")
        _note_glm_ok()
    reason, secs, detail = providers.classify("opencode", int(proc.returncode or 0), oc_stdout, oc_stderr)
    if rate_limited_abort.is_set() or reason:
        providers.mark_down("glm", reason or "rate_limit", secs or providers.COOLDOWN["rate_limit"], detail)
        fb_res = run_worker_subprocess(
            gemini_fallback_cmd,
            cwd=cwd,
            persona=persona,
            task_slug=task_slug,
            timeout_sec=timeout_sec,
        )
        fb_res["failover_used"] = True
        glm_why = f"Z.ai GLM {reason or 'rate-limit'} ({detail[:100] or str(rate_limit_hits) + 'x'}) -> automatic failover to {fallback_model}"
        fb_res["glm_failover_reason"] = glm_why
        fb_res.setdefault("actual_model", fallback_model)  # Claude fallback inside keeps its own model label
        fb_res.setdefault("failover_reason", glm_why)
        return fb_res

    return {
        "returncode": proc.returncode,
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
        "duration_sec": round(time.time() - started, 2),
        "failover_used": False,
    }


TupleResult = dict[str, Any]


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------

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
    spec = [f":(glob){p.replace(chr(92), '/').lstrip('/')}" if "*" in p else p.replace(chr(92), "/") for p in allowed_paths]
    out: dict[str, str] = {}
    for key, cmd in (("git_status", ["git", "status", "--short", "-uall"]), ("git_diff_stat", ["git", "diff", "--stat"])):
        try:
            r = subprocess.run(cmd + (["--"] + spec if spec else []), cwd=str(work_dir), text=True, capture_output=True, timeout=30)
            out[key] = (r.stdout if r.returncode == 0 else r.stderr)[-2000:]
        except Exception as exc:   # never let diagnostics break the result
            out[key] = f"unavailable: {type(exc).__name__}"
    return out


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
    engine_pref = (slice_spec.get("engine") or "auto").lower()
    try:
        slice_timeout = int(slice_spec.get("timeout_sec") or SLICE_TIMEOUT_DEFAULT_SEC)
    except (TypeError, ValueError):
        slice_timeout = SLICE_TIMEOUT_DEFAULT_SEC
    slice_timeout = max(60, slice_timeout)   # the wave deadline (_cap_timeout) is the hard upper limit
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

    # Smart Dual-Subscription Load Balancing:
    # Spread concurrent slices across GLM 5.4 (Z.ai) and Gemini 4 (Gemini Pro) so neither hits concurrency walls!
    if persona in ("ui-specialist", "repo-cartographer"):
        chosen_engine = "gemini"
    elif engine_pref in ("glm", "gemini"):
        chosen_engine = engine_pref
    else:
        # Even-indexed slices -> GLM 5.4 (with Gemini failover), Odd-indexed slices -> Gemini 4 directly!
        chosen_engine = "glm" if (idx % 2 == 0) else "gemini"

    schema_file = "qa-report.schema.json" if persona == "qa-engineer" else "impl-result.schema.json"
    schema_path = str(SCHEMAS_DIR / schema_file)
    schema_text = (SCHEMAS_DIR / schema_file).read_text(encoding="utf-8")

    slice_assignment = (
        f"PARALLEL SLICE `{slice_id}` OF TASK `{slug}`.\n"
        f"Sibling agents are editing other files concurrently — stay strictly inside `allowed_paths`.\n"
        f"{instruction}"
    )
    prompt_opencode = _build_cached_worker_prompt(
        work_dir, slice_dir / "01-plan.md", allowed_paths, forbidden_paths, slice_assignment, inline_schema_json=schema_text
    )
    prompt_gemini = _build_cached_worker_prompt(
        work_dir, slice_dir / "01-plan.md", allowed_paths, forbidden_paths, slice_assignment, inline_schema_json=None
    )

    before = git_changed_paths(work_dir)
    complexity = slice_spec.get("complexity") or "standard"
    gemini_model = resolve_gemini_model(persona, complexity, slice_spec.get("gemini_model"))
    glm_model = slice_spec.get("glm_model") or "zai-coding-plan/glm-5.4"

    gemini_cmd = [
        AGY_BIN,
        "--agent", persona,
        "--model", gemini_model,
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--json-schema", schema_path,
        "-p", prompt_gemini,
    ]

    try:
        if chosen_engine == "gemini":
            res = run_worker_subprocess(gemini_cmd, work_dir, persona=persona, task_slug=slice_slug, timeout_sec=slice_timeout)
            effective_model = res.get("actual_model", gemini_model)
            failover_used = bool(res.get("failover_used"))
        else:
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
            opencode_cmd = [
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
            res = run_opencode_with_gemini_failover(
                opencode_cmd=opencode_cmd,
                gemini_fallback_cmd=gemini_cmd,
                cwd=work_dir,
                persona=persona,
                task_slug=slice_slug,
                opencode_extra_env={"OPENCODE_CONFIG_CONTENT": opencode_mcp_override},
                fallback_model=gemini_model,
                timeout_sec=slice_timeout,
            )
            effective_model = res.get("actual_model", glm_model)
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
            parsed = {"status": "timeout" if rc == 124 else "failed", "summary": stderr_tail or f"worker exited with code {rc}",
                      "stdout_tail": stdout_tail}
            error = f"worker {'timed out' if rc == 124 else 'failed'} (exit {rc}): {stderr_tail[-300:]}".strip()
        else:
            parsed = extract_json_object(res["stdout"])
        out_record = {
            "slice_id": slice_id,
            "persona": persona,
            "engine_selected": chosen_engine,
            "model": effective_model,
            "failover_used": failover_used,
            "duration_sec": res["duration_sec"],
            "returncode": res["returncode"],
            "touched_files": touched_in_slice,
            "foreign_touched": foreign,
            "scope_violations_reverted": violations,
            "output": parsed,
            "log_file": f".ai/specs/{slug}/{slice_id}.log",
        }
        if error:
            out_record["error"] = error
            out_record["disk_state"] = disk_state
        if res.get("routing_hint"):
            out_record["routing_hint"] = res["routing_hint"]
        _emit_result(persona, base_repo, slug, effective_model, parsed if isinstance(parsed, dict) else {}, failover_used)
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

    slices: list[dict[str, Any]] = args["slices"]

    # Pre-flight check: verify exact file paths aren't duplicated across two concurrent slices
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
        return _run_wave(args, repo_root, slug, task_dir, slices, wave_dl, key)
    finally:
        with _ACTIVE_GUARD:
            _ACTIVE_WAVES.pop(key, None)
        lock.release()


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
                "done": [r["slice_id"] for r in results], **extra})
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

    crashed: BaseException | None = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(_with_deadline(_run_single_slice, wave_dl), idx, s, repo_root, slug, use_worktree,
                            (lambda i=idx: _siblings(i)) if not use_worktree else None): s
                for idx, s in enumerate(slices)
            }
            pending = set(futs)
            while pending:
                done, pending = concurrent.futures.wait(pending, timeout=WAVE_HEARTBEAT_SEC,
                                                        return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done:
                    try:  # one crashed slice must not lose the results of the others
                        results.append(fut.result())
                    except Exception as exc:
                        results.append(_failed(futs[fut], exc))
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

    max_fix = int(args.get("max_fix_iterations", 2))
    state_payload = {
        "task_slug": slug,
        "fix_attempts": 0,
        "max_fix_iterations": max_fix,
        "history": [],
    }
    if not state_file.is_file():
        state_file.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")

    (ai_dir / "specs" / "ACTIVE_TASK").write_text(slug, encoding="utf-8")
    telemetry.emit_event(
        "contract", sender=_lead_name(), recipient="squad-mcp", repo=str(repo_root), task_slug=slug,
        status="ok", headline=f"Contract locked: {slug}",
        payload={"plan": args["plan_markdown"][:3500], "allowed_paths": args["allowed_paths"], "forbidden_paths": args.get("forbidden_paths") or []},
    )

    return {
        "status": "initialized",
        "task_slug": slug,
        "plan_path": str(plan_file),
        "scope_path": str(scope_file),
        "git_excluded": True,
    }


def _load_task_state(task_dir: pathlib.Path) -> dict[str, Any]:
    state_file = task_dir / "state.json"
    if state_file.is_file():
        return json.loads(state_file.read_text(encoding="utf-8"))
    return {"fix_attempts": 0, "max_fix_iterations": 2, "history": []}


def _save_task_state(task_dir: pathlib.Path, state: dict[str, Any]) -> None:
    (task_dir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")


def tool_delegate_implementer(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = find_repo_root_real(args["workspace_dir"])
    ai_dir = ensure_ai_dirs(repo_root)
    slug = args["task_slug"].strip()
    task_dir = ai_dir / "specs" / slug
    if not (task_dir / "01-plan.md").is_file():
        return {"status": "error", "error": f"Missing .ai/specs/{slug}/01-plan.md. Call init_task_contract first."}

    state = _load_task_state(task_dir)
    if state["fix_attempts"] > state["max_fix_iterations"]:
        return {
            "status": "circuit_breaker_tripped",
            "fix_attempts": state["fix_attempts"],
            "max_fix_iterations": state["max_fix_iterations"],
            "message": "Circuit breaker tripped: maximum implementer<->QA fix cycles exceeded. Escalate root cause to user.",
        }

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
    )
    prompt_gemini = _build_cached_worker_prompt(
        repo_root,
        task_dir / "01-plan.md",
        scope_data.get("allowed_paths") or [],
        scope_data.get("forbidden_paths") or [],
        f"ACTIVE TASK `{slug}`:\n{instruction}\nRun quiet build/compile verification before finishing.",
        inline_schema_json=None,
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
    parsed = extract_json_object(res["stdout"])
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["status"] = "blocked"

    (task_dir / "02-impl-summary.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    _emit_result("core-implementer", repo_root, slug, effective_model, parsed, bool(res.get("failover_used")))
    state["history"].append(
        {
            "step": "core-implementer",
            "model": effective_model,
            "failover": bool(res.get("failover_used")),
            "duration_sec": res["duration_sec"],
            "rc": res["returncode"],
        }
    )
    _save_task_state(task_dir, state)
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
    parsed = extract_json_object(res["stdout"])
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["status"] = "blocked"

    (task_dir / "02-ui-summary.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    ui_model = res.get("actual_model", gemini_model)
    _emit_result("ui-specialist", repo_root, slug, ui_model, parsed, bool(res.get("failover_used")))
    state["history"].append(
        {"step": "ui-specialist", "model": ui_model, "duration_sec": res["duration_sec"], "rc": res["returncode"]}
    )
    _save_task_state(task_dir, state)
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

    glm_model = args.get("glm_model") or "zai-coding-plan/glm-5.4"
    test_command = args.get("test_command") or ""
    run_e2e = bool(args.get("run_e2e", False))
    instruction = args.get("instruction") or "Write/verify regression tests for 01-plan.md and execute test suite."
    schema_text = (SCHEMAS_DIR / "qa-report.schema.json").read_text(encoding="utf-8")

    qa_assignment = (
        f"ACTIVE QA TASK `{slug}` (DO NOT edit production `src/**`; tests only!):\n"
        f"{instruction}\n"
        f"{('Canonical quiet test command: `' + test_command + '`') if test_command else ''}\n"
        f"{'E2E browser verification requested: use Playwright MCP or playwright-cli skill.' if run_e2e else ''}"
    )
    prompt_opencode = _build_cached_worker_prompt(
        repo_root, task_dir / "01-plan.md", ["tests/**", "test/**", "*Tests/**"], ["src/**"], qa_assignment, inline_schema_json=schema_text
    )
    prompt_gemini = _build_cached_worker_prompt(
        repo_root, task_dir / "01-plan.md", ["tests/**", "test/**", "*Tests/**"], ["src/**"], qa_assignment, inline_schema_json=None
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
    parsed = extract_json_object(res["stdout"])
    if violations:
        parsed["scope_violations_reverted"] = violations
        parsed["verdict"] = "blocked"

    (task_dir / "03-qa-report.json").write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    _emit_result("qa-engineer", repo_root, slug, effective_qa_model, parsed, bool(res.get("failover_used")))

    if parsed.get("verdict") == "fail":
        state["fix_attempts"] = state.get("fix_attempts", 0) + 1
    state["history"].append(
        {
            "step": "qa-engineer",
            "model": effective_qa_model,
            "failover": bool(res.get("failover_used")),
            "verdict": parsed.get("verdict", "unknown"),
            "fix_attempts_now": state["fix_attempts"],
            "duration_sec": res["duration_sec"],
        }
    )
    _save_task_state(task_dir, state)

    return {
        "worker": "qa-engineer",
        "model": effective_qa_model,
        "failover_used": bool(res.get("failover_used")),
        "failover_reason": res.get("failover_reason", ""),
        "returncode": res["returncode"],
        "duration_sec": res["duration_sec"],
        "fix_attempts": state["fix_attempts"],
        "max_fix_iterations": state["max_fix_iterations"],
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
        "description": "PRIMARY HIGH-SPEED EXECUTION TOOL: Launches multiple disjoint persona slices (Backend, Frontend, Contract/Unit Tests, Docs) SIMULTANEOUSLY in parallel across GLM 5.4 (Z.ai) and Gemini 4 (Gemini Pro), cutting wall-clock time by 2x-4x.",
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
                            "engine": {"type": "string", "enum": ["auto", "glm", "gemini"], "default": "auto"},
                            "complexity": {
                                "type": "string",
                                "enum": ["fast", "standard", "deep"],
                                "default": "standard",
                                "description": "Selects optimal Gemini 4 tier & effort (Hydrogen / Neon / Carbon + medium/high/xhigh) for this slice.",
                            },
                            "gemini_model": {"type": "string", "description": "Optional explicit override; omit to use persona x complexity matrix."},
                            "run_e2e": {"type": "boolean", "default": False},
                            "timeout_sec": {"type": "integer", "default": 1200, "description": "Per-worker timeout for this slice (min 60); the wave deadline is the hard cap. Keep slices small enough to finish well inside it. Worker output is streamed to .ai/specs/<slug>/<slice_id>.log."},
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
            "properties": {"workspace_dir": {"type": "string"}, "task_slug": {"type": "string"}},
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
        "description": "Creates the locked contract (.ai/specs/<task_slug>/01-plan.md + 01-scope.json) before delegating to GLM 5.4 or Gemini 4 workers.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug", "plan_markdown", "allowed_paths"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string", "description": "Short kebab-case slug, e.g. '20261204-fix-token-refresh'."},
                "plan_markdown": {"type": "string", "description": "Exact step-by-step specification, acceptance criteria, and required tests."},
                "allowed_paths": {"type": "array", "items": {"type": "string"}, "description": "Glob patterns of files workers are allowed to create/modify."},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}, "description": "Glob patterns explicitly off-limits."},
                "max_fix_iterations": {"type": "integer", "default": 2},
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
                "test_command": {"type": "string", "description": "Exact test runner command (e.g. 'dotnet test', 'pytest', 'npm test')."},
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
        "description": "Collects git diff, scope contract, implementer summary, and QA report for Opus 5.5 final architectural & security review.",
        "inputSchema": {
            "type": "object",
            "required": ["workspace_dir", "task_slug"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_slug": {"type": "string"},
            },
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
                "serverInfo": {"name": "squad-orchestrator", "version": "1.0.0"},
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
        try:
            telemetry.emit_event(
                "dispatch", sender=_lead_name(), recipient="squad-mcp",
                repo=str(arguments.get("workspace_dir", "")), task_slug=str(arguments.get("task_slug", "")),
                status="working", headline=f"{name}",
                payload={k: v for k, v in arguments.items() if k not in ("plan_markdown", "instructions")},
            )
            _set_deadline(dl)
            _DL.received = received
            data = handler(arguments)
            if isinstance(data, dict):
                note = _budget_note(str(arguments.get("task_slug", "")))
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


def _flag_stale(resp: dict[str, Any]) -> None:
    """Append a visible notice to a tool result when server/*.py changed after this process started."""
    try:
        if _source_mtime() <= _STARTED_AT + 1:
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


if __name__ == "__main__":
    serve_stdio()
