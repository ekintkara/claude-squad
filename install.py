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


GUARD_MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Read|Bash|AskUserQuestion"
TELEMETRY_EVENTS = (
    ("UserPromptSubmit", None),
    ("PreToolUse", "*"),
    ("PostToolUse", "*"),
    ("PostToolUseFailure", "*"),
    ("Stop", None),
    ("SubagentStart", None),
    ("SubagentStop", None),
    ("SessionStart", None),
)
REPLY_CAP_FLAG = "--reply-cap"


def _is_reply_cap(cmd: str) -> bool:
    return "telemetry_hook.py" in cmd and REPLY_CAP_FLAG in cmd


def merge_claude_hooks(settings_data: dict, guard_cmd: str, tel_cmd: str) -> dict:
    """Merge the squad hooks into a ~/.claude/settings.json dict in place (idempotent).

    - guardrail.py on PreToolUse; the matcher of an already-registered entry is refreshed to GUARD_MATCHER
      (AskUserQuestion is included so the ask-after-failure reminder can fire).
    - telemetry_hook.py as an async observe-only hook on every TELEMETRY_EVENTS event.
    - telemetry_hook.py --reply-cap as a separate SYNCHRONOUS SubagentStop hook (an async hook cannot block).
    """
    hooks = settings_data.setdefault("hooks", {})
    pre = hooks.setdefault("PreToolUse", [])
    updated = False
    for entry in pre:
        for h in entry.get("hooks", []):
            if "guardrail.py" in h.get("command", ""):
                h["command"] = guard_cmd
                entry["matcher"] = GUARD_MATCHER
                updated = True
    if not updated:
        pre.append({"matcher": GUARD_MATCHER, "hooks": [{"type": "command", "command": guard_cmd, "timeout": 10}]})
    for event_name, matcher in TELEMETRY_EVENTS:
        groups = hooks.setdefault(event_name, [])
        done = False
        for entry in groups:
            for h in entry.get("hooks", []):
                cmd = h.get("command", "")
                if "telemetry_hook.py" in cmd and not _is_reply_cap(cmd):
                    h["command"] = tel_cmd
                    done = True
        if not done:
            group: dict = {"hooks": [{"type": "command", "command": tel_cmd, "timeout": 10, "async": True}]}
            if matcher:
                group["matcher"] = matcher
            groups.append(group)
    cap_cmd = f"{tel_cmd} {REPLY_CAP_FLAG}"
    stop_groups = hooks.setdefault("SubagentStop", [])
    done = False
    for entry in stop_groups:
        for h in entry.get("hooks", []):
            if _is_reply_cap(h.get("command", "")):
                h["command"] = cap_cmd
                h["timeout"] = 5
                h.pop("async", None)
                done = True
    if not done:
        stop_groups.append({"hooks": [{"type": "command", "command": cap_cmd, "timeout": 5}]})
    return settings_data


# Suites the doctor already runs above with a descriptive label; discover_extra_tests() skips them.
LABELLED_TESTS = frozenset({
    "test_usage.py", "test_fallback.py", "test_profiles_board.py", "test_session_scope.py", "test_specialists.py",
    "test_metrics.py", "test_metrics_hardening.py", "test_zcode_idle.py", "test_wave_robustness.py",
    "test_mcp_concurrency.py", "test_worker_chat.py", "test_token_quality.py",
})


def discover_extra_tests(tests_dir: pathlib.Path) -> list[pathlib.Path]:
    """tests/test_*.py not in LABELLED_TESTS, sorted (test_engine_*, test_telemetry_*, test_server2_*, ...)."""
    return sorted(p for p in tests_dir.glob("test_*.py") if p.name not in LABELLED_TESTS)


