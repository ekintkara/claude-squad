#!/usr/bin/env python3
"""
Cross-platform (Windows 10/11, macOS ARM/Intel, Linux), zero-dependency installer
& health doctor for Multi-Model Squad Orchestrator (claude-squad).

Usage:
  python install.py            # Windows
  python3 install.py           # macOS / Linux
  python install.py --doctor   # Health & subscription readiness check only
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

IS_WINDOWS = os.name == "nt"
REPO_ROOT = pathlib.Path(__file__).resolve().parent
HOME = pathlib.Path.home()
PYTHON_BIN = (
    (shutil.which("python") if IS_WINDOWS else shutil.which("python3"))
    or shutil.which("python3")
    or shutil.which("python")
    or sys.executable
)


def find_cli(name: str, extra: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for cand in extra:
        p = pathlib.Path(os.path.expandvars(os.path.expanduser(cand)))
        if p.is_file():
            return str(p)
    return None


def link_or_copy(src: pathlib.Path, dst: pathlib.Path) -> str:
    """Uses symlinks when permitted; falls back to file/dir copy on non-admin Windows."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    try:
        dst.symlink_to(src, target_is_directory=src.is_dir())
        return "linked"
    except (OSError, NotImplementedError):
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        return "copied"


def ensure_executable(path: pathlib.Path) -> None:
    if not IS_WINDOWS and path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | 0o111)


def ensure_windows_user_path(bin_dir: pathlib.Path) -> bool:
    """Adds %USERPROFILE%\\.local\\bin to Windows User PATH persistently if missing."""
    if not IS_WINDOWS:
        return False
    target = str(bin_dir)
    ps_script = (
        f'$target = "{target}"; '
        '$cur = [Environment]::GetEnvironmentVariable("Path", "User"); '
        'if (-not $cur) { $cur = "" }; '
        '$parts = $cur -split ";" | Where-Object { $_ -ne "" }; '
        'if ($parts -notcontains $target) { '
        '  $newPath = ($parts + $target) -join ";"; '
        '  [Environment]::SetEnvironmentVariable("Path", $newPath, "User"); '
        '  Write-Output "ADDED" '
        '} else { Write-Output "EXISTS" }'
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            text=True,
            capture_output=True,
            timeout=15,
        )
        return "ADDED" in (proc.stdout or "")
    except Exception:
        return False


def format_hook_command(py_bin: str, script_path: pathlib.Path) -> str:
    """Quotes paths safely when spaces or Windows backslashes are present."""
    py_s = f'"{py_bin}"' if (" " in py_bin or IS_WINDOWS) else py_bin
    sc_s = f'"{script_path}"' if (" " in str(script_path) or IS_WINDOWS) else str(script_path)
    return f"{py_s} {sc_s}"


