#!/usr/bin/env python3
"""Tests for the ZCode idle-time lane (no ZCode app, no network: fake databases and a fake DevTools client)."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

TASK_SCHEMA = """CREATE TABLE off_peak_tasks (off_peak_task_id TEXT PRIMARY KEY, server_ticket_id TEXT, title TEXT NOT NULL DEFAULT '',
  session_id TEXT, workspace_path TEXT, status TEXT NOT NULL, queue_position INTEGER, schedulable INTEGER NOT NULL DEFAULT 0,
  permission_mode TEXT, queued_at INTEGER, started_at INTEGER, ended_at INTEGER, failure_reason TEXT, files_changed INTEGER, last_error TEXT, created_at INTEGER NOT NULL)"""
SESS_SCHEMA = """CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL, sequence INTEGER);
CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL, sequence INTEGER)"""


class Base(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="zhome-"))
        self.tel = Path(tempfile.mkdtemp(prefix="ztel-"))
        os.environ["ZCODE_HOME"] = str(self.home)
        os.environ["SQUAD_TELEMETRY_DIR"] = str(self.tel)
        os.environ["SQUAD_METRICS_DISABLED"] = "1"
        for m in ("telemetry", "zcode_idle", "cdp", "metrics"):
            sys.modules.pop(m, None)
        import zcode_idle
        self.z = zcode_idle
        (self.home / "v2").mkdir(parents=True)
        (self.home / "cli" / "db").mkdir(parents=True)
        con = sqlite3.connect(str(self.home / "v2" / "tasks-index.sqlite"))
        con.execute(TASK_SCHEMA)
        con.commit()
        con.close()
        con = sqlite3.connect(str(self.home / "cli" / "db" / "db.sqlite"))
        con.executescript(SESS_SCHEMA)
        con.commit()
        con.close()
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("ZCODE_HOME", "SQUAD_TELEMETRY_DIR", "SQUAD_METRICS_DISABLED")])

    def add_task(self, tid="offpeak-1", status="queued", title="t", session=None, created=None, **kw):
        con = sqlite3.connect(str(self.home / "v2" / "tasks-index.sqlite"))
        con.execute("INSERT INTO off_peak_tasks(off_peak_task_id,title,status,session_id,created_at,server_ticket_id,workspace_path,queue_position,permission_mode) VALUES (?,?,?,?,?,?,?,?,?)",
                    (tid, title, status, session, created or int(time.time() * 1000), kw.get("ticket", "tk"), kw.get("workspace", "/w"), kw.get("pos"), kw.get("pmode", "build")))
        con.commit()
        con.close()

    def add_msg(self, session, mid, seq, role, parts):
        con = sqlite3.connect(str(self.home / "cli" / "db" / "db.sqlite"))
        con.execute("INSERT INTO message VALUES (?,?,?,?,?,?)", (mid, session, seq, seq, json.dumps({"role": role}), seq))
        for i, (typ, text) in enumerate(parts):
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?,?)", (f"{mid}-{i}", mid, session, seq, seq, json.dumps({"type": typ, "text": text}), i))
        con.commit()
        con.close()


class ReadTests(Base):
    def test_status_and_unknown(self):
        self.add_task(status="queued", pos=3)
        t = self.z.status("offpeak-1")
        self.assertEqual((t["status"], t["queue_position"], t["terminal"], t["ticket"]), ("queued", 3, False, True))
        with self.assertRaises(self.z.ZCodeIdleError):
            self.z.status("nope")

    def test_result_keeps_only_assistant_text_in_order(self):
        self.add_task(status="completed", session="s1")
        self.add_msg("s1", "m1", 0, "user", [("text", "prompt text"), ("text", "environment blob")])
        self.add_msg("s1", "m2", 1, "assistant", [("step-start", None), ("reasoning", "thinking..."), ("text", "first"), ("step-finish", None)])
        self.add_msg("s1", "m3", 2, "assistant", [("text", "final answer")])
        self.add_msg("other", "m9", 0, "assistant", [("text", "someone else")])
        r = self.z.status("offpeak-1", include_result=True)["result"]
        self.assertEqual(r["text"], "first\n\nfinal answer")
        self.assertEqual((r["final"], r["parts"]), ("final answer", 2))

    def test_result_is_capped(self):
        self.add_task(status="completed", session="s1")
        self.add_msg("s1", "m1", 0, "assistant", [("text", "x" * 500)])
        r = self.z.status("offpeak-1", include_result=True, max_chars=100)["result"]
        self.assertTrue(r["text"].endswith("[truncated]"))
        self.assertLess(len(r["text"]), 130)

    def test_no_result_before_completion(self):
        self.add_task(status="running", session="s1")
        self.assertNotIn("result", self.z.status("offpeak-1", include_result=True))

    def test_list_newest_first_and_limit(self):
        for i in range(5):
            self.add_task(tid=f"o{i}", created=1000 + i)
        self.assertEqual([t["id"] for t in self.z.list_tasks(3)], ["o4", "o3", "o2"])

    def test_schema_change_fails_loudly(self):
        con = sqlite3.connect(str(self.home / "v2" / "tasks-index.sqlite"))
        con.execute("ALTER TABLE off_peak_tasks RENAME COLUMN status TO state")
        con.commit()
        con.close()
        with self.assertRaises(self.z.ZCodeIdleError) as cm:
            self.z.list_tasks()
        self.assertIn("schema", str(cm.exception).lower())
        d = self.z.doctor()
        self.assertFalse(d["schema_ok"])
        self.assertIn("status", d["missing_columns"])

    def test_missing_database(self):
        (self.home / "v2" / "tasks-index.sqlite").unlink()
        with self.assertRaises(self.z.ZCodeIdleError):
            self.z.status("x")

    def test_connections_are_read_only(self):
        con = self.z._connect(self.z.tasks_db_path())
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM off_peak_tasks")
        con.close()


class TelemetryTests(Base):
    def test_terminal_status_emits_one_worker_end(self):
        self.add_task(status="queued")
        self.z._track_start(self.z.get_task("offpeak-1"), "/repo")
        con = sqlite3.connect(str(self.home / "v2" / "tasks-index.sqlite"))
        con.execute("UPDATE off_peak_tasks SET status='completed'")
        con.commit()
        con.close()
        self.z.status("offpeak-1")
        self.z.status("offpeak-1")
        ev = [json.loads(line) for line in (self.tel / "events.jsonl").read_text().splitlines()]
        types = [e["type"] for e in ev]
        self.assertEqual((types.count("worker_start"), types.count("worker_end")), (1, 1))
        self.assertEqual([e for e in ev if e["type"] == "worker_end"][0]["status"], "ok")


class AppStateTests(Base):
    def test_state_detection(self):
        z = self.z
        z._main_pids = lambda: []
        self.assertEqual(z.app_state(), {"running": False, "port": None})
        z._main_pids = lambda: [10]
        z._listen_ports = lambda pid: [47821, 9333]
        z._is_devtools = lambda p: p == 9333
        self.assertEqual(z.app_state(), {"running": True, "port": 9333})
        z._is_devtools = lambda p: False
        self.assertEqual(z.app_state(), {"running": True, "port": None})

    def test_running_without_port_is_not_restarted_implicitly(self):
        z = self.z
        z.app_binary = lambda: "/bin/zcode"
        z.app_state = lambda: {"running": True, "port": None}
        with self.assertRaises(z.ZCodeIdleError) as cm:
            z.ensure_app()
        self.assertIn("--restart", str(cm.exception))

    def test_missing_binary(self):
        self.z.app_binary = lambda: None
        with self.assertRaises(self.z.ZCodeIdleError):
            self.z.ensure_app()


class FakeCDP:
    """Records the driver's UI actions and simulates the app creating a row when the submit button is clicked."""
    log: list = []
    disabled = False
    outer = None
    n = 0
    stored_ws = None
    stored_mode = None

    @staticmethod
    def chosen_mode():
        for a in reversed(FakeCDP.log):
            if a[0] == "click" and "chat-mode-select-item-" in a[1]:
                return a[1].split("chat-mode-select-item-")[1].rstrip("]")
        return "build"

    def __init__(self, url, timeout=15):
        pass

    def close(self):
        pass

    def key(self, k):
        FakeCDP.log.append(("key", k))

    def click(self, sel):
        FakeCDP.log.append(("click", sel))
        if "offpeak-edit-submit" in sel and not FakeCDP.disabled:
            FakeCDP.n += 1
            FakeCDP.outer.add_task(tid="offpeak-new" if FakeCDP.n == 1 else f"offpeak-new{FakeCDP.n}", title=FakeCDP.values["title"], created=int(time.time() * 1000) + 5,
                                   workspace=FakeCDP.stored_ws or FakeCDP.outer.repo, pmode=FakeCDP.stored_mode or FakeCDP.chosen_mode())

    def click_text(self, sel, text):
        FakeCDP.log.append(("click_text", text))

    create_disabled = False
    tooltip = ""

    def call(self, method, params=None):
        FakeCDP.log.append(("call", method))
        return {}

    def evaluate(self, expr, await_promise=True):
        if "offpeak-create-button" in expr and "b.disabled" in expr:
            return FakeCDP.create_disabled
        if "offpeak-create-button" in expr and "getBoundingClientRect" in expr:
            return [10, 10]
        if "limit|plan|unavailable" in expr:
            return FakeCDP.tooltip
        if "document.querySelector" in expr and ".disabled" in expr:
            return FakeCDP.disabled
        if expr.startswith("!!document.querySelector"):
            return "offpeak-edit-view" in expr and FakeCDP.form_open
        if "innerText.trim()" in expr and "offpeak-project-select" in expr:
            return FakeCDP.project
        if "[role=option]" in expr and "map(e=>e.innerText.trim())" in expr:
            return ["alpha", FakeCDP.project]
        if "getOwnPropertyDescriptor" in expr:
            tid, val = json.loads("[" + expr[expr.rindex("})(") + 3:-1] + "]")
            FakeCDP.values["title" if tid.endswith("title") else "prompt"] = val
            return val
        if "[data-testid*=toast]" in expr:
            return ""
        return True


