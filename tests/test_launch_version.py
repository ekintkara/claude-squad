#!/usr/bin/env python3
"""Launcher start checks: MCP server version handshake (SQUAD_STALE_POLICY) and list-only orphan report."""

import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("launch_squad_v", ROOT / "bin" / "launch_squad.py")
launch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launch)

HEAD = "abcdef123456"


class VerdictTests(unittest.TestCase):
    def test_match(self):
        self.assertEqual(launch.server_version_verdict(HEAD, f"squad-orchestrator 1.0.0+{HEAD}", "fail")[0], "ok")

    def test_dirty_only_warns_even_under_fail(self):
        level, msg = launch.server_version_verdict(HEAD, f"squad-orchestrator 1.0.0+{HEAD}-dirty", "fail")
        self.assertEqual(level, "warn")
        self.assertIn("-dirty", msg)

    def test_mismatch_warns_by_default_fails_under_fail(self):
        rep = "squad-orchestrator 1.0.0+0123456789ab"
        self.assertEqual(launch.server_version_verdict(HEAD, rep, "warn")[0], "warn")
        self.assertEqual(launch.server_version_verdict(HEAD, rep, "fail")[0], "fail")
        self.assertEqual(launch.server_version_verdict(HEAD, rep + "-dirty", "fail")[0], "fail")

    def test_serverinfo_form_and_short_head(self):
        self.assertEqual(launch.server_version_verdict(HEAD[:7], f"1.0.0+{HEAD}", "fail")[0], "ok")

    def test_not_comparable_is_ok(self):
        for head, rep in (("", f"x 1.0.0+{HEAD}"), (HEAD, ""), (HEAD, "x 1.0.0+h-0123456789ab"), (HEAD, "garbage")):
            self.assertEqual(launch.server_version_verdict(head, rep, "fail")[0], "ok", (head, rep))


