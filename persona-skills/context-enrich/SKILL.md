---
name: context-enrich
description: Enrich an existing structural context folder with deep project-specific and domain-specific context files in parallel using Opus 5.5 + Hindsight + Gemini 4 (1M+ context).
---

# `/context-enrich` — Structural-to-Domain Context Builder

Use when the user has a folder containing structural/architectural guidelines (e.g. `context/`, `.context/`, `docs/`, `thoughts/`) and wants project-specific / domain-specific context documents created inside it.

## Execution Protocol (Opus 5.5 Lead)
1. **Read Structural Baseline + Hindsight:**
   - Read every existing structural file inside the user's target folder so you understand their exact conventions, layer rules, and terminology.
   - Query `mcp__hindsight__hindsight_list_pages` and `hindsight_search_pages` to pull historical domain decisions, business rules, and past pitfalls.
2. **Design Non-Overlapping Domain Topics:**
   - Decide the exact set of project-specific markdown files needed for this codebase (typically 3–5 focused files, never bloated filler), for example:
     - `domain-and-business-rules.md` (core entities, invariants, domain workflows)
     - `module-and-data-flow.md` (concrete services, DB schemas, external integrations, queues)
     - `api-and-auth-contracts.md` (endpoints, auth/tenancy boundaries, error conventions)
     - `testing-and-pitfalls.md` (golden tests, fixtures, negative constraints, past bug traps)
   - **Never overwrite** the user's existing structural files unless explicitly asked to update them.
3. **Parallel Gemini 4 Generation (`enrich_context_directory`):**
   - Call `mcp__squad-orchestrator__enrich_context_directory` passing `target_dir`, `hindsight_notes`, and all `topics` in ONE call so **multiple Gemini 4 (`repo-cartographer`, 1M+ context) agents scan the codebase and write all files simultaneously**.
4. **Architectural Audit (Opus 5.5):**
   - Read the generated files, verify zero contradiction with the structural rules and real code, and summarize the newly created context map for the user.
