#!/usr/bin/env python3
"""G1: code-version handshake, stale-code policy and the orphan reaper. No network, no LLM."""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="engine-ver-tele-"))

import squad_mcp as sm  # noqa: E402


def _call(i, name, args=None):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}


class Recorder:
    def __init__(self):
        self.events = []
        self.orig = sm.telemetry.emit_event

    def __enter__(self):
        def rec(event_type, sender, recipient="", repo="", task_slug="", model="", status="info", headline="", payload=None, session=None):
            self.events.append({"type": event_type, "model": model, "status": status, "task": task_slug,
                                "headline": headline, "payload": payload or {}})
        sm.telemetry.emit_event = rec
        return self

    def __exit__(self, *a):
        sm.telemetry.emit_event = self.orig


class VersionTests(unittest.TestCase):
    def test_sha_matches_git_head(self):
        head = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=str(ROOT), capture_output=True, text=True)
        if head.returncode == 0:
            self.assertTrue(sm.SERVER_SHA.startswith(head.stdout.strip()))
        else:
            self.assertTrue(sm.SERVER_SHA.startswith("h-"))

    def test_initialize_reports_sha(self):
        r = sm.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        info = r["result"]["serverInfo"]
        self.assertEqual(info["name"], "squad-orchestrator")
        self.assertIn(sm.SERVER_SHA, info["version"])

    def test_dispatch_and_worker_start_events_carry_sha(self):
        saved = dict(sm.TOOL_HANDLERS)
        sm.TOOL_HANDLERS["t_noop"] = lambda a: {"ok": True}
        try:
            with Recorder() as rec:
                sm.handle_rpc(_call(1, "t_noop", {"task_slug": "x"}))
                sm.run_worker_subprocess(["sh", "-c", "echo hi"], Path(tempfile.gettempdir()), "core-implementer", "x", timeout_sec=20)
        finally:
            sm.TOOL_HANDLERS.clear()
            sm.TOOL_HANDLERS.update(saved)
        disp = [e for e in rec.events if e["type"] == "dispatch"]
        start = [e for e in rec.events if e["type"] == "worker_start"]
        self.assertEqual(disp[0]["payload"]["server_sha"], sm.SERVER_SHA)
        self.assertEqual(start[0]["payload"]["server_sha"], sm.SERVER_SHA)

    def test_cli_version_flag(self):
        out = subprocess.run([sys.executable, str(ROOT / "server" / "squad_mcp.py"), "--version"], capture_output=True,
                             text=True, timeout=60, env={**os.environ, "SQUAD_TELEMETRY_DISABLED": "1"})
        self.assertEqual(out.returncode, 0)
        self.assertIn("squad-orchestrator 1.0.0+", out.stdout)


class StalePolicyTests(unittest.TestCase):
    def setUp(self):
        self.saved = (sm._is_stale, os.environ.get("SQUAD_STALE_POLICY"), dict(sm.TOOL_HANDLERS))
        self.ran = []
        sm.TOOL_HANDLERS["dispatch_parallel_wave"] = lambda a: self.ran.append("wave") or {"status": "completed"}
        sm.TOOL_HANDLERS["wave_result"] = lambda a: self.ran.append("result") or {"status": "none"}
        sm._is_stale = lambda: True

    def tearDown(self):
        sm._is_stale = self.saved[0]
        if self.saved[1] is None:
            os.environ.pop("SQUAD_STALE_POLICY", None)
        else:
            os.environ["SQUAD_STALE_POLICY"] = self.saved[1]
        sm.TOOL_HANDLERS.clear()
        sm.TOOL_HANDLERS.update(self.saved[2])

    def test_default_warn_runs_and_flags(self):
        os.environ.pop("SQUAD_STALE_POLICY", None)
        r = sm.handle_rpc(_call(1, "dispatch_parallel_wave"))
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(self.ran, ["wave"])
        sm._flag_stale(r)
        self.assertIn("OLD code", r["result"]["content"][-1]["text"])

    def test_fail_policy_refuses_new_dispatch_but_not_reads(self):
        os.environ["SQUAD_STALE_POLICY"] = "fail"
        r = sm.handle_rpc(_call(1, "dispatch_parallel_wave"))
        self.assertTrue(r["result"]["isError"])
        body = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(body["error_code"], "stale_server")
        self.assertIn("Restart", body["error"])
        self.assertEqual(self.ran, [])
        r2 = sm.handle_rpc(_call(2, "wave_result"))
        self.assertFalse(r2["result"]["isError"])
        self.assertEqual(self.ran, ["result"])

    def test_fresh_server_is_not_refused(self):
        os.environ["SQUAD_STALE_POLICY"] = "fail"
        sm._is_stale = lambda: False
        r = sm.handle_rpc(_call(1, "dispatch_parallel_wave"))
        self.assertFalse(r["result"]["isError"])