class CheckServerVersionTests(unittest.TestCase):
    def _run(self, reported, policy):
        def fake_run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, stdout=reported + "\n", stderr="")

        git = subprocess.CompletedProcess([], 0, stdout=HEAD + "\n", stderr="")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(launch, "_git", return_value=git), \
                mock.patch.object(launch.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(launch.shutil, "which", return_value="/usr/bin/git"), \
                mock.patch.dict(os.environ, {"SQUAD_STALE_POLICY": policy}), \
                redirect_stdout(out), redirect_stderr(err):
            rc = launch.check_server_version("python3")
        return rc, out.getvalue(), err.getvalue()

    def test_fail_policy_blocks_launch_on_mismatch(self):
        rc, _, err = self._run("squad-orchestrator 1.0.0+0123456789ab", "fail")
        self.assertEqual(rc, 1)
        self.assertIn("SQUAD_STALE_POLICY=fail", err)

    def test_warn_policy_prints_one_line(self):
        rc, out, _ = self._run("squad-orchestrator 1.0.0+0123456789ab", "warn")
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_dirty_under_fail_still_launches(self):
        rc, out, _ = self._run(f"squad-orchestrator 1.0.0+{HEAD}-dirty", "fail")
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", out)

    def test_real_server_matches_this_checkout(self):
        # end to end against this repo's own server: never a base mismatch
        out = io.StringIO()
        with mock.patch.object(launch, "registered_server_script", return_value=ROOT / "server" / "squad_mcp.py"), \
                mock.patch.object(launch, "ORCH_ROOT", ROOT), \
                mock.patch.dict(os.environ, {"SQUAD_STALE_POLICY": "fail"}), redirect_stdout(out):
            self.assertEqual(launch.check_server_version(sys.executable), 0)


class RegisteredScriptTests(unittest.TestCase):
    def test_reads_claude_json(self):
        with tempfile.TemporaryDirectory() as d:
            cj = pathlib.Path(d) / ".claude.json"
            cj.write_text(json.dumps({"mcpServers": {"squad-orchestrator": {"command": "python3", "args": ["/opt/x/server/squad_mcp.py"]}}}))
            self.assertEqual(launch.registered_server_script(cj), pathlib.Path("/opt/x/server/squad_mcp.py"))

    def test_fallback_to_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            cj = pathlib.Path(d) / "missing.json"
            self.assertEqual(launch.registered_server_script(cj), launch.ORCH_ROOT / "server" / "squad_mcp.py")


class OrphanSummaryTests(unittest.TestCase):
    def test_none(self):
        self.assertEqual(launch.orphan_summary("squad_mcp.py processes: 3 running, 0 orphaned (parent session gone)\n"), "")
        self.assertEqual(launch.orphan_summary(""), "")

    def test_lists_orphans_in_one_line(self):
        out = ("squad_mcp.py processes: 2 running, 1 orphaned (parent session gone)\n"
               "  pid    1234  ppid       1  ORPHAN  workers 0  python3 squad_mcp.py\n"
               "  pid    5678  ppid    5600  live    workers 0  python3 squad_mcp.py\n"
               "Nothing killed. Re-run with --reap-orphans --yes to stop the orphaned servers (and their workers).\n")
        line = launch.orphan_summary(out)
        self.assertIn("1 orphaned", line)
        self.assertIn("1234", line)
        self.assertNotIn("5678", line)
        self.assertNotIn("\n", line)

    def test_list_only_never_passes_yes(self):
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="squad_mcp.py processes: 0 running, 0 orphaned\n", stderr="")

        with mock.patch.object(launch.subprocess, "run", side_effect=fake_run), redirect_stdout(io.StringIO()):
            launch.list_orphan_servers("python3")
        self.assertEqual(len(seen), 1)
        self.assertIn("--reap-orphans", seen[0])
        self.assertNotIn("--yes", seen[0])

    def test_listing_timeout_is_short_and_errors_are_swallowed(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

        with mock.patch.object(launch.subprocess, "run", side_effect=fake_run):
            self.assertEqual(launch.list_orphan_servers("python3"), "")
        self.assertLessEqual(seen["timeout"], 5)


class OrphanBackgroundTests(unittest.TestCase):
    def test_enabled_policy(self):
        with mock.patch.object(launch.os, "name", "posix"):
            self.assertTrue(launch.orphan_check_enabled({}))
            self.assertFalse(launch.orphan_check_enabled({"SQUAD_ORPHAN_CHECK": "0"}))
        with mock.patch.object(launch.os, "name", "nt"):
            self.assertFalse(launch.orphan_check_enabled({}))
            self.assertTrue(launch.orphan_check_enabled({"SQUAD_ORPHAN_CHECK": "1"}))

    def test_disabled_starts_nothing(self):
        with mock.patch.object(launch, "orphan_check_enabled", return_value=False), \
                mock.patch.object(launch, "list_orphan_servers") as lister:
            self.assertIsNone(launch.start_orphan_listing("python3"))
            self.assertEqual(launch.finish_orphan_listing(None), "")
        lister.assert_not_called()

    def test_background_result_is_printed(self):
        with mock.patch.object(launch, "orphan_check_enabled", return_value=True), \
                mock.patch.object(launch, "list_orphan_servers", return_value="1 orphaned squad_mcp.py server(s)"):
            t = launch.start_orphan_listing("python3")
            buf = io.StringIO()
            with redirect_stdout(buf):
                line = launch.finish_orphan_listing(t, wait=5)
        self.assertIn("1 orphaned", line)
        self.assertIn("1 orphaned", buf.getvalue())

    def test_slow_check_does_not_block_launch(self):
        import threading
        import time
        release = threading.Event()

        def slow(_py=None):
            release.wait(5)
            return "late"

        with mock.patch.object(launch, "orphan_check_enabled", return_value=True), \
                mock.patch.object(launch, "list_orphan_servers", side_effect=slow):
            t = launch.start_orphan_listing("python3")
            start = time.monotonic()
            buf = io.StringIO()
            with redirect_stdout(buf):
                line = launch.finish_orphan_listing(t, wait=0.1)
            elapsed = time.monotonic() - start
            release.set()
        self.assertEqual(line, "")
        self.assertEqual(buf.getvalue(), "")
        self.assertLess(elapsed, 2)


class StalePolicyDefaultTests(unittest.TestCase):
    def test_main_exports_warn_default(self):
        env = {k: v for k, v in os.environ.items() if k != "SQUAD_STALE_POLICY"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["claude-squad", "--no-auto-update", "--no-ui"]), \
                mock.patch.object(launch, "find_claude_bin", return_value="/bin/true"), \
                mock.patch.object(launch, "check_server_version", return_value=1), \
                redirect_stdout(io.StringIO()):
            rc = launch.main()
            self.assertEqual(rc, 1)  # stopped by the (mocked) version check before anything is launched
            self.assertEqual(os.environ.get("SQUAD_STALE_POLICY"), "warn")


if __name__ == "__main__":
    unittest.main()