def install_all() -> None:
    print(f"==> Installing Squad Orchestrator ({'Windows' if IS_WINDOWS else 'POSIX'}) from: {REPO_ROOT}")

    # 1. Permissions on POSIX scripts
    for rel in ("bin/claude-squad", "bin/ai-init", "hooks/guardrail.py", "hooks/test_guardrail.py", "server/squad_mcp.py"):
        ensure_executable(REPO_ROOT / rel)

    # 2. Install CLI launchers into ~/.local/bin (Unix + Windows .cmd/.ps1)
    local_bin = HOME / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        for fn in ("claude-squad.cmd", "claude-squad.ps1", "ai-init.cmd", "ai-init.ps1", "ai-init"):
            link_or_copy(REPO_ROOT / "bin" / fn, local_bin / fn)
        if ensure_windows_user_path(local_bin):
            print(f"  [OK] Added {local_bin} to Windows User PATH (open a new terminal after install)")
    else:
        link_or_copy(REPO_ROOT / "bin" / "claude-squad", local_bin / "claude-squad")
        link_or_copy(REPO_ROOT / "bin" / "ai-init", local_bin / "ai-init")
    print(f"  [OK] Installed claude-squad & ai-init launchers -> {local_bin}")

    # 3. Install Claude Code agents & skills
    claude_agents = HOME / ".claude" / "agents"
    claude_skills = HOME / ".claude" / "skills"
    agents_skills = HOME / ".agents" / "skills"
    for md in (REPO_ROOT / "claude-agents").glob("*.md"):
        link_or_copy(md, claude_agents / md.name)
    for sk in ("squad", "squad-orchestration", "context-enrich", "diff-security-audit"):
        link_or_copy(REPO_ROOT / "persona-skills" / sk, claude_skills / sk)
        link_or_copy(REPO_ROOT / "persona-skills" / sk, agents_skills / sk)
    print("  [OK] Installed Claude Code agents & skills")

    # 4. Install OpenCode agents & skills (~/.config/opencode + Windows %APPDATA%/opencode if used)
    opencode_roots = [HOME / ".config" / "opencode"]
    if IS_WINDOWS and os.environ.get("APPDATA"):
        appdata_oc = pathlib.Path(os.environ["APPDATA"]) / "opencode"
        if appdata_oc.is_dir():
            opencode_roots.append(appdata_oc)
    for oc_root in opencode_roots:
        for md in (REPO_ROOT / "opencode-agents").glob("*.md"):
            link_or_copy(md, oc_root / "agents" / md.name)
        for sk in ("surgical-implementation", "tdd-qa-gate"):
            link_or_copy(REPO_ROOT / "persona-skills" / sk, oc_root / "skills" / sk)
    print("  [OK] Installed OpenCode GLM 5.4 agents & skills")

    # 5. Install Antigravity squad-personas plugin with JSON-safe cross-platform hook command
    agy_plugin_dst = HOME / ".gemini" / "config" / "plugins" / "squad-personas"
    agy_plugin_src = REPO_ROOT / "agy-plugin" / "squad-personas"
    if agy_plugin_dst.exists() and agy_plugin_dst.resolve() != agy_plugin_src.resolve():
        shutil.rmtree(agy_plugin_dst)
    if not agy_plugin_dst.exists():
        shutil.copytree(agy_plugin_src, agy_plugin_dst)

    guard_cmd = format_hook_command(PYTHON_BIN, REPO_ROOT / "hooks" / "guardrail.py")
    hooks_json_obj = {
        "squad-negative-guardrails": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": guard_cmd,
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    (agy_plugin_dst / "hooks.json").write_text(json.dumps(hooks_json_obj, indent=2) + "\n", encoding="utf-8")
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
    claude_bin = find_cli(
        "claude",
        [
            "~/.local/bin/claude",
            "~/.local/bin/claude.exe",
            "%APPDATA%/npm/claude.cmd",
            "/opt/homebrew/bin/claude",
            "/usr/local/bin/claude",
        ],
    )
    if claude_bin:
        subprocess.run([claude_bin, "mcp", "remove", "squad-orchestrator", "-s", "user"], capture_output=True)
        add_proc = subprocess.run(
            [
                claude_bin, "mcp", "add", "--scope", "user", "squad-orchestrator",
                "--", PYTHON_BIN, str(REPO_ROOT / "server" / "squad_mcp.py"),
            ],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        if add_proc.returncode == 0:
            print("  [OK] Registered 'squad-orchestrator' MCP in Claude Code (user scope)")
        else:
            print(f"  [WARN] Could not register MCP automatically: {add_proc.stderr.strip()}")
    else:
        print("  [WARN] 'claude' CLI not installed yet; install Claude Code then re-run install.py.")


def run_doctor() -> int:
    print("\n==> Squad Orchestrator Doctor")
    issues = 0

    local_bin = str(HOME / ".local" / "bin")
    path_entries = [os.path.normcase(os.path.normpath(p)) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if os.path.normcase(os.path.normpath(local_bin)) in path_entries:
        print(f"  [OK] {local_bin} is on current PATH")
    else:
        if IS_WINDOWS:
            print(f"  [INFO] Open a new PowerShell/CMD window so {local_bin} User PATH takes effect")
        else:
            print(f"  [ACTION] Add ~/.local/bin to PATH: export PATH=\"$HOME/.local/bin:$PATH\"")
            issues += 1

    clis = {
        "claude (Opus 5.5 Lead)": find_cli(
            "claude",
            ["~/.local/bin/claude", "~/.local/bin/claude.exe", "%APPDATA%/npm/claude.cmd", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"],
        ),
        "opencode (GLM 5.4 Worker)": find_cli(
            "opencode",
            ["~/.opencode/bin/opencode", "~/.opencode/bin/opencode.exe", "%LOCALAPPDATA%/Programs/opencode/opencode.exe", "%APPDATA%/npm/opencode.cmd", "/opt/homebrew/bin/opencode", "/usr/local/bin/opencode"],
        ),
        "agy (Gemini 4 Worker)": find_cli(
            "agy",
            ["~/.local/bin/agy", "~/.local/bin/agy.exe", "%LOCALAPPDATA%/agy/bin/agy.exe", "/opt/homebrew/bin/agy", "/usr/local/bin/agy"],
        ),
    }
    for label, path in clis.items():
        if path:
            print(f"  [OK] {label}: {path}")
        else:
            print(f"  [MISSING] {label} not found! See INSTALL_FOR_AI.md to install.")
            issues += 1

    oc_bin = clis["opencode (GLM 5.4 Worker)"]
    if oc_bin:
        m_proc = subprocess.run([oc_bin, "models"], text=True, encoding="utf-8", errors="replace", capture_output=True)
        if "zai-coding-plan/glm-5.4" in (m_proc.stdout or ""):
            print("  [OK] OpenCode model 'zai-coding-plan/glm-5.4' available")
        else:
            print("  [ACTION] Connect Z.ai Coding Plan in OpenCode (`opencode auth login` -> Z.ai)")
            issues += 1

    agy_bin = clis["agy (Gemini 4 Worker)"]
    plugin_dir = HOME / ".gemini" / "config" / "plugins" / "squad-personas"
    if agy_bin and plugin_dir.is_dir():
        v_proc = subprocess.run([agy_bin, "plugin", "validate", "--strict", str(plugin_dir)], text=True, encoding="utf-8", errors="replace", capture_output=True)
        if v_proc.returncode == 0:
            print("  [OK] Antigravity 'squad-personas' plugin validated (--strict)")
        else:
            print(f"  [WARN] Antigravity plugin validation output: {v_proc.stdout.strip()}")
            issues += 1

    if (HOME / ".hindsight").is_dir():
        print("  [OK] Hindsight memory directory (~/.hindsight) present")
    else:
        print("  [OPTIONAL] Hindsight not installed yet (`npx @vectorize-io/hindsight-coding-agents install all`)")

    t_proc = subprocess.run([PYTHON_BIN, str(REPO_ROOT / "hooks" / "test_guardrail.py")], text=True, encoding="utf-8", errors="replace", capture_output=True)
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
