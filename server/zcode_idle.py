#!/usr/bin/env python3
"""ZCode idle-time ("off-peak") task lane for claude-squad (stdlib only).

ZCode's idle-time tasks run on a free, off-peak plan: the desktop app takes a queue ticket from the Z.ai server, waits
for its turn and then runs the prompt unattended on GLM-5.3 without using the normal coding-plan quota.

How this lane works (verified against ZCode 4.1.2):
  submit   drive the app's own "Create Idle-time task" form over the Chrome DevTools Protocol (loopback). The app itself
           takes the ticket, so this code never reads credentials, keychain items or tokens. The app must run with
           --remote-debugging-port (this module starts it that way when it is not running).
  status   read ~/.zcode/v2/tasks-index.sqlite (table off_peak_tasks) read-only. No CDP needed.
  result   read the assistant text from ~/.zcode/cli/db/db.sqlite (message + part tables) for the task's session.

If ZCode changes its UI test ids or database schema this lane fails loudly (ZCodeIdleError) instead of guessing.

CLI:  python3 zcode_idle.py doctor|quota|start [--restart]|submit --title T --prompt P --repo DIR [--mode M]|status ID|result ID|list|cancel ID
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cdp  # noqa: E402
import telemetry  # noqa: E402

LANE = "zcode-idle"
MODES = {"ask": "build", "build": "build", "guarded": "guarded", "autonomous": "guarded", "plan": "plan", "full": "yolo", "yolo": "yolo"}
TERMINAL = {"completed", "failed", "cancelled"}
TEST_IDS = {
    "automations": "automations-open",
    "tabs": "offpeak-tab",
    "create": "offpeak-create-button",
    "form": "offpeak-edit-view",
    "title": "offpeak-form-title",
    "prompt": "offpeak-form-instructions",
    "project": "offpeak-project-select",
    "mode_trigger": "chat-mode-select-trigger",
    "submit": "offpeak-edit-submit",
}


# Idle-time task templates offered by the ZCode app itself (Automations > Idle-time task), so a user can name a use case.
TEMPLATES: dict[str, dict[str, str]] = {
    "standup": {
        "title": "Standup Git Summary", "mode": "ask",
        "prompt": "Summarize this week's git activity into a Friday standup: notable commits, merged PRs, and what changed. Keep it concise.",
    },
    "ci-failures": {
        "title": "CI Failures & Flaky Test Report", "mode": "guarded",
        "prompt": "Scan recent CI runs, list failing and flaky tests with likely causes, and propose fixes ranked by impact.",
    },
    "docs-sync": {
        "title": "Documentation sync check", "mode": "guarded",
        "prompt": ("Using the current implementation and recent commits as evidence, check whether README files, docs, configuration guidance, and usage "
                   "examples are outdated or inconsistent with the code. Modify only content that can be directly verified from code, configuration, or "
                   "commit history; do not infer unverified behavior, and preserve the existing document structure, terminology, and writing style. When "
                   "finished, list the files changed and the evidence for each change. If no update is needed, report the scope checked, the evidence "
                   "reviewed, and the conclusion."),
    },
}


class ZCodeIdleError(RuntimeError):
    pass


# --------------------------------------------------------------------------- locations

def data_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("ZCODE_HOME") or (pathlib.Path.home() / ".zcode"))


def tasks_db_path() -> pathlib.Path:
    return data_dir() / "v2" / "tasks-index.sqlite"


def sessions_db_path() -> pathlib.Path:
    return data_dir() / "cli" / "db" / "db.sqlite"


def app_binary() -> str | None:
    env = os.environ.get("ZCODE_BIN")
    if env and os.path.isfile(env):
        return env
    sysname = platform.system()
    cands: list[str] = []
    if sysname == "Darwin":
        cands = ["/Applications/ZCode.app/Contents/MacOS/ZCode", str(pathlib.Path.home() / "Applications/ZCode.app/Contents/MacOS/ZCode")]
    elif sysname == "Windows":
        for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base:
                cands += [os.path.join(base, "Programs", "ZCode", "ZCode.exe"), os.path.join(base, "ZCode", "ZCode.exe")]
    else:
        cands = ["/opt/ZCode/zcode", "/opt/ZCode/ZCode", "/usr/bin/zcode", "/usr/local/bin/zcode"]
        w = shutil.which("zcode")
        if w:
            cands.insert(0, w)
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def _state_file() -> pathlib.Path:
    return telemetry.TELEMETRY_DIR / "zcode-idle-state.json"


def _load_state() -> dict[str, Any]:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st: dict[str, Any]) -> None:
    try:
        telemetry.TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _state_file().with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st), encoding="utf-8")
        os.replace(tmp, _state_file())
    except OSError:
        pass


# --------------------------------------------------------------------------- app process / debug port

def _main_pids() -> list[int]:
    """PIDs of ZCode's main process. Electron rewrites its argv, so match the process name, not flags."""
    try:
        if platform.system() == "Windows":
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ZCode.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10).stdout
            return [int(row.split('","')[1]) for row in out.splitlines() if row.lower().startswith('"zcode.exe"')]
        names = ["ZCode", "zcode"]
        pids: list[int] = []
        for n in names:
            out = subprocess.run(["pgrep", "-x", n], capture_output=True, text=True, timeout=10).stdout
            pids += [int(x) for x in out.split()]
        return sorted(set(pids))
    except FileNotFoundError as e:
        raise ZCodeIdleError(f"cannot detect the ZCode process: {e.filename} is not installed") from e
    except Exception:
        return []


