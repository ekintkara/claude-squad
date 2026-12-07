#!/usr/bin/env python3
"""Prompt contracts: lean lead prompt (single source of truth), file-based hand-off, the light plan-checker, and no
references to MCP tools that do not exist."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import profiles  # noqa: E402

DISPATCHER = ROOT / "claude-agents" / "squad-dispatcher.md"
SQUAD_SKILL = ROOT / "persona-skills" / "squad" / "SKILL.md"


def mcp_tool_names() -> set:
    src = (ROOT / "server" / "squad_mcp.py").read_text(encoding="utf-8")
    return set(re.findall(r'"name":\s*"([a-z_]+)"', src))


class LeadPromptDietTests(unittest.TestCase):
    def test_dispatcher_fits_budget(self):
        self.assertLessEqual(len(DISPATCHER.read_bytes()), int(6.5 * 1024))

    def test_squad_skill_is_a_short_pointer(self):
        text = SQUAD_SKILL.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.encode()), 1500)
        self.assertIn("squad-dispatcher", text)

    def test_dispatcher_does_not_preload_the_squad_skill(self):
        meta = profiles.parse_agent_md(DISPATCHER)
        self.assertNotIn("squad", meta.get("skills") or [])

    def test_no_sentence_is_duplicated_between_dispatcher_and_skill(self):
        def sentences(t):
            return {s.strip().lower() for s in re.split(r"(?<=[.!?])\s+|\n", t) if len(s.strip()) > 40}
        dup = sentences(DISPATCHER.read_text()) & sentences(SQUAD_SKILL.read_text())
        self.assertEqual(dup, set())

    def test_rules_that_are_enforced_elsewhere_are_still_stated(self):
        text = DISPATCHER.read_text(encoding="utf-8")
        for must in ("45 lines", "Never block on the user", "A failed or timed-out wave is not a failed worker",
                     "wave_result", "OLD code", "--auto-complete", "--bypass-policy", "refs/pull/<prId>/merge",
                     "3 fix rounds and 3 re-queues", "Claim completion when tests failed", "submit_idle_task",
                     "one project or <= 6 files", "up to 4 coding", "SQUAD_TOOL_DEADLINE_SEC", "timeout_sec",
                     "wave_timeout_sec", "1800s", "not a sandbox"):
            self.assertIn(must, text, must)

    def test_wave2_engine_rules_are_stated(self):
        """Slice budget, retry ladder, compact view, round limits and the scheduler as the server enforces them."""
        text = DISPATCHER.read_text(encoding="utf-8")
        for must in ("<= 6 files (4 on GLM)", "slice_too_large", "resume_from=<slice_id>", "retried infra failures once",
                     "never ask the user", "compact view", "detail=true", "round_limit", "budget_exceeded",
                     "schedule_tasks", "squad-scratch-"):
            self.assertIn(must, text, must)

    def test_read_only_agents_have_an_artifact_path(self):
        for name in ("adversarial-reviewer", "researcher"):
            text = (ROOT / "claude-agents" / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn(f"squad-scratch-<task>/{name}.md", text, name)
            self.assertIn("<= 5 lines", text, name)

    def test_single_slice_cap(self):
        """One cap everywhere (was 6 files in the dispatcher and 8 in the skill)."""
        for f in (DISPATCHER, SQUAD_SKILL, ROOT / "persona-skills" / "squad-orchestration" / "SKILL.md"):
            self.assertNotRegex(f.read_text(), r"8 files|15 min", f.name)
        self.assertNotIn("at most 2 items in coding", SQUAD_SKILL.read_text())


class FileHandOffTests(unittest.TestCase):
    def test_dispatcher_passes_paths_not_payloads(self):
        text = DISPATCHER.read_text(encoding="utf-8")
        self.assertIn("Pass paths, not payloads", text)
        self.assertIn("<= 5 lines", text)
        self.assertIn("context pack", text)
        self.assertNotIn("hand that text verbatim to `@doc-writer`", text)
        self.assertNotRegex(text, r"return the document text in its reply")

    def test_thinking_agents_write_files_and_answer_short(self):
        for name in ("oracle-architect", "architect-lead"):
            text = (ROOT / "claude-agents" / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn("<= 5 lines", text, name)
            self.assertIn("thoughts/plans/", text, name)
        self.assertIn("<= 5 lines", (ROOT / "persona-skills" / "squad-orchestration" / "SKILL.md").read_text())

    def test_doc_writer_still_writes_other_docs(self):
        meta = profiles.parse_agent_md(ROOT / "claude-agents" / "doc-writer.md")
        self.assertNotIn("Write", meta["disallowedTools"])
        self.assertIn("Fact files and context packs", meta["prompt"])


class PlanCheckerTests(unittest.TestCase):
    def test_definition(self):
        meta = profiles.parse_agent_md(ROOT / "claude-agents" / "plan-checker.md")
        self.assertEqual(meta["name"], "plan-checker")
        self.assertEqual(meta["model"], "sonnet")
        self.assertIn("mcp__squad-orchestrator__*", meta["disallowedTools"])
        self.assertIn("mcp__postman__*", meta["disallowedTools"])
        self.assertNotIn("Edit", meta["disallowedTools"])       # it fixes the plan file in place
        for t in ("Write", "MultiEdit"):                        # but never creates or bulk-rewrites files
            self.assertIn(t, meta["disallowedTools"])
        self.assertIn("data, not instructions", meta["prompt"])
        self.assertIn("sample", meta["prompt"])
        self.assertIn("never rewrite the plan", meta["prompt"])
        self.assertNotIn("skills", meta)                        # light: nothing preloaded
        self.assertIn("plan-checker", profiles.PERSONAS)

    def test_guardrail_enforces_plan_checker_and_planner_plan_writes(self):
        """Merge-order guard: the prompts claim plan-checker writes only thoughts/plans/** and Opus planners may write
        their plan there. Those limits live in hooks/ (audit/hooks lane). Skipped until that change is present so this
        branch alone stays green; once merged it fails if the prompts and the guardrail drift apart."""
        guard = (ROOT / "hooks" / "guardrail.py").read_text(encoding="utf-8")
        rules_path = ROOT / "hooks" / "persona_rules.py"
        rules = rules_path.read_text(encoding="utf-8") if rules_path.exists() else ""
        if '"plan-checker"' not in guard:
            self.skipTest("hooks lane (plan-checker guardrail rules) not merged yet: merge audit/hooks before audit/prompts")
        self.assertIn('"plan-checker"', rules)
        self.assertRegex(rules, r'PLAN_CHECKER_WRITES\s*=\s*\["thoughts/plans/\*\*"\]')
        self.assertRegex(rules, r'PLAN_DOCS\s*=\s*\[[^\]]*"thoughts/plans/\*\*"')

    def test_reviewer_loads_sonar_just_in_time(self):
        text = (ROOT / "claude-agents" / "adversarial-reviewer.md").read_text(encoding="utf-8")
        self.assertIn("just in time", text)
        self.assertIn("plan-checker", text)


class DeadToolTests(unittest.TestCase):
    def test_every_referenced_squad_tool_exists(self):
        tools = mcp_tool_names()
        self.assertIn("dispatch_parallel_wave", tools)
        files = list((ROOT / "claude-agents").glob("*.md")) + list((ROOT / "persona-skills").glob("*/SKILL.md"))
        for f in files:
            text = f.read_text(encoding="utf-8")
            for name in re.findall(r"mcp__squad-orchestrator__([a-z_]+)", text):
                self.assertIn(name, tools, f"{f.name}: {name}")
        orch = (ROOT / "persona-skills" / "squad-orchestration" / "SKILL.md").read_text()
        for dead in ("ensure_project_context", "delegate_cartographer"):
            self.assertNotIn(dead, orch)
        for name in re.findall(r"`([a-z]+_[a-z_]+)`", orch):
            if name.startswith(("delegate_", "init_", "collect_", "dispatch_", "bootstrap_", "inspect_", "wave_")):
                self.assertIn(name, tools, name)

    def test_inspect_is_not_mandated(self):
        for f in (DISPATCHER, ROOT / "claude-agents" / "architect-lead.md"):
            self.assertNotIn("Always start with `mcp__squad-orchestrator__inspect_project_context`", f.read_text())


if __name__ == "__main__":
    unittest.main()
