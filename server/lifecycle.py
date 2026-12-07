#!/usr/bin/env python3
"""
Session and dashboard lifecycle helpers for claude-squad (stdlib only; Windows, macOS, Linux).

  * Session registry liveness: a record in ~/.claude/squad-telemetry/sessions/<pid>.json is alive only when the pid
    exists AND (when both are known) the process start time matches the one stored at registration, so a recycled pid
    never keeps a dead session "alive".
  * Closing sessions: only pids that are in the registry, verified alive and whose command looks like claude or
    launch_squad are ever terminated.
  * Stopping dashboards: finds every server/ui_server.py of THIS checkout (any port) and stops it.

CLI (used by `claude-squad --sessions | --close <pid|all> [--yes] | --ui-stop`):
  python3 server/lifecycle.py sessions
  python3 server/lifecycle.py close <pid|all> [--yes]
  python3 server/lifecycle.py ui-stop
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time

SERVER_DIR = pathlib.Path(__file__).resolve().parent
ORCH_ROOT = SERVER_DIR.parent
UI_SCRIPT = SERVER_DIR / "ui_server.py"
sys.path.insert(0, str(SERVER_DIR))
import telemetry  # noqa: E402

SESSION_CMD_RE = re.compile(r"(?i)(?:^|[\\/\s])(?:claude(?:\.exe|\.cmd|\.js)?|launch_squad\.py)(?:\s|$)|claude-code|launch_squad")
_C_ENV = dict(os.environ, LC_ALL="C", LANG="C")


def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout, stdin=subprocess.DEVNULL, env=_C_ENV)
    except Exception:
        return ""
    return out.stdout if out.returncode == 0 else ""


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def proc_start_time(pid: int) -> str | None:
    """Opaque, stable identifier of when `pid` started (None when unknown). Survives execv on POSIX."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h = k32.OpenProcess(0x1000, False, pid)
            if not h:
                return None
            ft = [wintypes.FILETIME() for _ in range(4)]
            ok = k32.GetProcessTimes(h, *[ctypes.byref(f) for f in ft])
            k32.CloseHandle(h)
            if not ok:
                return None
            return "win:" + str((ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime)
        except Exception:
            return None
    stat = pathlib.Path(f"/proc/{pid}/stat")
    if stat.is_file():
        try:
            raw = stat.read_text(encoding="utf-8", errors="replace")
            fields = raw[raw.rfind(")") + 2:].split()
            return "proc:" + fields[19]  # field 22 (starttime, clock ticks since boot)
        except (OSError, IndexError):
            pass
    out = " ".join(_run(["ps", "-o", "lstart=", "-p", str(pid)]).split())
    return ("ps:" + out) if out else None


def proc_command(pid: int) -> str:
    """Command line of `pid` ('' when unknown)."""
    if pid <= 0:
        return ""
    if os.name == "nt":
        ps = ("Get-CimInstance Win32_Process -Filter \"ProcessId=%d\" | ForEach-Object { $_.CommandLine }" % pid)
        return _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=10).strip()
    cmdline = pathlib.Path(f"/proc/{pid}/cmdline")
    if cmdline.is_file():
        try:
            return cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        except OSError:
            pass
    return _run(["ps", "-o", "command=", "-p", str(pid)]).strip()


def record_alive(rec: dict) -> bool:
    """pid exists AND its start time matches the registered one (pid-only when either side is unknown)."""
    try:
        pid = int(rec.get("pid", 0))
    except (TypeError, ValueError):
        return False
    if not pid_alive(pid):
        return False
    want = rec.get("start_time")
    if not want:
        return True
    have = proc_start_time(pid)
    return have is None or have == want


def _sessions_dir() -> pathlib.Path:
    return telemetry.SESSIONS_DIR


