#!/usr/bin/env python3
"""Wave robustness: a hung worker tree must not block the tool call; parallel slices in one worktree must not revert each other."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="wave-tele-"))

import squad_mcp as sm  # noqa: E402


class TimeoutTests(unittest.TestCase):
    def tearDown(self):
        sm._set_deadline(None)

    def test_grandchild_holding_pipe_does_not_hang(self):
        # parent exits-never; a grandchild inherits the pipes and sleeps: subprocess.run(timeout) used to block on it
        cmd = ["sh", "-c", "sleep 60 & sleep 60"]
        t0 = time.time()
        res = sm._run_worker_subprocess_impl(cmd, Path(tempfile.gettempdir()), "core-implementer", timeout_sec=2)
        self.assertEqual(res["returncode"], 124)
        self.assertLess(time.time() - t0, 15)

    def test_deadline_caps_worker_and_skips_when_exhausted(self):
        sm._set_deadline(time.time() + 3 + sm._MIN_WORKER_SEC)
        self.assertLessEqual(sm._cap_timeout(900), 3 + sm._MIN_WORKER_SEC)
        sm._set_deadline(time.time() + 1)
        res = sm._run_worker_subprocess_impl(["sh", "-c", "sleep 30"], Path(tempfile.gettempdir()), "core-implementer", timeout_sec=900)
        self.assertEqual(res["returncode"], 124)
        self.assertIn("deadline", res["stderr"])


class SiblingScopeTests(unittest.TestCase):
    def test_sibling_files_are_not_reverted(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, check=True)
            run("git", "init", "-q")
            run("git", "config", "user.email", "t@t")
            run("git", "config", "user.name", "t")
            (repo / "a").mkdir()
            (repo / "b").mkdir()
            (repo / "a" / "x.py").write_text("1")
            (repo / "b" / "y.py").write_text("1")
            run("git", "add", "-A")
            run("git", "commit", "-qm", "i")
            before = sm.git_changed_paths(repo)
            (repo / "b" / "y.py").write_text("sibling edit")  # sibling slice's work
            (repo / "a" / "x.py").write_text("own edit")
            viol = sm.enforce_post_run_scope(repo, before, "core-implementer", "t--a",
                                             sibling_allowed=["b/**"], own_allowed=["a/**"])
            self.assertEqual(viol, [])
            self.assertEqual((repo / "b" / "y.py").read_text(), "sibling edit")


if __name__ == "__main__":
    unittest.main()
