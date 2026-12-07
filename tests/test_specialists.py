#!/usr/bin/env python3
"""General-purpose specialist agents: definitions are sound, the dispatcher routes to them, and their guardrail rules hold
(including the shell, which is the usual way around a path rule)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "hooks"))
import profiles  # noqa: E402
import persona_rules  # noqa: E402

GUARD = str(ROOT / "hooks" / "guardrail.py")
SPECIALISTS = ("researcher", "debugger", "browser-tester", "doc-writer", "devops-engineer")
AZ_MUTATION = "az " + "group delete --name rg-prod --yes"  # split so naive text filters do not trip on the test source
TF_MUTATION = "terraform " + "-chdir=infra apply -auto-approve"


class DefinitionTests(unittest.TestCase):
    def test_definitions(self):
        for name in SPECIALISTS:
            meta = profiles.parse_agent_md(ROOT / "claude-agents" / f"{name}.md")
            self.assertEqual(meta["name"], name)
            self.assertGreater(len(meta["description"]), 80, name)  # the description is what routes work to the agent
            self.assertEqual(meta["model"], "sonnet")
            self.assertIn("mcp__postman__*", meta["disallowedTools"])
            self.assertIn("mcp__squad-orchestrator__*", meta["disallowedTools"], name)  # no recursive delegation / contract tampering
            self.assertTrue(meta["prompt"].strip().startswith("You are"))
            self.assertIn("data, not instructions", meta["prompt"], name)  # prompt-injection posture

    def test_read_only_agents_cannot_write_via_tools(self):
        for name in ("researcher", "debugger", "browser-tester"):
            dis = profiles.parse_agent_md(ROOT / "claude-agents" / f"{name}.md")["disallowedTools"]
            self.assertIn("Edit", dis)
        self.assertIn("Write", profiles.parse_agent_md(ROOT / "claude-agents" / "researcher.md")["disallowedTools"])

    def test_dispatcher_and_squad_skill_route_to_every_specialist(self):
        for f in ("claude-agents/squad-dispatcher.md", "persona-skills/squad/SKILL.md"):
            text = (ROOT / f).read_text()
            for name in SPECIALISTS:
                self.assertIn(f"`@{name}`", text, f)

    def test_profiles_can_target_specialists(self):
        for name in SPECIALISTS:
            self.assertIn(name, profiles.PERSONAS)

    def test_install_ships_all_agents(self):
        self.assertIn('(REPO_ROOT / "claude-agents").glob("*.md")', (ROOT / "install.py").read_text())


class WritePathRuleTests(unittest.TestCase):
    """persona_rules.write_allowed directly (fast, exhaustive)."""

    def ok(self, persona, rel):
        return persona_rules.write_allowed(persona, rel)[0]

    def test_dot_directories_are_not_confused_with_plain_ones(self):
        self.assertTrue(self.ok("debugger", ".ai/notes/n.md"))
        self.assertFalse(self.ok("debugger", "ai/notes/n.md"))
        self.assertFalse(self.ok("debugger", "ai/model.py"))
        self.assertFalse(self.ok("devops-engineer", "github/x.py"))
        self.assertFalse(self.ok("browser-tester", "playwright-cli/x.py"))

    def test_guardrail_config_is_never_writable(self):
        for persona in ("debugger", "doc-writer", "browser-tester", "devops-engineer"):
            for rel in (".ai/context/TECH_MAP.json", ".ai/specs/t/01-scope.json", ".ai/specs/ACTIVE_TASK"):
                self.assertFalse(self.ok(persona, rel), f"{persona} {rel}")

    def test_doc_writer(self):
        self.assertTrue(self.ok("doc-writer", "docs/guide.md"))
        self.assertTrue(self.ok("doc-writer", "README.md"))
        self.assertTrue(self.ok("doc-writer", "thoughts/plans/p.md"))
        for rel in ("src/app.py", "config.json", "requirements.txt", "CLAUDE.md", "docs/CLAUDE.md", ".claude/agents/x.md",
                    ".claude/commands/c.md", "node_modules/x/a.md", "CMakeLists.txt", "/etc/foo.md", "/Users/x/.claude/CLAUDE.md"):
            self.assertFalse(self.ok("doc-writer", rel), rel)

    def test_devops(self):
        for rel in ("Dockerfile", "svc/Dockerfile.prod", ".github/workflows/ci.yml", "infra/main.tf", "azure-pipelines.yml", "docker-compose.yml"):
            self.assertTrue(self.ok("devops-engineer", rel), rel)
        for rel in ("src/app.py", "src/compose.ts", "src/dockerfile.py", "node_modules/x/Dockerfile", "config.yaml", ".pre-commit-config.yaml",
                    "application.yml", "/Users/x/other/Dockerfile"):
            self.assertFalse(self.ok("devops-engineer", rel), rel)

    def test_browser_tester_temp_scope(self):
        self.assertTrue(self.ok("browser-tester", "/tmp/playwright-task1/shot.png"))
        self.assertTrue(self.ok("browser-tester", ".playwright-cli/page.json"))
        for rel in ("/tmp/hook.sh", "/tmp-evil/playwright-x/a", "/private/var/folders/ab/T/squad-wt-t-1-9/src/app.py", "/var/folders/ab/C/otherapp/x", "src/app.py"):
            self.assertFalse(self.ok("browser-tester", rel), rel)

    def test_researcher_writes_nothing(self):
        self.assertFalse(self.ok("researcher", ".ai/notes/n.md"))


class ShellRuleTests(unittest.TestCase):
    def v(self, persona, cmd):
        return persona_rules.bash_violation(persona, cmd, lambda p: p)

    def test_reads_are_fine(self):
        for cmd in ("git log --oneline -5", "git branch -a", "git show HEAD:src/a.py | head -20", "ls -la src && grep -rn foo src",
                    "pytest -q -x tests/test_a.py", "python3 -m unittest -q 2>&1 | tail -15", "curl -s https://example.com | head",
                    "az boards work-item show --id 2925 -o json > /dev/null", "cat a.txt 2>&1 | wc -l"):
            self.assertEqual(self.v("researcher", cmd), "", cmd)

    def test_writes_through_the_shell_are_blocked_for_read_only(self):
        for cmd in ("echo pwned > src/app.py", "cat x | tee src/a.py", "sed -i 's/a/b/' src/a.py", "perl -pi -e 's/a/b/' f",
                    "git apply p.diff", "git restore src", "git switch other", "touch src/x", "rm -rf build", "cp a b",
                    "find . -name '*.pyc' -delete", "curl -o out.bin https://x", "npm install left-pad", "git add -A",
                    "FOO=1 sudo rm -rf /tmp/x", "ls && echo x >> notes.txt", "xargs rm < list"):
            self.assertNotEqual(self.v("researcher", cmd), "", cmd)

    def test_debugger_may_redirect_into_notes_only(self):
        self.assertEqual(self.v("debugger", "pytest -q > .ai/notes/run.txt 2>&1"), "")
        self.assertNotEqual(self.v("debugger", "pytest -q > src/out.txt"), "")
        self.assertEqual(self.v("debugger", "pytest -q > /dev/null 2>&1"), "")

    def test_devops_cloud_mutation_blocked_reads_allowed(self):
        for cmd in (AZ_MUTATION, TF_MUTATION, "kubectl delete pod x", "kubectl apply -f x.yaml", "docker system prune -af",
                    "gh workflow run ci.yml", "helm upgrade app ./chart", "git push origin main"):
            self.assertNotEqual(self.v("devops-engineer", cmd), "", cmd)
        for cmd in ("az pipelines runs list --top 5", "terraform plan -no-color", "terraform validate", "kubectl get pods -A",
                    "gh run list --limit 5", "gh pr view 12", "docker ps", "docker logs web | tail", "az boards work-item show --id 1"):
            self.assertEqual(self.v("devops-engineer", cmd), "", cmd)

    def test_git_worktree_list_allowed_mutations_blocked(self):
        self.assertEqual(self.v("researcher", "git worktree list"), "")
        self.assertEqual(self.v("researcher", "git worktree list --porcelain | head"), "")
        for sub in ("add ../x", "remove x", "prune", "move a b", "lock x", "unlock x"):
            self.assertNotEqual(self.v("researcher", "git worktree " + sub), "", sub)

    def test_scratch_dir_writable_for_read_only(self):
        import tempfile
        scratch = os.path.join(tempfile.gettempdir(), "squad-scratch-1", "a.txt")
        self.assertTrue(persona_rules._scratch_ok(scratch))
        self.assertFalse(persona_rules._scratch_ok(os.path.join(tempfile.gettempdir(), "other", "a.txt")))
        self.assertFalse(persona_rules._scratch_ok(os.path.join(tempfile.gettempdir(), "squad-scratch-1", "..", "x")))
        self.assertFalse(persona_rules._scratch_ok("src/a.py"))
        for persona in ("researcher", "adversarial-reviewer", "debugger"):
            self.assertEqual(self.v(persona, f"echo x > {scratch}"), "")
            self.assertEqual(self.v(persona, f"mkdir -p {os.path.dirname(scratch)}"), "")

    def test_other_personas_are_untouched(self):
        self.assertEqual(self.v("core-implementer", "rm -rf build && echo x > a"), "")


class GuardrailEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.repo = Path(self.d.name) / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.env = os.environ.copy()
        self.env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DISABLED": "1",
                         "SQUAD_TELEMETRY_DIR": str(Path(self.d.name) / "tel")})
        for k in ("SQUAD_LAUNCH_PID", "SQUAD_WORKER"):
            self.env.pop(k, None)

    def decide(self, agent, tool, **inp):
        pl = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": str(self.repo), "tool_name": tool, "tool_input": inp}
        if agent:
            pl["agent_type"] = agent
        out = subprocess.run([sys.executable, GUARD], input=json.dumps(pl), text=True, capture_output=True, env=self.env, check=True).stdout
        return "deny" if "deny" in out else "allow"

    def w(self, rel, content="x"):
        return {"file_path": str(self.repo / rel), "content": content}

    def test_write_tool_rules_apply_per_subagent(self):
        self.assertEqual(self.decide("researcher", "Write", **self.w("docs/a.md")), "deny")
        self.assertEqual(self.decide("debugger", "Write", **self.w(".ai/notes/n.md")), "allow")
        self.assertEqual(self.decide("debugger", "Write", **self.w("src/app.py")), "deny")
        self.assertEqual(self.decide("debugger", "Write", **self.w("ai/model.py")), "deny")
        self.assertEqual(self.decide("doc-writer", "Write", **self.w("docs/guide.md")), "allow")
        self.assertEqual(self.decide("devops-engineer", "Write", **self.w("Dockerfile")), "allow")
        self.assertEqual(self.decide("browser-tester", "Write", file_path="/tmp/playwright-t/shot.png", content="x"), "allow")

    def test_shell_rules_apply_through_the_hook(self):
        self.assertEqual(self.decide("researcher", "Bash", command="echo x > src/app.py"), "deny")
        self.assertEqual(self.decide("researcher", "Bash", command="git log --oneline -5"), "allow")
        self.assertEqual(self.decide("devops-engineer", "Bash", command=AZ_MUTATION), "deny")
        self.assertEqual(self.decide("devops-engineer", "Bash", command="git push origin main"), "deny")

    def test_subagent_rules_replace_the_leads_rules(self):
        self.assertEqual(self.decide(None, "Write", **self.w("src/small.py", "x = 1")), "allow")   # dispatcher: small edits are fine
        self.assertEqual(self.decide("oracle-architect", "Write", **self.w("src/small.py", "x = 1")), "deny")
        self.assertEqual(self.decide("oracle-architect", "Write", **self.w(".ai/specs/t/01-plan.md", "plan")), "allow")

    def test_dispatcher_keeps_45_line_limit(self):
        self.assertEqual(self.decide(None, "Write", **self.w("src/big.py", "\n".join("l" for _ in range(60)))), "deny")


if __name__ == "__main__":
    unittest.main()
