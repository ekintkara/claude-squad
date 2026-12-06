#!/usr/bin/env python3
"""
Cross-platform Inverted-Pyramid launcher & Git auto-syncer for claude-squad (Windows, macOS, Linux).

1. Automatic Git Update on Launch:
   - Every 15 minutes (4s offline-safe timeout), checks `origin/main` in `~/.ai-orchestrator`.
   - If remote commits exist and local repo is clean, automatically pulls and runs `install.py --quick`
     (<0.2s) so personas, skills, hooks, and plugins stay synced across all your computers!

2. Built-in Sync Commands:
   - `claude-squad --update`           : Force check, pull latest changes, and re-sync immediately.
   - `claude-squad --push [message]`   : Secret-scan, commit, rebase-pull, and push local `~/.ai-orchestrator` edits to GitHub.
   - `claude-squad --doctor`           : Run full subscription/auth/guardrail health check.

3. Session Modes (Inverted Pyramid — protects Opus 5.5 quota!):
   - `claude-squad`                    : Default `squad-dispatcher` (`Sonnet`) + 3-Tier Triage
   - `claude-squad --opus`             : Full `architect-lead` (`Opus 5.5`) session
   - `claude-squad --opusplan`         : Hybrid `opusplan` model mode
   - `claude-squad --with-azure`       : Include `azure` MCP server in session
   - `claude-squad --all-mcps`         : Disable strict MCP filtering
   - `claude-squad --no-auto-update`   : Skip startup git update check

4. Squad Mission Control (live web dashboard, 127.0.0.1 only, 0 LLM tokens):
   - `claude-squad --ui`               : Start the dashboard in the background, open the browser, then launch claude as usual
   - `claude-squad --ui-only`          : Run the dashboard server in the foreground (no claude session)
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

ORCH_ROOT = pathlib.Path(__file__).resolve().parent.parent
HOME = pathlib.Path.home()
FETCH_STAMP = HOME / ".claude" / ".squad-last-fetch"
AUTO_FETCH_INTERVAL_SEC = 900  # 15 minutes

LEAN_LEAD_MCPS = {
    "squad-orchestrator",
    "hindsight",
    "augmentcode",
    "sonarqube",
}

SECRET_TOKEN_REGEX = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|gh[opru]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{35}|xox[baprs]-[A-Za-z0-9-]{20,})"
)


def get_python_bin() -> str:
    return (
        (shutil.which("python") if os.name == "nt" else shutil.which("python3"))
        or shutil.which("python3")
        or shutil.which("python")
        or sys.executable
    )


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


def _git(args: list[str], timeout: int = 8) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-C", str(ORCH_ROOT), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


def auto_update_orchestrator(force: bool = False) -> int:
    """Checks origin/main safely; pulls and runs install.py --quick if new commits exist."""
    if not (ORCH_ROOT / ".git").exists() or not shutil.which("git"):
        if force:
            print(f"[claude-squad] {ORCH_ROOT} is not a git repository.")
            return 1
        return 0

    if not force and FETCH_STAMP.is_file():
        try:
            age = time.time() - FETCH_STAMP.stat().st_mtime
            if age < AUTO_FETCH_INTERVAL_SEC:
                return 0
        except Exception:
            pass

    try:
        fetch_res = _git(["fetch", "origin", "main", "--quiet"], timeout=4 if not force else 15)
        if fetch_res.returncode != 0:
            if force:
                print(f"[claude-squad] git fetch failed: {fetch_res.stderr.strip()}")
                return 1
            return 0

        FETCH_STAMP.parent.mkdir(parents=True, exist_ok=True)
        FETCH_STAMP.write_text(str(int(time.time())), encoding="utf-8")

        behind_res = _git(["rev-list", "--count", "HEAD..origin/main"])
        behind = int((behind_res.stdout or "0").strip() or "0")
        head_sha = (_git(["rev-parse", "--short", "HEAD"]).stdout or "").strip()

        if behind == 0:
            if force:
                print(f"[claude-squad] Already up to date ({head_sha}). Syncing local links...")
                subprocess.run([get_python_bin(), str(ORCH_ROOT / "install.py"), "--quick"], check=False)
            return 0

        dirty = (_git(["status", "--porcelain"]).stdout or "").strip()
        if dirty:
            print(
                f"[claude-squad] Remote has {behind} new commit(s), but {ORCH_ROOT} has uncommitted local changes.\n"
                f"               Run `claude-squad --push \"message\"` to sync & publish your local changes."
            )
            return 1 if force else 0

        pull_res = _git(["pull", "--ff-only", "origin", "main", "--quiet"], timeout=15)
        if pull_res.returncode != 0:
            if force:
                print(f"[claude-squad] git pull failed: {pull_res.stderr.strip()}")
                return 1
            return 0

        new_sha = (_git(["rev-parse", "--short", "HEAD"]).stdout or "").strip()
        subprocess.run(
            [get_python_bin(), str(ORCH_ROOT / "install.py"), "--quick"],
            stdout=subprocess.DEVNULL if not force else None,
            stderr=subprocess.DEVNULL if not force else None,
            check=False,
        )
        print(f"[claude-squad] Auto-updated ({head_sha} -> {new_sha}, +{behind} commit(s)) and synced personas/plugins.")
        return 0
    except Exception as exc:
        if force:
            print(f"[claude-squad] Update error: {exc}")
            return 1
        return 0


def push_orchestrator_changes(commit_msg: str) -> int:
    """Scans ~/.ai-orchestrator for accidental secrets, commits, rebases on origin/main, and pushes."""
    if not (ORCH_ROOT / ".git").exists():
        print(f"Error: {ORCH_ROOT} is not a git repository.")
        return 1

    # Secret scan across all non-git files before staging
    for path in ORCH_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ORCH_ROOT).as_posix()
        if rel.startswith(".git/") or "__pycache__" in rel or path.suffix in (".pyc", ".png", ".jpg", ".webp"):
            continue
        try:
            txt = path.read_text(encoding="utf-8", errors="ignore")
            m = SECRET_TOKEN_REGEX.search(txt)
            if m:
                print(f"ABORTED: Potential secret/API token detected in `{rel}` ({m.group(0)[:8]}***). Remove it before pushing!")
                return 1
        except Exception:
            pass

    status = (_git(["status", "--porcelain"]).stdout or "").strip()
    if status:
        _git(["add", "-A"], timeout=10)
        msg = commit_msg.strip() or f"chore: sync squad config ({time.strftime('%Y-%m-%d %H:%M')})"
        c_res = _git(["commit", "-m", msg], timeout=10)
        if c_res.returncode != 0:
            print(f"Commit failed:\n{c_res.stderr}")
            return 1
        print(f"[claude-squad] Committed local changes: {msg}")
    else:
        print("[claude-squad] No uncommitted local changes; syncing with origin/main...")

    rb_res = _git(["pull", "--rebase", "origin", "main"], timeout=20)
    if rb_res.returncode != 0:
        print(f"Pull --rebase failed (resolve conflicts in {ORCH_ROOT}):\n{rb_res.stderr}")
        return 1

    # Note: run plain git push (SQUAD_ACTIVE_PERSONA is not set yet here)
    p_res = _git(["push", "origin", "main"], timeout=25)
    if p_res.returncode != 0:
        print(f"Push failed (ensure GitHub auth is active on this machine via `gh auth login`):\n{p_res.stderr}")
        return 1

    subprocess.run([get_python_bin(), str(ORCH_ROOT / "install.py"), "--quick"], stdout=subprocess.DEVNULL, check=False)
    sha = (_git(["rev-parse", "--short", "HEAD"]).stdout or "").strip()
    print(f"[claude-squad] Successfully synced & pushed to origin/main ({sha})! Other PCs will auto-pull on launch.")
    return 0


def build_lean_mcp_config(include_azure: bool) -> pathlib.Path | None:
    claude_json = HOME / ".claude.json"
    out_path = HOME / ".claude" / "squad-runtime-mcp.json"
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
        filtered["squad-orchestrator"] = {
            "type": "stdio",
            "command": get_python_bin(),
            "args": [str(ORCH_ROOT / "server" / "squad_mcp.py")],
        }

    out_path.write_text(json.dumps({"mcpServers": filtered}, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            out_path.chmod(0o600)
        except Exception:
            pass
    return out_path


def ui_server_cmd(open_browser: bool) -> list[str]:
    cmd = [get_python_bin(), str(ORCH_ROOT / "server" / "ui_server.py")]
    if not open_browser:
        cmd.append("--no-open")
    return cmd


def start_ui_background() -> None:
    """Start Mission Control detached from this process; the server itself opens the browser
    (or just re-opens it when an instance is already running)."""
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(ui_server_cmd(open_browser=True), **kwargs)
        port = os.environ.get("SQUAD_UI_PORT", "8765")
        print(f"[claude-squad] Mission Control: http://127.0.0.1:{port}/")
    except Exception as exc:
        print(f"[claude-squad] Could not start Mission Control: {exc}")


def main() -> int:
    raw_args = sys.argv[1:]

    # Standalone management flags (return without launching interactive Claude)
    if "--update" in raw_args:
        return auto_update_orchestrator(force=True)

    if "--doctor" in raw_args:
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "install.py"), "--doctor"])

    if "--ui-only" in raw_args:
        try:
            return subprocess.call(ui_server_cmd(open_browser=True))
        except KeyboardInterrupt:
            return 0

    if "--push" in raw_args:
        idx = raw_args.index("--push")
        msg = raw_args[idx + 1] if (idx + 1 < len(raw_args) and not raw_args[idx + 1].startswith("-")) else ""
        return push_orchestrator_changes(msg)

    claude_bin = find_claude_bin()
    if not claude_bin:
        sys.stderr.write("Error: 'claude' CLI not found on PATH. Install Claude Code first.\n")
        return 1

    include_azure = False
    use_all_mcps = False
    force_opus = False
    use_opusplan = False
    skip_auto_update = False
    start_ui = False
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
        elif arg == "--no-auto-update":
            skip_auto_update = True
        elif arg == "--ui":
            start_ui = True
        else:
            forwarded.append(arg)

    if not skip_auto_update:
        auto_update_orchestrator(force=False)

    if start_ui:
        start_ui_background()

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
