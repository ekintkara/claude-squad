#!/usr/bin/env python3
"""install.py hook wiring: guardrail matcher, async telemetry, sync SubagentStop reply cap, doctor test discovery."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import install  # noqa: E402

GUARD = "python3 /repo/hooks/guardrail.py"
TEL = "python3 /repo/hooks/telemetry_hook.py"


def _cmds(settings: dict, event: str) -> list[dict]:
    return [h for g in settings["hooks"].get(event, []) for h in g.get("hooks", [])]


class MergeHooksTest(unittest.TestCase):
    def test_fresh_install_registers_everything(self):
        s = install.merge_claude_hooks({}, GUARD, TEL)
        pre = s["hooks"]["PreToolUse"]
        guard = [g for g in pre if "guardrail.py" in g["hooks"][0]["command"]]
        self.assertEqual(len(guard), 1)
        self.assertIn("AskUserQuestion", guard[0]["matcher"].split("|"))
        stop = _cmds(s, "SubagentStop")
        self.assertEqual(len(stop), 2)
        tel = [h for h in stop if "--reply-cap" not in h["command"]]
        cap = [h for h in stop if "--reply-cap" in h["command"]]
        self.assertEqual(len(tel), 1)
        self.assertTrue(tel[0]["async"])
        self.assertEqual(len(cap), 1)
        self.assertEqual(cap[0]["command"], TEL + " --reply-cap")
        self.assertEqual(cap[0]["timeout"], 5)
        self.assertNotIn("async", cap[0])  # an async hook cannot block

    def test_idempotent(self):
        s = install.merge_claude_hooks({}, GUARD, TEL)
        s2 = install.merge_claude_hooks(s, GUARD, TEL)
        for ev, _ in install.TELEMETRY_EVENTS:
            n = 2 if ev == "SubagentStop" else 1
            tel = [h for h in _cmds(s2, ev) if "telemetry_hook.py" in h["command"]]
            self.assertEqual(len(tel), n, ev)
        self.assertEqual(len([h for h in _cmds(s2, "PreToolUse") if "guardrail.py" in h["command"]]), 1)

    def test_existing_entries_refreshed(self):
        old = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit|Write|MultiEdit|NotebookEdit|Read|Bash", "hooks": [{"type": "command", "command": "py old/guardrail.py", "timeout": 10}]},
                    {"matcher": "*", "hooks": [{"type": "command", "command": "py old/telemetry_hook.py", "async": True, "timeout": 10}]},
                ],
                "SubagentStop": [
                    {"hooks": [{"type": "command", "command": "py old/telemetry_hook.py", "async": True, "timeout": 10}]},
                    {"hooks": [{"type": "command", "command": "py old/telemetry_hook.py --reply-cap", "async": True, "timeout": 30}]},
                ],
                "Stop": [{"hooks": [{"type": "command", "command": "other-tool"}]}],
            }
        }
        s = install.merge_claude_hooks(old, GUARD, TEL)
        guard = s["hooks"]["PreToolUse"][0]
        self.assertEqual(guard["matcher"], install.GUARD_MATCHER)
        self.assertEqual(guard["hooks"][0]["command"], GUARD)
        stop = _cmds(s, "SubagentStop")
        self.assertEqual([h["command"] for h in stop], [TEL, TEL + " --reply-cap"])
        self.assertNotIn("async", stop[1])
        self.assertEqual(stop[1]["timeout"], 5)
        # foreign hooks are kept
        self.assertIn("other-tool", [h["command"] for h in _cmds(s, "Stop")])

    def test_reply_cap_entry_not_mistaken_for_telemetry(self):
        only_cap = {"hooks": {"SubagentStop": [{"hooks": [{"type": "command", "command": TEL + " --reply-cap", "timeout": 5}]}]}}
        s = install.merge_claude_hooks(only_cap, GUARD, TEL)
        cmds = [h["command"] for h in _cmds(s, "SubagentStop")]
        self.assertEqual(sorted(cmds), sorted([TEL, TEL + " --reply-cap"]))


class DoctorDiscoveryTest(unittest.TestCase):
    def test_glob_includes_new_suites_and_skips_labelled(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("test_usage.py", "test_engine_x.py", "test_server2_y.py", "test_future.py", "helper.py"):
                (pathlib.Path(d) / n).write_text("")
            names = [p.name for p in install.discover_extra_tests(pathlib.Path(d))]
        self.assertEqual(names, ["test_engine_x.py", "test_future.py", "test_server2_y.py"])

    def test_repo_suites_discovered(self):
        names = {p.name for p in install.discover_extra_tests(REPO / "tests")}
        self.assertIn("test_install_hooks.py", names)
        self.assertTrue(any(n.startswith("test_engine_") for n in names))
        self.assertTrue(names.isdisjoint(install.LABELLED_TESTS))


if __name__ == "__main__":
    unittest.main()
