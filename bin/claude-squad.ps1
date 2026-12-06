#!/usr/bin/env pwsh
$orchRoot = "$HOME\.ai-orchestrator"
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command python3 -ErrorAction SilentlyContinue }
if ($py) {
    & $py.Source "$orchRoot\bin\launch_squad.py" @args
    exit $LASTEXITCODE
}
& py -3 "$orchRoot\bin\launch_squad.py" @args
exit $LASTEXITCODE