class SubmitFlowTests(Base):
    def setUp(self):
        super().setUp()
        z = self.z
        FakeCDP.log, FakeCDP.disabled, FakeCDP.values, FakeCDP.outer, FakeCDP.form_open, FakeCDP.project, FakeCDP.n = [], False, {}, self, False, "proj", 0
        FakeCDP.stored_ws = FakeCDP.stored_mode = None
        FakeCDP.create_disabled, FakeCDP.tooltip = False, ""
        self.z.time.sleep = lambda n: None if n < 3 else time.sleep(n)
        z.cdp.CDP = FakeCDP
        z.ensure_app = lambda restart=False, timeout=60: 9999
        z.register_workspace = lambda path, timeout=20: "proj"
        z._page_target = lambda port: {"webSocketDebuggerUrl": "ws://127.0.0.1:9999/x"}
        z._wait = lambda c, sel, timeout=10: None
        self.repo = os.path.realpath(tempfile.mkdtemp(prefix="proj"))
        FakeCDP.project = "proj"

    def test_drives_the_form_in_order_and_returns_the_new_task(self):
        r = self.z.submit("My title", "Do the thing", self.repo, mode="full")
        self.assertEqual(r["id"], "offpeak-new")
        clicks = [a[1] for a in FakeCDP.log if a[0] == "click"]
        order = [c for c in clicks if any(k in c for k in ("automations-open", "offpeak-tab", "offpeak-create-button", "offpeak-project-select", "chat-mode-select-trigger", "chat-mode-select-item-yolo", "offpeak-edit-submit"))]
        self.assertEqual([next(k for k in ("automations-open", "offpeak-tab", "offpeak-create-button", "offpeak-project-select", "chat-mode-select-trigger", "chat-mode-select-item-yolo", "offpeak-edit-submit") if k in c) for c in order],
                         ["automations-open", "offpeak-tab", "offpeak-create-button", "offpeak-project-select", "chat-mode-select-trigger", "chat-mode-select-item-yolo", "offpeak-edit-submit"])
        self.assertTrue(FakeCDP.values["title"].startswith("My title ["))
        self.assertEqual(FakeCDP.values["prompt"], "Do the thing")

    def test_modes_map_to_zcode_ids(self):
        for mode, item in (("ask", "build"), ("guarded", "guarded"), ("plan", "plan"), ("full", "yolo")):
            FakeCDP.log = []
            self.z.submit("t", "p", self.repo, mode=mode)
            self.assertTrue(any(f"chat-mode-select-item-{item}" in a[1] for a in FakeCDP.log if a[0] == "click"), mode)

    def test_template_fills_defaults(self):
        r = self.z.submit("", "", self.repo, template="docs-sync")
        self.assertEqual(r["mode"], "guarded")
        self.assertTrue(FakeCDP.values["title"].startswith("Documentation sync check ["))
        self.assertIn("README", FakeCDP.values["prompt"])
        self.z.submit("", "extra focus: api/", self.repo, template="standup", mode="plan")
        self.assertTrue(FakeCDP.values["prompt"].startswith("extra focus: api/"))

    def test_disabled_submit_button_is_reported(self):
        FakeCDP.disabled = True
        with self.assertRaises(self.z.ZCodeIdleError) as cm:
            self.z.submit("t", "p", self.repo)
        self.assertIn("disabled", str(cm.exception))

    def test_validation(self):
        z = self.z
        for args, kw in ((("", "p", self.repo), {}), (("t", "", self.repo), {}), (("t", "p", self.repo), {"mode": "root"}),
                         (("t", "p", "/definitely/not/here"), {}), (("t", "p", self.repo), {"template": "nope"})):
            with self.assertRaises(z.ZCodeIdleError, msg=str((args, kw))):
                z.submit(*args, **kw)

    def test_free_tier_limit_is_reported_with_zcodes_own_message_and_not_retried(self):
        FakeCDP.create_disabled = True
        FakeCDP.tooltip = "Free tier limit reached. You can create another task in 17 hr 8 min."
        with self.assertRaises(self.z.IdleQuotaError) as cm:
            self.z.submit("t", "p", self.repo)
        self.assertIn("17 hr 8 min", str(cm.exception))
        self.assertEqual(sum(1 for a in FakeCDP.log if a == ("click", "[data-testid=automations-open]")), 1)  # no retry loop
        self.assertFalse(any("offpeak-edit-submit" in a[1] for a in FakeCDP.log if a[0] == "click"))
        FakeCDP.tooltip = ""
        with self.assertRaises(self.z.IdleQuotaError) as cm:  # no tooltip text: still a clear error
            self.z.submit("t", "p", self.repo)
        self.assertIn("greyed out", str(cm.exception))

    def test_quota_command(self):
        FakeCDP.create_disabled, FakeCDP.tooltip = True, "Free tier limit reached. You can create another task in 1 hr."
        r = self.z.quota()
        self.assertEqual((r["can_create"], r["message"][:15]), (False, "Free tier limit"))
        FakeCDP.create_disabled = False
        self.assertTrue(self.z.quota()["can_create"])

    def test_wrong_project_or_mode_is_never_reported_as_success(self):
        FakeCDP.stored_ws = "/some/other/old/proj"
        with self.assertRaises(self.z.ZCodeIdleError) as cm:
            self.z.submit("t", "p", self.repo)
        self.assertIn("workspace", str(cm.exception))
        self.assertIn("offpeak-new", str(cm.exception))  # the id is reported so the user can cancel it
        FakeCDP.stored_ws, FakeCDP.stored_mode = None, "yolo"
        with self.assertRaises(self.z.ZCodeIdleError) as cm:
            self.z.submit("t", "p", self.repo, mode="ask")
        self.assertIn("mode", str(cm.exception))

    def test_newlines_are_normalised_before_filling(self):
        self.z.submit("multi\nline\ttitle", "line1\r\nline2\rline3", self.repo)
        self.assertTrue(FakeCDP.values["title"].startswith("multi line title ["))
        self.assertEqual(FakeCDP.values["prompt"], "line1\nline2\nline3")

    def test_sqlite_busy_while_polling_is_tolerated(self):
        real = self.z._task_by_title
        calls = {"n": 0}

        def flaky(title, since):
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return real(title, since)
        self.z._task_by_title = flaky
        self.assertEqual(self.z.submit("t", "p", self.repo)["id"], "offpeak-new")

    def test_unconfirmed_task_error_tells_to_check_before_retrying(self):
        self.z._task_by_title = lambda title, since: None
        clock = [time.time()]
        orig_time, orig_sleep = self.z.time.time, self.z.time.sleep
        self.z.time.time = lambda: clock[0]
        self.z.time.sleep = lambda n: clock.__setitem__(0, clock[0] + n)  # fake clock: the 25 s confirmation window elapses instantly
        try:
            with self.assertRaises(self.z.ZCodeIdleError) as cm:
                self.z.submit("t", "p", self.repo)
        finally:
            self.z.time.time, self.z.time.sleep = orig_time, orig_sleep
        self.assertIn("list_idle_tasks", str(cm.exception))

    def test_submits_are_serialised_by_a_lock(self):
        with self.z._submit_lock():
            lock = self.tel / "zcode-idle.lock"
            self.assertTrue(lock.exists())
            t0 = time.time()
            with self.assertRaises(self.z.ZCodeIdleError):
                with self.z._submit_lock(timeout=1.2):
                    pass
            self.assertGreater(time.time() - t0, 1.0)
        self.assertFalse(lock.exists())

    def test_stale_lock_is_recovered(self):
        lock = self.tel / "zcode-idle.lock"
        lock.write_text("999999")
        old = time.time() - 1000
        os.utime(lock, (old, old))
        with self.z._submit_lock(timeout=2):
            pass

    def test_project_select_ambiguity(self):
        FakeCDP.project = "alpha"  # two projects with the same name
        with self.assertRaises(self.z.ZCodeIdleError):
            self.z._select_project(FakeCDP(""), "alpha")

    def test_submit_registers_telemetry_and_state(self):
        r = self.z.submit("t", "p", self.repo)
        self.assertIn(r["id"], self.z._load_state()["tasks"])
        ev = [json.loads(line) for line in (self.tel / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["type"] for e in ev], ["worker_start"])
        self.assertEqual(ev[0]["to"], "zcode-idle")


