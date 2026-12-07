#!/usr/bin/env python3
"""Unit tests for guardrail.py across Claude Code and Antigravity PreToolUse protocols."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GUARDRAIL = str(Path(__file__).resolve().with_name("guardrail.py"))
os.environ["SQUAD_TELEMETRY_DISABLED"] = "1"  # tests must never pollute the live dashboard
# empty session registry: persona rules are simulated through SQUAD_ACTIVE_PERSONA here; with the REAL registry present,
# running these tests from inside some other Claude process would (correctly) be classified as a nested session
os.environ["SQUAD_TELEMETRY_DIR"] = tempfile.mkdtemp(prefix="squad-guardrail-test-")


def run_hook(payload: dict, env_extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env.pop("SQUAD_ACTIVE_PERSONA", None)
    env.pop("SQUAD_TASK_SLUG", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, GUARDRAIL],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    out = proc.stdout.strip()
    return json.loads(out) if out else {}


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / ".git").mkdir()
        (self.repo / ".ai" / "context").mkdir(parents=True)
        (self.repo / ".ai" / "specs" / "feat-auth").mkdir(parents=True)
        (self.repo / ".ai" / "specs" / "feat-auth" / "01-scope.json").write_text(
            json.dumps(
                {
                    "allowed_paths": ["src/auth/**", "src/frontend/**"],
                    "forbidden_paths": ["src/auth/legacy.py"],
                }
            )
        )
        (self.repo / ".ai" / "context" / "TECH_MAP.json").write_text(
            json.dumps(
                {
                    "forbidden_content_patterns": [
                        {
                            "pattern": "Microsoft\\.AspNetCore\\.Components",
                            "applies_to_personas": ["core-implementer", "ui-specialist"],
                            "reason": "Blazor is forbidden in this repository.",
                        }
                    ]
                }
            )
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_claude_blocks_secret_env_read(self):
        res = run_hook(
            {"tool_name": "Read", "tool_input": {"file_path": ".env.production"}, "cwd": str(self.repo)}
        )
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_env_example(self):
        res = run_hook(
            {"tool_name": "Read", "tool_input": {"file_path": ".env.example"}, "cwd": str(self.repo)}
        )
        self.assertEqual(res, {})

    def test_architect_cannot_edit_src_but_can_write_specs(self):
        blocked = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py", "new_string": "x=1"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "architect-lead"},
        )
        self.assertEqual(blocked["hookSpecificOutput"]["permissionDecision"], "deny")

        allowed = run_hook(
            {"tool_name": "Write", "tool_input": {"file_path": ".ai/specs/feat-auth/01-plan.md", "content": "# Plan"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "architect-lead"},
        )
        self.assertEqual(allowed, {})

    def test_qa_cannot_edit_src_but_can_edit_tests(self):
        blocked = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/auth/login.py", "new_string": "pass"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "qa-engineer"},
        )
        self.assertEqual(blocked["hookSpecificOutput"]["permissionDecision"], "deny")

        allowed = run_hook(
            {"tool_name": "Write", "tool_input": {"file_path": "tests/test_login.py", "content": "def test_ok(): assert True"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "qa-engineer"},
        )
        self.assertEqual(allowed, {})

    def test_implementer_scope_and_skip_test_and_custom_pattern(self):
        # Out of scope
        out_scope = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/billing/pay.py", "new_string": "x=1"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "core-implementer", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(out_scope["hookSpecificOutput"]["permissionDecision"], "deny")

        # Forbidden path inside allowed tree
        forb = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/auth/legacy.py", "new_string": "x=1"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "core-implementer", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(forb["hookSpecificOutput"]["permissionDecision"], "deny")

        # Allowed path, clean code
        ok = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/auth/token.py", "new_string": "def verify(): return True"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "core-implementer", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(ok, {})

        # Anti-skip test annotation
        skip = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/auth/token.py", "new_string": "@pytest.mark.skip\ndef test_a(): pass"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "core-implementer", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(skip["hookSpecificOutput"]["permissionDecision"], "deny")

        # Project custom regex (Blazor)
        blazor = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/auth/ui.cs", "new_string": "using Microsoft.AspNetCore.Components;"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "core-implementer", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(blazor["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_antigravity_protocol_ui_specialist_blocks_backend_and_git_push(self):
        cs_block = run_hook(
            {
                "toolCall": {"name": "edit_file", "args": {"Path": "src/Backend/Api.cs", "Replacement": "class A {}"}},
                "cwd": str(self.repo),
            },
            {"SQUAD_ACTIVE_PERSONA": "ui-specialist", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(cs_block["decision"], "deny")

        tsx_allow = run_hook(
            {
                "toolCall": {"name": "edit_file", "args": {"Path": "src/frontend/Login.tsx", "Replacement": "export const Login = () => null;"}},
                "cwd": str(self.repo),
            },
            {"SQUAD_ACTIVE_PERSONA": "ui-specialist", "SQUAD_TASK_SLUG": "feat-auth"},
        )
        self.assertEqual(tsx_allow["decision"], "allow")

        push_block = run_hook(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
                "cwd": str(self.repo),
            },
            {"SQUAD_ACTIVE_PERSONA": "ui-specialist"},
        )
        self.assertEqual(push_block["decision"], "deny")

    def test_squad_dispatcher_allows_small_tier0_edit_and_blocks_large_edit(self):
        small_ok = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py", "new_string": "TIMEOUT = 30\n"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "squad-dispatcher"},
        )
        self.assertEqual(small_ok, {})

        big_code = "\n".join(f"line_{i} = {i}" for i in range(60))
        big_blocked = run_hook(
            {"tool_name": "Write", "tool_input": {"file_path": "src/new_service.py", "content": big_code}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "squad-dispatcher"},
        )
        self.assertEqual(big_blocked["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_oracle_architect_blocks_src_edits(self):
        blocked = run_hook(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py", "new_string": "x = 1"}, "cwd": str(self.repo)},
            {"SQUAD_ACTIVE_PERSONA": "oracle-architect"},
        )
        self.assertEqual(blocked["hookSpecificOutput"]["permissionDecision"], "deny")

    def _bash(self, cmd, persona="core-implementer"):
        return run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(self.repo)}, {"SQUAD_ACTIVE_PERSONA": persona})

    def test_az_reads_allowed_writes_blocked(self):
        for cmd in ("az account show -o json; sed 's/=.*/=set/' f", "az account show && echo a=set/ x",
                    "az repos pr list --status active", "az account get-access-token | jq .x", "az boards work-item show --id 1"):
            self.assertEqual(self._bash(cmd), {}, cmd)
        for cmd in ("az group delete -n x", "az repos pr create --title t", "az repos pr update --id 1", "az account set -s x",
                    "echo hi; az group delete -n x", "bash -c 'az group delete -n x'", "git push origin feature/x"):
            self.assertEqual(self._bash(cmd)["hookSpecificOutput"]["permissionDecision"], "deny", cmd)

    def test_dispatcher_delivery_lane_feature_push_pr_pipeline(self):
        d = "squad-dispatcher"
        for cmd in ("git push -u origin feature/ab-1-x", "git -C wt push origin HEAD:feature/ab-1-x", "git push --force-with-lease origin fix/a-b",
                    "git commit -m 'fix push bug' && git push origin feat/x",
                    "az repos pr create --source-branch feature/ab-1 --target-branch main --title t --work-items 1",
                    "az repos pr update --id 5 --description d", "az pipelines run --id 3 --branch refs/heads/feature/ab-1",
                    "az pipelines run --id 3 --branch refs/pull/7/merge", "az pipelines runs show --id 9", "az repos pr list --status active"):
            self.assertEqual(self._bash(cmd, d), {}, cmd)
        for cmd in ("git push", "git push origin", "git push origin main", "git push origin HEAD", "git push -f origin feature/x",
                    "git push --force origin feature/x", "git push origin +feature/x", "git push origin :feature/x", "git push --delete origin feature/x",
                    "git push --all origin", "git push --tags origin feature/x", "git push --no-verify origin feature/x", "git push origin feature/x main",
                    "bash -c 'git push origin main'", "echo $(git push origin main)",
                    "az repos pr update --id 5 --status completed", "az repos pr update --id 5 --auto-complete true",
                    "az repos pr create --source-branch main --title t", "az repos pr create --title t --bypass-policy true",
                    "az repos pr set-vote --id 5 --vote approve", "az pipelines run --id 3", "az pipelines run --id 3 --branch main",
                    "az group delete -n x", "az boards work-item update --id 1 --state Done"):
            self.assertEqual(self._bash(cmd, d)["hookSpecificOutput"]["permissionDecision"], "deny", cmd)
        for persona in ("core-implementer", "adversarial-reviewer", "devops-engineer"):  # nobody else gets the lane
            for cmd in ("git push -u origin feature/x", "git -C . push origin feature/x", "az repos pr create --title t", "az pipelines run --id 3 --branch feature/x"):
                self.assertEqual(self._bash(cmd, persona)["hookSpecificOutput"]["permissionDecision"], "deny", f"{persona}: {cmd}")

    def test_dispatcher_subagents_do_not_inherit_delivery_lane(self):
        def go(agent_type):
            payload = {"tool_name": "Bash", "tool_input": {"command": "git push -u origin feature/x"}, "cwd": str(self.repo)}
            if agent_type:
                payload["agent_type"] = agent_type
            return run_hook(payload, {"SQUAD_ACTIVE_PERSONA": "squad-dispatcher"})
        self.assertEqual(go(""), {})
        self.assertEqual(go("squad-dispatcher"), {})
        for t in ("general-purpose", "claude", "Plan"):
            self.assertEqual(go(t)["hookSpecificOutput"]["permissionDecision"], "deny", t)

    def test_az_write_hidden_behind_shell_constructs_blocked(self):
        for cmd in ("echo `az group delete -n x`", "{ az group delete -n x; }", "if true; then az group delete -n x; fi",
                    "ls | xargs -I{} az group delete -n {}"):
            self.assertEqual(self._bash(cmd)["hookSpecificOutput"]["permissionDecision"], "deny", cmd)

    def test_git_global_options_and_branch_for_read_only_persona(self):
        for cmd in ("git -C . commit -m x", "git -C . worktree remove x", "git branch newname", "git branch -D x"):
            self.assertEqual(self._bash(cmd, "adversarial-reviewer")["hookSpecificOutput"]["permissionDecision"], "deny", cmd)
        for cmd in ("git branch --list", "git branch -a", "git worktree list", "git -C . status"):
            self.assertEqual(self._bash(cmd, "adversarial-reviewer"), {}, cmd)

    def test_architect_denial_message_and_scratch_dir(self):
        denied = run_hook({"tool_name": "Write", "tool_input": {"file_path": "src/app.py", "content": "x"}, "cwd": str(self.repo)},
                          {"SQUAD_ACTIVE_PERSONA": "oracle-architect"})
        reason = denied["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("thoughts/plans/**", reason)
        self.assertIn("return only its path", reason)
        self.assertNotIn("doc-writer", reason)  # the old advice (relay the whole plan as text) bloated the lead
        self.assertEqual(run_hook({"tool_name": "Write", "tool_input": {"file_path": "/tmp/plan.md", "content": "x"}, "cwd": str(self.repo)},
                                  {"SQUAD_ACTIVE_PERSONA": "oracle-architect"}), {})  # temp files are fine for the planners
        scratch = os.path.join(tempfile.gettempdir(), "squad-scratch-abc", "n.md")
        for persona in ("oracle-architect", "adversarial-reviewer", "researcher"):
            self.assertEqual(run_hook({"tool_name": "Write", "tool_input": {"file_path": scratch, "content": "x"}, "cwd": str(self.repo)},
                                      {"SQUAD_ACTIVE_PERSONA": persona}), {}, persona)
            self.assertEqual(self._bash(f"echo x > {scratch}", persona), {}, persona)
            self.assertEqual(self._bash(f"touch {scratch}", persona), {}, persona)

    # ---- delivery-lane bypasses found when reviewing commit 0947e82
    def _deny(self, cmd, persona="squad-dispatcher"):
        return self._bash(cmd, persona).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def test_delivery_lane_bypasses_are_closed(self):
        for cmd in (
            "az repos pr create -s main -t develop --title t",            # short alias of --source-branch
            "az repos pr update --id 5 --auto true",                      # abbreviation of --auto-complete
            "az repos pr update --id 5 --bypass true",                    # abbreviation of --bypass-policy
            "az repos pr reviewer add --id 5 --reviewers x",              # 'add' was not a write verb
            "az repos pr work-item add --id 5 --work-items 1",
            "az devops invoke --area git --resource pullRequests --http-method PATCH --in-file f.json",
            "az rest --method patch --url https://dev.azure.com/o/p/_apis/git/pullrequests/5",
            "az rest --url https://dev.azure.com/o/p/_apis/x --body '{}'",  # --body defaults to POST
            "$(which az) repos pr update --id 5 --status completed",     # az as the tail of a substitution
            "\"$(command -v az)\" repos pr update --id 5 --status completed",
            "git -c remote.origin.mirror=true push origin feature/x",     # inline config turns the push into a mirror
            "git -c core.hooksPath=/dev/null push origin feature/x",     # hook bypass without --no-verify
            "git -c alias.p=push p origin main",                          # inline alias hides the push
            "git config alias.ship 'push origin main'",
            "git push --receive-pack=evil origin feature/x",
        ):
            self.assertTrue(self._deny(cmd), cmd)
        for cmd in ("az repos pr create -s feature/ab-1 -t develop --title t", "az devops invoke --area git --resource repositories",
                    "az rest --url https://dev.azure.com/o/_apis/projects", "az extension add --name azure-devops",
                    "az pipelines runs list --top 5", "git config --get alias.st", "git push -u origin feature/ab-1",
                    "az account show --query name -o tsv 2>&1 | head -2; cat nuget.config"):
            self.assertFalse(self._deny(cmd), cmd)
        for cmd in ("az repos pr reviewer add --id 5 --reviewers x", "az rest --method post --url https://x"):  # also for workers
            self.assertTrue(self._deny(cmd, "core-implementer"), cmd)

    def test_text_mentions_of_infra_mutation_are_not_blocked(self):
        tf = "terraform " + "apply"
        self.assertFalse(self._deny(f'grep -n -i -E "alerts|{tf}|stack" docs/infrastructure.md | head -30', "researcher"))
        for cmd in (tf, f"cd infra && {tf} -auto-approve", f'bash -c "{tf}"', f'echo "$({tf})"', f"sh -c 'terraform destroy'", f'eval "{tf}"'):
            self.assertTrue(self._deny(cmd, "core-implementer"), cmd)

    def test_quoted_code_runners_keep_their_quotes(self):
        """Only pure text consumers (grep, echo, git commit -m ...) lose their quoted literals; every other runner keeps them."""
        tf = "terraform " + "apply"
        for cmd in (f"ssh host '{tf}'", f"python3 -c \"import os; os.system('{tf}')\"", f"node -e \"require('child_process').execSync('{tf}')\"",
                    f"cmd /c \"{tf}\"", f"pwsh -Command \"{tf}\"", f"docker exec -it c sh -c '{tf}'", f"echo '{tf}' | sh",
                    f"grep -l x f | xargs -I{{}} sh -c '{tf}'", f"env X=1 bash -c '{tf}'", f"x=$(echo '{tf}'); $x"):
            self.assertTrue(self._deny(cmd, "core-implementer"), cmd)
        for cmd in (f"grep -rn '{tf}' docs", f"rg -n \"{tf}\" .", f"git commit -m 'docs: explain {tf}'", f"git log --grep '{tf}'",
                    f"printf '%s\\n' '{tf}' > notes.txt"):
            self.assertFalse(self._deny(cmd, "core-implementer"), cmd)

    def test_az_mentioned_in_text_literals_is_not_a_command(self):
        for cmd in ('echo "use az to add it"', 'grep -rn "az repos pr reviewer add" docs',
                    'git commit -m "docs: az repos pr reviewer add needs a feature branch"'):
            self.assertFalse(self._deny(cmd, "core-implementer"), cmd)
        for cmd in ("bash -c 'az group delete -n x'", 'echo "$(az group delete -n x)"', "ssh h 'az group delete -n x'"):
            self.assertTrue(self._deny(cmd, "core-implementer"), cmd)

    def test_git_alias_config_only_from_global_options(self):
        for cmd in ("git --config-env=alias.x=VAR x origin main", "git --config-env alias.x=VAR x origin main",
                    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0=push git x origin main",
                    "export GIT_CONFIG_KEY_0='alias.x'; git x", "git -C . -c alias.p=push p origin main"):
            self.assertTrue(self._deny(cmd), cmd)
        for cmd in ("git grep -c alias.foo", "git grep -n 'alias.x' -- docs", "git -c color.ui=never log -3"):
            self.assertFalse(self._deny(cmd), cmd)


if __name__ == "__main__":
    unittest.main()
