@echo off
rem agent-worktrees Windows tool hook, started by the hooks.json exec entry.
rem It runs the installed slot Python hook client directly when one is verified,
rem and otherwise hands the call, stdin still unread, to the PowerShell hook.
rem Every path exits 0: a launcher failure must never deny the tool call.
setlocal EnableExtensions EnableDelayedExpansion
set "KIND=%~1"
if "!KIND!"=="preToolUse" goto pre
if "!KIND!"=="postToolUse" goto post
exit /b 0

:pre
set "UNAVAILABLE={"additionalContext":"[agent-worktrees pre-tool] Boundary: command entry unavailable. Effect: this component could not evaluate policy; missing evidence is not authorization. This hook did not execute the tool; independent policy decisions remain in force. Next: inspect the selected installation pre-tool files and existing repairing-worktrees guidance; use its catalog command read-only doctor only if available. Retry: do not repeat the tool solely for this warning; inspect its result first, and retry evaluation only after this boundary changes."}"
set "PS_FAILED=[agent-worktrees pre-tool] Boundary: native entry failed. Effect: output completeness is unknown; no replacement JSON was appended and no authorization is asserted. Next: inspect the selected installation pre-tool files and existing repairing-worktrees guidance. Retry: inspect the tool result before retrying; do not repeat it solely for this warning."
set "PY_FAILED=[agent-worktrees pre-tool] Boundary: compatibility entry failed. Effect: output completeness is unknown; no replacement JSON was appended and no authorization is asserted. Next: inspect the selected installation pre-tool files and existing repairing-worktrees guidance. Retry: inspect the tool result before retrying; do not repeat it solely for this warning."
set "RESIDENT=!AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION!"
set "PS_SCRIPT=pre-tool-hook.ps1"
rem The selected resident owns policy; an unavailable one reports its boundary.
set "CLIENT_ARGS=--no-local-fallback"
set "PS_COMMAND=$r=$env:_AW_ROOT; $a=@{}; if ($env:AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION -ceq 'resident') { $i=[IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.UTF8Encoding]::new($false, $true), $false); try { $a.Raw=$i.ReadToEnd() } finally { $i.Dispose() }; $h=[IO.Path]::Combine($r, 'resident-handover.ps1'); if ([IO.File]::Exists($h)) { try { . $h; if (Test-ResidentHandover 'pre' $a.Raw) { exit 0 } } catch {} } }; & ([IO.Path]::Combine($r, 'pre-tool-hook.ps1')) @a; exit $LASTEXITCODE"
goto resolve

:post
set "UNAVAILABLE=agent-worktrees postToolUse: native hook unavailable; completion is unconfirmed; no fallback was run"
set "PS_FAILED=agent-worktrees postToolUse: native hook failed; completion is unconfirmed; no fallback or retry was run"
set "PY_FAILED=agent-worktrees postToolUse: compatibility hook failed; completion is unconfirmed; no fallback or retry was run"
set "RESIDENT=!AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION!"
set "PS_SCRIPT=post-tool-hook.ps1"
rem A timed-out monitor request may still apply; never replay it locally.
set "CLIENT_ARGS=--no-local-fallback"
set "PS_COMMAND=$utf8=[Text.UTF8Encoding]::new($false, $true); $OutputEncoding=$utf8; [Console]::OutputEncoding=$utf8; $i=[IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8, $false); try { $raw=$i.ReadToEnd() } finally { $i.Dispose() }; $r=$env:_AW_ROOT; if ($env:AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION -ceq 'resident' -and -not $env:COPILOT_EXTENSIONS_CONTEXT) { $h=[IO.Path]::Combine($r, 'resident-handover.ps1'); if ([IO.File]::Exists($h)) { try { . $h; if (Test-ResidentHandover 'post' $raw) { exit 0 } } catch {} } }; . ([IO.Path]::Combine($r, 'post-tool-hook.ps1')); Invoke-PostToolHook -Raw $raw; exit 0"

:resolve
set "ROOT="
if not "!COPILOT_PLUGIN_ROOT!"=="" (set "ROOT=!COPILOT_PLUGIN_ROOT!\scripts") else if "!COPILOT_EXTENSIONS_CONTEXT!"=="" set "ROOT=!USERPROFILE!\.agent-worktrees\bin"
if "!ROOT!"=="" goto unavailable
cd /d "!USERPROFILE!" 2>nul || cd /d "%SystemDrive%\" 2>nul
rem Contexts the Python client does not model keep the PowerShell hook.
if not "!COPILOT_EXTENSIONS_CONTEXT!"=="" goto powershell
if not "!AGENT_HOME!"=="" goto powershell
if "!RESIDENT!"=="resident" goto powershell
if not exist "!ROOT!\hook_client.py" goto powershell
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
rem RC 78: no slot client ran past its completeness check, so stdin is unread.
call :slot current-version
if "!RC!"=="78" call :slot last-known-good
if "!RC!"=="78" goto powershell
if not "!RC!"=="0" >&2 echo(!PY_FAILED!
exit /b 0

:powershell
if not exist "!ROOT!\!PS_SCRIPT!" goto unavailable
set "_AW_ROOT=!ROOT!"
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "!PS_COMMAND!"
if not "!errorlevel!"=="0" >&2 echo(!PS_FAILED!
exit /b 0

:unavailable
if "!KIND!"=="postToolUse" goto unavailable_post
echo(!UNAVAILABLE!
exit /b 0

:unavailable_post
>&2 echo(!UNAVAILABLE!
exit /b 0

rem Runs the client from the slot named by marker %1; the client itself checks
rem slot completeness before stdin and exits 78 when the slot is incomplete.
:slot
set "RC=78"
set "VER="
if not exist "!USERPROFILE!\.agent-worktrees\%~1" exit /b 0
set /p VER=<"!USERPROFILE!\.agent-worktrees\%~1"
if "!VER!"=="" exit /b 0
if "!VER!"=="." exit /b 0
if "!VER!"==".." exit /b 0
if not "!VER:/=!"=="!VER!" exit /b 0
if not "!VER:\=!"=="!VER!" exit /b 0
set "SLOT=!USERPROFILE!\.agent-worktrees\versions\!VER!"
if not exist "!SLOT!\.install-complete.json" exit /b 0
set "PY="
if exist "!SLOT!\.venv\Scripts\python.exe" (set "PY=!SLOT!\.venv\Scripts\python.exe") else if exist "!SLOT!\Scripts\python.exe" set "PY=!SLOT!\Scripts\python.exe"
if "!PY!"=="" exit /b 0
"!PY!" -S -B "!ROOT!\hook_client.py" !KIND! !CLIENT_ARGS! --require-slot "!VER!"
set "RC=!errorlevel!"
exit /b 0
