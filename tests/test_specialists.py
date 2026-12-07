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


class _HookCase(unittest.TestCase):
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


class GuardrailEndToEndTests(_HookCase):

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

    # ---- G5: the thinking agents write their own plan files (no more plan-as-text relays through the lead)
    def test_planners_write_plans_specs_adrs_never_code(self):
        for persona in ("architect-lead", "oracle-architect"):
            for rel in ("thoughts/plans/2026-01-01-1-x.md", "thoughts/plans/2026-01-01-1-x.handoff.md", "thoughts/shared/notes.md",
                        ".ai/specs/t/01-plan.md", "docs/specs/s.md", "docs/adr/0001-x.md"):
                self.assertEqual(self.decide(persona, "Write", **self.w(rel)), "allow", f"{persona} {rel}")
                self.assertEqual(self.decide(persona, "Edit", file_path=str(self.repo / rel), new_string="x"), "allow", f"{persona} {rel}")
            for rel in ("src/app.py", "tests/test_a.py", "thoughts/x.md", "docs/guide.md", "README.md", "package.json"):
                self.assertEqual(self.decide(persona, "Write", **self.w(rel)), "deny", f"{persona} {rel}")

    def test_planner_plan_in_sibling_worktree(self):
        wt = Path(self.d.name) / "repo-wt-1"
        (wt / ".git").mkdir(parents=True)  # a linked worktree has a .git file; a dir is equivalent for the marker
        self.assertEqual(self.decide("oracle-architect", "Write", file_path=str(wt / "thoughts/plans/p.md"), content="x"), "allow")
        self.assertEqual(self.decide("oracle-architect", "Write", file_path=str(wt / "src/app.py"), content="x"), "deny")
        self.assertEqual(self.decide("oracle-architect", "Write", file_path="/usr/local/squad-test-loose.md", content="x"), "deny")

    def test_planner_shell_writes_follow_the_same_rule(self):
        for persona in ("architect-lead", "oracle-architect"):
            for cmd in ("echo x > src/app.py", "cat > tests/t.py <<'EOF'\nx\nEOF", "tee -a src/a.py < f", "cp /tmp/a.cs src/a.cs",
                        "sed -i 's/a/b/' src/a.py", "perl -pi -e 's/a/b/' src/a.py", "git checkout -- src", "git commit -m x",
                        "git stash", "cd src && echo x > a.py", "bash -c 'echo x > src/a.py'", "curl -sSL -o src/x.bin https://x",
                        "npm install left-pad", "rm -rf build"):
                self.assertEqual(self.decide(persona, "Bash", command=cmd), "deny", f"{persona}: {cmd}")
            for cmd in ("git status --short", "git log --oneline -5", "git diff --stat", "ls src | head", "pytest -q > /dev/null 2>&1",
                        "echo plan > thoughts/plans/p.md", "mkdir -p .ai/specs/t thoughts/plans", "cat a > .ai/notes/x.md",
                        "mkdir -p /tmp/probe1 && cd /tmp/probe1 && curl -sSL -o puc.bin https://x && unzip -o puc.bin",
                        "cd /tmp && echo x > out.txt", "python3 -c 'print(1)' 2>&1 | tail -3", "sed -n 1,20p src/a.py"):
                self.assertEqual(self.decide(persona, "Bash", command=cmd), "allow", f"{persona}: {cmd}")

    def test_planner_heredocs_and_here_strings(self):
        """Only the heredoc BODY is data: the rest of the opening line and everything after the terminator is judged."""
        for persona in ("architect-lead", "oracle-architect"):
            for cmd in ("cat <<EOF > src/a.cs\nx\nEOF", "cat <<'EOF' >src/a.cs\nx\nEOF", "cat <<-EOF > src/b\n\tx\n\tEOF",
                        "cat <<<x; git commit -am x", "cat <<EOF\nx\nEOF\necho y > src/a.cs", "cat <<A <<B\n1\nA\n2\nB\necho > src/z",
                        "bash <<'EOF'\necho y > src/a.cs\nEOF", "echo \"a<<Z\"\necho y > src/a.cs"):
                self.assertEqual(self.decide(persona, "Bash", command=cmd), "deny", f"{persona}: {cmd!r}")
            for cmd in ("cat <<EOF > thoughts/plans/p.md\necho x > src/a.cs\ngit commit -am x\nEOF",
                        "cat > .ai/specs/t/01-plan.md <<'EOF'\nnpm install x && cp a src/b\nEOF\ngit status --short"):
                self.assertEqual(self.decide(persona, "Bash", command=cmd), "allow", f"{persona}: {cmd!r}")
        for persona in ("plan-checker", "debugger", "adversarial-reviewer", "researcher"):
            for cmd in ("cat <<<x > src/a.cs", "cat <<EOF > src/a.cs\nx\nEOF", "cat <<EOF\nx\nEOF\necho y > src/a.cs",
                        "bash -c 'echo x > src/a.cs'", "sh <<'EOF'\necho x > src/a.cs\nEOF"):
                self.assertEqual(self.decide(persona, "Bash", command=cmd), "deny", f"{persona}: {cmd!r}")

    def test_planner_copy_into_directory_null_devices_cd_back(self):
        (self.repo / "thoughts" / "plans").mkdir(parents=True)
        for cmd in ("cp a thoughts/plans/", "mv x thoughts/plans", "cp -t thoughts/plans a b", "echo x > NUL", "ls 2>nul",
                    "cd /tmp && cd src && cd - && echo x > out.txt", "git stash list", "git stash show -p stash@{0}",
                    "git apply --check p.diff"):
            self.assertEqual(self.decide("architect-lead", "Bash", command=cmd), "allow", cmd)
        for cmd in ("cp a src/", "mv x src", "cp -t src a", "cd src && cd /tmp && cd - && echo x > a.cs", "git stash", "git stash pop",
                    "git apply p.diff"):
            self.assertEqual(self.decide("architect-lead", "Bash", command=cmd), "deny", cmd)
        self.assertEqual(self.decide("researcher", "Bash", command="git stash list"), "allow")
        self.assertEqual(self.decide("researcher", "Bash", command="echo x > NUL"), "allow")

    def test_opus_lead_keeps_its_shell(self):
        """--opus mode runs the LEAD as architect-lead (no agent_type): the planner shell rule is for the subagent only."""
        self.env["SQUAD_ACTIVE_PERSONA"] = "architect-lead"
        for cmd in ("git commit -m x", "git stash", "git pull --ff-only", "git checkout -b feature/x", "npm install",
                    "echo x > src/a.py", "cat <<EOF > src/a.cs\nx\nEOF"):
            self.assertEqual(self.decide(None, "Bash", command=cmd), "allow", cmd)
        self.assertEqual(self.decide("architect-lead", "Bash", command="git commit -m x"), "deny")  # the same persona as a subagent
        self.assertEqual(self.decide(None, "Bash", command="git push origin main"), "deny")      # push rules are unchanged

    def test_plan_checker_edits_plan_files_only(self):
        self.assertIn("plan-checker", __import__("guardrail").SQUAD_SUBAGENT_PERSONAS)
        self.assertEqual(self.decide("plan-checker", "Edit", file_path=str(self.repo / "thoughts/plans/p.md"), new_string="x"), "allow")
        for rel in ("thoughts/shared/x.md", ".ai/specs/t/01-plan.md", "src/a.py", "docs/adr/1.md"):
            self.assertEqual(self.decide("plan-checker", "Write", **self.w(rel)), "deny", rel)
        self.assertEqual(self.decide("plan-checker", "Bash", command="git log -3"), "allow")
        for cmd in ("echo x > src/a.py", "git commit -m x", "rm thoughts/plans/p.md", "cp a b"):
            self.assertEqual(self.decide("plan-checker", "Bash", command=cmd), "deny", cmd)


