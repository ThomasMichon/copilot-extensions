# Installation driver contract: ssh-first-use-v1
$ErrorActionPreference = 'Stop'
function Write-SshEntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-ssh -Source agent-ssh-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (SSH entry); inspect command-error discovery') }
        catch {}
    }
}
function Exit-SshEntry {
    param([int]$Code, [string]$Cause = 'runtime-selection-failed')
    if ($Code -ne 0) { Write-SshEntryError $Code $Cause }
    exit $Code
}
trap {
    Write-SshEntryError $null explicit-error
    break
}
$env:PYTHONUTF8 = '1'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
$OutputEncoding = [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)

$forwardArgs = [string[]]@($args)
$payloadRoot = [Environment]::GetEnvironmentVariable('AGENT_SSH_PAYLOAD_ROOT', 'Process')
if (-not $payloadRoot -or -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    [Console]::Error.WriteLine('[agent-ssh] owning payload root is unavailable.')
    Exit-SshEntry 126 entrypoint-unavailable
}
$payloadRoot = (Resolve-Path -LiteralPath $payloadRoot).Path
$scriptDir = Join-Path $payloadRoot 'scripts'
$modeRunner = Join-Path $scriptDir 'installation-context\installation-context.ps1'
$runtimeResolver = Join-Path $scriptDir 'resolve-runtime.ps1'
$installer = Join-Path $scriptDir 'install.ps1'
$legacyRoot = Join-Path $env:USERPROFILE '.agent-ssh' # marketplace-isolation: allow legacy compatibility root
if (
    -not (Test-Path -LiteralPath $modeRunner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runtimeResolver -PathType Leaf) -or
    -not (Test-Path -LiteralPath $installer -PathType Leaf)
) {
    [Console]::Error.WriteLine(
        '[agent-ssh] installation-context runtime support is unavailable.'
    )
    Exit-SshEntry 126 entrypoint-unavailable
}

$hostExe = (Get-Process -Id $PID).Path
if (-not $hostExe) {
    [Console]::Error.WriteLine('[agent-ssh] PowerShell host executable is unavailable.')
    Exit-SshEntry 126 entrypoint-unavailable
}

$runtimeRoot = $legacyRoot
$context = ''
$statusArgs = @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
    'status',
    '-PayloadRoot', $payloadRoot,
    '-PluginId', 'agent-ssh',
    '-LegacyRoot', $legacyRoot
)
if ($env:COPILOT_EXTENSIONS_CONTEXT) {
    $statusArgs += @('-Context', $env:COPILOT_EXTENSIONS_CONTEXT)
    $durableHome = $env:COPILOT_EXTENSIONS_CONTEXT
    1..5 | ForEach-Object { $durableHome = Split-Path -Parent $durableHome }
    $statusArgs += @('-DurableHome', $durableHome)
}
$resolutionJson = @(& $hostExe @statusArgs)
if ($LASTEXITCODE -ne 0) {
    [Console]::Error.WriteLine(
        '[agent-ssh] installation context could not be resolved.'
    )
    Exit-SshEntry 126
}
try {
    $resolution = ($resolutionJson -join "`n") | ConvertFrom-Json
} catch {
    [Console]::Error.WriteLine(
        '[agent-ssh] installation context returned malformed status.'
    )
    Exit-SshEntry 126
}

$resolutionStatus = [string]$resolution.status
$resolutionReason = [string]$resolution.reason
$actualMode = [string]$resolution.actualMode
$desiredMode = [string]$resolution.desiredMode
$installGeneration = [string]$resolution.installGeneration

if (
    $resolutionStatus -ceq 'ready' -and
    $actualMode -ceq 'legacy' -and
    $desiredMode -ceq 'legacy'
) {
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        [Console]::Error.WriteLine(
            '[agent-ssh] requested installation context is not active.'
        )
        Exit-SshEntry 126
    }
}
elseif (
    -not $env:COPILOT_EXTENSIONS_CONTEXT -and
    $resolutionStatus -ceq 'provenance-blocked' -and
    $resolution.policy.enabled -is [bool] -and
    -not $resolution.policy.enabled -and
    $null -eq $resolution.legacy.tombstone -and
    [string]$resolution.legacy.disposition -ceq 'active'
) {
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
            "[agent-ssh] installation context blocks invocation: " +
            "status=$resolutionStatus reason=$resolutionReason."
        )
        Exit-SshEntry 126
    }
    $runtimeRoot = [string]$resolution.runtimeRoot
    $context = [string]$resolution.context
    if (-not $runtimeRoot -or -not $context) {
        [Console]::Error.WriteLine(
            '[agent-ssh] active installation context is incomplete.'
        )
        Exit-SshEntry 126
    }
    $validationDurableHome = $context
    1..5 | ForEach-Object {
        $validationDurableHome = Split-Path -Parent $validationDurableHome
    }
    $validationArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
        'validate',
        '-Context', $context,
        '-DurableHome', $validationDurableHome,
        '-ExpectedPluginId', 'agent-ssh',
        '-ExpectedPayloadRoot', $payloadRoot
    )
    $validationJson = @(& $hostExe @validationArgs)
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine(
            '[agent-ssh] installation context validation failed.'
        )
        Exit-SshEntry 126
    }
    try {
        $validatedContext = ($validationJson -join "`n") | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            '[agent-ssh] installation context validation was malformed.'
        )
        Exit-SshEntry 126
    }
    if ([string]$validatedContext.generation -cne $installGeneration) {
        [Console]::Error.WriteLine(
            '[agent-ssh] installation context generation does not match governance.'
        )
        Exit-SshEntry 126
    }
}
else {
    [Console]::Error.WriteLine(
        "[agent-ssh] installation context blocks invocation: " +
        "status=$resolutionStatus reason=$resolutionReason."
    )
    Exit-SshEntry 126
}

