#!/usr/bin/env python3
"""G6b: silence watchdog. A silent, idle worker is killed as 'stalled'; output, log growth or CPU work keep it alive."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="engine-wd-tele-"))

import squad_mcp as sm  # noqa: E402

TMP = Path(tempfile.gettempdir())


class EnvSilence:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        self.old = os.environ.get("SQUAD_WORKER_SILENCE_SEC")
        if self.value is None:
            os.environ.pop("SQUAD_WORKER_SILENCE_SEC", None)
        else:
            os.environ["SQUAD_WORKER_SILENCE_SEC"] = str(self.value)

    def __exit__(self, *a):
        if self.old is None:
            os.environ.pop("SQUAD_WORKER_SILENCE_SEC", None)
        else:
            os.environ["SQUAD_WORKER_SILENCE_SEC"] = self.old


@unittest.skipIf(os.name == "nt", "watchdog CPU probe is POSIX only")
class WatchdogTests(unittest.TestCase):
    def test_silent_idle_worker_is_stalled(self):
        with EnvSilence(1.5):
            t0 = time.time()
            res = sm._run_worker_subprocess_impl(["sh", "-c", "echo started; sleep 60"], TMP, "core-implementer", timeout_sec=60)
        self.assertEqual(res["returncode"], 124)
        self.assertTrue(res.get("stalled"))
        self.assertIn("stalled", res["stderr"])
        self.assertIn("started", res["stdout"])
        self.assertLess(time.time() - t0, 15)

    def test_chatty_worker_is_not_stalled(self):
        with EnvSilence(1.0):
            res = sm._run_worker_subprocess_impl(["sh", "-c", "for i in 1 2 3 4 5 6; do echo $i; sleep 0.5; done"], TMP,
                                                 "core-implementer", timeout_sec=30)
        self.assertEqual(res["returncode"], 0)
        self.assertFalse(res.get("stalled"))

    def test_cpu_busy_silent_worker_is_not_stalled(self):
        busy = "import time\nt=time.time()\nwhile time.time()-t<4.5: pass\n"
        with EnvSilence(2.0):
            res = sm._run_worker_subprocess_impl([sys.executable, "-c", busy], TMP, "core-implementer", timeout_sec=30)
        self.assertEqual(res["returncode"], 0, res.get("stderr"))

    def test_log_file_growth_keeps_worker_alive(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "w.log")
            script = 'for i in 1 2 3 4 5 6 7 8; do echo x >> "$1"; sleep 0.4; done'
            with EnvSilence(1.2):
                res = sm._run_worker_subprocess_impl(["sh", "-c", script, "--log-file", log], TMP, "core-implementer", timeout_sec=30)
        self.assertEqual(res["returncode"], 0, res.get("stderr"))

    def test_log_file_appearing_late_counts_as_life(self):
        # the log does not exist at the first polls; it is created once, then stays quiet until the worker exits
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "w.log")
            script = 'sleep 1.2; echo x > "$1"; sleep 1.5'
            with EnvSilence(2.0):
                res = sm._run_worker_subprocess_impl(["sh", "-c", script, "--log-file", log], TMP, "core-implementer", timeout_sec=30)
        self.assertEqual(res["returncode"], 0, res.get("stderr"))
        self.assertFalse(res.get("stalled"))

    def test_timeout_still_wins_over_silence(self):
        with EnvSilence(30):
            res = sm._run_worker_subprocess_impl(["sh", "-c", "sleep 60"], TMP, "core-implementer", timeout_sec=2)
        self.assertEqual(res["returncode"], 124)
        self.assertFalse(res.get("stalled"))
        self.assertIn("timed out", res["stderr"])

    def test_opencode_path_stalls_too(self):
        with EnvSilence(1.5):
            res = sm._run_opencode_with_gemini_failover_impl(["sh", "-c", "sleep 60"], ["true"], TMP, "core-implementer", "s", {},
                                                             timeout_sec=60)
        self.assertEqual(res["returncode"], 124)
        self.assertTrue(res.get("stalled"))
        self.assertFalse(res["failover_used"])
        sm._note_glm_ok()

    def test_limits(self):
        with EnvSilence(None):
            self.assertEqual(sm._silence_limit(["opencode", "run"]), sm.WORKER_SILENCE_DEFAULT_SEC)
            self.assertEqual(sm._silence_limit(["/x/agy", "-p", "x"]), sm.AGY_SILENCE_FLOOR_SEC)
        with EnvSilence(0):
            self.assertEqual(sm._silence_limit(["opencode"]), 0)
        with EnvSilence(42):
            self.assertEqual(sm._silence_limit(["/x/agy"]), 42)   # explicit value wins over the agy floor

    def test_cputime_parser(self):
        self.assertAlmostEqual(sm._parse_cputime("0:01.50"), 1.5)
        self.assertEqual(sm._parse_cputime("01:02:03"), 3723)
        self.assertEqual(sm._parse_cputime("2-00:00:01"), 172801)
        self.assertIsNotNone(sm._group_cpu_sec(os.getpgrp()))


if __name__ == "__main__":
    unittest.main()