class OrphanTests(unittest.TestCase):
    ROWS = [
        (1, 0, "/sbin/launchd"),
        (50, 1, "/usr/bin/login"),
        (100, 50, "node claude"),
        (200, 100, "/usr/bin/python3 /x/server/squad_mcp.py"),            # live: parent session alive
        (300, 1, "/usr/bin/python3 /x/server/squad_mcp.py"),              # orphan: re-parented to pid 1
        (400, 999, "python3 /x/server/squad_mcp.py"),                     # orphan: parent missing
        (450, 460, "python3 /x/server/squad_mcp.py"),                     # orphan: parent is a systemd --user subreaper
        (460, 1, "/usr/lib/systemd/systemd --user"),
        (500, 50, "grep squad_mcp.py"),                                   # not a server
        (600, 1, "python3 /x/server/squad_mcp.py --reap-orphans"),        # the reaper itself
        (700, 300, "opencode run"),                                       # worker of the orphan
    ]

    def test_classification(self):
        found = {p["pid"]: p for p in sm._find_server_processes(self.ROWS, self_pid=12345)}
        self.assertEqual(set(found), {200, 300, 400, 450})
        self.assertFalse(found[200]["orphan"])
        self.assertTrue(found[300]["orphan"] and found[400]["orphan"] and found[450]["orphan"])
        self.assertEqual(found[300]["children"], [700])
        self.assertNotIn(200, {p["pid"] for p in sm._find_server_processes(self.ROWS, self_pid=200)})

    def test_quoted_and_env_interpreters_are_detected(self):
        rows = [
            (10, 999, '"C:\\Program Files\\Python312\\python.exe" server\\squad_mcp.py'),
            (11, 999, "/usr/bin/env python3 /x/server/squad_mcp.py"),
            (12, 999, "/usr/bin/env -S PYTHONUNBUFFERED=1 python3 /x/server/squad_mcp.py"),
            (13, 999, "C:\\Windows\\py.exe -3 C:\\x\\squad_mcp.py"),
            (14, 999, '"C:\\Program Files\\Vim\\gvim.exe" squad_mcp.py'),            # an editor, not a server
        ]
        found = {p["pid"] for p in sm._find_server_processes(rows, self_pid=1)}
        self.assertEqual(found, {10, 11, 12, 13})
        self.assertEqual(sm._cmd_exe('"C:\\Program Files\\Python312\\python.exe" a'), "python.exe")
        self.assertEqual(sm._cmd_exe("/usr/bin/env python3 a"), "python3")
        self.assertEqual(sm._cmd_exe(""), "")

    def test_parse_ps(self):
        rows = sm._parse_ps_rows("  12     1 /usr/bin/python3 a b\nbad line\n  13  12 sh -c x\n")
        self.assertEqual(rows, [(12, 1, "/usr/bin/python3 a b"), (13, 12, "sh -c x")])

    @unittest.skipIf(os.name == "nt", "POSIX process re-parenting")
    def test_reaper_lists_without_yes_and_kills_with_yes(self):
        marker = f"squad_mcp.py-reaptest-{os.getpid()}"
        subprocess.run(["sh", "-c", f'"{sys.executable}" -c "import time; time.sleep(60)" {marker} >/dev/null 2>&1 &'], check=True)
        pid = None
        for _ in range(50):
            rows = [r for r in sm._process_table() if marker in r[2] and "sh -c" not in r[2]]
            if rows:
                pid = rows[0][0]
                break
            time.sleep(0.1)
        self.assertIsNotNone(pid)
        orig = sm._process_table
        sm._process_table = lambda: [r for r in orig() if marker in r[2] and "sh -c" not in r[2]]   # never touch real servers
        try:
            buf = io.StringIO()
            sm.reap_orphans(yes=False, out=buf)
            self.assertIn("ORPHAN", buf.getvalue())
            self.assertIn("Nothing killed", buf.getvalue())
            os.kill(pid, 0)   # still alive
            sm.reap_orphans(yes=True, out=io.StringIO())
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
                self.fail("orphan was not killed")
        finally:
            sm._process_table = orig


if __name__ == "__main__":
    unittest.main()
