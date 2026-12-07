#!/usr/bin/env python3
"""MCP server concurrency + wave result robustness. Fake workers and fake tool handlers only: no network, no LLM."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="mcp-conc-tele-"))

import squad_mcp as sm  # noqa: E402


class Server:
    """serve_stdio on real pipes, newline-delimited JSON."""

    def __init__(self):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self.to_server = os.fdopen(w_in, "wb")
        self.from_server = os.fdopen(r_out, "rb")
        self.q: "queue.Queue[dict]" = queue.Queue()
        self.raw: list[bytes] = []
        self._srv_in = os.fdopen(r_in, "rb")
        self._srv_out = os.fdopen(w_out, "wb")
        self.thread = threading.Thread(target=sm.serve_stdio, args=(self._srv_in, self._srv_out), daemon=True)
        self.thread.start()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.from_server:
            self.raw.append(line)
            self.q.put(json.loads(line))   # raises (-> test hangs/fails) when two frames interleave

    def send(self, obj):
        self.to_server.write(json.dumps(obj).encode() + b"\n")
        self.to_server.flush()

    def get(self, timeout=10):
        return self.q.get(timeout=timeout)

    def close(self):
        self.to_server.close()
        self.thread.join(timeout=20)
        self._srv_out.close()
        self.from_server.close()
        self._srv_in.close()


def call(i, name, args=None, token=None):
    p = {"name": name, "arguments": args or {}}
    if token is not None:
        p["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": p}


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(sm.TOOL_HANDLERS), sm.MAX_CONCURRENT_CALLS, sm.CLIENT_IDLE_LIMIT_SEC, sm.PROGRESS_INTERVAL_SEC)
        self.release = threading.Event()
        self.ran: list[str] = []

        def slow(args):
            self.ran.append(f"slow{args.get('n', '')}")
            self.release.wait(15)
            return {"ok": "slow", "n": args.get("n")}

        def fast(args):
            self.ran.append("fast")
            return {"ok": "fast"}

        sm.TOOL_HANDLERS.update({"t_slow": slow, "t_fast": fast})

    def tearDown(self):
        self.release.set()
        sm.TOOL_HANDLERS.clear()
        sm.TOOL_HANDLERS.update(self.saved[0])
        sm.MAX_CONCURRENT_CALLS, sm.CLIENT_IDLE_LIMIT_SEC, sm.PROGRESS_INTERVAL_SEC = self.saved[1:]

    def test_slow_tool_does_not_block_ping_or_other_tool(self):
        s = Server()
        s.send(call(1, "t_slow"))
        time.sleep(0.2)
        s.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        s.send(call(3, "t_fast"))
        got = {s.get()["id"], s.get()["id"]}
        self.assertEqual(got, {2, 3})                     # both answered while call 1 is still running
        self.assertTrue(s.q.empty())
        self.release.set()
        self.assertEqual(s.get()["id"], 1)
        s.close()

    def test_frames_not_interleaved_under_load(self):
        sm.TOOL_HANDLERS["t_big"] = lambda a: {"blob": "x" * 200000, "n": a["n"]}
        s = Server()
        for i in range(20):
            s.send(call(100 + i, "t_big", {"n": i}))
        ids = sorted(s.get()["id"] for _ in range(20))
        self.assertEqual(ids, list(range(100, 120)))
        for line in s.raw:                                 # every line is one complete JSON document
            json.loads(line)
        s.close()

    def test_progress_notifications_only_with_token(self):
        sm.PROGRESS_INTERVAL_SEC = 0.2
        s = Server()
        s.send(call(1, "t_slow", token="tok1"))
        s.send(call(2, "t_slow", {"n": 2}))                # no token: no progress frames for it
        note = s.get()
        self.assertEqual(note["method"], "notifications/progress")
        self.assertEqual(note["params"]["progressToken"], "tok1")
        time.sleep(0.5)
        self.release.set()
        msgs = [note]
        while len(msgs) < 6 and not (sum(1 for m in msgs if "id" in m) == 2):
            msgs.append(s.get())
        for m in msgs:
            if m.get("method") == "notifications/progress":
                self.assertEqual(m["params"]["progressToken"], "tok1")
        s.close()

    def test_cancelled_queued_request_is_never_run(self):
        sm.MAX_CONCURRENT_CALLS = 1
        s = Server()
        s.send(call(1, "t_slow", {"n": 1}))
        time.sleep(0.2)
        s.send(call(2, "t_slow", {"n": 2}))                # queued behind call 1
        s.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
        time.sleep(0.2)
        self.release.set()
        self.assertEqual(s.get()["id"], 1)
        s.close()
        self.assertEqual(self.ran, ["slow1"])
        self.assertTrue(s.q.empty())                       # no answer for the cancelled request

    def test_request_older_than_client_limit_is_not_started(self):
        sm.MAX_CONCURRENT_CALLS = 1
        sm.CLIENT_IDLE_LIMIT_SEC = 0.4
        s = Server()
        s.send(call(1, "t_slow", {"n": 1}))
        time.sleep(0.1)
        s.send(call(2, "t_slow", {"n": 2}))
        time.sleep(0.7)
        self.release.set()
        r = {m["id"]: m for m in (s.get(), s.get())}
        s.close()
        self.assertIn("error", r[2])
        self.assertIn("queue", r[2]["error"]["message"])
        self.assertEqual(self.ran, ["slow1"])

    def test_deadline_counts_from_when_request_was_read(self):
        seen = {}
        sm.TOOL_HANDLERS["t_dl"] = lambda a: seen.update(rem=sm._remaining_sec()) or {}
        sm.handle_rpc(call(1, "t_dl"), received_ts=time.time() - 400)
        self.assertLess(seen["rem"], sm.TOOL_DEADLINE_SEC - 390)
        self.assertGreater(seen["rem"], sm.TOOL_DEADLINE_SEC - 420)


def _git_repo(d: str) -> Path:
    repo = Path(d)
    run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    for sub in ("a", "b", "zz"):
        (repo / sub).mkdir()
        (repo / sub / "f.py").write_text("1")
    run("git", "add", "-A")
    run("git", "commit", "-qm", "i")
    return repo


def _ok_stdout(summary="done"):
    return json.dumps({"status": "completed", "summary": summary, "changed_files": []})


class WaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(self.tmp.name)
        self.orig = sm.run_worker_subprocess
        self.addCleanup(lambda: setattr(sm, "run_worker_subprocess", self.orig))
        self.addCleanup(self.tmp.cleanup)

    def wave_args(self, slug="t1", slices=None, **kw):
        slices = slices or [
            {"slice_id": "sa", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x", "engine": "gemini"},
            {"slice_id": "sb", "persona": "core-implementer", "allowed_paths": ["b/**"], "instruction": "x", "engine": "gemini"},
        ]
        return {"workspace_dir": str(self.repo), "task_slug": slug, "plan_markdown": "# plan", "slices": slices, **kw}

    def test_shared_worktree_keeps_sibling_files_and_reverts_strays_per_slice(self):
        a_done, b_edited = threading.Event(), threading.Event()

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=900, extra_env=None, **kw):
            cwd = Path(cwd)
            if task_slug.endswith("--sa"):
                (cwd / "a" / "f.py").write_text("A edit")
                (cwd / "zz" / "stray_a.py").write_text("stray")   # claimed by nobody
                b_edited.wait(10)                               # B has edited its file while A is still running
            else:
                time.sleep(0.2)
                (cwd / "b" / "f.py").write_text("B edit")
                b_edited.set()
                a_done.wait(10)                                 # A finishes (post-run audit) before B writes its stray
                (cwd / "zz" / "stray_b.py").write_text("stray")
            return {"returncode": 0, "stdout": _ok_stdout(), "stderr": "", "duration_sec": 0.1}

        sm.run_worker_subprocess = fake
        # release B once A's slice call returned: wrap the single-slice runner
        orig_slice = sm._run_single_slice

        def wrapped(*a, **kw):
            try:
                return orig_slice(*a, **kw)
            finally:
                if a[1]["slice_id"] == "sa":
                    a_done.set()

        sm._run_single_slice = wrapped
        self.addCleanup(lambda: setattr(sm, "_run_single_slice", orig_slice))
        out = sm.tool_dispatch_parallel_wave(self.wave_args())
        res = {r["slice_id"]: r for r in out["results"]}
        self.assertEqual((self.repo / "b" / "f.py").read_text(), "B edit")       # sibling's work kept by A's audit
        self.assertEqual((self.repo / "a" / "f.py").read_text(), "A edit")       # and A's by B's
        self.assertFalse((self.repo / "zz" / "stray_a.py").exists())              # unclaimed files are reverted ...
        self.assertFalse((self.repo / "zz" / "stray_b.py").exists())
        self.assertEqual([v.split(":")[0] for v in res["sa"]["scope_violations_reverted"]], ["zz/stray_a.py"])   # ... per slice
        self.assertEqual([v.split(":")[0] for v in res["sb"]["scope_violations_reverted"]], ["zz/stray_b.py"])
        self.assertEqual(res["sa"]["touched_files"], ["a/f.py"])
        self.assertEqual(res["sb"]["touched_files"], ["b/f.py"])
        self.assertEqual(res["sa"]["foreign_touched"], [])

    def test_timeout_result_shape_and_file_always_written(self):
        step = json.dumps({"type": "step_start", "part": {"type": "step-start"}})

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=900, extra_env=None, **kw):
            (Path(cwd) / "a" / "f.py").write_text("half done")
            return {"returncode": 124, "stdout": step + "\n" + "x" * 3000, "stderr": "Worker timed out after 5s.", "duration_sec": 5}

        sm.run_worker_subprocess = fake
        out = sm.tool_dispatch_parallel_wave(self.wave_args(slices=[
            {"slice_id": "sa", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x", "engine": "gemini"}]))
        r = out["results"][0]
        self.assertEqual(r["output"]["status"], "timeout")
        self.assertNotIn("step_start", json.dumps(r["output"]["summary"]))
        self.assertLessEqual(len(r["output"]["stdout_tail"]), 1500)
        self.assertIn("timed out", r["error"])
        self.assertIn("a/f.py", r["disk_state"]["git_status"])
        self.assertIn("a/f.py", r["disk_state"]["git_diff_stat"])
        self.assertEqual(out["status"], "partial_issues")
        self.assertEqual(out["timed_out_slices"], ["sa"])
        on_disk = json.loads((self.repo / ".ai/specs/t1/02-parallel-wave.json").read_text())
        self.assertEqual(on_disk["results"][0]["output"]["status"], "timeout")

    def test_crashing_worker_still_writes_result_file(self):
        def fake(*a, **kw):
            raise RuntimeError("boom")

        sm.run_worker_subprocess = fake
        out = sm.tool_dispatch_parallel_wave(self.wave_args(slug="t2"))
        self.assertTrue((self.repo / ".ai/specs/t2/02-parallel-wave.json").is_file())
        self.assertEqual({r["returncode"] for r in out["results"]}, {1})
        self.assertIn("boom", out["results"][0]["error"])

    def test_wave_result_tool_running_lost_and_final(self):
        gate, started = threading.Event(), threading.Event()

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=900, extra_env=None, **kw):
            started.set()
            gate.wait(15)
            return {"returncode": 0, "stdout": _ok_stdout(), "stderr": "", "duration_sec": 0.1}

        sm.run_worker_subprocess = fake
        args = self.wave_args(slug="t3", slices=[
            {"slice_id": "sa", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x", "engine": "gemini"}])
        holder = {}
        t = threading.Thread(target=lambda: holder.update(out=sm.tool_dispatch_parallel_wave(args)))
        t.start()
        self.assertTrue(started.wait(10))
        q = {"workspace_dir": str(self.repo), "task_slug": "t3"}
        live = sm.tool_wave_result(q)
        self.assertEqual(live["status"], "running")
        self.assertIn("sa", live["wave"]["slices"])
        # stale heartbeat -> lost
        sp = self.repo / ".ai/specs/t3/02-wave-status.json"
        st = json.loads(sp.read_text())
        st["updated_at"] = time.time() - 1000
        sp.write_text(json.dumps(st))
        self.assertEqual(sm.tool_wave_result(q)["status"], "lost")
        gate.set()
        t.join(20)
        final = sm.tool_wave_result(q)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["results"][0]["slice_id"], "sa")
        self.assertEqual(sm.tool_wave_result({**q, "task_slug": "never"})["status"], "none")

    def test_same_slug_waves_are_serialized_different_slugs_overlap(self):
        active = {"n": 0, "max": 0}
        lock = threading.Lock()

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=900, extra_env=None, **kw):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.4)
            with lock:
                active["n"] -= 1
            return {"returncode": 0, "stdout": _ok_stdout(), "stderr": "", "duration_sec": 0.4}

        sm.run_worker_subprocess = fake

        def one(slug, path):
            return sm.tool_dispatch_parallel_wave(self.wave_args(slug=slug, slices=[
                {"slice_id": "s", "persona": "core-implementer", "allowed_paths": [path], "instruction": "x", "engine": "gemini"}]))

        ts = [threading.Thread(target=one, args=("same", "a/**")) for _ in range(2)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(active["max"], 1)
        active["max"] = 0
        ts = [threading.Thread(target=one, args=("x1", "a/**")), threading.Thread(target=one, args=("x2", "b/**"))]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(active["max"], 2)

    def test_slice_timeout_and_log_streaming(self):
        seen = {}

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=900, extra_env=None, **kw):
            seen["timeout"] = timeout_sec
            return {"returncode": 0, "stdout": _ok_stdout(), "stderr": "", "duration_sec": 0.1}

        sm.run_worker_subprocess = fake
        sm.tool_dispatch_parallel_wave(self.wave_args(slug="t5", slices=[
            {"slice_id": "sa", "persona": "core-implementer", "allowed_paths": ["a/**"], "instruction": "x", "engine": "gemini", "timeout_sec": 333}]))
        self.assertEqual(seen["timeout"], 333)
        # the real worker runner streams into the slice log as lines arrive
        log = sm._SliceLog(self.repo / "w.log")
        sm._DL.slice_log = log
        try:
            res = sm._run_worker_subprocess_impl(["sh", "-c", "echo one; echo two 1>&2"], self.repo, "core-implementer", timeout_sec=20)
        finally:
            sm._DL.slice_log = None
            log.close()
        text = (self.repo / "w.log").read_text()
        self.assertIn("one", text)
        self.assertIn("[stderr] two", text)
        self.assertEqual(res["returncode"], 0)
        self.assertIn("one", res["stdout"])


class ExtractJsonTests(unittest.TestCase):
    def test_step_start_ignored_and_last_text_part_preferred(self):
        ev = lambda t, **k: json.dumps({"type": t, **k})
        raw = "\n".join([
            ev("step_start", part={"type": "step-start"}),
            ev("text", part={"text": json.dumps({"status": "draft"})}),
            ev("step_finish", part={"tokens": {}}),
            ev("step_start", part={"type": "step-start"}),
            ev("text", part={"text": "final:\n" + json.dumps({"status": "completed", "summary": "ok"})}),
        ])
        self.assertEqual(sm.extract_json_object(raw)["status"], "completed")
        only_noise = ev("step_start", part={"type": "step-start"})
        out = sm.extract_json_object(only_noise)
        self.assertEqual(set(out), {"raw_output"})

    def test_glm_timeout_counter_alerts_from_second_timeout(self):
        sm._note_glm_ok()
        self.assertEqual(sm._note_glm_timeout(Path(tempfile.gettempdir()), "core-implementer", "s", 900), "")
        self.assertIn("timeout", sm._note_glm_timeout(Path(tempfile.gettempdir()), "core-implementer", "s", 900))
        sm._note_glm_ok()
        self.assertEqual(sm._note_glm_timeout(Path(tempfile.gettempdir()), "core-implementer", "s", 900), "")
        sm._note_glm_ok()


if __name__ == "__main__":
    unittest.main()
