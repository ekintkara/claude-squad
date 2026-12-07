#!/usr/bin/env python3
"""G9 regression: concurrent dispatch_parallel_wave calls must not queue behind each other on the server, and every
call must get progress notifications while it runs. Real serve_stdio over pipes, fake fast workers."""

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

os.environ["SQUAD_PROGRESS_INTERVAL_SEC"] = "0.3"   # small heartbeat interval for the test (read at import)
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="engine-conc-tele-"))

import squad_mcp as sm  # noqa: E402

INTERVAL = float(os.environ["SQUAD_PROGRESS_INTERVAL_SEC"])


class Server:
    def __init__(self):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self.to_server = os.fdopen(w_in, "wb")
        self.from_server = os.fdopen(r_out, "rb")
        self.q: "queue.Queue[tuple[float, dict]]" = queue.Queue()
        self._srv_in = os.fdopen(r_in, "rb")
        self._srv_out = os.fdopen(w_out, "wb")
        self.thread = threading.Thread(target=sm.serve_stdio, args=(self._srv_in, self._srv_out), daemon=True)
        self.thread.start()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.from_server:
            self.q.put((time.time(), json.loads(line)))

    def send(self, obj):
        self.to_server.write(json.dumps(obj).encode() + b"\n")
        self.to_server.flush()

    def close(self):
        self.to_server.close()
        self.thread.join(timeout=30)
        self._srv_out.close()
        self.from_server.close()
        self._srv_in.close()


class ConcurrentWavesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
        run("git", "init", "-q")
        run("git", "config", "user.email", "t@t")
        run("git", "config", "user.name", "t")
        for sub in ("a", "b", "c"):
            (Path(d) / sub).mkdir()
            (Path(d) / sub / "f.py").write_text("1")
        run("git", "add", "-A")
        run("git", "commit", "-qm", "i")
        self.saved = (sm.run_worker_subprocess, sm.PROGRESS_INTERVAL_SEC)
        sm.PROGRESS_INTERVAL_SEC = INTERVAL
        self.starts: dict[str, float] = {}

        def fake(cmd, cwd, persona="", task_slug="", timeout_sec=0, extra_env=None, **kw):
            self.starts[task_slug.split("--")[0]] = time.time()
            time.sleep(2.0)   # long enough for several heartbeats
            return {"returncode": 0, "stdout": json.dumps({"status": "completed", "summary": "ok"}), "stderr": "", "duration_sec": 2.0}

        sm.run_worker_subprocess = fake

    def tearDown(self):
        sm.run_worker_subprocess, sm.PROGRESS_INTERVAL_SEC = self.saved
        self.tmp.cleanup()

    def test_three_waves_start_together_and_each_gets_heartbeats(self):
        s = Server()
        sent: dict[int, float] = {}
        for i, sub in enumerate(("a", "b", "c"), start=1):
            sent[i] = time.time()
            s.send({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
                "name": "dispatch_parallel_wave", "_meta": {"progressToken": f"tok{i}"},
                "arguments": {"workspace_dir": self.tmp.name, "task_slug": f"w{i}", "plan_markdown": "# p",
                              "slices": [{"slice_id": "s", "persona": "core-implementer", "allowed_paths": [f"{sub}/**"],
                                          "instruction": "x", "engine": "gemini"}]}}})
        first_progress: dict[str, float] = {}
        answers: dict[int, dict] = {}
        deadline = time.time() + 30
        while len(answers) < 3 and time.time() < deadline:
            ts, m = s.q.get(timeout=30)
            if m.get("method") == "notifications/progress":
                first_progress.setdefault(m["params"]["progressToken"], ts)
            elif "id" in m:
                answers[m["id"]] = m
        s.close()

        self.assertEqual(set(answers), {1, 2, 3})
        for m in answers.values():
            body = json.loads(m["result"]["content"][0]["text"])
            self.assertEqual(body["status"], "completed", body)
        self.assertEqual(set(self.starts), {"w1", "w2", "w3"})
        self.assertLess(max(self.starts.values()) - min(self.starts.values()), 5.0)   # no head-of-line blocking
        for i in (1, 2, 3):
            tok = f"tok{i}"
            self.assertIn(tok, first_progress, f"no heartbeat for request {i}")
            self.assertLess(first_progress[tok] - sent[i], INTERVAL + 1.0)              # within the configured interval


if __name__ == "__main__":
    unittest.main()
