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
