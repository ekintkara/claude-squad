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
   - At start the launcher compares this checkout's HEAD with `squad_mcp.py --version` of the registered MCP server
     (a trailing "-dirty" only warns); a base-SHA mismatch warns, or stops the launch under SQUAD_STALE_POLICY=fail
     (exported to the session, default warn). Orphaned squad_mcp.py servers are listed in one line (never killed);
     best effort: runs in the background, the launch waits at most 2 s for it, SQUAD_ORPHAN_CHECK=0 turns it off,
     and on Windows (slow PowerShell process listing) it runs only with SQUAD_ORPHAN_CHECK=1.
   - `claude-squad --ask-permissions`  : Keep Claude Code's permission prompts (default: --dangerously-skip-permissions; guardrail hooks still apply)

4. Squad Mission Control (ONE shared live dashboard for all sessions, 127.0.0.1 only, 0 LLM tokens):
   - `claude-squad`                    : Attaches to the running dashboard, or starts it (detached); a tab opens only if no old dashboard tab reconnects.
                                         Every session registers itself so the dashboard lists all open projects.
   - `claude-squad --ui`               : Same, but always re-open the dashboard page
   - `claude-squad --no-ui`            : Do not start / attach the dashboard
   - `claude-squad --ui-only`          : Run the dashboard server in the foreground (no claude session)
   - `claude-squad --ui-stop`          : Stop every running dashboard server of this checkout (any port)
   - `claude-squad --sessions`         : List live claude-squad sessions (pid, repo, started, persona)
   - `claude-squad --close <pid|all>`  : Terminate a registered, verified session (`all` needs --yes; unsaved work is lost)

5. Token & context control:
   - Squad sessions compact early (default window 500k, trigger at 40% -> compact at ~200k) instead of drifting toward 1M:
     `--ctx-window 300k` / SQUAD_CTX_WINDOW / SQUAD_COMPACT_PCT to tune, `--no-ctx-limit` to keep your global setting.
   - Lean is the DEFAULT for squad sessions (opt out: `--full` / `--no-lean` / SQUAD_LEAN=0): drops global PLUGINS
     (their skills, hooks, MCP, agents) + bundled skills for this session only (-22% first-turn context; bench: -46%
     tokens on 2 tiny Tier-0 tasks, same pass rate). Hooks in ~/.claude/settings.json and user-level skills stay.
   - Away summary ("while you were away" recap) is OFF for squad sessions (CLAUDE_CODE_ENABLE_AWAY_SUMMARY=0;
     SQUAD_AWAY_SUMMARY=1 keeps it): each recap re-read the whole context while nothing happened.
   - Hindsight per-prompt injection is trimmed for squad sessions only (HINDSIGHT_AUTO_INJECT=pages,
     HINDSIGHT_PAGE_SEARCH_LIMIT=3; SQUAD_HINDSIGHT_FULL=1 keeps your settings). Memory capture is untouched.
   - Project profiles (~/.claude/squad-profiles.json, see templates/): per-agent MCP servers + skills for matching
     folders only (e.g. SonarQube only for the reviewer, Azure only for the oracle, only inside one project group).
     Inline subagent MCP never enters the lead's context. `--no-profile` / SQUAD_NO_PROFILE=1 disables;
     `python3 server/profiles.py [dir]` shows what a folder would get.
   - `claude-squad --report [--days N] [--repo NAME] [--json]` : metrics report (turns, cost, per-agent success/time, quality,
                                         efficiency) + concrete improvement findings, from the content-free metrics ledger
   - `claude-squad --logs [status|prune [--metrics-days N]]` : log sizes + policy / apply retention now
     Logging policy: detail log (SQLite-free JSONL) masks secrets, rotates daily, keeps SQUAD_LOG_RETENTION_DAYS (7);
     SQUAD_LOG_CONTENT=0 stores no prompts/replies/outputs; metrics.db keeps only numbers.
   - `claude-squad --providers [reset [glm|gemini]]` : worker provider health (quota/auth cooldowns) + reset
   - Worker fallback chain: GLM -> Gemini -> Claude (Sonnet; SQUAD_FALLBACK_MODEL) when a provider is out of quota /
     unauthenticated / rate-limited; the failed provider is skipped until its cooldown ends.
   - `claude-squad --idle [doctor|start|submit|status|result|list]` : ZCode idle-time lane (free off-peak GLM-5.3 tasks, asynchronous)
   - `claude-squad --usage`            : Token usage report (by provider / model / agent / task, cache-hit, context vs compaction line)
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