function Resolve-RuntimePython {
    $script:AgentRtPy = $null
    $env:AGENT_RT_ROOT = $runtimeRoot
    if (-not (Select-String -LiteralPath $runtimeResolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
        throw 'Read-only runtime resolver is unavailable; update or repair the owning payload.'
    }
    . $runtimeResolver -TraceMode ready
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
        [Console]::Error.WriteLine("[agent-ssh] application runtime admission failed: $($_.Exception.Message)")
        Exit-SshEntry 126 python-unavailable
    }
}

function Invoke-Runtime {
    param([Parameter(Mandatory)][string]$Python)
    $Python = Get-AdmittedRuntimePython $Python
    $env:AGENT_SSH_HOME = $runtimeRoot
    $env:AGENT_SSH_PAYLOAD_ROOT = $payloadRoot
    if ($context) {
        $env:COPILOT_EXTENSIONS_CONTEXT = $context
    } else {
        Remove-Item Env:COPILOT_EXTENSIONS_CONTEXT -ErrorAction SilentlyContinue
    }
    # Relax EAP for just this forwarding call: the wrapped module's own
    # exit code is the only contract this dispatcher relays, so a
    # legitimate stderr diagnostic from a non-zero exit must never become
    # a terminating exception here (copilot-extensions#5494).
    $argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    if ($PSVersionTable.PSVersion -lt [version]'7.3') { $argumentMode = 'Legacy' }
    $entryArchive = Join-Path $scriptDir 'command-errors.pyz'
    $nativeArgs = @('-m', 'agent_ssh') + $forwardArgs
    if (Test-Path -LiteralPath $entryArchive -PathType Leaf) {
        $nativeArgs = @(
            $entryArchive, 'run', 'agent-ssh', 'agent-ssh-runtime', 'agent_ssh', '--'
        ) + $forwardArgs
    } else {
        [Console]::Error.WriteLine('[agent-ssh] command evidence support unavailable; original command continues.')
    }
    if (-not $argumentMode -or $argumentMode -eq 'Legacy') {
        $nativeArgs = @($nativeArgs | ForEach-Object {
            '"' + [regex]::Replace([regex]::Replace([string]$_, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
        })
    }
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Python @nativeArgs
    } finally {
        $ErrorActionPreference = $previousEap
    }
    Exit-SshEntry $LASTEXITCODE native-command-failed
}

$runtimePython = Resolve-RuntimePython
if ($runtimePython) {
    Invoke-Runtime -Python $runtimePython
}

if ($env:AGENT_SSH_NO_SELFPROVISION) {
    [Console]::Error.WriteLine(
        '[agent-ssh] runtime not provisioned (AGENT_SSH_NO_SELFPROVISION set).'
    )
    Exit-SshEntry 1 python-unavailable
}

if (Test-Path Env:AGENT_SSH_PINNED_CONTEXT) {
    [Console]::Error.WriteLine('[agent-ssh] pinned invocation requires a prepared owning runtime; provision independently.')
    Exit-SshEntry 126 python-unavailable
}
if ($context -or $runtimeRoot -ine $legacyRoot -or
    ($env:AGENT_SSH_HOME -and $env:AGENT_SSH_HOME -ine $legacyRoot)) {
    [Console]::Error.WriteLine('[agent-ssh] cold namespaced/custom-root provisioning requires explicit installation management.')
    Exit-SshEntry 126 bootstrap-failed
}
if (Test-Path Env:UPDATE_DRIVER_WITNESS) {
    [Console]::Error.WriteLine('[agent-ssh] nested first-use submission is unsupported; retain the current installation owner.')
    Exit-SshEntry 126 bootstrap-failed
}
$location = Get-Location
if ($location.Provider.Name -cne 'FileSystem') {
    throw 'Invocation requires a filesystem project location.'
}
$project = $location.ProviderPath
$executionRoot = Join-Path $env:USERPROFILE '.copilot-extensions\update-driver'
function Invoke-FirstUse {
    param([string]$Payload, [string]$Action)
    $firstUse = Join-Path $Payload 'libs\update-driver\scripts\first-use.ps1'
    if (-not (Test-Path -LiteralPath $firstUse -PathType Leaf) -or -not (
        Select-String -LiteralPath $firstUse -SimpleMatch `
            '# Installation driver lifecycle contract: ssh-command-v1' -Quiet
    )) {
        throw 'The packaged installation driver lacks the SSH stamp lifecycle contract.'
    }
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $nativeShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        & $nativeShell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $firstUse `
            -Root $executionRoot -Payload $Payload -RuntimeRoot $runtimeRoot `
            -Project $project -InstallerAction $Action -Wait
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousEap }
    if ($code -ne 0) { Exit-SshEntry $code bootstrap-failed }
}

Invoke-FirstUse -Payload $payloadRoot -Action stamp-provision
$runtimePython = Resolve-RuntimePython
if ($runtimePython) { Invoke-Runtime -Python $runtimePython }
[Console]::Error.WriteLine('[agent-ssh] driver completed without a resolvable runtime.')
Exit-SshEntry 1 bootstrap-failed
