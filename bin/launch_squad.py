#!/usr/bin/env python3
"""
Cross-platform Inverted-Pyramid launcher for claude-squad (Windows, macOS, Linux).

Default mode (Inverted Pyramid — protects Opus 5.5 quota!):
  - Front-Door Agent: `squad-dispatcher` on `sonnet` (medium effort)
    * Tier 0 (questions, typos, <=45-line surgical edits): handled directly in ~5s (0% Opus)
    * Tier 1 (clear multi-file tasks): dispatched in parallel to GLM 5.4 + Gemini 4 (0% Opus)
    * Tier 2 (complex architecture or escalated QA failures): invokes `@oracle-architect` & `@adversarial-reviewer` (`Opus 5.5` subagents!)

Optional wrapper flags (consumed before forwarding remaining args to `claude`):
  --opus            Launch directly in full `architect-lead` (`Opus 5.5`) session mode
  --opusplan        Launch `squad-dispatcher` with Claude Code's hybrid `opusplan` model alias
  --with-azure      Include the `azure` MCP server in this session
  --all-mcps        Disable strict MCP filtering and load all user MCP servers
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

LEAN_LEAD_MCPS = {
    "squad-orchestrator",
    "hindsight",
    "augmentcode",
    "sonarqube",
}


def find_claude_bin() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    candidates = [
        "~/.local/bin/claude",
        "~/.local/bin/claude.exe",
        "%APPDATA%/npm/claude.cmd",
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ]
    for cand in candidates:
        p = pathlib.Path(os.path.expandvars(os.path.expanduser(cand)))
        if p.is_file():
            return str(p)
    return None


def build_lean_mcp_config(include_azure: bool) -> pathlib.Path | None:
    home = pathlib.Path.home()
    claude_json = home / ".claude.json"
    out_path = home / ".claude" / "squad-runtime-mcp.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    allowed = set(LEAN_LEAD_MCPS)
    if include_azure:
        allowed.add("azure")

    filtered: dict[str, object] = {}
    if claude_json.is_file():
        try:
            raw = json.loads(claude_json.read_text(encoding="utf-8"))
            all_mcps = raw.get("mcpServers") or {}
            if isinstance(all_mcps, dict):
                for k, v in all_mcps.items():
                    if k in allowed:
                        filtered[k] = v
        except Exception:
            return None

    if "squad-orchestrator" not in filtered:
        py_bin = (
            (shutil.which("python") if os.name == "nt" else shutil.which("python3"))
            or shutil.which("python3")
            or shutil.which("python")
            or sys.executable
        )
        orch_root = pathlib.Path(__file__).resolve().parent.parent
        filtered["squad-orchestrator"] = {
            "type": "stdio",
            "command": py_bin,
            "args": [str(orch_root / "server" / "squad_mcp.py")],
        }

    out_path.write_text(json.dumps({"mcpServers": filtered}, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            out_path.chmod(0o600)
        except Exception:
            pass
    return out_path


def main() -> int:
    claude_bin = find_claude_bin()
    if not claude_bin:
        sys.stderr.write("Error: 'claude' CLI not found on PATH. Install Claude Code first.\n")
        return 1

    raw_args = sys.argv[1:]
    include_azure = False
    use_all_mcps = False
    force_opus = False
    use_opusplan = False
    forwarded: list[str] = []

    for arg in raw_args:
        if arg == "--with-azure":
            include_azure = True
        elif arg == "--all-mcps":
            use_all_mcps = True
        elif arg == "--opus":
            force_opus = True
        elif arg == "--opusplan":
            use_opusplan = True
        else:
            forwarded.append(arg)

    if force_opus:
        persona = "architect-lead"
        model_args = ["--agent", "architect-lead", "--model", "opus"]
    elif use_opusplan:
        persona = "squad-dispatcher"
        model_args = ["--agent", "squad-dispatcher", "--model", "opusplan"]
    else:
        persona = "squad-dispatcher"
        model_args = ["--agent", "squad-dispatcher", "--model", "sonnet", "--effort", "medium"]

    os.environ["SQUAD_ACTIVE_PERSONA"] = persona

    cmd = [
        claude_bin,
        *model_args,
        "--system-prompt-snapshot", "on",
    ]

    if not use_all_mcps:
        lean_cfg = build_lean_mcp_config(include_azure=include_azure)
        if lean_cfg is not None:
            cmd.extend(["--strict-mcp-config", "--mcp-config", str(lean_cfg)])

    cmd.extend(forwarded)

    if os.name == "nt":
        return subprocess.call(cmd)
    os.execv(claude_bin, cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