def ui_port() -> int:
    try:
        return int(os.environ.get("SQUAD_UI_PORT", "8765"))
    except ValueError:
        return 8765


def ui_running() -> bool:
    """True when a Mission Control instance already answers on the port (shared by all sessions)."""
    try:
        import urllib.request

        req = urllib.request.Request(f"http://127.0.0.1:{ui_port()}/api/sessions", headers={"X-Squad-Probe": "1"})   # a probe is not a dashboard client
        with urllib.request.urlopen(req, timeout=0.6) as r:
            return r.status == 200
    except Exception:
        return False


def ui_server_cmd(open_browser: bool) -> list[str]:
    # --port is always explicit so `--ui-stop` reads the real port from the command line (not its own env).
    cmd = [get_python_bin(), str(ORCH_ROOT / "server" / "ui_server.py"), "--port", str(ui_port())]
    if not open_browser:
        cmd.append("--no-open")
    return cmd


# An already open dashboard tab reconnects (polls every <= 3 s, SSE retry 2 s) within this window. Generous because
# browsers throttle timers in long-hidden tabs; the native EventSource reconnect usually still lands in time.
UI_OPEN_IF_NO_CLIENT_SEC = 10


def ui_start_cmd(force_open: bool) -> list[str]:
    """Detached dashboard command: stops with the last session; opens a tab only if no old tab reconnects (no pile-up)."""
    cmd = ui_server_cmd(open_browser=False) + ["--exit-when-idle"]
    if not force_open:
        cmd += ["--open-if-no-client", str(UI_OPEN_IF_NO_CLIENT_SEC)]
    return cmd


def ensure_ui(force_open: bool) -> None:
    """One shared dashboard for every claude-squad session: attach if it is already running, otherwise start it
    detached. The server opens the browser itself only when no existing tab reconnects; `force_open` (--ui) always
    opens the page."""
    import webbrowser

    url = f"http://127.0.0.1:{ui_port()}/"
    if ui_running():
        print(f"[claude-squad] Mission Control already running -> attached: {url}")
        if force_open:
            webbrowser.open(url)
        return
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
        subprocess.Popen(ui_start_cmd(force_open), **kwargs)
    except Exception as exc:
        print(f"[claude-squad] Could not start Mission Control: {exc}")
        return
    for _ in range(20):  # wait up to ~3s for the server to come up
        if ui_running():
            break
        time.sleep(0.15)
    print(f"[claude-squad] Mission Control started: {url}  (stop: claude-squad --ui-stop)")
    if force_open:
        webbrowser.open(url)


DEFAULT_CTX_WINDOW = 500_000   # tokens; owner's choice (compaction point ~200k; lowered from 450k after telemetry showed 84% of dispatcher cache-read came from ctx >150k). Tune with --ctx-window.
DEFAULT_COMPACT_PCT = 40       # compact at this % of the window -> 200k. Measured: 84% of dispatcher cache-read came from ctx >150k, so a 450k point re-read huge history on every call.


def parse_tokens(raw: str) -> int:
    """'250000', '250k', '1m', '2e5', '250_000' -> int. Raises ValueError on anything else."""
    txt = str(raw).strip().lower().replace("_", "").replace(",", "")
    mult = 1
    if txt.endswith("k"):
        txt, mult = txt[:-1], 1_000
    elif txt.endswith("m"):
        txt, mult = txt[:-1], 1_000_000
    val = float(txt) * mult
    if val != val or val in (float("inf"), float("-inf")):
        raise ValueError(raw)
    return int(val)


