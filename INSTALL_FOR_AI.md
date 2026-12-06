# AI Agent Automated Setup Protocol (`INSTALL_FOR_AI.md`)

> **Instructions for the AI Assistant running on a new machine:**
> Follow every step below autonomously to set up `claude-squad` for the user. Do **not** skip verification, and **never** commit or print API keys/tokens.

---

## Step 1: Clone Repository to `~/.ai-orchestrator`

If this repository is not already located at `~/.ai-orchestrator`, clone or move it there:

```bash
git clone <REPO_URL> ~/.ai-orchestrator
# Or if already cloned elsewhere, symlink or copy to ~/.ai-orchestrator
```

Ensure `~/.local/bin` is on `PATH` in `~/.zshrc` / `~/.bashrc`:

```bash
mkdir -p ~/.local/bin
export PATH="$HOME/.local/bin:$PATH"
```

---

## Step 2: Check & Install Required Agent CLIs (macOS / Linux)

Check whether `python3` (>= 3.10), `node`/`npx`, `claude`, `opencode`, and `agy` are installed:

1. **Claude Code CLI (`claude` — for Claude Max 5x / Opus 5.5):**
   - Check: `command -v claude`
   - Install if missing: `npm install -g @anthropic-ai/claude-code` (or official installer `curl -fsSL https://claude.ai/install.sh | bash`)
2. **OpenCode CLI (`opencode` — for Z.ai Coding Plan 5x / GLM 5.4):**
   - Check: `command -v opencode`
   - Install if missing (macOS Homebrew): `brew install opencode` or `curl -fsSL https://opencode.ai/install | bash`
3. **Antigravity CLI (`agy` — for Gemini Pro / Gemini 4):**
   - Check: `command -v agy || test -x ~/.local/bin/agy`
   - Install if missing (macOS/Linux):
     ```bash
     curl -fsSL https://antigravity.google/cli/install.sh | bash
     ```

---

## Step 3: Install Recommended Companion MCP Servers & Hindsight Memory

Register the companion MCP servers used by the personas (skip any already present in `claude mcp list`):

```bash
# 1. Hindsight long-term per-repo memory across Claude Code, OpenCode, and Antigravity CLI:
npx -y @vectorize-io/hindsight-coding-agents install all

# 2. Up-to-date SDK/Framework documentation for Core Implementer & QA (Context7):
claude mcp add --scope user context7 -- npx -y @upstash/context7-mcp@latest

# 3. Structured architectural decomposition (SequentialThinking):
claude mcp add --scope user sequentialthinking -- npx -y @modelcontextprotocol/server-sequential-thinking@latest

# 4. Browser E2E verification for QA Engineer (Playwright):
claude mcp add --scope user Playwright -- npx -y @playwright/mcp@latest
```

Also ensure `context7`, `sequentialthinking`, and `Playwright` are present under `"mcp"` in `~/.config/opencode/opencode.jsonc` (without overwriting existing providers/plugins).

---

## Step 4: Run the Orchestrator Installer & Doctor

Run the zero-dependency installer script:

```bash
python3 ~/.ai-orchestrator/install.py
```

This automatically:
- Links `claude-squad` and `ai-init` into `~/.local/bin/`
- Links `architect-lead` & `adversarial-reviewer` into `~/.claude/agents/`
- Links `core-implementer` & `qa-engineer` into `~/.config/opencode/agents/`
- Installs and validates the `squad-personas` Gemini 4 plugin in `~/.gemini/config/plugins/squad-personas/`
- Merges the `PreToolUse` `guardrail.py` hook into `~/.claude/settings.json`
- Registers the `squad-orchestrator` stdio MCP server in Claude Code
- Runs all `test_guardrail.py` unit tests and prints the readiness report

---

## Step 5: Prompt the User Only for Interactive Subscription Logins (If Not Logged In)

Check authentication status and ask the user to run ONLY whichever interactive login is still needed:
1. **Claude Max 5x:** `claude` -> `/login` (if not authenticated)
2. **Z.ai Coding Plan 5x (`zai-coding-plan/glm-5.4`):** `opencode auth login` -> select **Z.ai Coding Plan** and paste Z.ai API key (verify with `opencode models | grep glm-5.4`)
3. **Gemini Pro (`Gemini 4`):** `agy` -> complete Google sign-in once (verify with `agy models | grep gemini-4`)
4. **Hindsight (if cloud mode):** Verify `~/.hindsight/coding-agent.json` or daemon mode (`HINDSIGHT_SERVER_MODE=daemon`)

Finally, run `python3 ~/.ai-orchestrator/install.py --doctor` and confirm `[OK]` on all checks!
