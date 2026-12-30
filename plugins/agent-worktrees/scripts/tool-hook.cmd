@echo off
rem Fast exec entry for the Windows-only powershell/pwsh tool names.
setlocal EnableExtensions DisableDelayedExpansion
set "PY=?"
set "PYARGS="
rem Prefer the installed agent-worktrees runtime interpreter first (outside
rem isolated installation contexts) so an older Python on system PATH (e.g.
rem Python 3.9) does not force a fallback into PowerShell on every tool call.
if defined COPILOT_EXTENSIONS_CONTEXT goto find_path_python
set "FP="
if exist "%USERPROFILE%\.copilot-extensions\install-footprint" (
    set /p "FP="<"%USERPROFILE%\.copilot-extensions\install-footprint"
)
if "%FP%"=="new" call :try_venv "%USERPROFILE%\.copilot-extensions\apps\agent-worktrees"
if "%FP%"=="legacy" call :try_venv "%USERPROFILE%\.agent-worktrees" & rem footprint-path: allow legacy-install-venv-fallback
if "%PY%"=="?" call :try_venv "%USERPROFILE%\.copilot-extensions\apps\agent-worktrees"
if "%PY%"=="?" call :try_venv "%USERPROFILE%\.agent-worktrees" & rem footprint-path: allow legacy-install-venv-fallback
:find_path_python
if "%PY%"=="?" for %%P in (python.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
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

:try_venv
if not exist "%~1\current-version" exit /b 0
for /f "usebackq delims=" %%V in ("%~1\current-version") do (
    set "VER=%%V"
    goto check_ver
)
exit /b 0
:check_ver
if not defined VER exit /b 0
if not "%VER:/=%"=="%VER%" exit /b 0
if not "%VER:\=%"=="%VER%" exit /b 0
if "%VER%"=="." exit /b 0
if "%VER%"==".." exit /b 0
if exist "%~1\versions\%VER%\.venv\Scripts\python.exe" (
    set "PY=%~1\versions\%VER%\.venv\Scripts\python.exe"
    exit /b 0
)
if exist "%~1\versions\%VER%\Scripts\python.exe" (
    set "PY=%~1\versions\%VER%\Scripts\python.exe"
    exit /b 0
)
exit /b 0