# ---- contract: what an agent definition says it may write must be allowed by the guardrail --------------------------
# Convention (machine-readable, in the agent's YAML frontmatter):
#     writes:
#       - thoughts/plans/**
#       - .ai/**
# Each entry is a repo-relative glob. The test turns every glob into a concrete sample path and asks the real hook
# whether that persona may Write it. Agents without a `writes:` list are checked against EXPECTED_WRITES only.
EXPECTED_WRITES = {
    "architect-lead": [".ai/**", "docs/specs/**", "docs/adr/**", "thoughts/plans/**", "thoughts/shared/**"],
    "oracle-architect": [".ai/**", "docs/specs/**", "docs/adr/**", "thoughts/plans/**", "thoughts/shared/**"],
    "plan-checker": ["thoughts/plans/**"],
    "adversarial-reviewer": [".ai/specs/**"],
    "debugger": [".ai/notes/**"],
    "browser-tester": [".ai/notes/**", ".playwright-cli/**"],
    "doc-writer": ["docs/**", "thoughts/**", ".ai/notes/**"],
    "devops-engineer": [".github/**", "infra/**", "pipelines/**"],
    "researcher": [],
}


def sample_path(glob: str) -> str:
    g = glob.replace("\\", "/").strip().strip("'\"")
    g = g.replace("**/", "sub/").replace("/**", "/sub/x.md").replace("**", "sub/x.md")
    g = g.replace("*", "sample")
    return g if "." in g.rsplit("/", 1)[-1] else g.rstrip("/") + "/x.md"