def _listen_ports(pid: int) -> list[int]:
    try:
        if platform.system() == "Windows":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
            return [int(m.group(1)) for line in out.splitlines() if "LISTENING" in line and line.split()[-1] == str(pid)
                    for m in [re.search(r"127\.0\.0\.1:(\d+)", line)] if m]
        out = subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True, text=True, timeout=10).stdout
        return [int(m.group(1)) for line in out.splitlines() for m in [re.match(r"n127\.0\.0\.1:(\d+)$", line)] if m]
    except Exception:
        return []


def app_state() -> dict[str, Any]:
    """{'running': bool, 'port': int|None} - port is a loopback DevTools port of the running app (ours or one it was started with)."""
    pids = _main_pids()
    if not pids:
        return {"running": False, "port": None}
    cands: list[int] = []
    saved = _load_state().get("port")
    if isinstance(saved, int):
        cands.append(saved)
    for pid in pids:
        cands += _listen_ports(pid)
    for p in dict.fromkeys(cands):
        if _is_devtools(p):
            return {"running": True, "port": p}
    return {"running": True, "port": None}


def _is_devtools(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            return "webSocketDebuggerUrl" in json.loads(r.read())
    except Exception:
        return False


def _port_alive(port: int) -> bool:
    try:
        cdp.list_targets(port, timeout=2.0)
        return True
    except Exception:
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _quit_app() -> None:
    if platform.system() == "Darwin":
        subprocess.run(["osascript", "-e", 'tell application "ZCode" to quit'], capture_output=True, timeout=15)
    elif platform.system() == "Windows":
        subprocess.run(["taskkill", "/IM", "ZCode.exe", "/T"], capture_output=True, timeout=15)
    else:
        subprocess.run(["pkill", "-x", os.path.basename(app_binary() or "zcode")], capture_output=True, timeout=15)
    for _ in range(40):
        if not app_state()["running"]:
            return
        time.sleep(0.5)
    raise ZCodeIdleError("ZCode did not quit")


def ensure_app(restart: bool = False, timeout: float = 60.0) -> int:
    """Return a live DevTools port, starting ZCode with one when needed."""
    exe = app_binary()
    if not exe:
        raise ZCodeIdleError("ZCode is not installed (set ZCODE_BIN to its executable).")
    st = app_state()
    if st["running"] and st["port"] and _port_alive(st["port"]):
        return st["port"]
    if st["running"]:
        if not restart:
            raise ZCodeIdleError(
                "ZCode is running without a DevTools port. Close it and run `claude-squad --idle start` "
                "(or `claude-squad --idle start --restart` to let me restart it; unsaved drafts in ZCode are lost).")
        _quit_app()
    port = _free_port()
    kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if platform.system() == "Windows":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([exe, f"--remote-debugging-port={port}"], **kw)
    st = _load_state()
    st["port"] = port
    _save_state(st)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_alive(port) and _page_target(port):
            return port
        time.sleep(0.5)
    raise ZCodeIdleError("ZCode started but its DevTools port never became ready")


def _page_target(port: int) -> dict | None:
    for t in cdp.list_targets(port):
        if t.get("type") == "page" and "index.html" in t.get("url", ""):
            return t
    return None


# --------------------------------------------------------------------------- database access (read only)

def _connect(path: pathlib.Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ZCodeIdleError(f"{path} not found - is ZCode installed and signed in?")
    try:  # mode=ro never writes (no WAL checkpoint / file creation on close); fall back when SQLite cannot open it that way
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.Error:
        con = sqlite3.connect(str(path), timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=3000")
    return con


_TASK_COLS = ("off_peak_task_id", "title", "status", "queue_position", "schedulable", "session_id", "workspace_path", "queued_at",
              "started_at", "ended_at", "failure_reason", "files_changed", "last_error", "server_ticket_id", "permission_mode")


def _row_to_task(r: sqlite3.Row) -> dict[str, Any]:
    d = {k: r[k] for k in _TASK_COLS}
    d["id"] = d.pop("off_peak_task_id")
    d["ticket"] = bool(d.pop("server_ticket_id"))
    d["terminal"] = d["status"] in TERMINAL
    return d


def get_task(task_id: str) -> dict[str, Any] | None:
    con = _connect(tasks_db_path())
    try:
        r = con.execute(f"SELECT {','.join(_TASK_COLS)} FROM off_peak_tasks WHERE off_peak_task_id=?", (task_id,)).fetchone()
        return _row_to_task(r) if r else None
    except sqlite3.Error as e:
        raise ZCodeIdleError(f"cannot read off_peak_tasks (ZCode schema changed?): {e}") from e
    finally:
        con.close()


def list_tasks(limit: int = 20) -> list[dict[str, Any]]:
    con = _connect(tasks_db_path())
    try:
        rows = con.execute(f"SELECT {','.join(_TASK_COLS)} FROM off_peak_tasks ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
        return [_row_to_task(r) for r in rows]
    except sqlite3.Error as e:
        raise ZCodeIdleError(f"cannot read off_peak_tasks (ZCode schema changed?): {e}") from e
    finally:
        con.close()


def _task_by_title(title: str, since_ms: int) -> dict[str, Any] | None:
    con = _connect(tasks_db_path())
    try:
        r = con.execute(f"SELECT {','.join(_TASK_COLS)} FROM off_peak_tasks WHERE title=? AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                        (title, since_ms)).fetchone()
        return _row_to_task(r) if r else None
    finally:
        con.close()


def task_result(task: dict[str, Any], max_chars: int = 20000) -> dict[str, Any]:
    """Assistant text of the task's session (reasoning/tool parts excluded)."""
    sid = task.get("session_id")
    if not sid:
        return {"text": "", "final": "", "parts": 0}
    con = _connect(sessions_db_path())
    try:
        rows = con.execute(
            "SELECT json_extract(p.data,'$.text') AS t FROM part p JOIN message m ON m.id=p.message_id "
            "WHERE m.session_id=? AND json_extract(m.data,'$.role')='assistant' AND json_extract(p.data,'$.type')='text' "
            "ORDER BY m.sequence, m.time_created, p.sequence, p.time_created", (sid,)).fetchall()
    except sqlite3.Error as e:
        raise ZCodeIdleError(f"cannot read session messages (ZCode schema changed?): {e}") from e
    finally:
        con.close()
    parts = [r["t"] for r in rows if r["t"] and r["t"].strip()]
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... [truncated]"
    return {"text": text, "final": parts[-1] if parts else "", "parts": len(parts)}


# --------------------------------------------------------------------------- UI driver

def _T(tid: str) -> str:
    return f"[data-testid={tid}]"


def _wait(c: "cdp.CDP", selector: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    expr = f"!!document.querySelector({json.dumps(selector)})"
    while time.time() < deadline:
        if c.evaluate(expr):
            return
        time.sleep(0.2)
    raise ZCodeIdleError(f"UI element not found: {selector} (ZCode UI changed?)")


def _set_value(c: "cdp.CDP", tid: str, value: str) -> None:
    got = c.evaluate(
        "((tid,val)=>{const e=document.querySelector('[data-testid='+tid+']');if(!e)return null;"
        "const p=e.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;"
        "Object.getOwnPropertyDescriptor(p,'value').set.call(e,val);e.dispatchEvent(new Event('input',{bubbles:true}));return e.value})"
        f"({json.dumps(tid)},{json.dumps(value)})")
    if got != value:
        raise ZCodeIdleError(f"could not fill {tid}")


class IdleQuotaError(ZCodeIdleError):
    """ZCode's free tier allows only a few idle-time tasks per period; the create button is greyed out when it is used up."""


def _create_block_reason(c: "cdp.CDP") -> str | None:
    """None when the create button is usable, else ZCode's own explanation (its tooltip, e.g. 'Free tier limit reached ...')."""
    sel = _T(TEST_IDS["create"])
    if not c.evaluate(f"(()=>{{const b=document.querySelector({json.dumps(sel)});return !!b&&b.disabled}})()"):
        return None
    pos = c.evaluate(f"(()=>{{const b=document.querySelector({json.dumps(sel)});const r=b.getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]}})()")
    msg = ""
    for _attempt in range(3):
        if not pos or msg:
            break
        c.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 100, "y": 600})
        time.sleep(0.3)
        for i in range(8):  # Radix tooltips open on real pointer movement after a short delay
            c.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pos[0] + (i % 3), "y": pos[1] + (i % 2)})
            time.sleep(0.25)
        time.sleep(1.2)
        msg = c.evaluate("[...document.querySelectorAll('div')].map(e=>e.innerText||'').filter(x=>x.length<200&&/limit|plan|unavailable/i.test(x))"
                         ".sort((a,b)=>a.length-b.length)[0]||''") or ""
    msg = msg.strip().split("\n")[0]
    return msg.strip() or "ZCode greyed out 'Create idle-time task' (free-tier limit reached, no coding plan, or availability unknown)"


def _open_form(c: "cdp.CDP") -> None:
    if c.evaluate(f"!!document.querySelector({json.dumps(_T(TEST_IDS['form']))})"):
        return
    _wait(c, _T(TEST_IDS["automations"]), timeout=40)  # a cold-started app needs a few seconds to render
    c.click(_T(TEST_IDS["automations"]))
    _wait(c, _T(TEST_IDS["tabs"]))
    c.click(_T(TEST_IDS["tabs"]) + " button:nth-of-type(2)")  # "Idle-time task" tab
    _wait(c, _T(TEST_IDS["create"]))
    why = _create_block_reason(c)
    if why:
        raise IdleQuotaError(f"idle-time task limit: {why}")
    c.click(_T(TEST_IDS["create"]))
    _wait(c, _T(TEST_IDS["form"]))


def _select_project(c: "cdp.CDP", project_name: str) -> None:
    c.click(_T(TEST_IDS["project"]))
    time.sleep(0.5)
    names = c.evaluate("[...document.querySelectorAll('[role=option],[role=menuitem],[role=menuitemradio]')].map(e=>e.innerText.trim())") or []
    hits = [i for i, n in enumerate(names) if n == project_name]
    if len(hits) != 1:
        c.key("Escape")
        raise ZCodeIdleError(f"project {project_name!r} {'is ambiguous (two ZCode projects share this folder name)' if hits else 'is not listed yet'} in ZCode")
    c.click_text("[role=option],[role=menuitem],[role=menuitemradio]", project_name)
    time.sleep(0.4)
    if c.evaluate(f"document.querySelector({json.dumps(_T(TEST_IDS['project']))}).innerText.trim()") != project_name:
        raise ZCodeIdleError(f"could not select project {project_name!r}")


def _select_mode(c: "cdp.CDP", mode: str) -> None:
    c.click(_T(TEST_IDS["mode_trigger"]))
    _wait(c, _T(f"chat-mode-select-item-{mode}"))
    c.click(_T(f"chat-mode-select-item-{mode}"))
    time.sleep(0.3)


def register_workspace(path: str, timeout: float = 20.0) -> str:
    """Make ZCode know the folder as a project (the second instance forwards --open-workspace to the running app)."""
    exe = app_binary()
    name = os.path.basename(os.path.normpath(path))
    try:
        subprocess.run([exe, "--open-workspace", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    return name


@contextlib.contextmanager
def _submit_lock(timeout: float = 150.0):
    """Cross-process lock: submits drive ONE shared ZCode window, so they must not overlap."""
    telemetry.TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
    path = telemetry.TELEMETRY_DIR / "zcode-idle.lock"
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > 240:  # stale (crashed holder)
                    path.unlink()
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                raise ZCodeIdleError("another idle-task submit is still running; retry in a minute")
            time.sleep(0.5)
    try:
        yield
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _clean_title(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def submit(title: str, prompt: str, repo: str, mode: str = "", restart: bool = False, template: str = "") -> dict[str, Any]:
    if template:
        tp = TEMPLATES.get(template)
        if not tp:
            raise ZCodeIdleError(f"unknown template {template!r}; choose from {sorted(TEMPLATES)}")
        title = title or tp["title"]
        prompt = (prompt + "\n\n" if prompt else "") + tp["prompt"]
        mode = mode or tp["mode"]
    mode = mode or "ask"
    title = _clean_title(title)  # input elements drop newlines
    prompt = prompt.replace("\r\n", "\n").replace("\r", "\n").strip()  # textarea values normalise CRLF
    if not title or not prompt:
        raise ZCodeIdleError("title and prompt are required")
    if mode not in MODES:
        raise ZCodeIdleError(f"mode must be one of {sorted(MODES)}")
    repo_path = os.path.abspath(os.path.expanduser(repo))  # as given: ZCode keys projects by the literal path, so a resolved symlink would register a duplicate project
    if not os.path.isdir(repo_path):
        raise ZCodeIdleError(f"repo directory not found: {repo}")
    with _submit_lock():
        return _submit_locked(title, prompt, repo_path, mode, restart)


def _submit_locked(title: str, prompt: str, repo_path: str, mode: str, restart: bool) -> dict[str, Any]:
    port = ensure_app(restart=restart, timeout=45)
    project = register_workspace(repo_path)
    nonce = uuid.uuid4().hex[:6]
    full_title = f"{title[:60]} [{nonce}]"
    page = _page_target(port)
    if not page:
        raise ZCodeIdleError("ZCode window not found")
    c = cdp.CDP(page["webSocketDebuggerUrl"])
    since = int(time.time() * 1000) - 2000
    try:
        deadline = time.time() + 45
        last: Exception | None = None
        while time.time() < deadline:  # the project may take a moment to appear in the list
            try:
                _open_form(c)
                _select_project(c, project)
                last = None
                break
            except IdleQuotaError:
                raise
            except (ZCodeIdleError, cdp.CDPError) as e:
                last = e
                try:
                    c.key("Escape")
                except cdp.CDPError:
                    pass
                time.sleep(1.0)
        if last:
            raise last if isinstance(last, ZCodeIdleError) else ZCodeIdleError(f"ZCode UI automation failed: {last}")
        _select_mode(c, MODES[mode])
        _set_value(c, TEST_IDS["title"], full_title)
        _set_value(c, TEST_IDS["prompt"], prompt)
        time.sleep(0.3)
        if c.evaluate(f"document.querySelector({json.dumps(_T(TEST_IDS['submit']))}).disabled"):
            raise ZCodeIdleError("ZCode keeps the create button disabled (no idle plan / quota exhausted / form incomplete?)")
        c.click(_T(TEST_IDS["submit"]))
        task = None
        deadline = time.time() + 25
        while time.time() < deadline and not task:
            try:
                task = _task_by_title(full_title, since)
            except (sqlite3.Error, ZCodeIdleError):
                pass  # the app may hold a write lock while creating the row: keep polling
            if not task:
                time.sleep(0.5)
        if not task:
            try:
                toast = c.evaluate("[...document.querySelectorAll('[role=alert],[data-sonner-toast],[data-testid*=toast]')].map(e=>e.innerText).join(' | ')") or ""
            except (cdp.CDPError, OSError):
                toast = ""
            raise ZCodeIdleError("ZCode did not confirm the task (server refused the ticket, or it was created late). "
                                 f"Check list_idle_tasks for '{full_title}' before re-submitting. {toast[:200]}")
    finally:
        c.close()
    _track_start(task, repo_path)
    # Verify what ZCode actually stored: a wrong project (same folder name) or a mode that did not stick must never pass silently.
    problems = []
    if os.path.realpath(task.get("workspace_path") or "") != os.path.realpath(repo_path):
        problems.append("workspace")
    if task.get("permission_mode") != MODES[mode]:
        problems.append("mode")
    if problems:
        raise ZCodeIdleError(
            f"task {task['id']} was created but its {' and '.join(problems)} differs from the request "
            f"(stored: {task.get('workspace_path')!r}, {task.get('permission_mode')!r}). Cancel it in ZCode > Automations > Idle-time task.")
    return {"id": task["id"], "status": task["status"], "queue_position": task["queue_position"], "title": full_title,
            "repo": repo_path, "mode": mode, "port": port}


def quota() -> dict[str, Any]:
    """Can a new idle task be created right now? (reads ZCode's own greyed-out create button; needs the app with a DevTools port)"""
    port = ensure_app()
    page = _page_target(port)
    c = cdp.CDP(page["webSocketDebuggerUrl"])
    try:
        if not c.evaluate(f"!!document.querySelector({json.dumps(_T(TEST_IDS['create']))})"):
            _wait(c, _T(TEST_IDS["automations"]), timeout=40)
            c.click(_T(TEST_IDS["automations"]))
            _wait(c, _T(TEST_IDS["tabs"]))
            c.click(_T(TEST_IDS["tabs"]) + " button:nth-of-type(2)")
            _wait(c, _T(TEST_IDS["create"]))
        why = _create_block_reason(c)
    finally:
        c.close()
    return {"can_create": why is None, "message": why or "ok"}


def cancel(task_id: str) -> dict[str, Any]:
    raise ZCodeIdleError("cancel is done inside ZCode (Automations > Idle-time task); not automated yet")


# --------------------------------------------------------------------------- squad integration (telemetry)

def _track_start(task: dict[str, Any], repo_path: str) -> None:
    st = _load_state()
    st.setdefault("tasks", {})[task["id"]] = {"repo": repo_path, "start": time.time(), "done": False}
    # keep the state small
    if len(st["tasks"]) > 200:
        for k in sorted(st["tasks"], key=lambda k: st["tasks"][k].get("start", 0))[:50]:
            st["tasks"].pop(k, None)
    _save_state(st)
    try:
        telemetry.emit_event("worker_start", "squad-mcp", LANE, repo=repo_path, task_slug=f"idle--{task['id'][-8:]}", model="zcode-idle/GLM-5.3",
                             status="working", headline=f"idle task queued: {task['title'][:60]}")
    except Exception:
        pass


def _track_end(task: dict[str, Any]) -> None:
    st = _load_state()
    meta = st.get("tasks", {}).get(task["id"])
    if not meta or meta.get("done"):
        return
    meta["done"] = True
    _save_state(st)
    ok = task["status"] == "completed"
    try:
        telemetry.emit_event("worker_end", LANE, "squad-mcp", repo=meta.get("repo", ""), task_slug=f"idle--{task['id'][-8:]}", model="zcode-idle/GLM-5.3",
                             status="ok" if ok else "error", headline=f"idle task {task['status']}: {task['title'][:60]}")
    except Exception:
        pass


def status(task_id: str, include_result: bool = False, max_chars: int = 20000) -> dict[str, Any]:
    t = get_task(task_id)
    if not t:
        raise ZCodeIdleError(f"unknown idle task {task_id}")
    if t["terminal"]:
        _track_end(t)
    if t["status"] == "paused":
        t["hint"] = "The task is paused (probably waiting for a confirmation); open ZCode > Automations > Idle-time task to continue it."
    elif t["status"] == "queued" and not t["ticket"]:
        t["hint"] = "No queue ticket yet; ZCode will expire this task. Re-submit it."
    if include_result and t["status"] in ("completed", "failed"):
        t["result"] = task_result(t, max_chars)
    return t


# --------------------------------------------------------------------------- diagnostics

def doctor() -> dict[str, Any]:
    out: dict[str, Any] = {"binary": app_binary(), "tasks_db": tasks_db_path().is_file(), "sessions_db": sessions_db_path().is_file()}
    st = app_state()
    out["running"] = st["running"]
    out["debug_port"] = st["port"]
    ok_schema = False
    if out["tasks_db"]:
        try:
            con = _connect(tasks_db_path())
            cols = {r["name"] for r in con.execute("PRAGMA table_info(off_peak_tasks)")}
            con.close()
            ok_schema = set(_TASK_COLS) - {"id"} <= cols | {"id"}
            out["missing_columns"] = sorted(set(_TASK_COLS) - cols)
        except Exception as e:
            out["schema_error"] = str(e)
    out["schema_ok"] = ok_schema and not out.get("missing_columns")
    out["ready"] = bool(out["binary"] and out["tasks_db"] and out["schema_ok"])
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="claude-squad --idle")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("quota")
    sp = sub.add_parser("start")
    sp.add_argument("--restart", action="store_true")
    sb = sub.add_parser("submit")
    sb.add_argument("--title", default="")
    sb.add_argument("--prompt", default="")
    sb.add_argument("--template", default="", choices=[""] + sorted(TEMPLATES))
    sb.add_argument("--repo", default=os.getcwd())
    sb.add_argument("--mode", default="", choices=[""] + sorted(MODES))
    sb.add_argument("--restart", action="store_true")
    for name in ("status", "result", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("id")
    ls = sub.add_parser("list")
    ls.add_argument("--limit", type=int, default=20)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "doctor":
            r: Any = doctor()
        elif a.cmd == "quota":
            r = quota()
        elif a.cmd == "start":
            r = {"port": ensure_app(restart=a.restart)}
        elif a.cmd == "submit":
            r = submit(a.title, a.prompt, a.repo, a.mode, a.restart, a.template)
        elif a.cmd == "status":
            r = status(a.id)
        elif a.cmd == "result":
            r = status(a.id, include_result=True)
        elif a.cmd == "list":
            r = list_tasks(a.limit)
        else:
            r = cancel(a.id)
    except ZCodeIdleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
