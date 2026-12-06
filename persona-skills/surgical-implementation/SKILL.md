---
name: surgical-implementation
description: Disciplined contract-driven code implementation for the GLM 5.4 Core Implementer persona.
---

# Surgical Implementation Skill

1. Read `.ai/context/PROJECT_CONTEXT.md`, `.ai/context/NEGATIVE_CONSTRAINTS.md`, `.ai/specs/<task>/01-plan.md`, and `.ai/specs/<task>/01-scope.json` BEFORE reading or editing code.
2. Touch ONLY files matching `allowed_paths` in `01-scope.json`.
3. If an external library API is uncertain, query `context7` MCP first rather than guessing signatures.
4. Run the project's build/compile check before finishing.
5. Never weaken, delete, or skip existing tests. If an existing test contradicts `01-plan.md`, stop immediately and return `"status": "blocked"`.
6. Output ONLY the structured JSON summary matching `impl-result.schema.json` at the end of your turn.
