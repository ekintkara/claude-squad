#!/usr/bin/env python3
"""Worker chat transcript parser + /api/worker-chat and /vendor routes. Temp dirs only; no network, no LLM."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="wchat-tele-"))

import worker_chat as wc  # noqa: E402
import ui_server  # noqa: E402


def J(o) -> str:
    return json.dumps(o)


OPENCODE = [
    "--- opencode worker start 10:00:00 persona=implementer timeout=900s",
    J({"type": "step_start", "part": {"type": "step-start"}}),
    J({"type": "reasoning", "part": {"type": "reasoning", "text": "thinking about it"}}),
    J({"type": "text", "part": {"type": "text", "text": "Hel"}}),
    J({"type": "text", "part": {"type": "text", "text": "lo"}}),
    J({"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": {
        "status": "completed", "input": {"command": "ls -la"}, "output": "file.txt", "metadata": {"exit": 0}}}}),
    J({"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": {
        "status": "completed", "input": {"command": "false"}, "output": "boom", "metadata": {"exit": 1}}}}),
    J({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop", "tokens": {"input": 1, "output": 2}}}),
    "[stderr] INFO something on stderr",
]
CODEX = [
    "--- worker start 10:00:00 persona=implementer timeout=900s",
    J({"type": "thread.started", "thread_id": "t1"}),
    J({"type": "turn.started"}),
    J({"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "pytest", "status": "in_progress"}}),
    J({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "pytest",
                                          "aggregated_output": "1 passed", "exit_code": 0, "status": "completed"}}),
    J({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "all done"}}),
    J({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}),
]
CLAUDE = [
    "--- worker start 10:00:00 persona=implementer timeout=900s",
    J({"type": "result", "subtype": "success", "is_error": False, "result": "claude says hi", "num_turns": 3, "session_id": "s"}),
]
GEMINI_PRETTY = ["--- worker start 10:00:00 persona=implementer timeout=900s"] + json.dumps(
    {"response": "gemini answer", "stats": {"models": {}}}, indent=2).splitlines()


def write_log(root: Path, slug: str, slice_id: str, lines, age: float = 0.0) -> Path:
    d = root / ".ai" / "specs" / slug
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{slice_id}.log"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if age:
        t = time.time() - age
        os.utime(f, (t, t))
    return f


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wchat-")).resolve()
        self.repo = self.tmp / "demo-repo"
        self.repo.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run1(self, lines, task="demo-task", **kw):
        write_log(self.repo, "demo-task", "s1", lines, kw.get("age", 0.0))
        res = wc.read_runs(str(self.repo), task, kw.get("tail", 400))
        self.assertTrue(res["found"])
        return res["runs"][0]

    def test_opencode(self):
        r = self.run1(OPENCODE)
        self.assertEqual(r["engine"], "opencode")
        kinds = [i["kind"] for i in r["items"]]
        self.assertEqual(kinds, ["marker", "reasoning", "assistant", "tool", "tool_result", "tool", "tool_result", "stderr"])
        asst = [i for i in r["items"] if i["kind"] == "assistant"][0]
        self.assertEqual(asst["text"], "Hel\nlo")  # complete text parts are separated, only deltas glue
        res = [i for i in r["items"] if i["kind"] == "tool_result"]
        self.assertEqual([x["status"] for x in res], ["ok", "fail"])
        self.assertEqual(r["items"][3]["tool"], "bash")
        self.assertEqual(r["items"][3]["text"], "ls -la")
        self.assertTrue(r["ended"])
        self.assertFalse(r["running"])
        self.assertEqual(r["slice"], "s1")
        self.assertEqual(r["file"], ".ai/specs/demo-task/s1.log")

    def test_codex(self):
        r = self.run1(CODEX)
        self.assertEqual(r["engine"], "codex")
        self.assertEqual([i["kind"] for i in r["items"]], ["marker", "tool", "tool_result", "assistant"])
        self.assertEqual(r["items"][2]["status"], "ok")
        self.assertTrue(r["ended"])

    def test_claude_and_gemini(self):
        r = self.run1(CLAUDE)
        self.assertEqual(r["engine"], "claude")
        self.assertEqual(r["items"][-1], {"i": 1, "kind": "assistant", "text": "claude says hi", "tool": None, "status": None})
        r = self.run1(GEMINI_PRETTY)
        self.assertEqual(r["engine"], "gemini")
        self.assertEqual(r["items"][-1]["text"], "gemini answer")

    def test_unknown_line_is_system_truncated(self):
        r = self.run1(["--- worker start 1", "x" * 2000])
        self.assertEqual(r["items"][-1]["kind"], "system")
        self.assertLessEqual(len(r["items"][-1]["text"]), 603)
        self.assertEqual(r["engine"], "unknown")

    def test_delta_merge(self):
        lines = ["--- worker start 1"] + [J({"type": "text", "part": {"type": "text", "text": "x" * 3000}})] * 2
        r = self.run1(lines)
        self.assertEqual(len([i for i in r["items"] if i["kind"] == "assistant"]), 1)
        self.assertLessEqual(len(r["items"][-1]["text"]), 4003)

    def test_redaction(self):
        key = "sk-" + "a1B2c3D4" * 4
        r = self.run1(["--- worker start 1", J({"type": "text", "part": {"type": "text", "text": f"key {key} end"}}),
                       f"[stderr] token {key}"])
        blob = json.dumps(r)
        self.assertNotIn(key, blob)
        self.assertIn("REDACTED", blob)

    def test_running_vs_ended(self):
        r = self.run1(["--- worker start 1", J({"type": "text", "part": {"type": "text", "text": "hi"}})])
        self.assertTrue(r["running"])
        self.assertFalse(r["ended"])
        r = self.run1(["--- worker start 1", J({"type": "text", "part": {"type": "text", "text": "hi"}})], age=600)
        self.assertFalse(r["running"])
        r = self.run1(["--- worker start 1", "--- worker timed out after 5s"])
        self.assertTrue(r["ended"])
        self.assertFalse(r["running"])

    def test_tail_cap(self):
        lines = ["--- worker start 1"] + [f"line {n}" for n in range(50)]
        r = self.run1(lines, tail=5)
        self.assertEqual(len(r["items"]), 5)
        self.assertEqual(r["items"][-1]["text"], "line 49")
        self.assertEqual(r["items"][-1]["i"], 50)

    def test_prefix_match_and_sort(self):
        write_log(self.repo, "demo-task-2", "b", ["--- worker start 1"], age=100)
        write_log(self.repo, "demo-task", "a", ["--- worker start 1"], age=10)
        res = wc.read_runs(str(self.repo), "demo-task-2-extra")
        self.assertEqual([r["slug"] for r in res["runs"]], ["demo-task-2", "demo-task"])  # task startswith dir: both match
        res = wc.read_runs(str(self.repo), "demo-task-3")
        self.assertEqual([r["slug"] for r in res["runs"]], ["demo-task"])
        res = wc.read_runs(str(self.repo), "demo-task")
        self.assertEqual([r["slice"] for r in res["runs"]], ["b", "a"])

    def test_short_task_does_not_match_unrelated(self):
        write_log(self.repo, "abc-task", "s1", ["--- worker start 1"])
        for t in ("a", "ab", "abc", "demo", "abc-t"):
            self.assertFalse(wc.read_runs(str(self.repo), t)["found"], t)
        self.assertTrue(wc.read_runs(str(self.repo), "abc-task")["found"])
        self.assertTrue(wc.read_runs(str(self.repo), "abc-task-more")["found"])
        self.assertFalse(wc.read_runs(str(self.repo), "abc-taskette")["found"])  # prefix must end on a separator

    def test_bak_dir_not_merged(self):
        write_log(self.repo, "add-login-form.bak", "s1", ["--- worker start 1"])
        write_log(self.repo, "add-login-form", "s2", ["--- worker start 1"])
        write_log(self.repo, "add-login-form--s3", "s3", ["--- worker start 1"])
        write_log(self.repo, "add-login-form-v2", "s4", ["--- worker start 1"])
        res = wc.read_runs(str(self.repo), "add-login-form")
        self.assertEqual(sorted(r["slug"] for r in res["runs"]), ["add-login-form", "add-login-form--s3", "add-login-form-v2"])
        self.assertFalse(wc._slug_matches("add-login-form.bak", "add-login-form"))
        self.assertFalse(wc._slug_matches("add-login-form-.x", "add-login-form"))
        self.assertTrue(wc._slug_matches("add-login-form", "add-login-form"))

    def test_item_cap_and_absolute_index(self):
        n = wc.MAX_ITEMS + 50
        r = self.run1(["--- worker start 1"] + [f"line {k}" for k in range(n)], tail=3)
        self.assertEqual([i["text"] for i in r["items"]], [f"line {k}" for k in range(n - 3, n)])
        self.assertEqual(r["items"][-1]["i"], n)

    def test_persona_from_marker(self):
        r = self.run1(["--- worker start 10:00:00 persona=qa-engineer timeout=9s", "x"])
        self.assertEqual(r["persona"], "qa-engineer")

    def test_start_only_running_window(self):
        r = self.run1(["--- worker start 10:00:00 persona=implementer timeout=900s"], age=600)
        self.assertTrue(r["running"])
        r = self.run1(["--- worker start 10:00:00 persona=implementer timeout=900s"], age=1000)
        self.assertFalse(r["running"])

    def test_bare_close_lines_bounded(self):
        t0 = time.time()
        r = self.run1(["--- worker start 1", "{"] + ["}"] * 20000)
        self.assertLess(time.time() - t0, 3.0)
        self.assertTrue(r["items"])

    def test_retry_resets_ended(self):
        r = self.run1(["--- opencode worker start 1 persona=x timeout=5s", "--- opencode worker timed out after 5s",
                       "--- opencode worker start 2 persona=x timeout=5s",
                       J({"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": {"input": {"command": "ls"}}}})])
        self.assertFalse(r["ended"])
        self.assertTrue(r["running"])
        r = self.run1(["--- worker start 1", "--- worker timed out after 5s", "--- worker start 2",
                       J({"type": "result", "num_turns": 1, "result": "ok"})])
        self.assertTrue(r["ended"])
        self.assertEqual(r["engine"], "claude")   # engine follows the latest start marker

    def test_parse_cache_by_mtime_size(self):
        f = write_log(self.repo, "demo-task", "s1", ["--- worker start 1", "one"])
        a = wc.read_runs(str(self.repo), "demo-task")["runs"][0]["items"]
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("two\n")
        b = wc.read_runs(str(self.repo), "demo-task")["runs"][0]["items"]
        self.assertEqual(len(b), len(a) + 1)

    def test_nested_braces_not_quadratic(self):
        lines = ["--- worker start 1", "{"] + [f'"k{n}": {{' if n % 2 == 0 else "}," for n in range(3000)] + ["}"]
        t0 = time.time()
        r = self.run1(lines)
        self.assertLess(time.time() - t0, 3.0)
        self.assertTrue(r["items"])

    def test_big_file_tail(self):
        f = write_log(self.repo, "demo-task", "big", ["--- worker start 1"])
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(("y" * 99 + "\n") * (9 * 10000))
            fh.write("LAST\n")
        res = wc.read_runs(str(self.repo), "demo-task")
        self.assertTrue(res["runs"][0]["size"] > wc.MAX_FILE_BYTES)
        self.assertEqual(res["runs"][0]["items"][-1]["text"], "LAST")

    def test_traversal_rejected(self):
        write_log(self.repo, "demo-task", "s1", ["--- worker start 1"])
        for bad in ("../x", "a/b", "..", ".", "", "a b", "x" * 121, "demo-task\x00"):
            self.assertEqual(wc.read_runs(str(self.repo), bad), {"found": False, "runs": []}, bad)
        for bad in ("relative/path", str(self.tmp / "missing"), ""):
            self.assertFalse(wc.read_runs(bad, "demo-task")["found"], bad)

    @unittest.skipIf(os.name == "nt", "symlinks")
    def test_symlinks_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "evil.log").write_text("secret line\n")
        d = self.repo / ".ai" / "specs" / "demo-task"
        d.mkdir(parents=True)
        os.symlink(outside / "evil.log", d / "evil.log")
        os.symlink(outside, self.repo / ".ai" / "specs" / "demo-link")
        res = wc.read_runs(str(self.repo), "demo")
        self.assertFalse(res["found"])


@unittest.skipUnless(shutil.which("git"), "git missing")
class WorktreeTests(unittest.TestCase):
    def test_linked_worktree_logs_found(self):
        tmp = Path(tempfile.mkdtemp(prefix="wchat-git-")).resolve()
        try:
            main = tmp / "demo-repo"
            main.mkdir()
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

            def git(*a, cwd=main):
                subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True)

            git("init", "-q")
            (main / "f.txt").write_text("x")
            git("add", ".")
            git("commit", "-q", "-m", "init")
            wt = tmp / "demo-wt"
            git("worktree", "add", "-q", "-b", "feat", str(wt))
            write_log(wt, "demo-task", "wtslice", ["--- worker start 1"])
            write_log(main, "demo-task", "mainslice", ["--- worker start 1"], age=50)
            for base in (main, wt):  # asking from either checkout sees both
                res = wc.read_runs(str(base), "demo-task")
                self.assertEqual(sorted(r["slice"] for r in res["runs"]), ["mainslice", "wtslice"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="wchat-http-")).resolve()
        cls.repo = cls.tmp / "demo-repo"
        cls.repo.mkdir()
        write_log(cls.repo, "demo-task", "s1", OPENCODE)
        ui_server.telemetry.EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        cls._events_backup = ui_server.telemetry.EVENTS_FILE.read_bytes() if ui_server.telemetry.EVENTS_FILE.exists() else None
        with open(ui_server.telemetry.EVENTS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": 1, "type": "chat", "repo": "demo-repo", "repo_path": str(cls.repo)}) + "\n")
        cls.vendor = ui_server.VENDOR_DIR
        cls.made = not cls.vendor.exists()
        cls.vendor.mkdir(exist_ok=True)
        cls.files = {"zz_test.js": "var a=1;", "zz_test.css": "a{}", "zz_test.map": "{}", "ZZ_TEST.LICENSE": "MIT"}
        for n, c in cls.files.items():
            (cls.vendor / n).write_text(c)
        cls.srv = ui_server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for n in cls.files:
            (cls.vendor / n).unlink(missing_ok=True)
        if cls.made:
            shutil.rmtree(cls.vendor, ignore_errors=True)
        ef = ui_server.telemetry.EVENTS_FILE
        if cls._events_backup is None:
            ef.unlink(missing_ok=True)
        else:
            ef.write_bytes(cls._events_backup)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path, headers=None):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
            r = urllib.request.urlopen(req, timeout=10)
            return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            e.close()
            return e.code, e.headers, body

    def test_worker_chat_ok(self):
        from urllib.parse import quote
        st, h, body = self.get(f"/api/worker-chat?repo_path={quote(str(self.repo))}&task=demo-task&tail=3")
        self.assertEqual(st, 200)
        self.assertEqual(h["Cache-Control"], "no-store")
        d = json.loads(body)
        self.assertTrue(d["found"])
        self.assertEqual(len(d["runs"][0]["items"]), 3)

    def test_worker_chat_not_found_and_bad(self):
        from urllib.parse import quote
        st, _, body = self.get(f"/api/worker-chat?repo_path={quote(str(self.repo))}&task=nothing")
        self.assertEqual((st, json.loads(body)["found"]), (200, False))
        for q in ("task=demo-task", f"repo_path={quote(str(self.repo))}", f"repo_path={quote(str(self.repo))}&task=../x",
                  "repo_path=rel&task=demo-task", f"repo_path={quote(str(self.tmp / 'nope'))}&task=demo-task"):
            self.assertEqual(self.get("/api/worker-chat?" + q)[0], 400, q)

    def test_worker_chat_rejects_rebinding_and_unknown_repo(self):
        from urllib.parse import quote
        q = f"/api/worker-chat?repo_path={quote(str(self.repo))}&task=demo-task"
        self.assertEqual(self.get(q)[0], 200)
        self.assertEqual(self.get(q, {"Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.get(q, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.get(q, {"Host": "localhost:8765", "Origin": "http://localhost:8765"})[0], 200)
        self.assertEqual(self.get("/api/sessions", {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.get("/api/history", {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.get("/events", {"Host": "evil.example"})[0], 403)
        other = self.tmp / "other-repo"   # exists, has logs, but never appeared in telemetry
        other.mkdir()
        write_log(other, "demo-task", "s1", OPENCODE)
        st, _, _ = self.get(f"/api/worker-chat?repo_path={quote(str(other))}&task=demo-task")
        self.assertEqual(st, 403)

    def test_vendor(self):
        st, h, body = self.get("/vendor/zz_test.js")
        self.assertEqual((st, body), (200, b"var a=1;"))
        self.assertTrue(h["Content-Type"].startswith("application/javascript"))
        self.assertTrue(self.get("/vendor/zz_test.css")[1]["Content-Type"].startswith("text/css"))
        self.assertTrue(self.get("/vendor/ZZ_TEST.LICENSE")[1]["Content-Type"].startswith("text/plain"))
        self.assertEqual(self.get("/vendor/missing.js")[0], 404)
        self.assertEqual(self.get("/vendor/zz_test.exe")[0], 404)
        self.assertEqual(self.get("/vendor/..%2Findex.html")[0], 404)
        self.assertEqual(self.get("/vendor/../index.html")[0], 404)
        self.assertEqual(self.get("/vendor/a%20b.js")[0], 404)


if __name__ == "__main__":
    unittest.main()
