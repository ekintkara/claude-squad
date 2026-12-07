#!/usr/bin/env python3
"""Dashboard / session lifecycle: registry liveness, token-guarded controls, idle exit, tab reuse, --ui-stop."""

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

_TMP = tempfile.mkdtemp(prefix="squad-lifecycle-test-")
os.environ["SQUAD_TELEMETRY_DIR"] = _TMP
for _m in ("telemetry", "lifecycle", "ui_server"):
    sys.modules.pop(_m, None)
import telemetry  # noqa: E402
import lifecycle  # noqa: E402
import ui_server  # noqa: E402

SLEEP_CODE = "import time; time.sleep(120)"


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


def tmpdir(tc: unittest.TestCase, prefix: str) -> Path:
    d = Path(tempfile.mkdtemp(prefix=prefix))
    tc.addCleanup(shutil.rmtree, d, True)
    return d


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Sleeper:
    """A child process to stand in for a session; always reaped."""

    def __init__(self, tc: unittest.TestCase, script: Path | None = None):
        args = [sys.executable, str(script)] if script else [sys.executable, "-c", SLEEP_CODE]
        self.p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tc.addCleanup(self.stop)
        for _ in range(50):   # wait until the command line is visible (fork -> exec)
            if (script and "launch_squad" in lifecycle.proc_command(self.p.pid)) or (not script and "sleep" in lifecycle.proc_command(self.p.pid)):
                break
            time.sleep(0.05)

    @property
    def pid(self) -> int:
        return self.p.pid

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(timeout=10)


class RegistryBase(unittest.TestCase):
    def setUp(self):
        self.sdir = tmpdir(self, "squad-sessions-")
        self._orig = telemetry.SESSIONS_DIR
        telemetry.SESSIONS_DIR = self.sdir
        self.addCleanup(setattr, telemetry, "SESSIONS_DIR", self._orig)

    def register(self, pid: int, start_time="auto", repo="/tmp/proj") -> Path:
        rec = {"pid": pid, "repo": Path(repo).name, "repo_path": repo, "persona": "squad-dispatcher", "started": time.time()}
        if start_time == "auto":
            rec["start_time"] = lifecycle.proc_start_time(pid)
        elif start_time is not None:
            rec["start_time"] = start_time
        f = self.sdir / f"{pid}.json"
        f.write_text(json.dumps(rec), encoding="utf-8")
        return f


class RegistryLiveness(RegistryBase):
    def test_start_time_known_for_self(self):
        self.assertTrue(lifecycle.proc_start_time(os.getpid()))
        self.assertEqual(lifecycle.proc_start_time(os.getpid()), lifecycle.proc_start_time(os.getpid()))

    def test_register_session_records_start_time(self):
        telemetry.register_session("/tmp/some-repo", "squad-dispatcher")
        rec = json.loads((self.sdir / f"{os.getpid()}.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["start_time"], lifecycle.proc_start_time(os.getpid()))
        self.assertEqual([r["pid"] for r in lifecycle.read_sessions()], [os.getpid()])

    def test_pid_reuse_is_not_alive(self):
        s = Sleeper(self)
        good = self.register(s.pid)
        self.assertEqual([r["pid"] for r in lifecycle.read_sessions()], [s.pid])
        good.unlink()
        reused = self.register(s.pid, start_time="ps:Thu Jan  1 00:00:00 1970")   # same pid, different process
        self.assertFalse(lifecycle.record_alive(json.loads(reused.read_text())))
        self.assertEqual(lifecycle.read_sessions(), [])
        self.assertFalse(reused.exists(), "recycled-pid record must be pruned")

    def test_pid_only_fallback_and_dead_pid(self):
        s = Sleeper(self)
        self.register(s.pid, start_time=None)          # older record without start time
        self.assertEqual(len(lifecycle.read_sessions()), 1)
        s.stop()
        self.assertEqual(lifecycle.read_sessions(), [])
        self.assertEqual(list(self.sdir.glob("*.json")), [])

    def test_start_time_independent_of_tz(self):
        """Registered under one TZ, checked under another (DST change, launchd/cron env): must still match."""
        code = f"import sys; sys.path.insert(0, {str(ROOT / 'server')!r}); import lifecycle; print(lifecycle.proc_start_time({os.getpid()}))"
        seen = set()
        for tz in ("UTC", "Asia/Tokyo", "America/New_York", "Europe/Istanbul"):
            out = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, TZ=tz), capture_output=True, text=True, timeout=30)
            seen.add(out.stdout.strip())
        self.assertEqual(seen, {lifecycle.proc_start_time(os.getpid())})

    def test_ui_server_uses_verified_liveness(self):
        s = Sleeper(self)
        self.register(s.pid, start_time="proc:1")
        self.assertEqual(ui_server.read_sessions(), [])


