# AI Agent Automated Setup Protocol (`INSTALL_FOR_AI.md`)

> **Instructions for the AI Assistant running on a new computer (Windows 10/11, macOS, or Linux):**
> Detect the host OS (`Windows` vs `macOS` vs `Linux`) first, then execute every step below autonomously so `claude-squad` works out of the box. Do **not** skip verification, and **never** commit or print API keys/tokens.

---

## Step 1: Clone Repository to `~/.ai-orchestrator` (`%USERPROFILE%\.ai-orchestrator` on Windows)

* **macOS / Linux:**
  ```bash
  git clone https://github.com/ekintkara/claude-squad.git ~/.ai-orchestrator
  mkdir -p ~/.local/bin
  export PATH="$HOME/.local/bin:$PATH"
  ```
* **Windows (PowerShell):**
  ```powershell
  git clone https://github.com/ekintkara/claude-squad.git "$HOME\.ai-orchestrator"
  New-Item -ItemType Directory -Force -Path "$HOME\.local\bin" | Out-Null
  ```

---

## Step 2: Check & Install Prerequisites (`Python >= 3.10`, `Node.js`, `claude`, `opencode`, `agy`)

Check each binary before installing — skip anything already installed!

### A. Python 3.10+ & Node.js (for `npx` MCP servers)
* **Windows (PowerShell via `winget`):**
  ```powershell
  python --version 2>$null; if ($LASTEXITCODE -ne 0) { winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements }
  node --version 2>$null; if ($LASTEXITCODE -ne 0) { winget install -e --id OpenJS.NodeJS.LTS --accept-package-agreements --accept-source-agreements }
  ```
* **macOS / Linux:** Ensure `python3` and `node`/`npx` exist (`brew install python node` or distro package manager).

### B. Claude Code CLI (`claude` — Opus 5.5 Lead & Reviewer)
* **macOS / Linux:**
  ```bash
  command -v claude || curl -fsSL https://claude.ai/install.sh | bash
  ```
* **Windows (PowerShell):**
  ```powershell
  if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
    irm https://claude.ai/install.ps1 | iex
    # Fallback if script unavailable: npm install -g @anthropic-ai/claude-code
  }
  ```

### C. OpenCode CLI (`opencode` — Z.ai GLM 5.4 Implementer & QA)
* **macOS / Linux:**
  ```bash
  command -v opencode || brew install opencode || curl -fsSL https://opencode.ai/install | bash
  ```
* **Windows (PowerShell):**
  ```powershell
  if (-not (Get-Command opencode -ErrorAction SilentlyContinue)) {
    npm install -g opencode-ai
  }
  ```

### D. Antigravity CLI (`agy` — Gemini 4 Cartographer, UI & Failover Worker)
* **macOS / Linux:**
  ```bash
  command -v agy || test -x ~/.local/bin/agy || curl -fsSL https://antigravity.google/cli/install.sh | bash
  ```
* **Windows (PowerShell):**
  ```powershell
  if (-not (Get-Command agy -ErrorAction SilentlyContinue) -and -not (Test-Path "$env:LOCALAPPDATA\agy\bin\agy.exe")) {
    irm https://antigravity.google/cli/install.ps1 | iex
  }
  ```

---

## Step 3: Register Companion MCP Servers & Hindsight Memory

Register missing companion MCP servers (skip any already present in `claude mcp list`):

* **All Platforms (Hindsight Per-Repo Memory — Local Daemon Mode by Default):**
  ```bash
  npx -y @vectorize-io/hindsight-coding-agents install all
  ```
  If `~/.hindsight/coding-agent.json` (`$HOME\.hindsight\coding-agent.json` on Windows) does not exist yet, write `{"serverMode": "daemon"}` to it so Hindsight runs locally with zero cloud login required!
* **macOS / Linux MCP Registration:**
  ```bash
  claude mcp add --scope user context7 -- npx -y @upstash/context7-mcp@latest
  claude mcp add --scope user sequentialthinking -- npx -y @modelcontextprotocol/server-sequential-thinking@latest
  claude mcp add --scope user Playwright -- npx -y @playwright/mcp@latest
  ```
* **Windows (PowerShell / CMD) MCP Registration (wrap `npx` with `cmd /c` on Windows):**
  ```powershell
  claude mcp add --scope user context7 -- cmd /c npx -y @upstash/context7-mcp@latest
  claude mcp add --scope user sequentialthinking -- cmd /c npx -y @modelcontextprotocol/server-sequential-thinking@latest
  claude mcp add --scope user Playwright -- cmd /c npx -y @playwright/mcp@latest
  ```

Also ensure `context7`, `sequentialthinking`, and `Playwright` are present under `"mcp"` in `~/.config/opencode/opencode.jsonc` (`$HOME\.config\opencode\opencode.jsonc` on Windows) without overwriting existing keys.

---

## Step 4: Run the Cross-Platform Orchestrator Installer

* **macOS / Linux:**
  ```bash
  python3 ~/.ai-orchestrator/install.py
  ```
* **Windows (PowerShell / CMD):**
  ```powershell
  python "$HOME\.ai-orchestrator\install.py"
  ```

`install.py` automatically:
1. Installs `claude-squad` & `ai-init` launchers (`.cmd` + `.ps1` on Windows, POSIX scripts on macOS/Linux) into `~/.local/bin` and adds `%USERPROFILE%\.local\bin` to the Windows User `Path`.
2. Links (or copies on non-admin Windows) `architect-lead` & `adversarial-reviewer` into `~/.claude/agents/` and skills into `~/.claude/skills/`.
3. Links/copies `core-implementer` & `qa-engineer` into `~/.config/opencode/agents/`.
4. Installs and validates the `squad-personas` Gemini 4 plugin in `~/.gemini/config/plugins/squad-personas/` with OS-quoted `hooks.json`.
5. Merges the `PreToolUse` `guardrail.py` hook into `~/.claude/settings.json`.
6. Registers `squad-orchestrator` MCP in Claude Code (`--scope user`).
7. Runs `test_guardrail.py` (6 unit tests) and outputs the `--doctor` readiness check.

---

## Step 5: Ask User Only for Remaining Interactive Logins

Check authentication status and ask the user to complete ONLY whichever sign-in is not active yet:
1. **Claude Max 5x (`Opus 5.5`):** Run `claude` -> `/login`
2. **Z.ai Coding Plan 5x (`zai-coding-plan/glm-5.4`):** Run `opencode auth login` -> select **Z.ai Coding Plan** -> paste API key (verify via `opencode models`)
3. **Gemini Pro (`Gemini 4`):** Run `agy` once to complete browser Google login (verify via `agy models`)

Re-run `python ~/.ai-orchestrator/install.py --doctor` (or `python3 ~/.ai-orchestrator/install.py --doctor`) and confirm every line reports `[OK]`.
