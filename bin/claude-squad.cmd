@echo off
setlocal
set "ORCH_ROOT=%USERPROFILE%\.ai-orchestrator"
where python >nul 2>nul
if %ERRORLEVEL% EQU 0 (
    python "%ORCH_ROOT%\bin\launch_squad.py" %*
    exit /b %ERRORLEVEL%
)
py -3 "%ORCH_ROOT%\bin\launch_squad.py" %*
