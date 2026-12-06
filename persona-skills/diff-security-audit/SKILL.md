---
name: diff-security-audit
description: Adversarial code review, scope verification, security audit, and Sonar compliance check for the Opus 5.5 Reviewer persona.
---

# Adversarial Diff & Security Audit Skill

1. Compare `git diff` against `.ai/specs/<task>/01-plan.md`, `01-scope.json`, and `.ai/context/NEGATIVE_CONSTRAINTS.md`.
2. Fail the review (`approved: false`) immediately if:
   - Any modified file falls outside `allowed_paths` or inside `forbidden_paths`.
   - Any existing test assertion was deleted, weakened, or skipped.
   - Secrets, hardcoded URLs/credentials, SQL/command injection vectors, or vulnerable dependencies were introduced.
   - `03-qa-report.json` shows unexecuted or failing tests.
3. Query `sonarqube` MCP if available for static analysis rules and `augmentcode` MCP to verify callers of changed signatures weren't broken.