class CloseSession(RegistryBase):
    def test_refuses_unregistered_pid(self):
        s = Sleeper(self)
        ok, msg = lifecycle.close_session(s.pid)
        self.assertFalse(ok)
        self.assertIn("not a registered", msg)
        self.assertIsNone(s.p.poll(), "an unregistered process must never be touched")
        self.assertFalse(lifecycle.close_session(os.getpid())[0])
        self.assertFalse(lifecycle.close_session("abc")[0])

    def test_refuses_non_session_command(self):
        s = Sleeper(self)   # registered, alive, but the command is not claude / launch_squad
        self.register(s.pid)
        ok, msg = lifecycle.close_session(s.pid)
        self.assertFalse(ok)
        self.assertIn("does not look like", msg)
        self.assertIsNone(s.p.poll())

    def test_refuses_record_without_start_time_unless_forced(self):
        d = tmpdir(self, "squad-fake-launcher-")
        script = d / "launch_squad.py"
        script.write_text(SLEEP_CODE + "\n", encoding="utf-8")
        s = Sleeper(self, script)
        f = self.register(s.pid, start_time=None)   # older launcher: pid-only, could be a recycled pid
        ok, msg = lifecycle.close_session(s.pid)
        self.assertFalse(ok)
        self.assertIn("no start time", msg)
        self.assertIsNone(s.p.poll())
        ok, msg = lifecycle.close_session(s.pid, force=True)
        self.assertTrue(ok, msg)
        s.p.wait(timeout=10)
        self.assertFalse(f.exists())

    def test_session_command_match_is_strict(self):
        yes = [["claude", "--resume"], ["/opt/x/claude.app/Contents/MacOS/claude", "-p"], ["C:\\Tools\\claude.exe"],
               ["/usr/bin/python3", "-u", "/a/bin/launch_squad.py"], ["node", "/n/@anthropic-ai/claude-code/cli.js"],
               ["node.exe", "C:\\npm\\claude.cmd"]]
        no = [["node", "/x/claude-code-router/cli.js"], ["vim", "launch_squad_notes.txt"], ["vim", "/x/claude"],
              ["/usr/bin/python3", "-c", "launch_squad"], ["bash", "-c", "claude"], []]
        for argv in yes:
            self.assertTrue(lifecycle.argv_looks_like_session(argv), argv)
        for argv in no:
            self.assertFalse(lifecycle.argv_looks_like_session(argv), argv)
        self.assertFalse(lifecycle.command_looks_like_session("node /x/claude-code-router/cli.js"))

    def test_refuses_start_time_mismatch(self):
        killed = []
        s = Sleeper(self)
        self.register(s.pid, start_time="ps:Thu Jan  1 00:00:00 1970")
        ok, _ = lifecycle.close_session(s.pid, terminate=lambda pid: killed.append(pid) or True)
        self.assertFalse(ok)
        self.assertEqual(killed, [])
        self.assertIsNone(s.p.poll())

    def test_closes_verified_session(self):
        d = tmpdir(self, "squad-fake-launcher-")
        script = d / "launch_squad.py"
        script.write_text(SLEEP_CODE + "\n", encoding="utf-8")
        s = Sleeper(self, script)
        f = self.register(s.pid)
        ok, msg = lifecycle.close_session(s.pid)
        self.assertTrue(ok, msg)
        self.assertIsNotNone(s.p.wait(timeout=10))
        self.assertFalse(f.exists())

    def test_cli_close_all_requires_yes(self):
        d = tmpdir(self, "squad-fake-launcher-")
        script = d / "launch_squad.py"
        script.write_text(SLEEP_CODE + "\n", encoding="utf-8")
        s = Sleeper(self, script)
        self.register(s.pid)
        self.assertEqual(lifecycle.cli_close("all", yes=False), 2)
        self.assertIsNone(s.p.poll())
        self.assertEqual(lifecycle.cli_close("all", yes=True), 0)
        s.p.wait(timeout=10)