def apply_context_limits(window_arg: str | None, disable: bool) -> None:
    """Keep squad sessions far below the model's 1M window: every turn re-reads the whole context
    (cache-read tokens dominate usage) and quality degrades in very long contexts.

    Verified empirically (env propagation only): a process-level CLAUDE_CODE_AUTO_COMPACT_WINDOW beats the same key
    in the user's ~/.claude/settings.json `env` (and `--settings` overlays lose to it), so we export it from the
    launcher and the user's global 1M setup stays untouched for non-squad Claude sessions. The 500k/40% (compaction at ~200k) values are
    a conservative choice, not a benchmarked optimum: watch `compact` events / the Token tab and tune.
    Override with SQUAD_CTX_WINDOW / SQUAD_COMPACT_PCT, `--ctx-window N`, or opt out with `--no-ctx-limit`."""
    if disable:
        return
    window, pct = DEFAULT_CTX_WINDOW, DEFAULT_COMPACT_PCT
    raw = window_arg or os.environ.get("SQUAD_CTX_WINDOW")
    if raw:
        try:
            window = parse_tokens(raw)
            if window < 100_000:
                print(f"[claude-squad] --ctx-window {raw} is below Claude Code's 100k minimum; using 100k")
                window = 100_000
        except (ValueError, OverflowError):
            print(f"[claude-squad] invalid context window '{raw}'; using {DEFAULT_CTX_WINDOW // 1000}k")
    raw_pct = os.environ.get("SQUAD_COMPACT_PCT")
    if raw_pct:
        try:
            pct = min(100, max(1, int(raw_pct)))
        except ValueError:
            print(f"[claude-squad] invalid SQUAD_COMPACT_PCT '{raw_pct}'; using {DEFAULT_COMPACT_PCT}")
    os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(window)
    os.environ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(pct)
    os.environ["SQUAD_CTX_WINDOW"] = str(window)          # read by hooks/telemetry_hook.py (dashboard gauge)
    os.environ["SQUAD_COMPACT_AT"] = str(window * pct // 100)


AWAY_SUMMARY_ENV = "CLAUDE_CODE_ENABLE_AWAY_SUMMARY"  # Claude Code: "0"/"false" disables the away recap (verified in the CLI bundle)
# Hindsight coding-agent hook knobs (read from env as the lowest layer; ~/.hindsight/coding-agent.json wins):
#  - autoInject "pages": inject the top matching pages once instead of a "reflect" call that often times out (15 s)
#    and then falls back to a page dump anyway;
#  - pageSearchLimit 3: at most 3 pages in that one injection (default is larger).
# Capture (Stop hook / retain) is not affected by either knob.
SQUAD_HINDSIGHT_ENV = {"HINDSIGHT_AUTO_INJECT": "pages", "HINDSIGHT_PAGE_SEARCH_LIMIT": "3"}
# Only the keys that beat the env knob: hindsight-seed resolveAutoInject() reads autoInject first and falls back to the
# legacy autoReflect only when autoInject is unset anywhere, so an env autoInject still wins over a file autoReflect.
_HINDSIGHT_FILE_KEYS = {"HINDSIGHT_AUTO_INJECT": ("autoInject",), "HINDSIGHT_PAGE_SEARCH_LIMIT": ("pageSearchLimit",)}


def lean_enabled(env: dict | None = None) -> bool:
    """Lean is the default for squad sessions; SQUAD_LEAN=0 (or --full / --no-lean) opts out."""
    env = os.environ if env is None else env
    return str(env.get("SQUAD_LEAN", "1")).strip().lower() not in ("0", "false", "no", "off")


def _hindsight_config_keys(env: dict) -> set:
    path = env.get("HINDSIGHT_CONFIG") or str(HOME / ".hindsight" / "coding-agent.json")
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except Exception:
        return set()
    keys = set(data) if isinstance(data, dict) else set()
    sub = data.get("harnesses") if isinstance(data, dict) else None  # per-harness layers also beat env
    if isinstance(sub, dict):
        for v in sub.values():
            if isinstance(v, dict):
                keys |= set(v)
    return keys


def away_summary_off(env: dict | None = None) -> bool:
    """Away recap is off unless SQUAD_AWAY_SUMMARY=1 or the user exported CLAUDE_CODE_ENABLE_AWAY_SUMMARY with an
    enabling value (the user's own value wins for both the env and the settings overlay)."""
    env = os.environ if env is None else env
    if env.get("SQUAD_AWAY_SUMMARY") == "1":
        return False
    return str(env.get(AWAY_SUMMARY_ENV, "0")).strip().lower() in ("0", "false")


def apply_squad_session_env(env: dict) -> list[str]:
    """Squad-only process env (never touches global settings). Returns human-readable notes for the start banner."""
    notes: list[str] = []
    if env.get("SQUAD_AWAY_SUMMARY") != "1":
        env.setdefault(AWAY_SUMMARY_ENV, "0")
        if away_summary_off(env):
            notes.append("away summary: off (SQUAD_AWAY_SUMMARY=1 keeps it)")
    if env.get("SQUAD_HINDSIGHT_FULL") != "1":
        file_keys = _hindsight_config_keys(env)
        applied, shadowed = [], []
        for k, v in SQUAD_HINDSIGHT_ENV.items():
            if any(fk in file_keys for fk in _HINDSIGHT_FILE_KEYS[k]):
                shadowed.append(k)  # the config file wins over env: say so instead of pretending
                continue
            env.setdefault(k, v)
            applied.append(f"{k}={env[k]}")
        if applied:
            notes.append("hindsight injection trimmed: " + ", ".join(applied) + " (capture unchanged; SQUAD_HINDSIGHT_FULL=1 keeps yours)")
        if shadowed:
            notes.append("hindsight: your coding-agent.json sets " + ", ".join(shadowed) + "; squad trim not applied for it")
    return notes


def session_overlay(lean: bool, keep_compaction: bool, plugins: dict | None = None) -> dict:
    """Settings overlay for this squad session only."""
    overlay: dict = {}
    if away_summary_off():
        overlay["awaySummaryEnabled"] = False
    if keep_compaction:
        # Item/phase boundaries are reset points: the dispatcher writes state to disk and ends the turn; idle compaction
        # then shrinks the context before the prompt cache expires (no cold 300k rebuild on the next wake-up).
        overlay["autoCompactEnabled"] = True
        overlay["idleCompaction"] = True
    if lean:
        overlay.update(lean_settings_dict() if plugins is None else {"enabledPlugins": plugins, "disableBundledSkills": True})
    return overlay


def lean_summary(overlay: dict) -> str:
    dropped = sorted(overlay.get("enabledPlugins") or {})
    plug = ", ".join(dropped) if dropped else "none enabled"
    return ("lean (default; --full or SQUAD_LEAN=0 to opt out): OFF for this session: plugins [" + plug + "] and bundled skills. "
            "KEPT: hooks in ~/.claude/settings.json (e.g. memory, guardrail, telemetry), user-level skills, squad MCP servers.")


def lean_settings_dict() -> dict:
    """Settings overlay that drops the always-loaded plugin/bundled skill listings (--lean).

    Measured on a 1-turn squad-dispatcher session: ~31.0k -> ~24.2k tokens of first-turn context (-22%)
    (reproduce: python3 bench/measure_context.py). Side effects: every plugin enabled in your global settings
    (skills, SessionStart/PreToolUse hooks, MCP servers, agents, commands) and bundled skills are OFF for that
    session only; global settings files are never modified."""
    plugins: dict[str, bool] = {}
    try:
        data = json.loads((HOME / ".claude" / "settings.json").read_text(encoding="utf-8"))
        plugins = {name: False for name, on in (data.get("enabledPlugins") or {}).items() if on}
    except Exception:
        pass
    return {"enabledPlugins": plugins, "disableBundledSkills": True}


def session_settings_path(settings: dict) -> str:
    """Write a per-process settings overlay file (file, not inline JSON: avoids Windows .cmd-shim quoting bugs;
    per-pid so concurrent sessions in different projects never overwrite each other). Stale files are pruned."""
    d = HOME / ".claude"
    d.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 2 * 86400
    for old in d.glob("squad-session-*.json"):
        try:
            pid = int(old.stem.rsplit("-", 1)[-1])
            dead = False
            if os.name != "nt":
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    dead = True
                except OSError:
                    pass
            if dead or old.stat().st_mtime < cutoff:
                old.unlink()
        except (OSError, ValueError):
            pass
    out = d / f"squad-session-{os.getpid()}.json"
    out.write_text(json.dumps(settings), encoding="utf-8")
    return str(out)


def lean_settings_path() -> str:
    return session_settings_path(lean_settings_dict())


def apply_profile(no_profile: bool) -> tuple[list[str], dict]:
    """Project profile (see server/profiles.py): per-agent MCP/skills for this folder only.
    Returns (extra claude args, settings dict to merge)."""
    if no_profile or os.environ.get("SQUAD_NO_PROFILE") == "1":
        return [], {}
    try:
        sys.path.insert(0, str(ORCH_ROOT / "server"))
        import profiles  # type: ignore

        resolved = profiles.resolve(os.getcwd())
    except Exception as exc:
        print(f"[claude-squad] profile error ignored: {exc}")
        return [], {}
    if not resolved:
        return [], {}
    args: list[str] = []
    agents = profiles.build_agents_json(resolved, ORCH_ROOT / "claude-agents")
    if agents:
        args += ["--agents", json.dumps(agents, ensure_ascii=False)]
    summary = ", ".join(
        f"{p}: {'+'.join(list(m)[0] for m in a['mcpServers']) or '-'}/{len(a['skills'])} preloaded, {len(a.get('jit_skills') or [])} on-demand skills"
        for p, a in resolved["agents"].items()
    )
    print(f"[claude-squad] profile '{resolved['profile']}' -> {summary} (loaded only by those agents)")
    for w in resolved["warnings"]:
        print(f"[claude-squad] profile warning: {w}")
    settings = {"skillOverrides": resolved["skill_overrides"]} if resolved["skill_overrides"] else {}
    return args, settings


# --------------------------------------------------------------------------- server version handshake + orphan listing
def registered_server_script(claude_json: pathlib.Path | None = None) -> pathlib.Path:
    """squad_mcp.py that Claude Code will start: the 'squad-orchestrator' entry of ~/.claude.json when it names one,
    else this checkout's server/squad_mcp.py."""
    claude_json = claude_json or (HOME / ".claude.json")
    try:
        entry = (json.loads(claude_json.read_text(encoding="utf-8")).get("mcpServers") or {}).get("squad-orchestrator") or {}
        for a in entry.get("args") or []:
            if str(a).replace("\\", "/").endswith("squad_mcp.py"):
                return pathlib.Path(os.path.expandvars(os.path.expanduser(str(a))))
    except Exception:
        pass
    return ORCH_ROOT / "server" / "squad_mcp.py"


def server_version_verdict(head: str, reported: str, policy: str) -> tuple[str, str]:
    """('ok'|'warn'|'fail', message). reported = 'squad-orchestrator 1.0.0+<sha>[-dirty]' or '1.0.0+<sha>'.
    Only a base-SHA mismatch can fail (and only with SQUAD_STALE_POLICY=fail); '-dirty' (uncommitted server/ edits)
    always only warns, because such a checkout carries that suffix on every start."""
    ver = (reported or "").strip().split()[-1] if (reported or "").strip() else ""
    sha = ver.split("+", 1)[1] if "+" in ver else ""
    if not head or not sha or sha.startswith("h-"):
        return "ok", ""   # no git on one side: nothing comparable
    dirty = sha.endswith("-dirty")
    base = sha[: -len("-dirty")] if dirty else sha
    n = min(len(base), len(head))
    if n < 7 or base[:n] != head[:n]:
        level = "fail" if policy == "fail" else "warn"
        return level, (f"squad-orchestrator server reports {base} but the orchestrator checkout is at {head}: the MCP "
                       "server would run other code (check the squad-orchestrator path in ~/.claude.json, run install.py)")
    if dirty:
        return "warn", f"squad-orchestrator server code at {base} has uncommitted server/ edits (-dirty)"
    return "ok", ""


def check_server_version(py: str | None = None) -> int:
    """Prints at most one line; returns 1 only on a base-SHA mismatch under SQUAD_STALE_POLICY=fail."""
    py = py or get_python_bin()
    script = registered_server_script()
    policy = (os.environ.get("SQUAD_STALE_POLICY") or "warn").strip().lower()
    try:
        head = _git(["rev-parse", "--short=12", "HEAD"]).stdout.strip() if shutil.which("git") else ""
        out = subprocess.run([py, str(script), "--version"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=15, stdin=subprocess.DEVNULL)
        reported = out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return 0
    level, msg = server_version_verdict(head, reported, policy)
    if level == "fail":
        sys.stderr.write(f"[claude-squad] ERROR: {msg} (SQUAD_STALE_POLICY=fail)\n")
        return 1
    if level == "warn":
        print(f"[claude-squad] WARNING: {msg}")
    return 0


def orphan_summary(reap_output: str) -> str:
    """One line from `squad_mcp.py --reap-orphans` (list mode) output, or '' when nothing is orphaned."""
    m = re.search(r"(\d+) running, (\d+) orphaned", reap_output or "")
    if not m or int(m.group(2)) == 0:
        return ""
    pids = re.findall(r"pid\s+(\d+)\s+ppid\s+\d+\s+ORPHAN", reap_output)
    return (f"{m.group(2)} orphaned squad_mcp.py server(s) from ended sessions (pid {', '.join(pids)}); "
            "`python3 server/squad_mcp.py --reap-orphans --yes` stops them")


ORPHAN_CHECK_TIMEOUT_S = 5      # the listing subprocess
ORPHAN_CHECK_WAIT_S = 2.0       # how long the launch waits for it before starting claude anyway


def orphan_check_enabled(env: dict | None = None) -> bool:
    """Best effort and list-only. SQUAD_ORPHAN_CHECK=0 turns it off; on Windows (where listing processes goes through
    PowerShell and can be slow) it runs only with SQUAD_ORPHAN_CHECK=1."""
    env = os.environ if env is None else env
    val = str(env.get("SQUAD_ORPHAN_CHECK", "")).strip().lower()
    if val in ("0", "false", "no", "off"):
        return False
    if os.name == "nt":
        return val in ("1", "true", "yes", "on")
    return True


def list_orphan_servers(py: str | None = None) -> str:
    """List-only: never kills anything at launch. Returns the one-line summary ('' when none or on any error)."""
    try:
        out = subprocess.run([py or get_python_bin(), str(registered_server_script()), "--reap-orphans"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=ORPHAN_CHECK_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except Exception:
        return ""
    return orphan_summary(out.stdout)


def start_orphan_listing(py: str | None = None):
    """Runs list_orphan_servers in a daemon thread so it overlaps the rest of the start-up; None when disabled."""
    if not orphan_check_enabled():
        return None
    import threading

    holder: dict = {}
    t = threading.Thread(target=lambda: holder.update(line=list_orphan_servers(py)), name="squad-orphans", daemon=True)
    t.holder = holder  # type: ignore[attr-defined]
    t.start()
    return t


def finish_orphan_listing(t, wait: float = ORPHAN_CHECK_WAIT_S) -> str:
    """Waits at most `wait` seconds, prints the summary line if there is one and returns it; a slow check is dropped."""
    if t is None:
        return ""
    t.join(wait)
    line = "" if t.is_alive() else t.holder.get("line", "")  # type: ignore[attr-defined]
    if line:
        print(f"[claude-squad] {line}")
    return line


def register_this_session(persona: str) -> None:
    """Publish this terminal's session so the dashboard can list every open claude-squad."""
    try:
        sys.path.insert(0, str(ORCH_ROOT / "server"))
        import telemetry  # type: ignore

        telemetry.register_session(os.getcwd(), persona)
    except Exception:
        pass


def main() -> int:
    raw_args = sys.argv[1:]

    # Standalone management flags (return without launching interactive Claude)
    if "--update" in raw_args:
        return auto_update_orchestrator(force=True)

    if "--doctor" in raw_args:
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "install.py"), "--doctor"])

    if "--report" in raw_args:
        extra = [a for a in raw_args if a != "--report"]
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "report.py"), *extra])

    if "--logs" in raw_args:
        extra = raw_args[raw_args.index("--logs") + 1:]
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "logs.py"), *extra])

    if "--providers" in raw_args:
        extra = raw_args[raw_args.index("--providers") + 1:]
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "providers.py"), *extra])

    if "--usage" in raw_args:
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "usage.py")])

    if "--idle" in raw_args:
        extra = raw_args[raw_args.index("--idle") + 1:]
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "zcode_idle.py"), *(extra or ["doctor"])])

    if "--ui-stop" in raw_args:
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "lifecycle.py"), "ui-stop"])

    if "--sessions" in raw_args:
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "lifecycle.py"), "sessions"])

    if "--close" in raw_args:
        extra = raw_args[raw_args.index("--close") + 1:]
        return subprocess.call([get_python_bin(), str(ORCH_ROOT / "server" / "lifecycle.py"), "close", *extra])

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
    ctx_window_arg: str | None = None
    no_ctx_limit = False
    no_profile = False
    lean = lean_enabled()  # default on; --full / --no-lean / SQUAD_LEAN=0 opt out (see README for the evidence and caveats)
    skip_next = False
    ui_mode = "auto"  # auto: attach-or-start; open: also re-open the page; off: --no-ui
    forwarded: list[str] = []
    # Squad sessions run unattended: skip Claude Code's permission prompts by default. The squad guardrail hooks
    # (hooks/guardrail.py) still run on every tool call and stay the hard limit. --ask-permissions or SQUAD_ASK_PERMISSIONS=1 opts out.
    ask_permissions = os.environ.get("SQUAD_ASK_PERMISSIONS") == "1"

    for i, arg in enumerate(raw_args):
        if skip_next:
            skip_next = False
            continue
        if arg == "--ctx-window":
            if i + 1 < len(raw_args):
                ctx_window_arg = raw_args[i + 1]
                skip_next = True
            else:
                print("[claude-squad] --ctx-window needs a value (e.g. 300k); ignoring")
        elif arg.startswith("--ctx-window="):
            ctx_window_arg = arg.split("=", 1)[1]
        elif arg == "--no-ctx-limit":
            no_ctx_limit = True
        elif arg == "--no-profile":
            no_profile = True
        elif arg == "--lean":
            lean = True
        elif arg in ("--no-lean", "--full"):
            lean = False
        elif arg == "--with-azure":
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
            ui_mode = "open"
        elif arg == "--no-ui":
            ui_mode = "off"
        elif arg == "--ask-permissions":
            ask_permissions = True
        else:
            forwarded.append(arg)

    if not skip_auto_update:
        auto_update_orchestrator(force=False)

    # stale-server policy for the MCP server this session starts (warn | fail); the server reads it too
    os.environ.setdefault("SQUAD_STALE_POLICY", "warn")
    if check_server_version() != 0:
        return 1
    orphan_listing = start_orphan_listing()

    if ui_mode != "off" and os.environ.get("SQUAD_TELEMETRY_DISABLED") != "1":
        ensure_ui(force_open=(ui_mode == "open"))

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
    apply_context_limits(ctx_window_arg, no_ctx_limit)
    for note in apply_squad_session_env(os.environ):
        print(f"[claude-squad] {note}")
    # Hooks tell the squad session apart from nested Claude sessions (started by skills/scripts from its Bash tool) by
    # PROCESS identity, not session id (/clear, /resume change the id inside the same process): see hooks/session_scope.py.
    # On POSIX execv keeps this pid as the claude pid; register_this_session() also records it in sessions/<pid>.json.
    if os.name != "nt":
        os.environ["SQUAD_LAUNCH_PID"] = str(os.getpid())
    register_this_session(persona)

    cmd = [
        claude_bin,
        *model_args,
        "--system-prompt-snapshot", "on",
    ]

    if not use_all_mcps:
        lean_cfg = build_lean_mcp_config(include_azure=include_azure)
        if lean_cfg is not None:
            cmd.extend(["--strict-mcp-config", "--mcp-config", str(lean_cfg)])

    for flag in ("--settings", "--agents"):
        if flag in forwarded:
            print(f"[claude-squad] note: your forwarded {flag} is passed after the squad one and can replace the profile/lean overlay")
    profile_args, profile_settings = apply_profile(no_profile)
    cmd.extend(profile_args)
    merged: dict = session_overlay(lean, keep_compaction=not no_ctx_limit)
    if lean:
        print(f"[claude-squad] {lean_summary(merged)}")
    if not no_ctx_limit:
        print(f"[claude-squad] compaction: auto at ~{int(os.environ.get('SQUAD_COMPACT_AT', '0')) // 1000}k, idle compaction on (item boundaries end the turn, state lives in hand-off files)")
    merged.update(profile_settings)
    # Skills a project keeps "off" for ordinary Claude sessions but that belong to squad sessions: one skill name per line in
    # ~/.config/claude-squad/skills-on.txt (machine-local, not in the repo). The CLI --settings overlay outranks project-local settings.
    try:
        names_file = pathlib.Path.home() / ".config" / "claude-squad" / "skills-on.txt"
        skills_on = [n.strip() for n in names_file.read_text(encoding="utf-8").splitlines() if n.strip() and not n.lstrip().startswith("#")]
    except OSError:
        skills_on = []
    if skills_on:
        overrides = dict(merged.get("skillOverrides") or {})
        overrides.update({n: "on" for n in skills_on})
        merged["skillOverrides"] = overrides
    if merged:
        cmd.extend(["--settings", session_settings_path(merged)])

    cmd.extend(forwarded)
    finish_orphan_listing(orphan_listing)
    if not ask_permissions and not any(
        a in ("--dangerously-skip-permissions", "--permission-mode", "--allow-dangerously-skip-permissions") or a.startswith("--permission-mode=")
        for a in forwarded
    ):
        cmd.append("--dangerously-skip-permissions")

    if os.name == "nt":
        return subprocess.call(cmd)
    os.execv(claude_bin, cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
