$ErrorActionPreference = 'Stop'
function Write-WorktreesEntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-worktrees -Source agent-worktrees-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (Worktrees entry); inspect command-error discovery') }
        catch {}
    }
}

function Exit-WorktreesEntry {
    param([int]$Code, [string]$Cause = 'runtime-selection-failed')
    if ($Code -ne 0) { Write-WorktreesEntryError $Code $Cause }
    exit $Code
}

trap {
    Write-WorktreesEntryError $null explicit-error
    break
}

$env:PYTHONUTF8 = '1'
$forwardArgs = @($args)
$hasPipelineInput = $MyInvocation.ExpectingInput -and $MyInvocation.Line
$pipelineInput = if ($hasPipelineInput) { @(Get-Variable input -ValueOnly) } else { @() }

$payloadRoot = [Environment]::GetEnvironmentVariable(
    'AGENT_WORKTREES_PAYLOAD_ROOT',
    'Process'
)
if (-not $payloadRoot -or -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    [Console]::Error.WriteLine('[agent-worktrees] owning payload root is unavailable.')
    Exit-WorktreesEntry 126 entrypoint-unavailable
}
$payloadRoot = (Resolve-Path -LiteralPath $payloadRoot).Path
$_awUpdateCaller = $PSCommandPath
$_awUpdatePayload = $true
. (Join-Path $payloadRoot 'bin\agent-worktrees-update-entry.ps1') @args
if ($_awUpdateHandled) { Exit-WorktreesEntry $LASTEXITCODE bootstrap-failed }
$passiveObservation = $false
$readinessEntry = $false
$skipProject = $false
$worktreesAlias = $false
$firstArgument = $true
foreach ($argument in $forwardArgs) {
    if ($firstArgument) {
        $firstArgument = $false
        if ($argument -ceq 'agent-worktrees') { continue }
    }
    if ($skipProject) { $skipProject = $false; continue }
    if ($argument -in @('--project', '-p')) { $skipProject = $true; continue }
    if ($argument -like '--project=*') { continue }
    if ($argument -in @('worktree', 'worktrees') -and -not $worktreesAlias) {
        $worktreesAlias = $true
        continue
    }
    $passiveObservation = $argument -in @('worktree-observations', 'worktree-observation-history', 'worktree-data-read')
    $readinessEntry = $argument -cin @('installer-readiness', 'invocation-contract')
    break
}
$scriptDir = Join-Path $payloadRoot 'scripts'
$modeRunner = Join-Path $scriptDir 'installation-context\installation-context.ps1'
$runtimeResolver = Join-Path $scriptDir 'resolve-runtime.ps1'
$installer = Join-Path $scriptDir 'install.ps1'
$legacyRoot = Join-Path $env:USERPROFILE '.agent-worktrees' # marketplace-isolation: allow legacy compatibility root

function Get-BootTraceIsoTimestamp {
    return [DateTimeOffset]::UtcNow.ToString('yyyy-MM-ddTHH:mm:sszzz')
}

