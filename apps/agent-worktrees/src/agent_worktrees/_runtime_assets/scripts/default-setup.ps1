# agent-worktrees:launch-seed-boundary-v1
# agent-worktrees:launch-attempt-boundary-v1
# agent-worktrees:native-setup-owner-v1
<#
.SYNOPSIS
    Default / normalized session setup script for repos.

.DESCRIPTION
    Used by agent-worktrees as the normalized launcher. Prepends any
    repo-provided session PATH directories, runs an optional repo setup hook
    (vault / MCP; context passed by argument, not ambient env), displays a
    brief welcome banner, and launches the Copilot CLI.

    A repo opts into this normalized flow by declaring a ``setup_hook`` in its
    ``.agent-worktrees/config.yaml``. When absent, this script is still used as
    the fallback launcher for repos without their own
    ``tools/setup/setup.ps1``.

    The launcher (launch-session.ps1) sets the working directory before
    calling this script. Context (project) resolves from CWD, git-like --
    no ambient WORKTREE_PROJECT is required.
#>
# PositionalBinding=$false is required here: forwarded Copilot CLI flags
# (--allow-all, --model, --reasoning-effort, --context, --resume=...) use a
# single or double leading dash that PowerShell's named-parameter matcher
# does not recognize as this script's own named parameters (which need an
# exact `-Name` match). Without this, PowerShell falls back to binding them
# POSITIONALLY against this script's own unbound optional string parameters
# (SessionPath / EnvScript / CopilotPath) in declaration order whenever a
# caller omits one of those optional flags by name -- silently mis-routing
# e.g. `--model` into $CopilotPath instead of $CopilotArgs. Forcing
# name-only binding makes every unmatched token fall through to
# $CopilotArgs via ValueFromRemainingArguments, as intended.
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$Machine = $env:COMPUTERNAME,
    [switch]$Recovery,
    # Path to an optional repo setup hook (.ps1). Run before Copilot launches
    # (skipped in -Recovery). Receives -Machine; self-resolves paths via
    # `agent-worktrees get`. It must NOT launch Copilot itself.
    [string]$SetupHook,
    # OS-path-separator-joined directories to prepend to PATH before launch.
    [string]$SessionPath,
    # Path to an optional repo environment-priming script (.bat/.cmd/.ps1).
    # UNLIKE -SetupHook (a child process whose env is discarded), this script's
    # resulting environment is captured and imported into THIS process so the
    # Copilot launched below inherits it (e.g. an Office/SPO OpenEnlistment.bat
    # that sets build vars + PATH). Runs even in -Recovery -- the build env is
    # always needed.
    [string]$EnvScript,
    # Optional project-scoped Copilot executable. When set, use it instead of
    # resolving the ambient `copilot` command from PATH.
    [string]$CopilotPath,
    # Bind native resume after PowerShell parameter parsing, which can split
    # short directory flags containing a Windows drive colon.
    [string]$ExecutionDirectory,
    # Guarded machine-local root exported to the setup hook. An explicit value
    # is validated before the hook runs.
    [string]$ConfigRoot,
    # Exact current runtime interpreter supplied by the launch plan. Direct
    # callers fall back to the installed runtime resolver.
    [string]$RuntimePython,
    [string]$LaunchSeedRecord,
    [string]$LaunchSeedId,
    [string]$LaunchSeedRuntimePython,
    [string]$LaunchSeedPreparation,
    [string]$LaunchSeedNativeRoot,
    [string]$LaunchSeedPreserveId,
    [string]$LaunchNativeResumeSession,
    [switch]$LaunchAutomaticRestore,
    [string]$LaunchAttemptId,
    [string]$LaunchResolutionId,
    [string]$LaunchParentId,
    [string]$NativeArgumentsJson,
    [Parameter(ValueFromRemainingArguments)]
    [string[]]$CopilotArgs
)

