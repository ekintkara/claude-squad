# Negative Constraints (Hard Red Lines)

> Every persona is bound by these rules. Violations are also blocked deterministically by `guardrail.py` (`PreToolUse`).

## 1. Universal Red Lines (All Projects)
- **NEVER** modify, refactor, or reformat files outside `.ai/specs/<task>/01-scope.json` (`allowed_paths`).
- **NEVER** delete, skip (`Skip`, `.skip`, `@pytest.mark.skip`, `[Ignore]`), or weaken existing test assertions to make a failing build green. Fix the implementation, or stop and report `BLOCKED`.
- **NEVER** add new third-party dependencies/packages without explicit approval in `01-plan.md` and a clean security audit.
- **NEVER** read, print, commit, or hardcode secrets, tokens, `.env` values, or connection strings.
- **NEVER** run destructive or remote-mutating git/cloud commands (`git push`, `git reset --hard`, `git checkout --`, `rm -rf`, `terraform apply`, production CLI mutations).
- **NEVER** guess ambiguous domain rules or silently swallow exceptions; return `status: "blocked"` with exact questions.

## 2. Role Separation Red Lines
- **Architect (`Opus 5.5`) & Reviewer (`Opus 5.5`):** NEVER edit `src/` or `tests/` directly; delegate implementation to `core-implementer` (`GLM 5.4`) or `ui-specialist` (`Gemini 4`).
- **QA Engineer (`GLM 5.4` / `Gemini 4`):** NEVER edit production code under `src/`; only write/run tests under `tests/` and record failures in `03-qa-report.json`.

## 3. Project-Specific Red Lines ({{PROJECT_NAME}})
<!-- Populate from repo AGENTS.md / CLAUDE.md / Hindsight during ai-init -->
{{PROJECT_SPECIFIC_NEGATIVES}}
