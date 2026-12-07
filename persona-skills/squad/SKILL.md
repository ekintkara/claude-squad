---
name: squad
description: 3-Tier Triage + Parallel Multi-Model Orchestration (/squad). Handles Tier-0 small edits instantly (0% Opus), dispatches Tier-1 clear tasks in parallel to GLM 5.4 + Gemini 4 (0% Opus), and escalates Tier-2 complex architecture & failed QA to Opus 5.5 (@oracle-architect).
---

# `/squad` — 3-Tier Triage & Parallel Execution Protocol

## Step 1 — Route non-code work to a specialist (before the tiers)
Work that is not code implementation and needs more than ~3 tool calls goes to a specialist subagent with a self-contained brief: `@researcher` (investigate/analyze, tickets, logs, web), `@debugger` (root cause of failures), `@browser-tester` (links/pages/UI in a real browser), `@doc-writer` (docs, plans, ADRs), `@devops-engineer` (pipelines, Docker, IaC, az/gh/docker diagnostics). Independent jobs run in parallel. Code work continues below; if no specialist fits, say so and handle it as Tier 0.

Then classify every remaining request into **Tier 0**, **Tier 1**, or **Tier 2** so neither wall-clock time nor **Opus 5.5** quota is wasted:

## Tier 0 — Instant Direct Execution (0% Opus, 0 Subagents)
- **When:** One-shot question answerable from 1-3 lookups, typo, text/config change, or single-file clear edit **<= 45 lines**.
- **How:** Answer or edit directly right now (`guardrail.py` allows `squad-dispatcher` edits <= 45 lines). Run a quick quiet check if code changed. Done in seconds.

## Tier 1 — Parallel Squad Without Opus (0% Opus, Parallel GLM 5.4 + Gemini 4)
- **When:** Clear bugfix, standard endpoint/service/UI addition, or test task across 1–4 files where existing repo patterns are clear.
- **How:**
  1. Call `mcp__squad-orchestrator__inspect_project_context` (<50ms) to reuse existing `AGENTS.md` / `CLAUDE.md` / `docs/`.
  2. Write concise `plan_markdown` (exact method/DTO signatures) and call `mcp__squad-orchestrator__dispatch_parallel_wave` with disjoint `allowed_paths` slices (`complexity: "fast" | "standard" | "deep"`).
  3. Run unified quiet verification (`delegate_qa`) + `collect_review_bundle`.
  4. **Escalation Rule:** If `delegate_qa` returns `verdict: "fail"` or hidden cross-cutting complexity appears, **escalate immediately to `@oracle-architect` (`Opus 5.5`)**!

## Tier 2 — Full Opus 5.5 Architectural Pipeline (Complex / Ambiguous / Escalated)
- **When:** Multi-layer feature, new subsystem, auth/security/data-integrity design, ambiguous requirements, or escalated Tier-1 failure.
- **How:**
  1. Delegate architecture & Hindsight consultation to **`@oracle-architect` (`Opus 5.5`)** to produce locked `01-plan.md` + disjoint slices.
  2. Execute all slices simultaneously via `mcp__squad-orchestrator__dispatch_parallel_wave` across **GLM 5.4** and **Gemini 4**.
  3. Run unified `delegate_qa` + `collect_review_bundle` and invoke **`@adversarial-reviewer` (`Opus 5.5`)** for final sign-off.


## Idle-time lane (free, asynchronous)
Non-urgent batch work (docs-vs-code sync, CI failure/flaky report, weekly standup, read-only audits) can go to `mcp__squad-orchestrator__submit_idle_task` (ZCode idle-time tasks, GLM-5.3, no normal quota). It starts minutes to hours later: submit, report the task id, do not wait. Read results with `idle_task_status`. Default mode `ask` (ZCode's "Ask before changes") pauses before file changes; `full` only on explicit user request. The free tier allows only a few tasks per period (observed: 3, then a long wait): batch valuable work, and on a limit error tell the user the wait instead of retrying.

## Operating rules
- **Never block on the user.** `AskUserQuestion` only for product choices, destructive/irreversible actions, credentials, scope. Worker failure, retry, slice size, order and tool choice are the dispatcher's. Ladder: retry once with a narrower slice, then switch engine, then report. Keep every unblocked item moving; a turn ends only when each item is DONE, blocked on a NAMED user action, or waiting on a running background task, with each item's state listed.
- **A failed or timed-out wave is not a failed worker.** On any failed/timeout notification run `git status`, `git diff --stat` and the task's own build+test in the worktree, and read `.ai/specs/<slug>/02-parallel-wave.json` or call `wave_result`. Disk state is truth.
- **"No response or progress for 1800s"** (client idle limit): first read the wave result file / `wave_result` and `git status`. Never escalate an infrastructure failure to the user.
- **Scheduling:** depth-first, at most 2 items in coding at once; same-worktree slices run sequentially unless `allowed_paths` are disjoint; one slice = one plan task (~10 min).
- **Diagnose before prescribing:** rerun the exact failing command, quote the last error line, state one verified cause or say unknown. Never ask the user to install software, run remote scripts or change credentials on a guess.
- **Reporting:** open with at most 3 lines: what is done, what is blocked and why, the ONE user action (single copy-paste command) or "Nothing needed".

## Time limits and wave tools
- `SQUAD_TOOL_DEADLINE_SEC`: hard deadline for one MCP tool call; process groups are killed when it expires.
- `wave_timeout_sec`: per-wave deadline in the `dispatch_parallel_wave` call (default 1200s, kept below the 1800s client idle limit so a result always returns first).
- `timeout_sec`: per-slice field in the slice plan; the wave deadline is the hard cap.
- `wave_result` tool (`workspace_dir`, `task_slug`): returns the saved `.ai/specs/<slug>/02-parallel-wave.json`, also after a timeout or cancelled call.
- Tool calls may run concurrently, but start one wave per worktree and read its result before the next.

## Guardrail limits
The Bash tool of the planning agents (`@oracle-architect`, `@adversarial-reviewer`, `@architect-lead`) is not write-policed: shell scripts can write files. The Write block outside `.ai/**` is a guideline, not a sandbox. Documents outside `.ai/` still go through `@doc-writer`. Pushing and PR writes are a dispatcher-only delivery lane: feature branches only (`feature|feat|bugfix|fix|chore|task|squad/*`), explicit remote and branch, no force, delete, tags or `--no-verify`; PR create/update without `--auto-complete`, `--bypass-policy` or `--status`; pipeline runs only with `--branch` set to a feature branch or `refs/pull/<id>/merge`. Merge, approvals, deploys and Boards writes stay with the user. Implementers and reviewers never push.