$ErrorActionPreference = 'Stop'
if ($PSBoundParameters.ContainsKey('NativeArgumentsJson')) {
    if ($null -ne $CopilotArgs -and $CopilotArgs.Count -gt 0) {
        throw 'Native argument envelope cannot be combined with remaining arguments.'
    }
    if ($PSVersionTable.PSVersion.Major -lt 7) {
        $nativeEnvelope = ConvertFrom-Json -InputObject $NativeArgumentsJson
        if ($null -eq $nativeEnvelope -or $nativeEnvelope.args -isnot [System.Array]) {
            throw 'Native argument envelope must contain an args array.'
        }
        foreach ($nativeArgument in $nativeEnvelope.args) {
            if ($nativeArgument -isnot [string]) {
                throw 'Native argument envelope must contain only strings.'
            }
        }
        $CopilotArgs = [string[]]$nativeEnvelope.args
    } else {
        $nativeDocument = [System.Text.Json.JsonDocument]::Parse($NativeArgumentsJson)
        try {
            $nativeArguments = $nativeDocument.RootElement.GetProperty('args')
            if ($nativeArguments.ValueKind -ne [System.Text.Json.JsonValueKind]::Array) {
                throw 'Native argument envelope must contain an args array.'
            }
            $values = [Collections.Generic.List[string]]::new()
            foreach ($nativeArgument in $nativeArguments.EnumerateArray()) {
                if ($nativeArgument.ValueKind -ne [System.Text.Json.JsonValueKind]::String) {
                    throw 'Native argument envelope must contain only strings.'
                }
                $values.Add($nativeArgument.GetString())
            }
            $CopilotArgs = $values.ToArray()
        } finally { $nativeDocument.Dispose() }
    }
}
if ($ExecutionDirectory) {
    $CopilotArgs = @('-C', $ExecutionDirectory) + $CopilotArgs
}

