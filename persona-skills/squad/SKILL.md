---
name: squad
description: Zero-setup parallel multi-model orchestration (/squad). Automatically reuses existing repo context (AGENTS.md, CLAUDE.md, docs/, Hindsight), plans shared contracts with Opus 5.5, and dispatches independent slices in parallel waves across GLM 5.4 and Gemini 4.
---

# `/squad` — High-Speed Parallel Multi-Model Execution

When invoked (or when acting as `architect-lead`), execute the user's request with **zero manual setup** and **maximum safe parallelism**:

## Step 1: Zero-Setup Context Reuse (<5s)
1. Call `mcp__squad-orchestrator__inspect_project_context(workspace_dir=...)`.
   - If the repo ALREADY has `AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/`, or `thoughts/`, **use them directly**! Do NOT ask the user to initialize anything and do NOT run `bootstrap_project_context` unless the repository has zero architectural docs.
2. Query `mcp__hindsight__hindsight_search_pages` in parallel with reading the relevant target files so past project decisions are respected.

## Step 2: Contract-First Wave Decomposition (Opus 5.5)
To avoid sequential waiting without sacrificing quality, **lock interfaces/contracts upfront** in `plan_markdown`:
- Define exact function signatures, API routes/DTOs, file paths, and error contracts in `plan_markdown`.
- Partition work into **disjoint `allowed_paths` slices** that can execute **100% simultaneously**:
  - `backend-*` slices -> `persona: "core-implementer"` (auto-balanced across `GLM 5.4` & `Gemini 4`)
  - `frontend-*` slices -> `persona: "ui-specialist"` (`Gemini 4`)
  - `contract-tests` slice -> `persona: "qa-engineer"` (`tests/**` — writes unit/regression tests against the locked contract **in parallel** with implementation instead of waiting!)

## Step 3: Parallel Wave Execution (`dispatch_parallel_wave`) & Gemini 4 Tier Selection
- Call `mcp__squad-orchestrator__dispatch_parallel_wave` with all independent slices in ONE call!
- Set `complexity` (`"fast" | "standard" | "deep"`) on each slice so the right Gemini 4 model family (`Hydrogen`, `Neon`, `Carbon`) and effort (`medium`, `high`, `xhigh`) is selected without wasting Carbon quota or wall-clock time:
  - **`"fast"`**: Boilerplate/DTOs, pure test suite runs, structural file scans (`Hydrogen Medium/High` or `Neon Medium`).
  - **`"standard"` (default)**: Normal business logic, contract-locked slices, regression test authoring, standard UI components (`Hydrogen High` for Cartographer, `Neon High` for Implementer/QA/Context-Enrich, `Carbon Medium` for UI Specialist).
  - **`"deep"`**: Complex algorithms/concurrency, intricate design-system/stateful UI, multi-failure root-cause triage (`Carbon High` for UI/Implementer, `Neon XHigh` for QA). Note: Retries after a QA failure automatically escalate `standard` -> `deep`!
- Set `isolate_worktrees: true` if multiple slices run compiled language builds concurrently (e.g. `.NET`, Rust, Go) that would lock `obj/` or `target/`.

## Step 4: Unified Verification & Opus Gate
- After the parallel wave lands, run ONE unified verification pass (`delegate_qa` with the full test command, or `run_e2e: true` if UI changed) + `collect_review_bundle`.
- Verify zero scope violations, zero skipped/weakened tests, and clean build before reporting completion.