def read_sessions(prune: bool = True) -> list[dict]:
    """Live claude-squad sessions; removes registry files of dead (or recycled) pids when `prune`."""
    out: list[dict] = []
    d = _sessions_dir()
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(rec, dict) and record_alive(rec):
            out.append(rec)
        elif prune:
            try:
                f.unlink()
            except OSError:
                pass
    out.sort(key=lambda r: r.get("started", 0))
    return out


def prune_dead_sessions() -> int:
    """Removes the registry files of every dead session; returns how many live ones remain."""
    try:
        return len(read_sessions(prune=True))
    except Exception:
        return 0


def command_looks_like_session(cmd: str) -> bool:
    return bool(cmd) and bool(SESSION_CMD_RE.search(cmd))


def _terminate(pid: int) -> bool:
    if os.name == "nt":
        try:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15,
                               stdin=subprocess.DEVNULL)
            return r.returncode == 0
        except Exception:
            return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def close_session(pid: int, *, terminate=_terminate) -> tuple[bool, str]:
    """Terminates a registered, verified claude-squad session. Never touches a pid that is not in the registry."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, "invalid pid"
    if pid <= 0 or pid == os.getpid():
        return False, "invalid pid"
    f = _sessions_dir() / f"{pid}.json"
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return False, "not a registered claude-squad session"
    if not isinstance(rec, dict) or int(rec.get("pid", 0) or 0) != pid:
        return False, "not a registered claude-squad session"
    if not record_alive(rec):
        try:
            f.unlink()
        except OSError:
            pass
        return False, "session is no longer running"
    if rec.get("start_time") and proc_start_time(pid) != rec.get("start_time"):
        return False, "cannot verify the process start time; refusing"
    if not command_looks_like_session(proc_command(pid)):
        return False, "process does not look like a claude-squad session; refusing"
    if not terminate(pid):
        return False, "could not terminate the process"
    for _ in range(30):
        if not pid_alive(pid):
            break
        time.sleep(0.1)
    try:
        f.unlink()
    except OSError:
        pass
    return True, f"closed session {pid} ({rec.get('repo', '?')})"


# ------------------------------------------------------------------ dashboard servers of this checkout

def _proc_cwd(pid: int) -> str:
    p = pathlib.Path(f"/proc/{pid}/cwd")
    try:
        if p.exists():
            return os.readlink(p)
    except OSError:
        pass
    if os.name == "nt":
        return ""
    out = _run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def _list_processes() -> list[tuple[int, str]]:
    if os.name == "nt":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*ui_server.py*' } | "
              "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }")
        raw = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=20)
    else:
        raw = _run(["ps", "-axo", "pid=,command="])
    out: list[tuple[int, str]] = []
    for line in raw.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            out.append((int(parts[0]), parts[1]))
    return out


def _same_file(a: str, b: pathlib.Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(str(b)))
    except (OSError, ValueError):
        return False


def _script_arg(cmd: str) -> str:
    for tok in re.split(r"\s+", cmd.strip()):
        t = tok.strip("\"'")
        if t.endswith("ui_server.py"):
            return t
    return ""


def _port_of(cmd: str) -> int:
    m = re.search(r"--port(?:=|\s+)(\d+)", cmd)
    if m:
        return int(m.group(1))
    try:
        return int(os.environ.get("SQUAD_UI_PORT", "8765"))
    except ValueError:
        return 8765


def find_ui_servers(script: pathlib.Path = UI_SCRIPT, procs: list[tuple[int, str]] | None = None,
                    cwd_of=_proc_cwd) -> list[dict]:
    """Every running ui_server.py of this checkout: [{pid, port, cmd}]."""
    found: list[dict] = []
    me = os.getpid()
    for pid, cmd in (_list_processes() if procs is None else procs):
        if pid == me or "ui_server.py" not in cmd:
            continue
        exe = os.path.basename(cmd.strip().split(None, 1)[0].strip("\"'")).lower()
        if "python" not in exe and exe not in ("py", "py.exe"):
            continue
        arg = _script_arg(cmd)
        if not arg:
            continue
        if not os.path.isabs(arg):
            cwd = cwd_of(pid)
            if not cwd:
                continue
            arg = os.path.join(cwd, arg)
        if _same_file(arg, script):
            found.append({"pid": pid, "port": _port_of(cmd), "cmd": cmd})
    return found


def _http(method: str, port: int, path: str, token: str = "", timeout: float = 2.0) -> tuple[int, bytes]:
    import urllib.request

    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=(b"{}" if method == "POST" else None),
                                 headers={"X-Squad-Probe": "1", "Content-Type": "application/json",
                                          **({"X-Squad-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except Exception as exc:
        code = getattr(exc, "code", 0)
        return int(code or 0), b""


def request_shutdown(port: int) -> bool:
    code, body = _http("GET", port, "/api/token")
    if code != 200:
        return False
    try:
        token = json.loads(body.decode("utf-8")).get("token", "")
    except Exception:
        return False
    code, _ = _http("POST", port, "/api/shutdown", token)
    return code == 200


def stop_ui_servers(servers: list[dict] | None = None, *, shutdown=request_shutdown, terminate=_terminate,
                    alive=pid_alive, wait: float = 4.0) -> list[dict]:
    """Stops each server gracefully (shutdown endpoint), else terminates it. Returns [{pid, port, how}]."""
    done: list[dict] = []
    for s in (find_ui_servers() if servers is None else servers):
        how = "shutdown" if shutdown(s["port"]) else ""
        deadline = time.time() + wait
        while how and alive(s["pid"]) and time.time() < deadline:
            time.sleep(0.1)
        if alive(s["pid"]):
            how = "terminated" if terminate(s["pid"]) else "failed"
        done.append({"pid": s["pid"], "port": s["port"], "how": how or "shutdown"})
    return done


# ------------------------------------------------------------------ CLI

def _fmt_started(rec: dict) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(rec.get("started", 0))))
    except (TypeError, ValueError, OverflowError):
        return "?"


def cli_sessions() -> int:
    rows = read_sessions()
    if not rows:
        print("No live claude-squad session.")
        return 0
    print(f"{'PID':>8}  {'STARTED':19}  {'PERSONA':18}  REPO")
    for r in rows:
        print(f"{r.get('pid', '?'):>8}  {_fmt_started(r):19}  {str(r.get('persona', '')):18}  {r.get('repo_path') or r.get('repo', '')}")
    return 0


def cli_close(target: str, yes: bool) -> int:
    if target == "all":
        rows = read_sessions()
        if not rows:
            print("No live claude-squad session.")
            return 0
        print(f"WARNING: closing {len(rows)} session(s); unsaved work in those sessions is lost.")
        if not yes:
            print("Refusing without --yes: claude-squad --close all --yes")
            return 2
        pids = [int(r["pid"]) for r in rows]
    else:
        if not target.isdigit():
            print("Usage: claude-squad --close <pid|all> [--yes]")
            return 2
        print("WARNING: unsaved work in that session is lost.")
        pids = [int(target)]
    rc = 0
    for pid in pids:
        ok, msg = close_session(pid)
        print(("closed: " if ok else "refused: ") + f"{pid} - {msg}")
        rc = rc if ok else 1
    return rc


def cli_ui_stop() -> int:
    done = stop_ui_servers()
    if not done:
        print("No Mission Control server of this checkout is running.")
    for d in done:
        print(f"stopped Mission Control pid {d['pid']} on port {d['port']} ({d['how']})")
    prune_dead_sessions()
    return 0 if all(d["how"] != "failed" for d in done) else 1


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "sessions":
        return cli_sessions()
    if cmd == "close":
        targets = [a for a in rest if not a.startswith("-")]
        if not targets:
            print("Usage: claude-squad --close <pid|all> [--yes]")
            return 2
        return cli_close(targets[0], "--yes" in rest or "-y" in rest)
    if cmd == "ui-stop":
        return cli_ui_stop()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