function Resolve-SetupInstallRoot {
    $seedRoot = Get-Variable -Name LaunchSeedNativeRoot -ValueOnly -ErrorAction SilentlyContinue
    if ($seedRoot -and [IO.Path]::IsPathRooted($seedRoot)) {
        return $seedRoot
    }
    if ($env:AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT) {
        return $env:AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT
    }
    if ($env:AGENT_RT_ROOT) {
        return $env:AGENT_RT_ROOT
    }
    $_fpH = @(
        (Join-Path $PSScriptRoot 'footprint-paths.ps1'),
        (Join-Path $PSScriptRoot '..\bin\footprint-paths.ps1')
    ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if ($_fpH) {
        . $_fpH
        return Resolve-CopilotExtensionRoot -Name 'agent-worktrees'
    }
    $_fpSel = Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'install-footprint'
    $_fpNew = $false
    if (Test-Path -LiteralPath $_fpSel -PathType Leaf) {
        try {
            $_fpItem = Get-Item -LiteralPath $_fpSel -Force -ErrorAction Stop
            if (-not ($_fpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $_fpItem.Length -le 64) {
                $_fs = [IO.File]::Open($_fpSel, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                try {
                    $_buf = New-Object byte[] 65; $_read = 0
                    while ($_read -lt $_buf.Length) {
                        $_n = $_fs.Read($_buf, $_read, $_buf.Length - $_read); if ($_n -eq 0) { break }; $_read += $_n
                    }
                } finally { $_fs.Dispose() }
                if ($_read -le 64) {
                    $_fpNew = ((New-Object Text.UTF8Encoding($false, $true)).GetString($_buf, 0, $_read) -cmatch '^new(?:\r?\n)?\z')
                }
            }
        } catch { }
    }
    if ($_fpNew) {
        return Join-Path $env:USERPROFILE '.copilot-extensions\apps\agent-worktrees'
    }
    return Join-Path $env:USERPROFILE '.agent-worktrees' # footprint-path: allow standalone-fallback
}

function Write-AwSetupFailureTelemetry {
    param([string]$Reason = 'setup_script_failed', [string]$Stage = 'worktree_init')
    try {
        $resolvedRoot = if ($env:AGENT_WORKTREES_CONFIG_DIR -and [IO.Path]::IsPathRooted($env:AGENT_WORKTREES_CONFIG_DIR)) {
            $env:AGENT_WORKTREES_CONFIG_DIR
        } else {
            Resolve-SetupInstallRoot
        }
        if (Get-Command Write-AwFailureTelemetry -ErrorAction SilentlyContinue) {
            Write-AwFailureTelemetry -Stage $Stage -Reason $Reason -Outcome 'failure' -ConfigRoot $resolvedRoot
            return
        }
        if (-not $resolvedRoot -or -not [IO.Path]::IsPathRooted($resolvedRoot) -or $resolvedRoot.StartsWith('\\') -or $resolvedRoot.StartsWith('//')) { return }
        if ($null -ne $script:AwSetupTelemetryInFlight) {
            if ($script:AwSetupTelemetryInFlight.Async.IsCompleted) {
                try { $null = $script:AwSetupTelemetryInFlight.Ps.EndInvoke($script:AwSetupTelemetryInFlight.Async) } catch {}
                try { $script:AwSetupTelemetryInFlight.Ps.Dispose() } catch {}
                $script:AwSetupTelemetryInFlight = $null
            } else {
                return
            }
        }
        $ps = [powershell]::Create()
        $null = $ps.AddScript({
            param($BaseDir, $StageName, $ReasonName)
            try {
                try {
                    $bRoot = [IO.Path]::GetPathRoot($BaseDir)
                    if ($IsWindows -and $bRoot -and [IO.DriveInfo]::new($bRoot).DriveType -eq [IO.DriveType]::Network) { return }
                } catch {}
                $configPath = Join-Path $BaseDir 'telemetry.json'
                if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { return }
                $cfgItem = Get-Item -LiteralPath $configPath -Force -ErrorAction Stop
                if (($cfgItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $cfgItem.Length -gt 65536) { return }
                $parsed = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($configPath, [Text.UTF8Encoding]::new($false))) -ErrorAction Stop
                if ($null -eq $parsed -or $null -eq $parsed.retained_spool) { return }
                $bucketDir = [string]$parsed.retained_spool.directory
                if (-not $bucketDir -or -not [IO.Path]::IsPathRooted($bucketDir) -or $bucketDir.StartsWith('\\') -or $bucketDir.StartsWith('//')) { return }
                try {
                    $dRoot = [IO.Path]::GetPathRoot($bucketDir)
                    if ($IsWindows -and $dRoot -and [IO.DriveInfo]::new($dRoot).DriveType -eq [IO.DriveType]::Network) { return }
                } catch {}
                $retainedDir = Join-Path $bucketDir 'retained'
                if (-not (Test-Path -LiteralPath $retainedDir -PathType Container)) { return }
                $retItem = Get-Item -LiteralPath $retainedDir -Force -ErrorAction Stop
                if ($retItem.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
                $target = Join-Path $retainedDir 'agent-worktrees-shell-telemetry.jsonl'
                if (Test-Path -LiteralPath $target) {
                    $tItem = Get-Item -LiteralPath $target -Force -ErrorAction Stop
                    if (($tItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $tItem.PSIsContainer -or $tItem.Length -ge 4194304) { return }
                }
                $ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                $line = ('{"attempt":1,"kind":"stage","outcome":"failure","reason":"' + $ReasonName +
                    '","source":"agent-worktrees","source_schema":"worktrees.lifecycle.v2","stage":"' + $StageName +
                    '","ts":' + $ts + '}' + "`n")
                [IO.File]::AppendAllText($target, $line, [Text.UTF8Encoding]::new($false))
            } catch {}
        }).AddArgument($resolvedRoot).AddArgument($Stage).AddArgument($Reason)
        $async = $ps.BeginInvoke()
        if ($async.AsyncWaitHandle.WaitOne(500)) {
            try { $null = $ps.EndInvoke($async) } finally { $ps.Dispose() }
        } else {
            $script:AwSetupTelemetryInFlight = @{ Ps = $ps; Async = $async }
            try { $null = $ps.BeginStop($null, $null) } catch {}
        }
    } catch {}
}

function Get-SetupRuntimePython {
    if ($RuntimePython) { return $RuntimePython }
    $runtimeRoot = Resolve-SetupInstallRoot
    $resolver = Join-Path $runtimeRoot 'bin\resolve-runtime.ps1'
    if (-not (Test-Path -LiteralPath $resolver)) { return $null }
    $previousRoot = $env:AGENT_RT_ROOT
    $AwPy = $null
    try {
        $env:AGENT_RT_ROOT = $runtimeRoot
        . $resolver
        return $AwPy
    } finally {
        if ($null -eq $previousRoot) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue }
        else { $env:AGENT_RT_ROOT = $previousRoot }
    }
}

$nativeSetup = $null
$nativeSetupExit = $null
if ($LaunchSeedPreparation) {
    if (
        $LaunchSeedPreparation -notin @('seed', 'admission') -or -not $LaunchSeedRecord -or
        -not [IO.Path]::IsPathRooted($LaunchSeedNativeRoot) -or
        (($LaunchAttemptId -or $LaunchResolutionId -or $LaunchParentId) -and
            (-not $LaunchAttemptId -or -not $LaunchResolutionId))
    ) { throw 'Native setup correlation or admission is incomplete.' }
    . (Join-Path $PSScriptRoot 'native-seed-boundary.ps1')
    $hostProcess = [Diagnostics.Process]::GetCurrentProcess()
    $setupArguments = @(
        '--phase', 'setup', '--record', $LaunchSeedRecord,
        '--pid', [string]$PID, '--process-start-time',
        $hostProcess.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(
            [Globalization.CultureInfo]::InvariantCulture
        )
    )
    if ($LaunchSeedPreparation -eq 'admission') { $setupArguments += '--admission-only' }
    if ($LaunchAutomaticRestore) { $setupArguments += '--automatic-restore' }
    foreach ($pair in @(
        @('--seed-id', $LaunchSeedId), @('--preserve-seed-id', $LaunchSeedPreserveId),
        @('--native-resume-session', $LaunchNativeResumeSession),
        @('--launch-attempt-id', $LaunchAttemptId), @('--launch-resolution-id', $LaunchResolutionId),
        @('--launch-parent-id', $LaunchParentId)
    )) {
        if ($pair[1]) { $setupArguments += @($pair[0], $pair[1]) }
    }
    $nativeSetup = Invoke-AwNativeSeedPhase $LaunchSeedNativeRoot (
        $setupArguments + @('--', $hostProcess.MainModule.FileName, '-NoProfile', '-NoLogo', '-File', $PSCommandPath)
    )
    if (
        -not $nativeSetup -or $nativeSetup.version -ne 1 -or
        -not $nativeSetup.attempt_id -or -not $nativeSetup.resolution_id -or -not $nativeSetup.operation_id
    ) { throw 'Native setup preparation is unconfirmed; no backend started.' }
    $nativeSetupRecord = $LaunchSeedRecord
    $nativeSetupCallback = @(
        '--record', $nativeSetupRecord, '--launch-attempt-id', [string]$nativeSetup.attempt_id,
        '--launch-resolution-id', [string]$nativeSetup.resolution_id,
        '--operation-id', [string]$nativeSetup.operation_id
    )
    if ($nativeSetup.parent_id) { $nativeSetupCallback += @('--launch-parent-id', [string]$nativeSetup.parent_id) }
    $LaunchSeedId = [string]$nativeSetup.setup_seed_id
    if (-not $LaunchSeedId) { $LaunchSeedRecord = '' }
    $LaunchAttemptId = [string]$nativeSetup.attempt_id
    $LaunchResolutionId = [string]$nativeSetup.resolution_id
    $LaunchParentId = [string]$nativeSetup.operation_id
    Remove-Item Env:AGENT_WORKTREES_LAUNCH_EXECUTION -ErrorAction SilentlyContinue
}

Get-ChildItem Env:AGENT_WORKTREES_IDENTITY_VAULT_* -ErrorAction SilentlyContinue |
    Remove-Item -ErrorAction SilentlyContinue

try {
# ── --stdio (ACP) mode: keep human output off the JSON-RPC channel ────────
# In --stdio mode stdout is the ACP JSON-RPC stream (SSH merges Information into
# stdout), so redirect all Write-Host to stderr. The repo setup hook runs as a
# child process, so its output is redirected at invocation (below).
$script:StdioMode = ($CopilotArgs -contains '--stdio')
if ($script:StdioMode) {
    function global:Write-Host {
        param(
            [Parameter(Position = 0, ValueFromRemainingArguments)]
            [object[]]$Object,
            [switch]$NoNewline,
            [ConsoleColor]$ForegroundColor,
            [ConsoleColor]$BackgroundColor
        )
        $text = ($Object -join ' ')
        if ($NoNewline) { [Console]::Error.Write($text) } else { [Console]::Error.WriteLine($text) }
    }
}

# ── Guarded setup configuration root ─────────────────────────────────────
# setup_hook is the supported cooperative writer boundary. Resolve its
# machine-local root, or validate an explicit caller-supplied root, before the
# hook gets a chance to execute.
if ($SetupHook -and -not $Recovery) {
    $guardPython = Get-SetupRuntimePython
    $guardPythonExecutable = $null
    if ($guardPython) {
        $isPath = [IO.Path]::IsPathRooted($guardPython) -or
            $guardPython.Contains('\') -or $guardPython.Contains('/')
        if ($isPath) {
            if (Test-Path -LiteralPath $guardPython -PathType Leaf) {
                $guardPythonExecutable = (Get-Item -LiteralPath $guardPython).FullName
            }
        } else {
            $commandName = [Management.Automation.WildcardPattern]::Escape($guardPython)
            $guardPythonCommand = Get-Command $commandName -CommandType Application `
                -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($guardPythonCommand) {
                $guardPythonExecutable = $guardPythonCommand.Source
            }
        }
    }
    if (-not $guardPythonExecutable) {
        Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
        [Console]::Error.WriteLine(
            'ERROR: agent-worktrees runtime is unavailable; cannot validate the setup config root.'
        )
        exit 3
    }
    $configRootArgs = @('-I', '-m', 'agent_worktrees', 'config-root')
    if ($ConfigRoot) {
        $configRootArgs += @('--destination', $ConfigRoot)
    }
    $guardedConfigRoot = (& $guardPythonExecutable @configRootArgs | Out-String).Trim()
    $configRootExit = $LASTEXITCODE
    if ($configRootExit -ne 0) {
        Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
        exit $configRootExit
    }
    if (-not $guardedConfigRoot) {
        Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
        [Console]::Error.WriteLine('ERROR: agent-worktrees returned an empty setup config root.')
        exit 3
    }
}

# ── Session PATH prepend (generic; repo-provided dirs) ───────────────────
if ($SessionPath) {
    $dirs = $SessionPath.Split([IO.Path]::PathSeparator) | Where-Object { $_ }
    if ($dirs) {
        $env:PATH = ($dirs -join [IO.Path]::PathSeparator) + [IO.Path]::PathSeparator + $env:PATH
    }
}

# ── Enlistment env priming (repo env_script) ─────────────────────────────
# Run the repo's env-priming script in a child cmd, snapshot the resulting
# environment, and import it into THIS process so the Copilot exec below
# inherits the build environment. This is the whole point of env_script vs a
# setup hook (whose child-process env would be lost). Runs even in recovery.
# The script's own output is silenced (`>nul 2>&1`); only the `set` dump is
# captured, so nothing leaks onto the ACP stdout channel.
if ($EnvScript) {
    if (Test-Path -LiteralPath $EnvScript) {
        Write-Host "  Env:      $EnvScript" -ForegroundColor DarkGray
        $captured = & cmd.exe /c "call `"$EnvScript`" >nul 2>&1 && set" 2>$null
        # A parent that upper-cased the block (e.g. Python's os.environ) makes
        # `set` echo SYSTEMROOT; restore the standard spelling. Win32 keeps an
        # existing name's casing on update, so a re-cased name is removed first.
        $canonical = @{}
        foreach ($known in 'SystemRoot', 'SystemDrive', 'ComSpec', 'Path', 'windir', 'ProgramFiles',
            'ProgramFiles(x86)', 'ProgramW6432', 'ProgramData', 'CommonProgramFiles',
            'CommonProgramFiles(x86)', 'CommonProgramW6432', 'DriverData', 'PSModulePath') {
            $canonical[$known] = $known
        }
        $existingKeys = @{}
        foreach ($key in [Environment]::GetEnvironmentVariables('Process').Keys) { $existingKeys[$key] = $key }
        foreach ($line in $captured) {
            $eq = $line.IndexOf('=')
            if ($eq -gt 0) {
                $name = $line.Substring(0, $eq)
                $value = $line.Substring($eq + 1)
                if ($name -ceq $name.ToUpperInvariant() -and $canonical.ContainsKey($name)) {
                    $name = $canonical[$name]
                }
                $existingKey = $existingKeys[$name]
                if ($existingKey -and $existingKey -cne $name) {
                    [Environment]::SetEnvironmentVariable($existingKey, $null, 'Process')
                }
                if ($name.ToUpperInvariant().StartsWith('AGENT_WORKTREES_IDENTITY_VAULT_')) {
                    continue
                }
                [Environment]::SetEnvironmentVariable($name, $value, 'Process')
                $existingKeys[$name] = $name
            }
        }
    } else {
        Write-Warning "env_script not found: $EnvScript"
    }
}

Get-ChildItem Env:AGENT_WORKTREES_IDENTITY_VAULT_* -ErrorAction SilentlyContinue |
    Remove-Item -ErrorAction SilentlyContinue

# ── Environment ──────────────────────────────────────────────────────────
# Fast local project label without spawning a blocking CLI subprocess before Copilot.
$project = Split-Path -Leaf $PWD
$env:WORKTREE_MACHINE = $Machine

# ── Repo setup hook (vault / MCP; repo-specific) ─────────────────────────
# Runs before launch, context passed by argument. Skipped in recovery so a
# broken hook can never lock the operator out of a recovery session. A
# non-zero exit warns but does not abort the launch.
if ($SetupHook -and -not $Recovery) {
    $env:AGENT_WORKTREES_CONFIG_ROOT = $guardedConfigRoot
    if (Test-Path -LiteralPath $SetupHook) {
        Write-Host "  Setup:    $SetupHook" -ForegroundColor DarkGray
        if ($script:StdioMode) {
            # Keep the hook's stdout off the ACP channel.
            & pwsh.exe -NoProfile -NoLogo -File $SetupHook -Machine $Machine 2>&1 |
                ForEach-Object { [Console]::Error.WriteLine($_) }
        } else {
            & pwsh.exe -NoProfile -NoLogo -File $SetupHook -Machine $Machine
        }
        if ($LASTEXITCODE -ne 0) {
            Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
            Write-Warning "Setup hook exited with code $LASTEXITCODE; continuing to launch."
        }
    } else {
        Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
        Write-Warning "Setup hook not found: $SetupHook"
    }
}

# ── Welcome banner ───────────────────────────────────────────────────────
# Read HEAD directly (<1 ms) instead of spawning git branch / git status across large repos.
$branch = '(detached)'
$gitCmd = $null
try {
    $dotGit = Join-Path $PWD.ProviderPath '.git'
    $gitDir = $null
    if (Test-Path -LiteralPath $dotGit -PathType Container) {
        $gitDir = $dotGit
    } elseif (Test-Path -LiteralPath $dotGit -PathType Leaf) {
        $gitPtr = [IO.File]::ReadAllText($dotGit).Trim()
        if ($gitPtr -match '^gitdir:\s*(.+)$') {
            $rawDir = $Matches[1].Trim()
            $gitDir = if ([IO.Path]::IsPathRooted($rawDir)) { $rawDir } else { Join-Path $PWD.ProviderPath $rawDir }
        }
    }
    if ($gitDir) {
        $headFile = Join-Path $gitDir 'HEAD'
        if (Test-Path -LiteralPath $headFile -PathType Leaf) {
            $headText = [IO.File]::ReadAllText($headFile).Trim()
            if ($headText -match '^ref:\s*refs/heads/(.+)$') { $branch = $Matches[1] }
        }
    }
} catch {}

Write-Host ''
Write-Host "  Project:  $project" -ForegroundColor Cyan
Write-Host "  Branch:   $branch"
Write-Host "  Machine:  $Machine"
Write-Host "  Path:     $PWD"
Write-Host ''

# ── Launch Copilot ───────────────────────────────────────────────────────
# Stage 3 (copilot_invoked): fired right before Copilot actually starts, off the
# critical path (no synchronous get worktree-id subprocess before Copilot).
function Invoke-CopilotInvokedLog {
    $awPy = Get-SetupRuntimePython
    if (-not ($awPy -and (Test-Path -LiteralPath $awPy))) { return }
    try {
        $wtId = if ($LaunchSeedRecord) { [IO.Path]::GetFileNameWithoutExtension($LaunchSeedRecord) }
                elseif ($nativeSetupRecord) { [IO.Path]::GetFileNameWithoutExtension($nativeSetupRecord) }
                else { $null }
        if (-not $wtId) { return }
        Start-Process -FilePath 'conhost.exe' -ArgumentList (@('--headless', "`"$awPy`"",
            '-I', '-m', 'agent_worktrees', 'activity-log', 'copilot_invoked',
            '--worktree-id', $wtId, '--source', 'launcher')) `
            -WindowStyle Hidden -ErrorAction Stop | Out-Null
    } catch { }
}

function Resolve-CopilotApplication {
    <# Forwarders may route literal multiline prompts through cmd.exe. Prefer
       a concrete CLI, retaining the original fallback when none is available.
       On Windows, reject non-executable shims (such as extensionless npm POSIX
       shell scripts) before recording fallbacks or returning a candidate. #>
    $isWindowsHost = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
    $commands = @(Get-Command copilot -CommandType Application -All `
        -ErrorAction SilentlyContinue)
    if ($isWindowsHost) {
        $commands += @(Get-Command copilot -CommandType ExternalScript -All `
            -ErrorAction SilentlyContinue)
    }
    $windowsNative = @('.exe', '.com')
    $windowsWrappers = @('.cmd', '.bat', '.ps1')
    $windowsAllowed = $windowsNative + $windowsWrappers
    $fallback = $null
    $windowsAppsFallback = $null
    foreach ($command in $commands) {
        $source = [string]$command.Source
        if (-not $source) { continue }
        $ext = [IO.Path]::GetExtension($source)
        if ($isWindowsHost -and ($ext -notin $windowsAllowed)) { continue }
        if (
            $source -notmatch '\\WindowsApps\\' -and
            (Test-Path -LiteralPath $source -PathType Leaf)
        ) {
            if (-not $fallback) { $fallback = $command }
            if ($ext -in $windowsWrappers) { continue }
            $companion = Join-Path (Split-Path -Parent $source) 'copilot'
            if (Test-Path -LiteralPath $companion -PathType Leaf) {
                $stream = $null
                try {
                    $stream = [IO.File]::OpenRead($companion)
                    $prefix = [byte[]]::new(512)
                    $count = $stream.Read($prefix, 0, $prefix.Length)
                    if ([Text.Encoding]::UTF8.GetString($prefix, 0, $count).Contains('vscode-copilot-launcher')) {
                        continue
                    }
                } catch [IO.IOException] {
                    continue
                } catch [UnauthorizedAccessException] {
                    continue
                } finally {
                    if ($stream) { $stream.Dispose() }
                }
            }
            return $command
        }
        if (
            $source -match '\\WindowsApps\\' -and
            -not $windowsAppsFallback -and
            (Test-Path -LiteralPath $source) -and
            -not (Test-Path -LiteralPath $source -PathType Container)
        ) {
            $windowsAppsFallback = $command
        }
    }
    if ($fallback) { return $fallback }
    if ($windowsAppsFallback) { return $windowsAppsFallback }
    return $null
}

function Invoke-CopilotBackend {
    param([string]$Executable, [string[]]$LeadingArgs = @())
    $backendRecord = $LaunchSeedRecord
    if (
        -not $backendRecord -and $nativeSetup -and
        [IO.Path]::GetFileName($Executable) -in @('copilot', 'copilot.exe')
    ) {
        $contractDiagnostics = @{}
        $headedSupported = Test-AwHeadedPreparation $LaunchSeedNativeRoot (
            Get-AwNativeSeedRuntime $LaunchSeedNativeRoot
        ) -Diagnostics $contractDiagnostics
        if ($contractDiagnostics['timed_out'] -eq $true) {
            Write-AwNativeSeedContractProbeTimeout -Diagnostics $contractDiagnostics
            $global:LASTEXITCODE = 3
            return
        }
        if ($headedSupported) { $backendRecord = $nativeSetupRecord }
    }
    if (-not $backendRecord) {
        if (
            -not $nativeSetup -and $LeadingArgs.Count -eq 0 -and
            [IO.Path]::GetFileName($Executable) -in @('copilot', 'copilot.exe')
        ) {
            $backendPython = Get-SetupRuntimePython
            if (-not $backendPython -and $env:AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT) {
                Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
                throw 'Normalized Copilot runtime is unavailable; no backend started.'
            }
            if ($backendPython) {
                if (-not (Test-Path -LiteralPath $backendPython -PathType Leaf)) {
                    Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
                    throw 'Normalized Copilot runtime is unavailable; no backend started.'
                }
                & $backendPython -I -m agent_worktrees.normalized_backend -- $Executable @CopilotArgs
                return
            }
        }
        $consoleControl = $null
        try {
            if ($nativeSetup) { $consoleControl = Register-AwNativeSeedConsoleControl }
            & $Executable @LeadingArgs @CopilotArgs
        } finally {
            if ($consoleControl) {
                $null = [AwNativeSeed.ConsoleControl]::SetConsoleCtrlHandler($consoleControl.Pointer, $false)
                [GC]::KeepAlive($consoleControl.Callback)
            }
        }
        return
    }
    if ($LaunchSeedNativeRoot -and [IO.Path]::GetExtension($Executable) -notin @('.cmd', '.bat')) {
        if ([IO.Path]::GetExtension($Executable) -eq '.ps1') {
            $LeadingArgs = @('-NoProfile', '-NoLogo', '-File', $Executable) + $LeadingArgs
            $Executable = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
        }
        $code = Invoke-AwNativeSeedBackend -Root $LaunchSeedNativeRoot -Record $backendRecord `
            -SeedId $LaunchSeedId -Command (@($Executable) + $LeadingArgs + $CopilotArgs) `
            -LaunchAttemptId $LaunchAttemptId -LaunchResolutionId $LaunchResolutionId -LaunchParentId $LaunchParentId `
            -AdmissionOnly:($LaunchSeedPreparation -eq 'admission') `
            -PreserveSeedId $LaunchSeedPreserveId -NativeResumeSession $LaunchNativeResumeSession `
            -AutomaticRestore:$LaunchAutomaticRestore
        $global:LASTEXITCODE = $code
        return
    }
    if ($LaunchSeedNativeRoot) {
        $runtime = Get-AwNativeSeedRuntime $LaunchSeedNativeRoot
        if ($runtime) { $LaunchSeedRuntimePython = $runtime.Python }
    }
    if (-not $LaunchSeedRuntimePython -or -not (Test-Path -LiteralPath $LaunchSeedRuntimePython -PathType Leaf)) {
        throw 'Launch-seed runtime is unavailable; the prompt remains staged.'
    }
    if ([IO.Path]::GetExtension($Executable) -eq '.ps1') {
        $LeadingArgs = @('-NoProfile', '-NoLogo', '-File', $Executable) + $LeadingArgs
        $Executable = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    }
    $attemptArgs = @()
    if ($LaunchAttemptId -or $LaunchResolutionId -or $LaunchParentId) {
        if (-not $LaunchAttemptId -or -not $LaunchResolutionId) {
            throw 'Launch-attempt correlation is incomplete; no backend started.'
        }
        $attemptArgs = @('--launch-attempt-id', $LaunchAttemptId, '--launch-resolution-id', $LaunchResolutionId)
        if ($LaunchParentId) { $attemptArgs += @('--launch-parent-id', $LaunchParentId) }
    }
    & $LaunchSeedRuntimePython -I -m agent_worktrees.launch_seed_exec `
        --invoke --record $LaunchSeedRecord --seed-id $LaunchSeedId @attemptArgs -- $Executable @LeadingArgs @CopilotArgs
}

$copilotCmd = if ($CopilotPath) { $null } else { Resolve-CopilotApplication }
# This session's own worktree directory -- captured before launch so the
# fsmonitor teardown below (in `finally`) targets the exact directory this
# script's `git`/Copilot invocations may have lazily started a daemon for,
# regardless of which branch below (or none, on an early error exit) ran.
$launchWorktreePath = $PWD.ProviderPath
try {
    if ($CopilotPath) {
        $overrideCmd = Get-Command $CopilotPath -ErrorAction SilentlyContinue
        if (-not $overrideCmd) {
            Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
            Write-Error "Configured Copilot executable not found: $CopilotPath"
            exit 1
        }
        Invoke-CopilotInvokedLog
        Invoke-CopilotBackend $overrideCmd.Source
    } elseif (-not $copilotCmd) {
        $ghCmd = Get-Command gh -ErrorAction SilentlyContinue
        if ($ghCmd) {
            Invoke-CopilotInvokedLog
            Invoke-CopilotBackend $ghCmd.Source @('copilot')
        } else {
            Write-AwSetupFailureTelemetry -Reason 'setup_script_failed'
            Write-Error 'Neither copilot nor gh found on PATH.'
            exit 1
        }
    } else {
        Invoke-CopilotInvokedLog
        Invoke-CopilotBackend $copilotCmd.Source
    }
} finally {
    # worktree-finality-and-obligations: stop this worktree's fsmonitor
    # daemon deterministically when the hosted Copilot process exits -- for
    # ANY reason (clean exit, Ctrl+C, mux pane/window close) -- instead of
    # relying solely on the resident status-monitor's best-effort mux-dark
    # reap sweep, which only reaps while that SEPARATE process happens to be
    # alive and observing this worktree's mux session at the right moment.
    # This is the deterministic owner of the relationship: the process that
    # hosts Copilot in this worktree is exactly the one whose lifecycle
    # should bound the daemon's. Best-effort/non-fatal -- a missing git, a
    # missing daemon, a disabled fsmonitor, or a since-removed directory are
    # all silently fine outcomes here (mirrors
    # `tracking.stop_fsmonitor_daemon`'s own contract).
    $copilotExitCode = $LASTEXITCODE
    $fsmonitorGitCmd = $gitCmd
    if (-not $fsmonitorGitCmd) {
        $fsmonitorGitCmd = Get-Command git -ErrorAction SilentlyContinue
    }
    if ($fsmonitorGitCmd -and (Test-Path -LiteralPath $launchWorktreePath)) {
        try {
            & $fsmonitorGitCmd.Source -C $launchWorktreePath `
                fsmonitor--daemon stop 2>$null | Out-Null
        } catch { }
    }
}

if ($null -eq $copilotExitCode) { $copilotExitCode = 0 }
$nativeSetupExit = $copilotExitCode
exit $copilotExitCode
} finally {
    if ($nativeSetup) {
        if ($null -eq $nativeSetupExit) {
            $outcome = @('--phase', 'interrupted') + $nativeSetupCallback
        } else {
            $outcome = @('--phase', 'returned', '--exit-code', [string]$nativeSetupExit) + $nativeSetupCallback
        }
        $null = Invoke-AwNativeSeedPhase $LaunchSeedNativeRoot $outcome
    }
}