class CdpFramingTests(unittest.TestCase):
    """cdp.py against a tiny loopback WebSocket server: ping/pong, fragmentation, big payloads, timeouts."""

    def setUp(self):
        import socket
        import threading
        import base64
        import hashlib
        import struct
        sys.modules.pop("cdp", None)
        import cdp
        self.cdp = cdp
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.script = []

        def frame(op, data, fin=True):
            h = bytes([(0x80 if fin else 0) | op])
            n = len(data)
            h += bytes([n]) if n < 126 else (bytes([126]) + struct.pack(">H", n) if n < 65536 else bytes([127]) + struct.pack(">Q", n))
            return h + data

        def read_frame(conn):
            b = conn.recv(2)
            ln = b[1] & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", conn.recv(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", conn.recv(8))[0]
            mask = conn.recv(4)
            data = b""
            while len(data) < ln:
                data += conn.recv(ln - len(data))
            return bytes(x ^ mask[i % 4] for i, x in enumerate(data))

        def serve():
            conn, _ = self.srv.accept()
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = [line.split(b": ")[1] for line in req.split(b"\r\n") if line.lower().startswith(b"sec-websocket-key")][0]
            acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            msg = json.loads(read_frame(conn))
            for kind in self.script:
                if kind == "ping":
                    conn.sendall(frame(0x9, b"hi"))
                elif kind == "pong":
                    conn.sendall(frame(0xA, b"stray"))
                elif kind == "event":
                    conn.sendall(frame(0x1, json.dumps({"method": "Page.x"}).encode()))
                elif kind == "fragment":
                    body = json.dumps({"id": msg["id"], "result": {"v": "ok"}}).encode()
                    conn.sendall(frame(0x1, body[:5], fin=False) + frame(0x9, b"p") + frame(0x0, body[5:]))
                elif kind == "big":
                    conn.sendall(frame(0x1, json.dumps({"id": msg["id"], "result": {"v": "x" * 300000}}).encode()))
                elif kind == "reply":
                    conn.sendall(frame(0x1, json.dumps({"id": msg["id"], "result": {"v": 1}}).encode()))
                elif kind == "stall":
                    time.sleep(2)
            time.sleep(0.3)
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        self.addCleanup(self.srv.close)

    def connect(self, timeout=5):
        return self.cdp.CDP(f"ws://127.0.0.1:{self.port}/devtools/page/x", timeout=timeout)

    def test_pong_ping_event_and_fragments_are_handled(self):
        self.script = ["pong", "ping", "event", "fragment"]
        self.assertEqual(self.connect().call("A.b"), {"v": "ok"})

    def test_large_payload(self):
        self.script = ["big"]
        self.assertEqual(len(self.connect().call("A.b")["v"]), 300000)

    def test_timeout_becomes_cdp_error(self):
        self.script = ["stall"]
        with self.assertRaises(self.cdp.CDPError):
            self.connect(timeout=0.5).call("A.b")

    def test_refuses_non_loopback(self):
        with self.assertRaises(self.cdp.CDPError):
            self.cdp.CDP("ws://example.com:9222/x")

    def test_connection_refused_is_cdp_error(self):
        self.srv.close()
        with self.assertRaises(self.cdp.CDPError):
            self.connect()


class McpToolTests(Base):
    def test_tools_registered_and_errors_are_returned_not_raised(self):
        import squad_mcp
        names = {t["name"] for t in squad_mcp.TOOLS_SPEC}
        self.assertTrue({"submit_idle_task", "idle_task_status", "list_idle_tasks"} <= names)
        self.assertTrue(names == set(squad_mcp.TOOL_HANDLERS))
        out = squad_mcp.tool_idle_task_status({"task_id": "missing"})
        self.assertEqual(out["status"], "error")
        out = squad_mcp.tool_submit_idle_task({"workspace_dir": "/definitely/not/here", "title": "t", "instructions": "p"})
        self.assertEqual(out["status"], "error")
        self.assertEqual(squad_mcp.tool_submit_idle_task({"title": "t"})["status"], "error")
        self.assertIn("mode", squad_mcp.tool_submit_idle_task({"workspace_dir": "/tmp", "mode": "yolo"})["error"])
        self.assertEqual(squad_mcp.tool_idle_task_status({})["status"], "error")


if __name__ == "__main__":
    unittest.main()
