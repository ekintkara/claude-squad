@echo off
setlocal
set "SQUAD_ACTIVE_PERSONA=architect-lead"

where claude >nul 2>nul
if %ERRORLEVEL% EQU 0 (
    claude --agent architect-lead --model opus %*
    exit /b %ERRORLEVEL%
)

if exist "%USERPROFILE%\.local\bin\claude.exe" (
    "%USERPROFILE%\.local\bin\claude.exe" --agent architect-lead --model opus %*
    exit /b %ERRORLEVEL%
)

if exist "%APPDATA%\npm\claude.cmd" (
    call "%APPDATA%\npm\claude.cmd" --agent architect-lead --model opus %*
    exit /b %ERRORLEVEL%
)

echo Error: 'claude' CLI not found on PATH. Install Claude Code first. 1>&2
exit /b 1
