#!/usr/bin/env pwsh
$env:SQUAD_ACTIVE_PERSONA = "architect-lead"

$claudeCmd = Get-Command claude -ErrorAction SilentlyContinue
if ($claudeCmd) {
    & $claudeCmd.Source --agent architect-lead --model opus @args
    exit $LASTEXITCODE
}

$candidates = @(
    "$HOME\.local\bin\claude.exe",
    "$env:APPDATA\npm\claude.cmd"
)
foreach ($c in $candidates) {
    if (Test-Path $c) {
        & $c --agent architect-lead --model opus @args
        exit $LASTEXITCODE
    }
}

Write-Error "Error: 'claude' CLI not found on PATH. Install Claude Code first."
exit 1