def install_all() -> None:
    print(f"==> Installing Squad Orchestrator ({'Windows' if IS_WINDOWS else 'POSIX'}) from: {REPO_ROOT}")

    # 1. Permissions on POSIX scripts
    for rel in ("bin/claude-squad", "bin/launch_squad.py", "bin/ai-init", "hooks/guardrail.py", "hooks/test_guardrail.py", "server/squad_mcp.py", "server/ui_server.py", "hooks/telemetry_hook.py"):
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

    # 6b. Observe-only telemetry hooks for the live Mission Control dashboard (chat + tool completion),
    # plus the synchronous SubagentStop reply cap.
    tel_cmd = format_hook_command(PYTHON_BIN, REPO_ROOT / "hooks" / "telemetry_hook.py")
    merge_claude_hooks(settings_data, guard_cmd, tel_cmd)
    claude_settings.write_text(json.dumps(settings_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("  [OK] Configured PreToolUse guardrail + telemetry hooks in ~/.claude/settings.json")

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


def _strip_ansi(text: str) -> str:
    import re
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def check_claude_auth(claude_bin: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [claude_bin, "auth", "status"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
        )
        raw = _strip_ansi((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            data = json.loads(raw[start : end + 1])
            if data.get("loggedIn") is True:
                method = data.get("authMethod") or "authenticated"
                sub = data.get("subscriptionType") or ""
                extra = f" ({method}{', ' + sub if sub else ''})"
                return True, f"Claude Code logged in{extra}"
            return False, "Not logged in -> run `claude auth login` (or open `claude` and run `/login`) with your Claude Max account"
    except Exception as exc:
        return False, f"Could not verify `claude auth status` ({exc}) -> run `claude auth login`"
    return False, "Not logged in -> run `claude auth login` with your Claude Max account"


def check_opencode_zai_auth(oc_bin: str) -> tuple[bool, str]:
    try:
        auth_proc = subprocess.run(
            [oc_bin, "auth", "list"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
        )
        auth_out = _strip_ansi((auth_proc.stdout or "") + "\n" + (auth_proc.stderr or "")).lower()
        has_zai_cred = ("z.ai" in auth_out) or ("zai" in auth_out)

        mod_proc = subprocess.run(
            [oc_bin, "models"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=20,
        )
        has_glm54 = "zai-coding-plan/glm-5.4" in (mod_proc.stdout or "")

        if has_zai_cred and has_glm54:
            return True, "Z.AI Coding Plan stored & model `zai-coding-plan/glm-5.4` active"
        if not has_zai_cred:
            return False, "Z.AI credential missing -> run `opencode auth login`, choose `Z.AI Coding Plan`, and paste your Z.ai API key"
        return False, "Z.AI stored, but `zai-coding-plan/glm-5.4` not listed -> verify your Z.ai Coding Plan subscription in `opencode models`"
    except Exception as exc:
        return False, f"Could not verify OpenCode Z.ai auth ({exc}) -> run `opencode auth login`"


def check_agy_gemini_auth(agy_bin: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [agy_bin, "models"],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=25,
        )
        out = _strip_ansi((proc.stdout or "") + "\n" + (proc.stderr or ""))
        if proc.returncode == 0 and "gemini-4" in out:
            return True, "Gemini Pro authenticated (`gemini-4` models available)"
        return False, "Not signed into Gemini Pro -> run `agy` once interactively and complete Google account login"
    except subprocess.TimeoutExpired:
        return False, "`agy models` timed out waiting for interactive login -> run `agy` once in terminal to sign in with Google"
    except Exception as exc:
        return False, f"Could not verify `agy` login ({exc}) -> run `agy` to sign in"


def check_hindsight_status() -> tuple[bool, str]:
    hs_dir = HOME / ".hindsight"
    cfg_file = hs_dir / "coding-agent.json"
    if not hs_dir.is_dir():
        return False, "Hindsight not installed -> run `npx -y @vectorize-io/hindsight-coding-agents install all`"
    if cfg_file.is_file():
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            mode = cfg.get("serverMode", "cloud")
            if mode == "daemon":
                return True, "Hindsight configured in local `daemon` mode (no cloud login needed)"
            if mode == "self-hosted":
                url = cfg.get("apiUrl") or os.environ.get("HINDSIGHT_API_URL")
                return (bool(url), f"Hindsight `self-hosted` mode ({'URL set' if url else 'missing apiUrl in ~/.hindsight/coding-agent.json'})")
            has_token = bool(cfg.get("apiToken") or os.environ.get("HINDSIGHT_API_TOKEN"))
            if has_token:
                return True, "Hindsight `cloud` mode authenticated (API token present)"
            return (
                False,
                "Hindsight is in `cloud` mode without token -> either set `\"serverMode\": \"daemon\"` in ~/.hindsight/coding-agent.json (local, no login) or add your Hindsight API token",
            )
        except Exception:
            pass
    if os.environ.get("HINDSIGHT_SERVER_MODE") == "daemon" or os.environ.get("HINDSIGHT_API_TOKEN"):
        return True, "Hindsight configured via environment variables"
    return (
        False,
        "Configure ~/.hindsight/coding-agent.json with `{\"serverMode\": \"daemon\"}` for local zero-login memory (or add Hindsight cloud token)",
    )


def run_doctor() -> int:
    print("\n==> Squad Orchestrator Doctor (Binaries, Auth & Guardrails)")
    issues = 0
    login_actions: list[str] = []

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
            print(f"  [OK] Binary {label}: {path}")
        else:
            print(f"  [MISSING] Binary {label} not found! See INSTALL_FOR_AI.md to install.")
            issues += 1

    print("\n==> Subscription & Memory Login Status")
    claude_bin = clis["claude (Opus 5.5 Lead)"]
    if claude_bin:
        ok, msg = check_claude_auth(claude_bin)
        print(f"  [{'OK' if ok else 'LOGIN REQUIRED'}] Claude Max (Opus 5.5): {msg}")
        if not ok:
            login_actions.append(f"Claude Max: {msg}")
            issues += 1

    oc_bin = clis["opencode (GLM 5.4 Worker)"]
    if oc_bin:
        ok, msg = check_opencode_zai_auth(oc_bin)
        print(f"  [{'OK' if ok else 'LOGIN REQUIRED'}] Z.ai Coding Plan (GLM 5.4): {msg}")
        if not ok:
            login_actions.append(f"Z.ai GLM 5.4: {msg}")
            issues += 1

    agy_bin = clis["agy (Gemini 4 Worker)"]
    if agy_bin:
        ok, msg = check_agy_gemini_auth(agy_bin)
        print(f"  [{'OK' if ok else 'LOGIN REQUIRED'}] Gemini Pro (Gemini 4): {msg}")
        if not ok:
            login_actions.append(f"Gemini Pro: {msg}")
            issues += 1

    hs_ok, hs_msg = check_hindsight_status()
    print(f"  [{'OK' if hs_ok else 'ACTION'}] Hindsight Memory: {hs_msg}")
    if not hs_ok:
        login_actions.append(f"Hindsight: {hs_msg}")
        issues += 1

    print("\n==> Plugin & Guardrail Integrity")
    plugin_dir = HOME / ".gemini" / "config" / "plugins" / "squad-personas"
    if agy_bin and plugin_dir.is_dir():
        v_proc = subprocess.run([agy_bin, "plugin", "validate", "--strict", str(plugin_dir)], text=True, encoding="utf-8", errors="replace", capture_output=True)
        if v_proc.returncode == 0:
            print("  [OK] Antigravity 'squad-personas' plugin validated (--strict)")
        else:
            print(f"  [WARN] Antigravity plugin validation output: {v_proc.stdout.strip()}")
            issues += 1

    t_proc = subprocess.run([PYTHON_BIN, str(REPO_ROOT / "hooks" / "test_guardrail.py")], text=True, encoding="utf-8", errors="replace", capture_output=True)
    if t_proc.returncode == 0:
        print("  [OK] Guardrail unit tests passed (8/8)")
    else:
        print(f"  [FAIL] Guardrail unit tests failed:\n{t_proc.stderr}")
        issues += 1

    for tname, label in (("test_usage.py", "Token-usage / telemetry hook"), ("test_fallback.py", "Worker fallback chain (GLM -> Gemini -> Claude)"),
                         ("test_profiles_board.py", "Project profiles + team board"), ("test_session_scope.py", "Nested-session scoping"), ("test_specialists.py", "Specialist agents + guardrails"), ("test_metrics.py", "Logging policy + metrics ledger"), ("test_metrics_hardening.py", "Ledger hardening regressions"), ("test_zcode_idle.py", "ZCode idle-time lane"), ("test_wave_robustness.py", "Wave deadline + sibling scope"), ("test_mcp_concurrency.py", "MCP concurrency + wave result"), ("test_worker_chat.py", "Worker chat transcript parser + UI routes"), ("test_token_quality.py", "Token/quality audit regressions")):
        u_proc = subprocess.run([PYTHON_BIN, str(REPO_ROOT / "tests" / tname)], text=True, encoding="utf-8", errors="replace", capture_output=True)
        if u_proc.returncode == 0:
            print(f"  [OK] {label} unit tests passed")
        else:
            print(f"  [FAIL] {label} unit tests failed:\n{u_proc.stderr[-800:]}")
            issues += 1

    # Every other tests/test_*.py (wave-1/2 suites and any future file) runs too, without a hand-kept list.
    for tpath in discover_extra_tests(REPO_ROOT / "tests"):
        u_proc = subprocess.run([PYTHON_BIN, str(tpath)], text=True, encoding="utf-8", errors="replace", capture_output=True)
        if u_proc.returncode == 0:
            print(f"  [OK] {tpath.name} passed")
        else:
            print(f"  [FAIL] {tpath.name} failed:\n{u_proc.stderr[-800:]}")
            issues += 1

    try:  # optional ZCode idle-time lane (free off-peak GLM-5.3 tasks); never fails the doctor
        sys.path.insert(0, str(REPO_ROOT / "server"))
        import zcode_idle  # type: ignore

        zd = zcode_idle.doctor()
        if zd["ready"]:
            print(f"  [OK] ZCode idle-time lane ready (app {'running' if zd['running'] else 'closed - starts on demand'}; `claude-squad --idle`)")
        else:
            print("  [INFO] ZCode idle-time lane not available on this machine (install + sign in to the ZCode desktop app to enable it)")
    except Exception:
        pass

    try:  # live provider health (state learned from real failures; no calls are made here)
        sys.path.insert(0, str(REPO_ROOT / "server"))
        import providers  # type: ignore

        for prov, v in providers.status().items():
            if v["state"] == "down":
                print(f"  [WARN] Worker provider {prov} is DOWN ({v['reason']}, {v['remaining_s'] // 60} min left): work falls back down the chain (-> Claude)")
    except Exception:
        pass

    # Token baseline guard (reads saved benchmark results only; never spends quota)
    try:
        res_dir = REPO_ROOT / "bench" / "results"
        base_f, lean_f = res_dir / "baseline.json", res_dir / "lean.json"
        if base_f.is_file() and lean_f.is_file():
            b, c = json.loads(base_f.read_text(encoding="utf-8")), json.loads(lean_f.read_text(encoding="utf-8"))
            print(f"  [OK] Token benchmark on file: baseline {b['units']:.0f} units -> lean {c['units']:.0f} units "
                  f"(pass rate {b['pass_rate']} -> {c['pass_rate']}); re-run `python3 bench/run_bench.py` + `bench/compare.py` after prompt changes")
        else:
            print("  [INFO] No token benchmark results yet (python3 bench/run_bench.py --label baseline)")
    except Exception as exc:  # pragma: no cover - informational only
        print(f"  [INFO] Token benchmark results unreadable: {exc}")

    if issues == 0:
        print("\nALL SYSTEMS & LOGINS READY: Run `claude-squad` inside any repository!")
    else:
        print(f"\nCOMPLETED WITH {issues} ITEM(S) NEEDING ATTENTION:")
        for idx, act in enumerate(login_actions, 1):
            print(f"  {idx}. {act}")
    return 0 if issues == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or verify Multi-Model Squad Orchestrator.")
    parser.add_argument("--doctor", action="store_true", help="Run health checks only without modifying files")
    parser.add_argument("--quick", action="store_true", help="Fast file/plugin sync only (<0.2s, skips slow network doctor checks; used by auto-updater)")
    args = parser.parse_args()

    if args.quick:
        install_all()
        return 0
    if not args.doctor:
        install_all()
    return run_doctor()


if __name__ == "__main__":
    sys.exit(main())
