# Multi-Model Persona Orchestrator (`~/.ai-orchestrator`)

Deterministic, subscription-backed multi-agent coding system combining:
- **Claude Max 5x (`Opus 5.5`)** via native Claude Code CLI — `architect-lead` & `adversarial-reviewer`
- **Z.ai Coding Plan 5x (`GLM 5.4`)** via OpenCode v2.4.1 — `core-implementer` & `qa-engineer`
- **Gemini Pro (`Gemini 4`)** via Antigravity CLI (`agy`) — `repo-cartographer` & `ui-specialist`
- **Hindsight (`hindsight-coding-agents`)** — shared per-repo memory (`coding-agent::<repo>`) with Single-Writer curation

---

## Quick Usage

### 1. Initialize `.ai/` Context in Any Repository
```bash
cd /path/to/your/repo

# Fast template setup (hidden locally via .git/info/exclude):
ai-init

# Full 1M+ context architectural scan powered by Gemini 4:
ai-init --bootstrap
```

### 2. Launch the Opus 5.5 Orchestrator Command Center
```bash
cd /path/to/your/repo
claude-squad
```
*(Or inside regular `claude`, invoke `@architect-lead` or `@adversarial-reviewer` directly.)*

---

## Persona & Capability Matrix

| Persona | Runtime & Model | Allowed MCPs | Skills | Hard Guardrails (`guardrail.py`) |
| :--- | :--- | :--- | :--- | :--- |
| `architect-lead` | Claude Code (`opus`) | `squad-orchestrator`, `hindsight`, `sequentialthinking`, `augmentcode`, `azure` | `squad-orchestration`, `hindsight-coding-agent` | May only write `.ai/**` & ADR docs; blocked from editing `src/` & `tests/` directly |
| `repo-cartographer` | `agy` (`gemini-4-carbon-high`) | None (`inheritMcp: false`) | `context-cartographer` | May only write `.ai/context/**` & `.ai/specs/**`; mutating shell blocked |
| `core-implementer` | OpenCode (`zai-coding-plan/glm-5.4`) | `context7`, `sequentialthinking` | `surgical-implementation`, `caveman` | Locked to `01-scope.json` `allowed_paths`; test-skip annotations blocked |
| `ui-specialist` | `agy` (`gemini-4-carbon-high`) | None (`inheritMcp: false`) | `ui-craft` | Locked to frontend `allowed_paths`; backend/infra extensions blocked |
| `qa-engineer` | OpenCode (`zai-coding-plan/glm-5.4`) | `Playwright`, `context7` | `tdd-qa-gate`, `playwright-cli` | Blocked from editing production `src/**`; writes tests & `03-qa-report.json` |
| `adversarial-reviewer` | Claude Code (`opus`) | `sonarqube`, `augmentcode`, `hindsight` | `diff-security-audit` | Strictly read-only |