class TokenControls(RegistryBase):
    def setUp(self):
        super().setUp()
        self.srv = ui_server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def test_page_embeds_token(self):
        code, body = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(ui_server.TOKEN.encode(), body)
        self.assertNotIn(ui_server.TOKEN_PLACEHOLDER, body)
        self.assertEqual(json.loads(self.req("GET", "/api/token")[1])["token"], ui_server.TOKEN)
        self.assertEqual(self.req("GET", "/api/token", headers={"Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.req("GET", "/", headers={"Host": "evil.example"})[0], 403)

    def test_missing_or_bad_token_403(self):
        self.assertEqual(self.req("POST", "/api/shutdown", {})[0], 403)
        self.assertEqual(self.req("POST", "/api/shutdown", {}, {"X-Squad-Token": "nope"})[0], 403)
        self.assertEqual(self.req("POST", "/api/sessions/close", {"pid": 1})[0], 403)

    def test_bad_origin_or_host_403(self):
        tok = {"X-Squad-Token": ui_server.TOKEN}
        self.assertEqual(self.req("POST", "/api/shutdown", {}, dict(tok, Origin="http://evil.example"))[0], 403)
        self.assertEqual(self.req("POST", "/api/shutdown", {}, dict(tok, Origin="http://localhost:1"))[0], 403)
        self.assertEqual(self.req("POST", "/api/shutdown", {}, dict(tok, Host="evil.example"))[0], 403)
        self.assertTrue(self.thread.is_alive())

    def test_close_unregistered_pid_refused(self):
        s = Sleeper(self)
        code, body = self.req("POST", "/api/sessions/close", {"pid": s.pid}, {"X-Squad-Token": ui_server.TOKEN})
        self.assertEqual(code, 404)
        self.assertFalse(json.loads(body)["ok"])
        self.assertIsNone(s.p.poll())

    def test_good_token_shutdown_200(self):
        origin = f"http://127.0.0.1:{self.port}"
        code, body = self.req("POST", "/api/shutdown", {}, {"X-Squad-Token": ui_server.TOKEN, "Origin": origin})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive(), "serve_forever must return after /api/shutdown")

    def test_request_shutdown_checks_server_pid(self):
        self.assertFalse(lifecycle.request_shutdown(self.port, os.getpid() + 999999))   # another dashboard on that port
        self.assertTrue(self.thread.is_alive())
        self.assertTrue(lifecycle.request_shutdown(self.port, os.getpid()))
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def test_probe_is_not_a_client(self):
        ui_server.CLIENTS.last = 0.0
        self.req("GET", "/api/sessions", headers={"X-Squad-Probe": "1"})
        self.assertEqual(ui_server.CLIENTS.last, 0.0)
        self.req("GET", "/api/sessions")
        self.assertGreater(ui_server.CLIENTS.last, 0.0)


class FakeHttpd:
    def __init__(self):
        self.stopped = False

    def shutdown(self):
        self.stopped = True


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class IdleExit(unittest.TestCase):
    def run_watch(self, sessions, exit_when_idle, max_idle, client_touch=None, limit=10_000):
        clk = Clock()
        clients = ui_server.ClientTracker(clock=clk)
        httpd = FakeHttpd()
        steps = {"n": 0}

        def sleep(s):
            steps["n"] += 1
            if steps["n"] > limit:
                raise RuntimeError("idle_watch did not stop")
            clk.sleep(s)
            if client_touch and client_touch(clk.t):
                clients.touch()

        start = clk.t
        reason = ui_server.idle_watch(httpd, exit_when_idle, grace=90, idle_exit=20, max_idle=max_idle, poll=5,
                                      clock=clk, sleep=sleep, sessions=lambda: sessions(clk.t), clients=clients)
        return reason, clk.t - start, httpd.stopped

    def test_launcher_server_exits_after_last_session(self):
        reason, took, stopped = self.run_watch(lambda t: [] if t > 1200 else [{"pid": 1}], True, 0)
        self.assertTrue(stopped)
        self.assertIn("no live claude-squad session", reason)
        self.assertTrue(200 <= took <= 230, took)

    def test_launcher_server_respects_start_grace(self):
        reason, took, _ = self.run_watch(lambda t: [], True, 0)
        self.assertTrue(110 <= took <= 120, took)   # 90 s grace + 20 s idle

    def test_manual_server_stops_after_max_idle(self):
        reason, took, stopped = self.run_watch(lambda t: [], False, 1800)
        self.assertTrue(stopped)
        self.assertIn("no dashboard client", reason)
        self.assertTrue(1800 <= took <= 1810, took)

    def test_manual_server_kept_alive_by_client(self):
        reason, took, _ = self.run_watch(lambda t: [], False, 300, client_touch=lambda t: t < 2000)
        self.assertTrue(took >= 1000 + 300 - 10, took)   # clients until t=2000, then 300 s more

    def test_live_session_blocks_max_idle(self):
        reason, took, _ = self.run_watch(lambda t: [{"pid": 1}] if t < 5000 else [], False, 300)
        self.assertTrue(took >= 5000 - 1000 + 300 - 10, took)

    def test_idle_check_zero_disables(self):
        self.assertEqual(ui_server.idle_check(10**6, 0, False, 0, 0, exit_when_idle=False, grace=90, idle_exit=20, max_idle=0), "")

    def test_env_timeouts_parsed(self):
        env = dict(os.environ, SQUAD_UI_MAX_IDLE_SEC="7", SQUAD_UI_IDLE_EXIT="3")
        out = subprocess.run([sys.executable, "-c", "import ui_server as u; print(u.MAX_IDLE_SEC, u.IDLE_EXIT_AFTER_SEC)"],
                             cwd=str(ROOT / "server"), env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.split(), ["7.0", "3.0"])


class OpenIfNoClient(unittest.TestCase):
    def test_opens_when_no_tab_reconnects(self):
        clk = Clock()
        opened = []
        res = ui_server.open_if_no_client("http://x/", 5, clients=ui_server.ClientTracker(clock=clk), opener=opened.append, sleep=clk.sleep)
        self.assertTrue(res)
        self.assertEqual(opened, ["http://x/"])

    def test_skips_when_old_tab_reconnects(self):
        clk = Clock()
        tr = ui_server.ClientTracker(clock=clk)
        opened = []

        def sleep(s):
            clk.sleep(s / 2)
            tr.touch()    # the old tab's poll arrives within the window
            clk.sleep(s / 2)

        self.assertFalse(ui_server.open_if_no_client("http://x/", 5, clients=tr, opener=opened.append, sleep=sleep))
        self.assertEqual(opened, [])

    def test_earlier_activity_does_not_count(self):
        clk = Clock()
        tr = ui_server.ClientTracker(clock=clk)
        tr.touch()
        clk.sleep(1)
        opened = []
        self.assertTrue(ui_server.open_if_no_client("http://x/", 5, clients=tr, opener=opened.append, sleep=clk.sleep))

    def test_launcher_passes_flag(self):
        sys.path.insert(0, str(ROOT / "bin"))
        import launch_squad

        self.assertIn("--open-if-no-client", launch_squad.ui_start_cmd(False))
        self.assertIn("--exit-when-idle", launch_squad.ui_start_cmd(False))
        self.assertNotIn("--open-if-no-client", launch_squad.ui_start_cmd(True))   # --ui opens the page itself
        cmd = launch_squad.ui_start_cmd(False)
        self.assertEqual(int(cmd[cmd.index("--port") + 1]), launch_squad.ui_port())   # --ui-stop reads the real port


class UiStop(unittest.TestCase):
    def test_find_matches_only_this_checkout(self):
        here = str(lifecycle.UI_SCRIPT)
        other = "/elsewhere/checkout/server/ui_server.py"
        procs = [
            (101, f"/usr/bin/python3 {here} --no-open --exit-when-idle"),
            (102, "python3 server/ui_server.py --no-open --port 18775"),
            (103, f"python3 {other} --port 9000"),
            (104, f"vim {here}"),
            (105, "python3 server/ui_server.py --port 9100"),
        ]
        cwds = {102: str(lifecycle.ORCH_ROOT), 105: "/elsewhere/checkout"}
        found = lifecycle.find_ui_servers(procs=procs, cwd_of=lambda pid: cwds.get(pid, ""))
        self.assertEqual([(f["pid"], f["port"]) for f in found], [(101, int(os.environ.get("SQUAD_UI_PORT", "8765"))), (102, 18775)])

    def test_stop_falls_back_to_terminate(self):
        terminated, alive = [], {7: True}
        out = lifecycle.stop_ui_servers([{"pid": 7, "port": 1, "cmd": ""}], shutdown=lambda port, pid: False,
                                        terminate=lambda pid: terminated.append(pid) or True, alive=lambda pid: alive[pid], wait=0)
        self.assertEqual(terminated, [7])
        self.assertEqual(out[0]["how"], "terminated")

    def test_real_server_found_and_stopped(self):
        port = free_port()
        env = dict(os.environ, SQUAD_TELEMETRY_DIR=_TMP, SQUAD_UI_START_GRACE="600")
        p = subprocess.Popen([sys.executable, str(lifecycle.UI_SCRIPT), "--no-open", "--port", str(port)], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(timeout=10)))
        for _ in range(100):
            if ui_server.port_in_use(port):
                break
            time.sleep(0.05)
        found = [s for s in lifecycle.find_ui_servers() if s["pid"] == p.pid]
        self.assertEqual(len(found), 1, lifecycle.find_ui_servers())
        self.assertEqual(found[0]["port"], port)
        out = lifecycle.stop_ui_servers(found, alive=lambda pid: p.poll() is None)   # our own child stays a zombie until reaped
        self.assertEqual(out[0]["how"], "shutdown")
        self.assertIsNotNone(p.wait(timeout=10))


if __name__ == "__main__":
    unittest.main()
