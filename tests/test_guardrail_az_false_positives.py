#!/usr/bin/env python3
"""az write-verb rule: the wider verb list (add/run/start/remove/import/assign...) must never trip on read-only az
commands or on plain text that merely mentions az; real writes stay blocked."""

import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hooks"))
os.environ["SQUAD_TELEMETRY_DISABLED"] = "1"
os.environ.setdefault("SQUAD_TELEMETRY_DIR", tempfile.mkdtemp(prefix="squad-az-fp-"))

import guardrail  # noqa: E402

READS = [
    "az account show",
    "az repos pr list --status active -o table",
    "az repos pr reviewer list --id 3",
    "az repos pr show --id 12 --query \"{s:status}\"",
    "az boards work-item show --id 1",
    "az pipelines runs list --branch feature/x --top 5",
    "az pipelines runs show --id 5",
    "az pipelines variable list --pipeline-id 3",
    "az pipelines runs artifact list --run-id 7",
    "az vm list -d --query \"[?powerState=='VM running'].name\"",
    "az monitor activity-log list --query \"[?contains(operationName.value, 'start')]\"",
    "az group list --tag env=run",
    "az ad signed-in-user show",
    "az config get",
    "which az && az version",
    "az devops invoke --area git --resource repositories",
    "az storage blob list --account-name acct --container-name c --query \"[].name\"",
]

TEXT = [
    "echo \"use az to add it\"",
    "grep -rn \"az repos pr reviewer add\" docs",
    "rg -n 'az (add|run|start)' README.md",
    "git commit -m \"docs: explain az vm start and az role assignment create\"",
    "git log --grep \"az pipelines run\" --oneline",
    "printf '%s\\n' 'az group delete'",
    "cat README.md | grep az",
    "echo 'run az start later' > /dev/null",
    "ls docs/az-run-notes",
    "echo daha az run edildi",                                  # unquoted echo arguments are text (Turkish 'az' = few)
    "grep -n az README.md | grep add",
    "cat > /tmp/notes.md <<'EOF'\naz vm start --name vm1\nEOF",  # heredoc body written to a file is data
    "git commit -F - <<'EOF'\ndocs: az role assignment create\nEOF",
]

WRITES = [
    "az vm start --name vm1 -g rg",
    "az repos pr reviewer add --id 3 --reviewers someone@example.com",
    "az role assignment create --assignee x --role Reader",
    "az group delete -n rg --yes",
    "az boards work-item update --id 1 --state Closed",
    "az pipelines run --name ci --branch main",
    "bash -c \"az vm restart -n vm1 -g rg\"",
    "echo ok; az webapp stop -n app -g rg",
    "x=$(az keyvault secret set --vault-name v -n s --value y)",
    "az rest --method post --url https://example.invalid/x",
    "bash <<'EOF'\naz vm start --name vm1 -g rg\nEOF",            # heredoc fed to a shell is a script
    "echo $(az vm start --name vm1 -g rg)",
    "echo `az vm start --name vm1 -g rg`",
    "echo x && az vm start --name vm1 -g rg",
    "echo vm1 | xargs -I{} az vm start --name {} -g rg",
    # heredoc bodies fed to anything but a known data sink are scripts
    "ssh host <<EOF\naz vm delete -n x -g y\nEOF",
    "python3 - <<EOF\nimport os\nos.system('az vm delete -n x -g y')\nEOF",
    "pwsh <<EOF\naz vm delete -n x -g y\nEOF",
    "cat <<EOF | bash\naz vm delete -n x -g y\nEOF",
    # echo output that is executed is not text
    "echo az vm delete -n x -g y | bash",
    "eval $(echo az vm delete -n x -g y)",
    "eval \"$(echo az vm delete -n x -g y)\"",
    "eval `echo az vm delete -n x -g y`",
    "FOO=1 echo az vm delete -n x -g y",
]

# Data heredocs: the opener is a known sink, so the body is never a script.
DATA_HEREDOCS = [
    "gh pr create --title t --body-file - <<'EOF'\nRan az vm start on the test box.\nEOF",
    "tee /tmp/a.md >/dev/null <<EOF\naz group delete is not used here\nEOF",
    "> /tmp/b.md <<EOF\naz role assignment create example\nEOF",
]


class AzFalsePositiveTests(unittest.TestCase):
    def test_read_only_az_commands_pass(self):
        for cmd in READS:
            self.assertFalse(guardrail.az_write_violation(cmd), cmd)

    def test_text_mentioning_az_passes(self):
        for cmd in TEXT:
            self.assertFalse(guardrail.az_write_violation(cmd), cmd)

    def test_data_heredocs_pass(self):
        for cmd in DATA_HEREDOCS:
            self.assertFalse(guardrail.az_write_violation(cmd), cmd)

    def test_real_writes_stay_blocked(self):
        for cmd in WRITES:
            self.assertTrue(guardrail.az_write_violation(cmd), cmd)

    def test_delivery_lane_still_allows_feature_pr_and_runs(self):
        self.assertFalse(guardrail.az_write_violation("az repos pr create --source-branch feature/x --target-branch main",
                                                      allow_delivery=True))
        self.assertFalse(guardrail.az_write_violation("az pipelines run --id 4 --branch refs/pull/12/merge", allow_delivery=True))
        self.assertTrue(guardrail.az_write_violation("az repos pr create --source-branch feature/x --auto-complete true",
                                                     allow_delivery=True))


if __name__ == "__main__":
    unittest.main()