function Escape-BootTraceJson([string]$Value) {
    if ($null -eq $Value) { return '' }
    return $Value.Replace('\', '\\').Replace('"', '\"')
}

function Write-BootTraceRecord(
    [string]$Phase,
    [long]$TimestampMs,
    [string]$DispatchPath = ''
) {
    if (-not $runtimeRoot) { return }
    # Never force-create the LEGACY root purely to write a boot-trace
    # record: an ordinary read-only command (e.g. --version) against an
    # already-resolved runtime in legacy-default mode must stay side-
    # effect-free, an invariant this repo tests extensively (Copilot
    # review follow-up, PR #3310 -- distinct from the namespaced-cell
    # case below, where a resolved ACTIVE context is always expected to
    # get its own directory touched regardless). A genuine first-ever
    # legacy install is NOT suppressed by this guard: `$script:willProvision`
    # is set true as soon as self-provisioning is actually committed to
    # (see the call site below), which creates the legacy root eagerly so
    # even the earlier `resolver-loaded`/`shim-start` phases -- emitted
    # before `provision-start`'s own explicit `New-Item` -- are captured
    # instead of silently dropped (Copilot review follow-up, PR #3310).
    if ($runtimeRoot -eq $legacyRoot -and -not (Test-Path -LiteralPath $runtimeRoot)) {
        if (-not $script:willProvision) { return }
        try {
            New-Item -ItemType Directory -Path $runtimeRoot -Force -ErrorAction Stop | Out-Null
        } catch {
            return
        }
    }
    $bootTraceLogPath = Join-Path $runtimeRoot 'logs\activity.jsonl'
    try {
        [IO.Directory]::CreateDirectory((Split-Path -Parent $bootTraceLogPath)) | Out-Null
        $parts = [System.Collections.Generic.List[string]]::new()
        [void]$parts.Add('"ts":"' + (Escape-BootTraceJson (Get-BootTraceIsoTimestamp)) + '"')
        [void]$parts.Add('"event":"boot_trace"')
        [void]$parts.Add('"plugin":"agent-worktrees"')
        [void]$parts.Add('"phase":"' + (Escape-BootTraceJson $Phase) + '"')
        [void]$parts.Add('"t_ms":' + $TimestampMs)
        [void]$parts.Add('"pid":' + $PID)
        $hostName = [Environment]::MachineName
        if ($hostName) {
            [void]$parts.Add('"host":"' + (Escape-BootTraceJson $hostName) + '"')
        }
        [void]$parts.Add('"source":"launcher"')
        if ($DispatchPath) {
            [void]$parts.Add('"path":"' + (Escape-BootTraceJson $DispatchPath) + '"')
        }
        $line = '{' + ($parts -join ',') + '}'
        # See `powershell-shim.tmpl`'s own identical `AppendAllText` comment
        # for the full synchronous-write-latency rationale (Copilot review,
        # PR #3310): a real, bounded tradeoff, never a fire-and-forget
        # guarantee, kept synchronous deliberately rather than backgrounded.
        [IO.File]::AppendAllText(
            $bootTraceLogPath,
            $line + [Environment]::NewLine,
            [Text.UTF8Encoding]::new($false)
        )
        Invoke-BootTraceMaybePrune -LogPath $bootTraceLogPath
    } catch {}
}

# Mirrors agent_worktrees.activity._maybe_prune/_prune's own retention window
# (RETENTION_DAYS=7, _PRUNE_SIZE_BYTES=512*1024) so a launch that emits
# boot_trace lines but never triggers a later Python-side log_event() call
# does not grow activity.jsonl unbounded.
#
# The rewrite itself is NEVER run inline here. This function can run on
# every single launch (including a key/action dispatched from a live
# picker session), and rewriting a multi-megabyte log line-by-line takes
# several seconds -- long enough to freeze that picker between keypresses.
# Instead, once the file is large, this claims the current debounce
# window's marker (see Invoke-ClaimPruneMarker) and hands the actual
# rewrite to a detached, windowless `agent_worktrees activity-prune-worker`
# child -- mirroring the Python-side activity._dispatch_background_prune --
# so the caller never waits on it. Best-effort throughout: a pruning
# failure (or a runtime not yet resolved to dispatch the worker with)
# never affects the caller.
function Invoke-BootTraceMaybePrune([string]$LogPath) {
    try {
        $info = Get-Item -LiteralPath $LogPath -ErrorAction Stop
        if ($info.Length -lt 524288) { return }
    } catch { return }
    if (-not $script:python) { return }  # no runtime yet to dispatch the worker with
    if (-not (Invoke-ClaimPruneMarker -LogPath $LogPath)) { return }
    try {
        Start-Process -FilePath 'conhost.exe' -ArgumentList (@(
            '--headless', "`"$script:python`"", '-I', '-m', 'agent_worktrees',
            'activity-prune-worker', "`"$LogPath`"", '7'
        )) -WindowStyle Hidden -ErrorAction Stop | Out-Null
    } catch {}
}

# Atomically claims *this debounce window's* dispatch slot for $LogPath, so
# a burst of concurrent launches -- all seeing the log large at the same
# time -- dispatches at most one background prune for this window, not one
# per launch. Mirrors the Python-side activity._claim_prune_marker: each
# window gets its own marker file (named by its epoch-hour bucket number),
# claimed with an exclusive create (`CreateNew`, which throws if the file
# already exists). Unlike a single shared marker refreshed in place, there
# is no separate "renew a stale marker" step and therefore no window where
# multiple processes can all believe they renewed the same claim.
function Invoke-ClaimPruneMarker([string]$LogPath) {
    $bucket = [long][Math]::Floor(
        ((Get-Date).ToUniversalTime() - [datetime]'1970-01-01').TotalSeconds / 3600
    )
    $marker = "$LogPath.prune-marker.$bucket"
    try {
        $fs = [IO.File]::Open($marker, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
        $fs.Dispose()
    } catch {
        return $false
    }
    # Cleans up markers at least 2 whole windows behind $bucket -- never the
    # immediately-preceding one ($bucket - 1). Mirrors the Python-side
    # activity._PRUNE_MARKER_CLEANUP_GRACE_WINDOWS: a caller that read the
    # clock right at the previous window's tail and was then descheduled
    # before its (otherwise instantaneous) exclusive create can still be
    # holding that bucket's claim-in-flight -- deleting it here would let
    # that delayed caller's create succeed a second time once it resumes,
    # dispatching a duplicate worker. Requiring a full extra window's worth
    # of delay between reading the clock and one file-create call makes
    # that race a scheduling pathology, not a realistic occurrence -- same
    # best-effort posture as the rest of this module.
    try {
        $dir = Split-Path -Parent $LogPath
        $leaf = Split-Path -Leaf $LogPath
        $cutoff = $bucket - 1
        Get-ChildItem -LiteralPath $dir -Filter "$leaf.prune-marker.*" -ErrorAction SilentlyContinue |
            Where-Object {
                $siblingBucket = $null
                [long]::TryParse(
                    $_.Name.Substring("$leaf.prune-marker.".Length), [ref]$siblingBucket
                ) -and $siblingBucket -lt $cutoff
            } |
            Remove-Item -Force -ErrorAction SilentlyContinue
    } catch {}
    return $true
}



function Write-BootTrace([string]$Phase, [string]$DispatchPath = '') {
    $timestampMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    Write-BootTraceRecord -Phase $Phase -TimestampMs $timestampMs -DispatchPath $DispatchPath
    if (-not $env:COPILOT_EXTENSIONS_BOOT_TRACE) { return }
    $plugin = if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN) {
        $env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN
    } else {
        'agent-worktrees'
    }
    $line = "::boot-trace:: plugin=$plugin phase=$Phase t=$timestampMs"
    if ($DispatchPath) { $line += " path=$DispatchPath" }
    [Console]::Error.WriteLine($line)
}
if (
    -not (Test-Path -LiteralPath $modeRunner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runtimeResolver -PathType Leaf) -or
    -not (Test-Path -LiteralPath $installer -PathType Leaf)
) {
    [Console]::Error.WriteLine(
        '[agent-worktrees] installation-context runtime support is unavailable.'
    )
    Exit-WorktreesEntry 126 entrypoint-unavailable
}

$hostExe = (Get-Process -Id $PID).Path
if (-not $hostExe) {
    [Console]::Error.WriteLine('[agent-worktrees] PowerShell host executable is unavailable.')
    Exit-WorktreesEntry 126 entrypoint-unavailable
}

$runtimeRoot = $legacyRoot
$context = ''
$resolutionStatus = 'ready'
$resolutionReason = 'policy-default-false'
$actualMode = 'legacy'
$desiredMode = 'legacy'
$policy = Join-Path $env:USERPROFILE '.copilot-extensions\installation-mode.json'
$policyPresent = (
    (Test-Path -LiteralPath $policy) -or
    $null -ne (Get-Item -LiteralPath $policy -Force -ErrorAction SilentlyContinue)
)
$statusArgs = @{
    Action = 'status'
    PayloadRoot = $payloadRoot
    PluginId = 'agent-worktrees'
    LegacyRoot = $legacyRoot
    WithContextValidation = $true
    ExpectedPluginId = 'agent-worktrees'
    ExpectedPayloadRoot = $payloadRoot
}
if ($env:COPILOT_EXTENSIONS_CONTEXT) {
    $statusArgs.Context = $env:COPILOT_EXTENSIONS_CONTEXT
    $durableHome = $env:COPILOT_EXTENSIONS_CONTEXT
    1..5 | ForEach-Object { $durableHome = Split-Path -Parent $durableHome }
    $statusArgs.DurableHome = $durableHome
}
# Invoke in a child script scope, retaining native types but no receipt state
# between the initial, pre-provision and post-provision checks.
$resolutionJson = @(& $modeRunner @statusArgs)
if ($LASTEXITCODE -ne 0) {
    [Console]::Error.WriteLine(
        '[agent-worktrees] installation context could not be resolved.'
    )
    Exit-WorktreesEntry 126
}
try {
    $resolution = ($resolutionJson -join "`n") | ConvertFrom-Json
} catch {
    [Console]::Error.WriteLine(
        '[agent-worktrees] installation context returned malformed status.'
    )
    Exit-WorktreesEntry 126
}
$resolutionStatus = [string]$resolution.status
$resolutionReason = [string]$resolution.reason
$actualMode = [string]$resolution.actualMode
$desiredMode = [string]$resolution.desiredMode
$activationGeneration = [string]$resolution.activationGeneration
# NOTE: the `status` action's result schema never includes `namespaceGeneration`
# (only `activationGeneration` and `installGeneration` -- see
# installation-context.ps1's status/probe-legacy $result construction). A prior
# version of this script read it anyway; property access on a PSCustomObject
# missing a key is normally a silent $null under PowerShell's non-strict
# default, so the always-false comparisons below went unnoticed until some
# invocation paths run with Set-StrictMode active, which throws instead.
# Removed rather than worked around: `namespaceGeneration` genuinely belongs
# to the `validate` action's richer result (see `$validatedNamespaceGeneration`
# below), not `status`.
$installGeneration = [string]$resolution.installGeneration
$simplePolicyLegacy = $false
if (
    -not $env:COPILOT_EXTENSIONS_CONTEXT -and
    -not $policyPresent -and
    $resolutionStatus -ceq 'provenance-blocked' -and
    [string]$resolution.policy.state -ceq 'missing' -and
    $resolution.policy.enabled -is [bool] -and
    -not $resolution.policy.enabled -and
    [string]$resolution.policy.reason -ceq 'policy-default-false' -and
    $null -eq $resolution.legacy.tombstone -and
    [string]$resolution.legacy.disposition -ceq 'active'
) {
    $simplePolicyLegacy = $true
}
elseif (
    -not $env:COPILOT_EXTENSIONS_CONTEXT -and
    $resolutionStatus -ceq 'provenance-blocked' -and
    [string]$resolution.policy.state -ceq 'valid' -and
    $resolution.policy.enabled -is [bool] -and
    -not $resolution.policy.enabled -and
    $null -eq $resolution.legacy.tombstone -and
    [string]$resolution.legacy.disposition -ceq 'active'
) {
    try {
        $policyDocument = Get-Content -LiteralPath $policy -Raw | ConvertFrom-Json
        $installationMode = @(
            $policyDocument.PSObject.Properties |
                Where-Object { $_.Name -ceq 'installationMode' }
        )
        $marketplaces = @()
        if ($installationMode.Count -eq 1) {
            $marketplaces = @(
                $installationMode[0].Value.PSObject.Properties |
                    Where-Object { $_.Name -ceq 'marketplaces' }
            )
        }
        $simplePolicyLegacy = (
            $marketplaces.Count -eq 0 -or
            $marketplaces[0].Value.PSObject.Properties.Count -eq 0
        )
    } catch {
        $simplePolicyLegacy = $false
    }
}
$script:newFootprint = $false
if (
    (
        $resolutionStatus -ceq 'ready' -and
        $actualMode -ceq 'legacy' -and
        $desiredMode -ceq 'legacy'
    ) -or
    $simplePolicyLegacy
) {
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        [Console]::Error.WriteLine(
            '[agent-worktrees] requested installation context is not active.'
        )
        Exit-WorktreesEntry 126
    }
    $_fpSel = Join-Path $env:USERPROFILE '.copilot-extensions\install-footprint'
    if ($env:AGENT_RT_FOLLOW -ne '0' -and [IO.File]::Exists($_fpSel)) {
        try {
            $_fpItem = Get-Item -LiteralPath $_fpSel -Force -ErrorAction Stop
            if (-not ($_fpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $_fpItem.Length -le 64) {
                $_fpRaw = [IO.File]::ReadAllText($_fpSel)
                if ($_fpRaw -ceq 'new' -or $_fpRaw -ceq "new`n" -or $_fpRaw -ceq "new`r`n") {
                    $runtimeRoot = Join-Path $env:USERPROFILE '.copilot-extensions\apps\agent-worktrees'
                    $script:newFootprint = $true
                }
            }
        } catch {}
    }
}
elseif (
    (
        $resolutionStatus -ceq 'ready' -and
        $resolutionReason -ceq 'namespaced-active'
    ) -or
    $resolutionStatus -ceq 'deactivation-required'
) {
    if ($actualMode -cne 'namespaced') {
        [Console]::Error.WriteLine(
            "[agent-worktrees] installation context blocks invocation: " +
            "status=$resolutionStatus reason=$resolutionReason."
        )
        Exit-WorktreesEntry 126
    }
    $runtimeRoot = [string]$resolution.runtimeRoot
    $context = [string]$resolution.context
    if (-not $runtimeRoot -or -not $context) {
        [Console]::Error.WriteLine(
            '[agent-worktrees] active installation context is incomplete.'
        )
        Exit-WorktreesEntry 126
    }
}
else {
    [Console]::Error.WriteLine(
        "[agent-worktrees] installation context blocks invocation: " +
        "status=$resolutionStatus reason=$resolutionReason."
    )
    Exit-WorktreesEntry 126
}

$validatedNamespaceGeneration = ''
if ($actualMode -ceq 'namespaced') {
    $validatedContext = $resolution.contextValidation
    if ($null -eq $validatedContext) {
        [Console]::Error.WriteLine(
            '[agent-worktrees] installation context validation was malformed.'
        )
        Exit-WorktreesEntry 126
    }
    $validatedNamespaceGeneration = [string]$validatedContext.namespaceGeneration
    if ([string]$validatedContext.generation -cne $installGeneration) {
        [Console]::Error.WriteLine(
            '[agent-worktrees] installation context generation does not match governance.'
        )
        Exit-WorktreesEntry 126
    }
}

function Test-InstallationResolutionCurrent {
    $currentJson = @(& $modeRunner @statusArgs)
    if ($LASTEXITCODE -ne 0) { return $false }
    try {
        $current = ($currentJson -join "`n") | ConvertFrom-Json
    } catch {
        return $false
    }
    if (
        [string]$current.status -cne $resolutionStatus -or
        [string]$current.reason -cne $resolutionReason -or
        [string]$current.actualMode -cne $actualMode -or
        [string]$current.desiredMode -cne $desiredMode -or
        [string]$current.activationGeneration -cne $activationGeneration -or
        [string]$current.installGeneration -cne $installGeneration
    ) {
        return $false
    }
    if ($actualMode -ceq 'namespaced') {
        if (
            [string]$current.runtimeRoot -cne $runtimeRoot -or
            [string]$current.context -cne $context
        ) {
            return $false
        }
        $currentValidated = $current.contextValidation
        if ($null -eq $currentValidated) { return $false }
        return (
            [string]$currentValidated.namespaceGeneration -ceq
                $validatedNamespaceGeneration -and
            [string]$currentValidated.generation -ceq $installGeneration
        )
    }
    return $true
}

function Resolve-AgentWorktreesRuntime {
    $AgentRtPy = $null
    $AwFenced = $null
    if ($env:COPILOT_EXTENSIONS_BOOT_TRACE) {
        $env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN = 'agent-worktrees'
    }
    $env:AGENT_RT_ROOT = $runtimeRoot
    . $runtimeResolver -TraceMode ready
    # A migration copy-window fence outlasted the resolver's wait; a missing
    # $AgentRtPy is then not a missing install to provision around.
    if ($AwFenced) { Exit-WorktreesEntry 75 runtime-selection-failed }
    if ($AgentRtPy) { return Get-AdmittedRuntimePython $AgentRtPy }
    return $AgentRtPy
}

function Get-AdmittedRuntimePython([string]$Interpreter) {
    try {
        $supportRoot = Join-Path $scriptDir '_bootstrap_python'
        . (Join-Path $supportRoot 'bootstrap-uv.ps1')
        $windowsCapture = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
        if ($windowsCapture) {
            . (Join-Path $supportRoot 'bootstrap-capture.ps1')
        } else {
            . (Join-Path $supportRoot 'versioned_runtime_native.ps1')
        }
        $admissionBudget = Get-UvRuntimeAdmissionBudget
        $capture = {
            param([string]$FilePath, [string[]]$ArgList, [hashtable]$Environment)
            if ($windowsCapture) {
                return Invoke-BootstrapOwnedCapture -FilePath $FilePath -ArgList $ArgList `
                    -Environment $Environment -TimeoutMilliseconds $admissionBudget.TimeoutMilliseconds `
                    -CleanupMilliseconds $admissionBudget.CleanupMilliseconds
            }
            $diagnostic = ''
            $output = Invoke-Hidden -FilePath $FilePath -ArgList $ArgList -Environment $Environment `
                -InputText '' -ErrorOutput ([ref]$diagnostic) `
                -TimeoutMilliseconds $admissionBudget.TimeoutMilliseconds `
                -CleanupMilliseconds $admissionBudget.CleanupMilliseconds
            [pscustomobject]@{
                ExitCode = $LASTEXITCODE; Stdout = [string]$output; Stderr = $diagnostic
            }
        }
        $selected = Resolve-UvRuntimePython -ExpectedPython $Interpreter -InvokeCaptured $capture
        if ($selected.Status -cne 'selected') {
            throw 'Prepared UV prerequisites are unavailable; use explicit installation management.'
        }
        return $selected.Python
    } catch {
        [Console]::Error.WriteLine("[agent-worktrees] application runtime admission failed: $($_.Exception.Message)")
        Exit-WorktreesEntry 126 python-unavailable
    }
}

function Assert-PluginRuntimePublication {
    $probeArgs = @{}
    foreach ($key in $statusArgs.Keys) { $probeArgs[$key] = $statusArgs[$key] }
    $probeArgs.Action = 'probe-plugin-publication'
    $probeArgs.Remove('WithContextValidation')
    $probe = @(& $modeRunner @probeArgs)
    $probeCode = $LASTEXITCODE
    try {
        $decision = ($probe -join "`n") | ConvertFrom-Json -ErrorAction Stop
        $expectedRoot = if ($actualMode -ceq 'legacy' -or $simplePolicyLegacy) {
            [string]$resolution.legacy.root
        } else {
            [string]$resolution.runtimeRoot
        }
        if ($probeCode -eq 0 -and
            [string]$decision.actualMode -ceq $actualMode -and
            $decision.deployment.allowPluginPublication -is [bool] -and
            $decision.deployment.allowPluginPublication -and
            [string]$decision.deployment.path -ceq
                (Join-Path $expectedRoot 'runtime-deployment.json')) {
            return
        }
    } catch {
        [Console]::Error.WriteLine(
            '[agent-worktrees] Runtime publication probe returned an invalid decision.'
        )
    }
    [Console]::Error.WriteLine(
        "[agent-worktrees] Runtime publication refused: $($probe -join ' ') " +
        'Use explicit installation management to install or repair this runtime.'
    )
    Exit-WorktreesEntry 126
}

function ConvertTo-WorktreesNativeArguments {
    param([AllowEmptyCollection()][AllowEmptyString()][string[]]$Arguments)
    $argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    if ($PSVersionTable.PSVersion -lt [version]'7.3' -or
        -not $argumentMode -or $argumentMode -eq 'Legacy') {
        return ,@($Arguments | ForEach-Object {
            '"' + [regex]::Replace([regex]::Replace([string]$_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
        })
    }
    return ,$Arguments
}

function Invoke-AgentWorktreesRuntime([string]$Python) {
    if ($context) {
        $env:COPILOT_EXTENSIONS_CONTEXT = $context
    } else {
        Remove-Item Env:COPILOT_EXTENSIONS_CONTEXT -ErrorAction SilentlyContinue
    }
    # Relax EAP for just this forwarding call: the wrapped CLI's own exit
    # code is the only contract this dispatcher relays (the very next line
    # below), so a legitimate stderr diagnostic from a non-zero exit must
    # never become a terminating exception here. Confirmed: when a CALLER
    # further up the stack redirects this dispatcher's error stream (e.g.
    # `2>$null`), 'Stop' at this scope converts that diagnostic into a
    # terminating RemoteException/NativeCommandError that propagates past
    # every ancestor's own EAP (including an ancestor that set 'Continue'),
    # silently killing the whole calling script with no PASS/JAM line and
    # no chance to branch on $LASTEXITCODE (copilot-extensions#5494).
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($readinessEntry) {
            $probeEntry = Join-Path $payloadRoot 'scripts\versioned_runtime_probe.py'
            $probeArguments = ConvertTo-WorktreesNativeArguments (@(
                '-I', '-B', '-X', 'utf8', $probeEntry,
                '--plugin', 'agent-worktrees', '--module', 'agent_worktrees', '--'
            ) + $forwardArgs)
            if ($hasPipelineInput) {
                $OutputEncoding = [Text.UTF8Encoding]::new($false)
                $PSNativeCommandUseErrorActionPreference = $false
                $pipelineInput | & $Python @probeArguments
            } else {
                & $Python @probeArguments
            }
            Exit-WorktreesEntry $LASTEXITCODE native-command-failed
        }
        $cacheArguments = @('-B')
        $cacheSelector = @'
import json, sys
try:
    from agent_procutil.python_cache import POLICY_VERSION, policy_arguments
    assert POLICY_VERSION == 2
    arguments = policy_arguments(sys.argv[1], runtime=sys.executable)
except Exception:
    arguments = ['-B']
print(json.dumps(arguments, ensure_ascii=True))
'@
        try {
            $selectedCache = & $Python -I -B -X utf8 -c $cacheSelector $runtimeRoot
            if ($LASTEXITCODE -eq 0 -and @($selectedCache).Count -eq 1) {
                $selectedArguments = ConvertFrom-Json -InputObject ([string]$selectedCache)
                if ($selectedArguments.Count -eq 2 -and $selectedArguments[0] -ceq '-X' -and
                    $selectedArguments[1] -is [string] -and
                    $selectedArguments[1].StartsWith('pycache_prefix=') -and
                    $selectedArguments[1].Length -gt 15 -and $selectedArguments[1] -notmatch "[`r`n]" -and
                    $selectedArguments[1].IndexOf([char]0) -lt 0) {
                    $cacheArguments = $selectedArguments
                }
            }
        } catch {}
        $nativeArguments = $cacheArguments + @('-m', 'agent_worktrees') + $forwardArgs
        $entryArchive = Join-Path $scriptDir 'command-errors.pyz'
        if (Test-Path -LiteralPath $entryArchive -PathType Leaf) {
            $nativeArguments = $cacheArguments + @(
                $entryArchive, 'run', 'agent-worktrees', 'agent-worktrees-runtime',
                'agent_worktrees', '--'
            ) + $forwardArgs
        } else {
            [Console]::Error.WriteLine('[agent-worktrees] command evidence support unavailable; original command continues.')
        }
        $nativeArguments = ConvertTo-WorktreesNativeArguments $nativeArguments
        $terminalHost = Join-Path $payloadRoot 'bin\terminal-launch.ps1'
        $hasTerminalHost = Test-Path -LiteralPath $terminalHost -PathType Leaf
        if ($hasPipelineInput -and (-not $env:CE_TERMINAL_LAUNCH -or -not $hasTerminalHost)) {
            $OutputEncoding = [Text.UTF8Encoding]::new($false)
            $PSNativeCommandUseErrorActionPreference = $false
            $pipelineInput | & $Python @nativeArguments
        } elseif ($hasTerminalHost) {
            . $terminalHost
            $terminalArgs = @{}
            if ($hasPipelineInput) {
                if (-not (Get-Command Invoke-WorktreeTerminalLaunch).Parameters.ContainsKey('HasObjectInput')) {
                    [Console]::Error.WriteLine('[agent-worktrees] terminal launch host cannot forward PowerShell input.')
                    Exit-WorktreesEntry 126 entrypoint-unavailable
                }
                $terminalArgs = @{ HasObjectInput = $true; ObjectInput = @($pipelineInput) }
            }
            Invoke-WorktreeTerminalLaunch -Executable $Python -Arguments $nativeArguments `
                -QueryArguments @('-I', '-B', '-m', 'agent_worktrees', '--version') -Package agent_worktrees @terminalArgs
        } else {
            & $Python @nativeArguments
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
    Exit-WorktreesEntry $LASTEXITCODE native-command-failed
}

$python = Resolve-AgentWorktreesRuntime
if (-not $python -and -not $script:newFootprint -and -not $env:AGENT_WORKTREES_NO_SELFPROVISION -and -not $passiveObservation -and -not $_awUpdateDiagnostic) {
    Assert-PluginRuntimePublication
}
# Commit to self-provisioning (and, in doing so, permit the boot-trace
# writer to eagerly create a not-yet-existing legacy root) as soon as we
# actually know provisioning will happen -- i.e. no runtime resolved AND
# self-provisioning isn't disabled -- so the traces below, which fire
# strictly before `provision-start`'s own `New-Item`, are captured on a
# genuine first-ever launch instead of silently dropped (Copilot review
# follow-up, PR #3310).
$script:willProvision = (-not $python) -and (-not $script:newFootprint) -and (-not $env:AGENT_WORKTREES_NO_SELFPROVISION) -and (-not $passiveObservation) -and (-not $_awUpdateDiagnostic)
Write-BootTrace 'resolver-loaded'
# Log the outer dispatcher template's own 'shim-start' phase here, now
# that $runtimeRoot reflects whichever root (legacy or an active
# namespaced context) is genuinely active -- the outer template forwards
# its own timestamp via this env var but never writes the durable record
# itself, precisely because it cannot know which root is correct
# (Copilot review, PR #3310; see the outer dispatcher-powershell.tmpl's
# own comment for the full rationale).
if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS) {
    Write-BootTraceRecord -Phase 'shim-start' -TimestampMs ([long]$env:COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS)
}
if ($python) {
    Write-BootTrace 'dispatch' 'fast'
    Invoke-AgentWorktreesRuntime $python
}
if ($_awUpdateDiagnostic) {
    [Console]::Error.WriteLine('[agent-worktrees] selected update operation requires a provisioned runtime; use ordinary update to repair it.')
    Exit-WorktreesEntry 127
}
if ($passiveObservation) {
    [Console]::Error.WriteLine('[agent-worktrees] observation reads require an existing runtime; self-provisioning is disabled.')
    Exit-WorktreesEntry 1
}
if ($env:AGENT_WORKTREES_NO_SELFPROVISION) {
    [Console]::Error.WriteLine(
        '[agent-worktrees] runtime not provisioned ' +
        '(AGENT_WORKTREES_NO_SELFPROVISION set).'
    )
    Exit-WorktreesEntry 1
}
if ($script:newFootprint) {
    [Console]::Error.WriteLine('[agent-worktrees] application-footprint runtime is not provisioned; run worktree-manager update to install or repair it.')
    Exit-WorktreesEntry 127
}

[Console]::Error.WriteLine(
    '[agent-worktrees] runtime not provisioned -- provisioning from the owning payload.'
)
[Console]::Error.WriteLine(
    '::agent-provisioning:: plugin=agent-worktrees eta_seconds=120 reason=first-use'
)
Write-BootTrace 'provision-start'
if (-not (Test-Path -LiteralPath $runtimeRoot)) {
    New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
}
$lockPath = Join-Path $runtimeRoot '.provision.lock'
function Invoke-FirstUseInstaller {
    param([string]$Path, [string[]]$InstallerArgs)
    $script:worktreesDriverBusy = $false
    $script:worktreesDriverReselect = $false
    if (-not ([IO.File]::ReadAllText($Path).Contains('# agent-worktrees:first-use-driver-nonblocking-v1'))) {
        [Console]::Error.WriteLine(
            '[agent-worktrees] selected installer lacks safe first-use admission; run an explicit install or repair.'
        )
        return 126
    }
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $hostExe -NoProfile -ExecutionPolicy Bypass -File $Path @InstallerArgs 2>&1 |
            ForEach-Object {
                if ([string]$_ -ceq '::agent-worktrees-driver-busy::') {
                    $script:worktreesDriverBusy = $true
                } elseif ([string]$_ -ceq '::agent-worktrees-driver-reselect::') {
                    $script:worktreesDriverReselect = $true
                } else {
                    [Console]::Error.WriteLine($_)
                }
            }
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousEap
    }
}
function Restore-FirstUseEnvironment {
    param($NoWait, $Snapshot)
    if ($null -eq $NoWait) {
        Remove-Item Env:AGENT_WORKTREES_FIRST_USE_NO_WAIT -ErrorAction SilentlyContinue
    } else {
        $env:AGENT_WORKTREES_FIRST_USE_NO_WAIT = $NoWait
    }
    if ($null -eq $Snapshot) {
        Remove-Item Env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT -ErrorAction SilentlyContinue
    } else {
        $env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT = $Snapshot
    }
}
$retryDeadline = [DateTime]::UtcNow.AddSeconds(120)
$reportedBusy = $false
while ($true) {
    $lock = $null
    while (-not $lock) {
        try {
            $lock = [IO.File]::Open(
                $lockPath,
                [IO.FileMode]::OpenOrCreate,
                [IO.FileAccess]::ReadWrite,
                [IO.FileShare]::None
            )
        } catch {
            Start-Sleep -Milliseconds 200
        }
    }
    $previousNoWait = [Environment]::GetEnvironmentVariable('AGENT_WORKTREES_FIRST_USE_NO_WAIT', 'Process')
    $previousSnapshot = [Environment]::GetEnvironmentVariable('AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT', 'Process')
    $retry = $false
    try {
        if (-not (Test-InstallationResolutionCurrent)) {
            [Console]::Error.WriteLine(
                '[agent-worktrees] installation governance changed while waiting; retry.'
            )
            Exit-WorktreesEntry 126
        }
        $python = Resolve-AgentWorktreesRuntime
        if ($python) {
            $lock.Dispose()
            $lock = $null
            Write-BootTrace 'resolver-loaded'
            Write-BootTrace 'dispatch' 'locked-fast'
            Invoke-AgentWorktreesRuntime $python
        }

        Assert-PluginRuntimePublication
        Write-BootTrace 'resolver-loaded'
        $env:AGENT_WORKTREES_FIRST_USE_NO_WAIT = '1'
        Remove-Item Env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT -ErrorAction SilentlyContinue
        if ($actualMode -ceq 'namespaced') {
            if (
                $resolutionStatus -cne 'ready' -or
                $resolutionReason -cne 'namespaced-active'
            ) {
                [Console]::Error.WriteLine(
                    '[agent-worktrees] deactivation-pending installation cannot ' +
                    'provision a new runtime.'
                )
                Exit-WorktreesEntry 126
            }
            $env:COPILOT_EXTENSIONS_CONTEXT = $context
            $provisionStatus = Invoke-FirstUseInstaller -Path $installer -InstallerArgs @(
                'install', '-InstallDir', $runtimeRoot
            )
            $retry = $provisionStatus -eq 75 -and $script:worktreesDriverBusy
            if (-not $retry -and $provisionStatus -ne 0) { Exit-WorktreesEntry $provisionStatus bootstrap-failed }
        } else {
            $stampStatus = Invoke-FirstUseInstaller -Path $installer -InstallerArgs @('stamp')
            $retry = $stampStatus -eq 75 -and $script:worktreesDriverBusy
            if (-not $retry -and $stampStatus -ne 0) { Exit-WorktreesEntry $stampStatus bootstrap-failed }
            if (-not $retry) {
                $snapshot = ''
                try {
                    $snapshot = ([IO.File]::ReadAllText(
                        (Join-Path $legacyRoot 'payload-dir')
                    )).Trim()
                } catch {}
                $snapshotInstaller = if ($snapshot) {
                    Join-Path $snapshot 'scripts\install.ps1'
                } else {
                    ''
                }
                if (
                    -not $snapshotInstaller -or
                    -not (Test-Path -LiteralPath $snapshotInstaller -PathType Leaf)
                ) {
                    [Console]::Error.WriteLine(
                        "[agent-worktrees] stamped snapshot installer not found: " +
                        $snapshotInstaller
                    )
                    Exit-WorktreesEntry 127
                }
                $env:AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT = $snapshot
                $provisionStatus = Invoke-FirstUseInstaller -Path $snapshotInstaller -InstallerArgs @('provision')
                if ($provisionStatus -eq 75 -and $script:worktreesDriverReselect) {
                    [Console]::Error.WriteLine('[agent-worktrees] selected snapshot changed during first use; retry.')
                    Exit-WorktreesEntry 126
                }
                $retry = $provisionStatus -eq 75 -and $script:worktreesDriverBusy
                if (-not $retry -and $provisionStatus -ne 0) { Exit-WorktreesEntry $provisionStatus bootstrap-failed }
            }
        }
        if (-not $retry) {
            Write-BootTrace 'provision-end'

            if (-not (Test-InstallationResolutionCurrent)) {
                [Console]::Error.WriteLine(
                    '[agent-worktrees] installation governance changed during provisioning.'
                )
                Exit-WorktreesEntry 126
            }
            $python = Resolve-AgentWorktreesRuntime
            Write-BootTrace 'resolver-loaded'
            if ($python) {
                Restore-FirstUseEnvironment $previousNoWait $previousSnapshot
                $lock.Dispose()
                $lock = $null
                Write-BootTrace 'dispatch' 'provisioned'
                Invoke-AgentWorktreesRuntime $python
            }
        }
    } finally {
        Restore-FirstUseEnvironment $previousNoWait $previousSnapshot
        if ($lock) { $lock.Dispose() }
    }
    if (-not $retry) { break }
    if (-not $reportedBusy) {
        [Console]::Error.WriteLine('[agent-worktrees] update driver is busy; releasing the provision lock before retry.')
        $reportedBusy = $true
    }
    if ([DateTime]::UtcNow -ge $retryDeadline) {
        [Console]::Error.WriteLine('[agent-worktrees] update driver remained busy; retry after the active update finishes.')
        Exit-WorktreesEntry 75
    }
    Start-Sleep -Milliseconds 200
}
[Console]::Error.WriteLine(
    '[agent-worktrees] provisioning completed without a resolvable runtime.'
)
Exit-WorktreesEntry 1