def declared_writes(md: Path) -> "list[str] | None":
    meta = profiles.parse_agent_md(md)
    w = meta.get("writes")
    if w is None:
        return None
    return [w] if isinstance(w, str) and w else list(w or [])


class WritesContractTests(_HookCase):
    def test_sample_path(self):
        self.assertEqual(sample_path("thoughts/plans/**"), "thoughts/plans/sub/x.md")
        self.assertEqual(sample_path(".ai/specs/*/01-plan.md"), ".ai/specs/sample/01-plan.md")
        self.assertEqual(sample_path("docs/adr/"), "docs/adr/x.md")

    def _assert_allowed(self, persona, globs, origin):
        for g in globs:
            rel = sample_path(g)
            self.assertEqual(self.decide(persona, "Write", **self.w(rel)), "allow", f"{origin}: {persona} may write {g} ({rel})")

    def test_expected_writes_are_allowed(self):
        for persona, globs in EXPECTED_WRITES.items():
            self._assert_allowed(persona, globs, "EXPECTED_WRITES")
        self.assertEqual(self.decide("researcher", "Write", **self.w(".ai/notes/n.md")), "deny")

    def test_agent_frontmatter_writes_are_allowed(self):
        found = 0
        for md in sorted((ROOT / "claude-agents").glob("*.md")):
            globs = declared_writes(md)
            if globs is None:
                continue
            found += 1
            persona = profiles.parse_agent_md(md)["name"]
            if persona == "squad-dispatcher":
                continue  # the lead's own rules are size-based, not path-based
            self._assert_allowed(persona, globs, md.name)
        # optional extra prompt folders (e.g. a private delivery skill) with the same frontmatter convention
        for d in filter(None, os.environ.get("SQUAD_CONTRACT_PROMPT_DIRS", "").split(os.pathsep)):
            for md in sorted(Path(d).expanduser().glob("**/*.md")):
                meta = profiles.parse_agent_md(md)
                if meta.get("writes") is not None and meta.get("agent"):
                    self._assert_allowed(meta["agent"], declared_writes(md) or [], str(md))
        self.assertGreaterEqual(found, len(EXPECTED_WRITES))

    def test_every_specialist_declares_its_writes(self):
        """The frontmatter list is the single machine-readable statement; it must match the guardrail contract."""
        for persona, globs in EXPECTED_WRITES.items():
            md = ROOT / "claude-agents" / f"{persona}.md"
            self.assertEqual(declared_writes(md), globs, md.name)


