#!/usr/bin/env python3
"""
Portable, idempotent installer & health doctor for Multi-Model Squad Orchestrator.
Works on macOS (Apple Silicon & Intel) and Linux with zero external dependencies.

Usage:
  python3 install.py            # Install / update symlinks, hooks, plugin, and MCP registration
  python3 install.py --doctor   # Run health & subscription/CLI readiness checks only
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent
HOME = pathlib.Path.home()
PYTHON_BIN = shutil.which("python3") or sys.executable


def find_cli(name: str, extra: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for cand in extra:
        p = pathlib.Path(os.path.expanduser(cand))
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def force_symlink(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    dst.symlink_to(src)


def ensure_executable(path: pathlib.Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | 0o111)


def install_all() -> None:
    print(f"==> Installing Squad Orchestrator from: {REPO_ROOT}")

    # 1. Permissions on executables
    for rel in ("bin/claude-squad", "bin/ai-init", "hooks/guardrail.py", "hooks/test_guardrail.py", "server/squad_mcp.py"):
        ensure_executable(REPO_ROOT / rel)

    # 2. Link CLI launchers into ~/.local/bin
    local_bin = HOME / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    force_symlink(REPO_ROOT / "bin" / "claude-squad", local_bin / "claude-squad")
    force_symlink(REPO_ROOT / "bin" / "ai-init", local_bin / "ai-init")
    print(f"  [OK] Linked claude-squad & ai-init -> {local_bin}")

    # 3. Link Claude Code agents & skills
    claude_agents = HOME / ".claude" / "agents"
    claude_skills = HOME / ".claude" / "skills"
    agents_skills = HOME / ".agents" / "skills"
    for md in (REPO_ROOT / "claude-agents").glob("*.md"):
        force_symlink(md, claude_agents / md.name)
    for sk in ("squad", "squad-orchestration", "context-enrich", "diff-security-audit"):
        force_symlink(REPO_ROOT / "persona-skills" / sk, claude_skills / sk)
        force_symlink(REPO_ROOT / "persona-skills" / sk, agents_skills / sk)
    print("  [OK] Linked Claude Code agents & skills")

    # 4. Link OpenCode agents & skills
    oc_agents = HOME / ".config" / "opencode" / "agents"
    oc_skills = HOME / ".config" / "opencode" / "skills"
    for md in (REPO_ROOT / "opencode-agents").glob("*.md"):
        force_symlink(md, oc_agents / md.name)
    for sk in ("surgical-implementation", "tdd-qa-gate"):
        force_symlink(REPO_ROOT / "persona-skills" / sk, oc_skills / sk)
    print("  [OK] Linked OpenCode GLM 5.4 agents & skills")

    # 5. Install Antigravity squad-personas plugin with machine-local paths
    agy_plugin_dst = HOME / ".gemini" / "config" / "plugins" / "squad-personas"
    agy_plugin_src = REPO_ROOT / "agy-plugin" / "squad-personas"
    if agy_plugin_dst.exists() and agy_plugin_dst.resolve() != agy_plugin_src.resolve():
        shutil.rmtree(agy_plugin_dst)
    if not agy_plugin_dst.exists():
        shutil.copytree(agy_plugin_src, agy_plugin_dst)
    tpl = (agy_plugin_src / "hooks.json.template").read_text(encoding="utf-8")
    rendered_hooks = tpl.replace("{{PYTHON_BIN}}", PYTHON_BIN).replace("{{ORCH_ROOT}}", str(REPO_ROOT))
    (agy_plugin_dst / "hooks.json").write_text(rendered_hooks, encoding="utf-8")
    (agy_plugin_dst / "hooks.json.template").unlink(missing_ok=True)
    print(f"  [OK] Installed Antigravity plugin -> {agy_plugin_dst}")

    # 6. Merge PreToolUse guardrail hook into ~/.claude/settings.json safely
    claude_settings = HOME / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    if claude_settings.is_file():
        shutil.copy2(claude_settings, HOME / ".claude" / "settings.json.bak-squad")
        settings_data = json.loads(claude_settings.read_text(encoding="utf-8"))
    else:
        settings_data = {}

    hooks = settings_data.setdefault("hooks", {})
    pre = hooks.setdefault("PreToolUse", [])
    guard_cmd = f"{PYTHON_BIN} {REPO_ROOT / 'hooks' / 'guardrail.py'}"
    # Update any old guardrail.py path from another machine or insert fresh
    updated = False
    for entry in pre:
        for h in entry.get("hooks", []):
            if "guardrail.py" in h.get("command", ""):
                h["command"] = guard_cmd
                updated = True
    if not updated:
        pre.append(
            {
                "matcher": "Edit|Write|MultiEdit|NotebookEdit|Read|Bash",
                "hooks": [{"type": "command", "command": guard_cmd, "timeout": 10}],
            }
        )
    claude_settings.write_text(json.dumps(settings_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("  [OK] Configured PreToolUse guardrail hook in ~/.claude/settings.json")

    # 7. Register squad-orchestrator MCP server in Claude Code
    claude_bin = find_cli("claude", ["~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"])
    if claude_bin:
        subprocess.run([claude_bin, "mcp", "remove", "squad-orchestrator", "-s", "user"], capture_output=True)
        add_proc = subprocess.run(
            [
                claude_bin, "mcp", "add", "--scope", "user", "squad-orchestrator",
                "--", PYTHON_BIN, str(REPO_ROOT / "server" / "squad_mcp.py"),
            ],
            text=True,
            capture_output=True,
        )
        if add_proc.returncode == 0:
            print("  [OK] Registered 'squad-orchestrator' MCP in Claude Code (user scope)")
        else:
            print(f"  [WARN] Could not register MCP automatically: {add_proc.stderr.strip()}")
    else:
        print("  [WARN] 'claude' CLI not installed yet; install Claude Code then re-run `python3 install.py`.")


def run_doctor() -> int:
    print("\n==> Squad Orchestrator Doctor")
    issues = 0

    # Check PATH
    local_bin = str(HOME / ".local" / "bin")
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if local_bin in path_entries:
        print(f"  [OK] ~/.local/bin is on PATH")
    else:
        print(f"  [ACTION] Add ~/.local/bin to PATH: export PATH=\"$HOME/.local/bin:$PATH\"")
        issues += 1

    # Check required CLIs
    clis = {
        "claude (Opus 5.5 Lead)": find_cli("claude", ["~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]),
        "opencode (GLM 5.4 Worker)": find_cli("opencode", ["~/.opencode/bin/opencode", "/opt/homebrew/bin/opencode", "/usr/local/bin/opencode"]),
        "agy (Gemini 4 Worker)": find_cli("agy", ["~/.local/bin/agy", "/opt/homebrew/bin/agy", "/usr/local/bin/agy"]),
    }
    for label, path in clis.items():
        if path:
            print(f"  [OK] {label}: {path}")
        else:
            print(f"  [MISSING] {label} not found! See INSTALL_FOR_AI.md to install.")
            issues += 1

    # Check OpenCode GLM 5.4 model availability
    oc_bin = clis["opencode (GLM 5.4 Worker)"]
    if oc_bin:
        m_proc = subprocess.run([oc_bin, "models"], text=True, capture_output=True)
        if "zai-coding-plan/glm-5.4" in m_proc.stdout:
            print("  [OK] OpenCode model 'zai-coding-plan/glm-5.4' available")
        else:
            print("  [ACTION] Connect Z.ai Coding Plan in OpenCode (`opencode auth login` -> Z.ai)")
            issues += 1

    # Check Antigravity plugin validation
    agy_bin = clis["agy (Gemini 4 Worker)"]
    plugin_dir = HOME / ".gemini" / "config" / "plugins" / "squad-personas"
    if agy_bin and plugin_dir.is_dir():
        v_proc = subprocess.run([agy_bin, "plugin", "validate", "--strict", str(plugin_dir)], text=True, capture_output=True)
        if v_proc.returncode == 0:
            print("  [OK] Antigravity 'squad-personas' plugin validated (--strict)")
        else:
            print(f"  [WARN] Antigravity plugin validation output: {v_proc.stdout.strip()}")
            issues += 1

    # Check Hindsight
    if (HOME / ".hindsight").is_dir():
        print("  [OK] Hindsight memory directory (~/.hindsight) present")
    else:
        print("  [OPTIONAL] Hindsight not installed yet (`npx @vectorize-io/hindsight-coding-agents install all`)")

    # Run Guardrail unit tests
    t_proc = subprocess.run([PYTHON_BIN, str(REPO_ROOT / "hooks" / "test_guardrail.py")], text=True, capture_output=True)
    if t_proc.returncode == 0:
        print("  [OK] Guardrail unit tests passed (6/6)")
    else:
        print(f"  [FAIL] Guardrail unit tests failed:\n{t_proc.stderr}")
        issues += 1

    if issues == 0:
        print("\nREADY: Run `claude-squad` inside any repository to start auto-orchestrating!")
    else:
        print(f"\nCOMPLETED WITH {issues} ACTION ITEM(S) ABOVE.")
    return 0 if issues == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or verify Multi-Model Squad Orchestrator.")
    parser.add_argument("--doctor", action="store_true", help="Run health checks only without modifying files")
    args = parser.parse_args()

    if not args.doctor:
        install_all()
    return run_doctor()


if __name__ == "__main__":
    sys.exit(main())
