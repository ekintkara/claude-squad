#!/usr/bin/env python3
"""
Squad Mission Control: zero-dependency, local-only (127.0.0.1) live dashboard server.

  GET /                -> ui/index.html
  GET /api/history?n=  -> last N telemetry events (JSON)
  GET /api/metrics?days=&repo= -> report (overview, agents, quality, efficiency, findings)
  GET/POST /api/feedback -> thumbs up/down per turn
  GET /api/providers   -> worker provider health (glm / gemini / claude) incl. cooldowns
  GET /api/usage?session=&task= -> token usage report (totals, by provider/model/agent/task, context gauges)
  GET /api/sessions    -> live claude-squad sessions (one per terminal / project)
  GET /api/worker-chat?repo_path=&task=&tail= -> normalized worker chat transcript parsed from slice logs (JSON)
  GET /vendor/<name>   -> static vendored UI libraries from ui/vendor/ (js, css, map, txt)
  GET /events          -> Server-Sent Events stream tailing events.jsonl in real time

Runs on Windows, macOS, Linux with the Python standard library only. Costs 0 LLM tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ORCH_ROOT = pathlib.Path(__file__).resolve().parent.parent
UI_FILE = ORCH_ROOT / "ui" / "index.html"
VENDOR_DIR = ORCH_ROOT / "ui" / "vendor"
VENDOR_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VENDOR_TYPES = {".js": "application/javascript", ".css": "text/css", ".map": "application/json",
                ".txt": "text/plain; charset=utf-8", ".license": "text/plain; charset=utf-8"}
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import telemetry  # noqa: E402
import usage  # noqa: E402
import providers  # noqa: E402
import metrics  # noqa: E402
import report  # noqa: E402
import worker_chat  # noqa: E402

DEFAULT_PORT = 8765


def read_history(limit: int) -> list[dict]:
    events: list[dict] = []
    for f in telemetry.log_files():
        if not f.is_file():
            continue
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if line and '"type": "usage"' not in line:  # usage is served by /api/usage
                        try:
                            events.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass
    return events[-limit:]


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


def read_sessions() -> list[dict]:
    """Live claude-squad sessions; prunes files of dead PIDs."""
    out: list[dict] = []
    d = telemetry.SESSIONS_DIR
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if pid_alive(int(rec.get("pid", 0))):
                out.append(rec)
            else:
                f.unlink(missing_ok=True)
        except Exception:
            pass
    out.sort(key=lambda r: r.get("started", 0))
    return out


LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
_REPO_CACHE: dict[str, tuple[tuple[float, int], set[str]]] = {}


def _real(p: str) -> str:
    try:
        return os.path.realpath(p)
    except (OSError, ValueError):
        return ""


def known_repo_paths() -> set[str]:
    """Real paths of every repo_path seen in telemetry logs or live sessions. Per-file results are cached by (mtime, size)."""
    out: set[str] = set()
    for f in telemetry.log_files():
        try:
            st = f.stat()
        except OSError:
            continue
        key = (st.st_mtime, st.st_size)
        hit = _REPO_CACHE.get(str(f))
        if not hit or hit[0] != key:
            found: set[str] = set()
            try:
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"repo_path"' not in line:
                            continue
                        try:
                            rp = json.loads(line).get("repo_path")
                        except Exception:
                            continue
                        if isinstance(rp, str) and os.path.isabs(rp):
                            found.add(_real(rp))
            except OSError:
                pass
            hit = (key, found)
            _REPO_CACHE[str(f)] = hit
        out |= hit[1]
    for rec in read_sessions():
        rp = rec.get("repo_path")
        if isinstance(rp, str) and os.path.isabs(rp):
            out.add(_real(rp))
    out.discard("")
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "SquadMissionControl/1.0"

    def log_message(self, fmt: str, *args) -> None:  # silence request logging
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _local_request(self) -> bool:
        """Reject DNS-rebinding / cross-site reads: Host and Origin (when present) must be loopback names."""
        host = (self.headers.get("Host") or "").strip()
        hname = host[:host.rfind("]") + 1] if host.startswith("[") else host.split(":")[0]
        origin = self.headers.get("Origin") or ""
        if hname.lower() not in LOCAL_HOSTS:
            return False
        if origin and origin != "null" and (urlparse(origin).hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            return False
        return not (origin == "null")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if (parsed.path.startswith("/api/") or parsed.path == "/events") and not self._local_request():
            self._send(403, b"forbidden", "text/plain")
            return
        if parsed.path in ("/", "/index.html"):
            if UI_FILE.is_file():
                self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, b"ui/index.html not found", "text/plain")
            return

        if parsed.path == "/api/history":
            q = parse_qs(parsed.query)
            try:
                n = max(1, min(int(q.get("n", ["400"])[0]), 3000))
            except ValueError:
                n = 400
            self._send(200, json.dumps(read_history(n)).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/sessions":
            self._send(200, json.dumps(read_sessions()).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/metrics":
            q = parse_qs(parsed.query)
            try:
                days = max(1, min(int(q.get("days", ["7"])[0]), 365))
            except ValueError:
                days = 7
            self._send(200, json.dumps(report.compute(days, q.get("repo", [""])[0]), default=str).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/feedback":
            self._send(200, json.dumps(metrics.feedback_map()).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/providers":
            self._send(200, json.dumps(providers.status()).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/usage":
            q = parse_qs(parsed.query)
            rep = usage.summarize(
                usage.load_events(telemetry.TELEMETRY_DIR),
                session_path=q.get("session", [""])[0],
                task=q.get("task", [""])[0],
            )
            self._send(200, json.dumps(rep).encode("utf-8"), "application/json")
            return

        if parsed.path == "/api/worker-chat":
            q = parse_qs(parsed.query)
            repo_path = q.get("repo_path", [""])[0]
            task = q.get("task", [""])[0]
            try:
                tail = max(1, min(int(q.get("tail", ["400"])[0]), 1000))
            except ValueError:
                tail = 400
            if not worker_chat.TASK_RE.match(task) or not repo_path or "\x00" in repo_path or not os.path.isabs(repo_path) or not os.path.isdir(repo_path):
                self._send(400, json.dumps({"error": "invalid repo_path or task"}).encode("utf-8"), "application/json")
                return
            if _real(repo_path) not in known_repo_paths():
                self._send(403, json.dumps({"error": "unknown repo_path"}).encode("utf-8"), "application/json")
                return
            try:
                data = worker_chat.read_runs(repo_path, task, tail)
            except Exception:
                data = {"found": False, "runs": []}
            self._send(200, json.dumps(data).encode("utf-8"), "application/json")
            return

        if parsed.path.startswith("/vendor/"):
            name = parsed.path[len("/vendor/"):]
            ctype = VENDOR_TYPES.get(os.path.splitext(name)[1].lower()) if VENDOR_NAME_RE.match(name) and name not in (".", "..") else None
            if ctype is None and VENDOR_NAME_RE.match(name) and name.upper().endswith("LICENSE"):
                ctype = "text/plain; charset=utf-8"
            f = VENDOR_DIR / name
            if ctype is None or f.is_symlink() or not f.is_file():
                self._send(404, b"not found", "text/plain")
                return
            self._send(200, f.read_bytes(), ctype)
            return

        if parsed.path == "/events":
            self._stream_events()
            return

        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != "/api/feedback":
            self._send(404, b"not found", "text/plain")
            return
        if not self._local_request():
            self._send(403, b"forbidden", "text/plain")   # no cross-site posts / DNS-rebinding to the local dashboard
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > 4096:
                self._send(413, b"too large", "text/plain")
                return
            body = json.loads(self.rfile.read(n) or b"{}")
            rating = int(body["rating"])
            ok = rating in (-1, 1) and metrics.add_feedback(int(body["turn"]), rating)
        except Exception:
            ok = False
        self._send(200 if ok else 400, json.dumps({"ok": ok}).encode("utf-8"), "application/json")

    def _stream_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        events_file = telemetry.EVENTS_FILE
        pos = events_file.stat().st_size if events_file.is_file() else 0
        last_beat = time.time()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                if events_file.is_file():
                    size = events_file.stat().st_size
                    if size < pos:  # rotated
                        pos = 0
                    if size > pos:
                        with open(events_file, "r", encoding="utf-8", errors="replace") as fh:
                            fh.seek(pos)
                            chunk = fh.read()
                            pos = fh.tell()
                        for line in chunk.splitlines():
                            line = line.strip()
                            if line:
                                self.wfile.write(f"data: {line}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_beat = time.time()
                if time.time() - last_beat > 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_beat = time.time()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


IDLE_START_GRACE_SEC = float(os.environ.get("SQUAD_UI_START_GRACE", "90"))   # the launching session registers right after the server starts
IDLE_EXIT_AFTER_SEC = float(os.environ.get("SQUAD_UI_IDLE_EXIT", "20"))      # no live session for this long -> shut down
IDLE_POLL_SEC = float(os.environ.get("SQUAD_UI_IDLE_POLL", "5"))


def idle_watch(httpd: ThreadingHTTPServer) -> None:
    """Stop the dashboard once no claude-squad session is alive any more (it was started on behalf of sessions)."""
    time.sleep(IDLE_START_GRACE_SEC)
    empty_since: float | None = None
    while True:
        try:
            alive = bool(read_sessions())
        except Exception:
            alive = True   # unknown: never shut down on an error
        now = time.time()
        if alive:
            empty_since = None
        elif empty_since is None:
            empty_since = now
        elif now - empty_since >= IDLE_EXIT_AFTER_SEC:
            print("[squad-ui] no live claude-squad session left, shutting down")
            httpd.shutdown()
            return
        time.sleep(IDLE_POLL_SEC)


def main() -> int:
    ap = argparse.ArgumentParser(description="Squad Mission Control live dashboard")
    ap.add_argument("--port", type=int, default=int(os.environ.get("SQUAD_UI_PORT", DEFAULT_PORT)))
    ap.add_argument("--no-open", action="store_true", help="Do not open the browser automatically")
    ap.add_argument("--exit-when-idle", action="store_true",
                    help="Exit once no live claude-squad session is registered (the launcher starts it this way; manual --ui-only keeps running)")
    args = ap.parse_args()

    url = f"http://127.0.0.1:{args.port}/"
    if port_in_use(args.port):
        print(f"[squad-ui] Already running at {url}")
        if not args.no_open:
            webbrowser.open(url)
        return 0

    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"[squad-ui] Cannot bind port {args.port}: {exc}")
        return 1
    httpd.daemon_threads = True
    print(f"[squad-ui] Squad Mission Control live at {url}  (Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    if args.exit_when_idle:
        threading.Thread(target=idle_watch, args=(httpd,), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
