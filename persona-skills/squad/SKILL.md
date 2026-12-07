---
name: squad
description: 3-Tier Triage + Parallel Multi-Model Orchestration (/squad). Tier 0 small edits directly, Tier 1 clear tasks to parallel GLM/Gemini workers (no Opus), Tier 2 architecture and failed QA to Opus (@oracle-architect). Pointer to the squad-dispatcher rules.
---

# `/squad`

The squad rules have one source: the `squad-dispatcher` agent definition (`~/.claude/agents/squad-dispatcher.md`, in the repo `claude-agents/squad-dispatcher.md`). If you are the squad-dispatcher you already have them; otherwise read that file once and follow it.

In short:
1. Route non-code work (> ~3 tool calls) to a specialist: `@researcher`, `@debugger`, `@browser-tester`, `@doc-writer`, `@plan-checker`, `@devops-engineer`.
2. Code work: Tier 0 (<= 45 lines, do it), Tier 1 (parallel workers via `dispatch_parallel_wave`, no Opus), Tier 2 (`@oracle-architect` plans, `@adversarial-reviewer` signs off).
3. Pass paths, not payloads: thinking agents write files and answer in <= 5 lines.
