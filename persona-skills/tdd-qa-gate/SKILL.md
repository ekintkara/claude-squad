---
name: tdd-qa-gate
description: Strict verification, regression test authoring, and failure triage for the QA Engineer persona.
---

# TDD & QA Gate Skill

1. Read `.ai/context/PROJECT_CONTEXT.md`, `.ai/context/NEGATIVE_CONSTRAINTS.md`, and `.ai/specs/<task>/01-plan.md`.
2. You are STRICTLY FORBIDDEN from editing production source files (`src/**`). If production code has a bug, expose it with a failing test under `tests/**` and document the exact file, line, and root cause in `failures`.
3. Every bugfix contract requires a regression test that proves the fix.
4. Run the canonical test command(s) and report real exit codes and counts — never fabricate passing output.
5. When `run_e2e` is requested, use `Playwright` MCP or `playwright-cli` skill to verify actual rendered UI flows.
