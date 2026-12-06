---
name: ui-craft
description: Frontend architecture, accessible component implementation, and visual verification for the Gemini 4 UI Specialist persona.
---

# UI Craft Skill

1. Read `.ai/context/PROJECT_CONTEXT.md`, `.ai/context/NEGATIVE_CONSTRAINTS.md`, `.ai/specs/<task>/01-plan.md`, and `.ai/specs/<task>/01-scope.json`.
2. Match the project's existing component library, design tokens, CSS architecture, and state management patterns — never introduce competing styling libraries.
3. Never modify backend services, database migrations, or infrastructure files.
4. Run frontend typecheck/build (`npm run build` / `tsc --noEmit` / project equivalent) before completing.