# ---- G8: soft reminder when the lead asks the user right after a worker failure ---------------------------------------
class AskUserSoftGuardTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.tel = Path(self.d.name) / "tel"
        self.tel.mkdir()
        self.env = os.environ.copy()
        self.env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DISABLED": "1", "SQUAD_TELEMETRY_DIR": str(self.tel)})
        for k in ("SQUAD_LAUNCH_PID", "SQUAD_WORKER", "SQUAD_ASK_GUARD"):
            self.env.pop(k, None)
        import time
        self.now = time.time()

    def events(self, *evs):
        with open(self.tel / "events.jsonl", "w", encoding="utf-8") as f:
            for e in evs:
                f.write(json.dumps(e) + "\n")

    def ask(self, agent_type=None, session="S1"):
        pl = {"hook_event_name": "PreToolUse", "session_id": session, "cwd": self.d.name, "tool_name": "AskUserQuestion",
              "tool_input": {"questions": [{"question": "retry?"}]}}
        if agent_type:
            pl["agent_type"] = agent_type
        out = subprocess.run([sys.executable, GUARD], input=json.dumps(pl), text=True, capture_output=True, env=self.env, check=True).stdout.strip()
        return json.loads(out) if out else {}

    def wfail(self, dt, task="t1"):
        return {"ts": self.now - dt, "type": "worker_end", "status": "fail", "task": task, "session": "", "headline": "exit=124 in 900s"}

    def test_reminds_after_unchecked_failure_never_denies(self):
        self.events(self.wfail(60))
        out = self.ask()
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("wave_result", ctx)
        self.assertIn("git status", ctx)
        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_mcp_task_failure_notification_counts(self):
        self.events({"ts": self.now - 30, "type": "chat", "status": "info", "session": "S1", "headline": "<task-notification>",
                     "payload": {"text": "<task-notification><status>failed</status><summary>MCP task k1 (squad...)</summary>"}})
        self.assertIn("additionalContext", self.ask().get("hookSpecificOutput", {}))

    def test_quiet_after_disk_check_or_retry_or_elsewhere(self):
        for check in ("Bash: cd ../wt && git status --short | head", "Bash: git -C ../wt diff --stat",
                      "mcp__squad-orchestrator__wave_result: w1"):
            self.events(self.wfail(120), {"ts": self.now - 60, "type": "tool_use", "status": "ok", "session": "S1", "from": "squad-dispatcher",
                                          "headline": check})
            self.assertEqual(self.ask(), {}, check)
        self.events(self.wfail(120), {"ts": self.now - 100, "type": "worker_start", "task": "t1", "session": ""})  # server retried it
        self.assertEqual(self.ask(), {})
        self.events(self.wfail(7200))  # stale (outside the 1 h window)
        self.assertEqual(self.ask(), {})
        self.events({"ts": self.now - 30, "type": "chat", "status": "info", "session": "S2", "headline": "x",
                     "payload": {"text": "<task-notification><status>failed</status><summary>MCP task k</summary>"}})
        self.assertEqual(self.ask(), {})  # another lead's conversation
        self.events(self.wfail(60))
        self.assertEqual(self.ask(agent_type="oracle-architect"), {})  # subagents are not the lead
        self.env["SQUAD_ASK_GUARD"] = "0"
        self.assertEqual(self.ask(), {})
        self.env.pop("SQUAD_ACTIVE_PERSONA")
        self.env.pop("SQUAD_ASK_GUARD")
        self.assertEqual(self.ask(), {})  # not a squad session

    def test_only_the_leads_own_disk_checks_count(self):
        """A sibling worker's or a reviewer's `git status` after the failure does not mean the LEAD looked."""
        for other in ({"type": "tool_use", "from": "ui-specialist", "session": "", "headline": "run_command: git status --short"},
                      {"type": "tool_use", "from": "core-implementer", "session": "", "headline": "run_command: git diff --stat"},
                      {"type": "tool_use", "from": "adversarial-reviewer", "session": "S1", "headline": "Bash: git diff main"},
                      {"type": "tool_use", "from": "squad-dispatcher", "session": "S2", "headline": "Bash: git status"},
                      {"type": "tool_use", "from": "squad-dispatcher", "session": "", "headline": "Bash: git status"}):
            self.events(self.wfail(120), dict(other, ts=self.now - 60, status="ok"))
            self.assertIn("additionalContext", self.ask().get("hookSpecificOutput", {}), other)
        # the --opus lead (architect-lead) looking counts, and so does a finished wave_result call
        for mine in ({"type": "tool_use", "from": "architect-lead", "session": "S1", "headline": "Bash: git status --short"},
                     {"type": "tool_done", "from": "squad-dispatcher", "session": "S1", "headline": "mcp__squad-orchestrator__wave_result"}):
            self.events(self.wfail(120), dict(mine, ts=self.now - 60, status="ok"))
            self.assertEqual(self.ask(), {}, mine)


if __name__ == "__main__":
    unittest.main()
