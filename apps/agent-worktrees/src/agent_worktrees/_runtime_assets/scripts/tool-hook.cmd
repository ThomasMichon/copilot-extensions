@echo off
rem Fast exec entry for the Windows-only powershell/pwsh tool names.
setlocal EnableExtensions DisableDelayedExpansion
set "PY=?"
set "PYARGS="
for %%P in (python.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
if not "%PY:\WindowsApps\=%"=="%PY%" set "PY=?"
if "%PY%"=="?" for %%P in (python3.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
if not "%PY:\WindowsApps\=%"=="%PY%" set "PY=?"
if "%PY%"=="?" for %%P in (py.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
if not "%PY:\WindowsApps\=%"=="%PY%" set "PY=?"
if /i "%PY:~-6%"=="py.exe" set "PYARGS=-3"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
rem Leave the payload directory so plugin updates never find it held open.
cd /d "%USERPROFILE%" 2>nul || cd /d "%SystemDrive%\" 2>nul
if not "%PY%"=="?" if exist "%~dp0hook_client.py" (
    "%PY%" %PYARGS% -S "%~dp0hook_client.py" %1
    rem The child may have consumed input or produced effects. Never replay it.
    if errorlevel 1 echo [agent-worktrees] Tool hook client failed; evaluation is unconfirmed; no retry was run. 1>&2
    exit /b 0
)
rem No interpreter or client was started, so stdin is still available.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0tool-hook-fallback.ps1" %1
exit /b 0
