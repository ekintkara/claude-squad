---
name: context-cartographer
description: Repository architecture mapping and .ai/context generation for the Gemini 4 Repo Cartographer persona.
---

# Context Cartographer Skill

1. Scan build manifests (`*.sln`, `*.csproj`, `package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`), root docs (`README.md`, `AGENTS.md`, `CLAUDE.md`), and top-level directory structure.
2. Produce concise, high-signal `.ai/context/PROJECT_CONTEXT.md`, `.ai/context/NEGATIVE_CONSTRAINTS.md`, and `.ai/context/TECH_MAP.json`.
3. Extract exact build, test, lint, and e2e commands from actual scripts/CI files — never invent non-existent commands.
4. Capture every project-specific prohibition from `AGENTS.md` / `CLAUDE.md` into `NEGATIVE_CONSTRAINTS.md` and `TECH_MAP.json`.
5. Never modify source or test files outside `.ai/context/`.
