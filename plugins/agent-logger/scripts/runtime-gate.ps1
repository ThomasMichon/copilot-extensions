# Installation driver contract: logger-first-use-v1
$ErrorActionPreference = 'Stop'
function Write-LoggerEntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-logger -Source agent-logger-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (Logger entry); inspect command-error discovery') }
        catch {}
    }
}
function Exit-LoggerEntry {
    param([int]$Code, [string]$Cause = 'runtime-selection-failed')
    if ($Code -ne 0) { Write-LoggerEntryError $Code $Cause }
    exit $Code
}
trap {
    Write-LoggerEntryError $null explicit-error
    break
}
$env:PYTHONUTF8 = '1'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
$OutputEncoding = [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)

$forwardArgs = [string[]]@($args)
$payloadRoot = [Environment]::GetEnvironmentVariable('AGENT_LOGGER_PAYLOAD_ROOT', 'Process')
if (-not $payloadRoot -or -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    [Console]::Error.WriteLine('[agent-logger] owning payload root is unavailable.')
    Exit-LoggerEntry 126 entrypoint-unavailable
}
$commandName = if ($env:COPILOT_EXTENSIONS_PAYLOAD_COMMAND) {
    [string]$env:COPILOT_EXTENSIONS_PAYLOAD_COMMAND
} else {
    'agent-logger'
}
$moduleName = if ($env:COPILOT_EXTENSIONS_PAYLOAD_MODULE) {
    [string]$env:COPILOT_EXTENSIONS_PAYLOAD_MODULE
} else {
    'agent_logger'
}
$allowedTargets = @{
    'agent-logger' = 'agent_logger'
    'collate-session' = 'agent_logger.segmenter.collate'
    'read-session-digest' = 'agent_logger.segmenter.read_digest'
    'prepare-session-log' = 'agent_logger.segmenter.prepare_log'
    'ramp-up-session' = 'agent_logger.segmenter.ramp_up'
    'session-sync' = 'agent_logger.sync.engine'
}
if (-not ($allowedTargets.ContainsKey($commandName) -and $allowedTargets[$commandName] -ceq $moduleName)) {
    [Console]::Error.WriteLine(
        "[agent-logger] unsupported payload dispatch target: $commandName -> $moduleName"
    )
    Exit-LoggerEntry 126 invalid-arguments
}
$payloadRoot = (Resolve-Path -LiteralPath $payloadRoot).Path
$scriptDir = Join-Path $payloadRoot 'scripts'
$modeRunner = Join-Path $scriptDir 'installation-context\installation-context.ps1'
$runtimeResolver = Join-Path $scriptDir 'resolve-runtime.ps1'
$installer = Join-Path $scriptDir 'install.ps1'
$legacyRoot = if ($env:AGENT_LOGGER_HOME) {
    $env:AGENT_LOGGER_HOME
} else {
    Join-Path $env:USERPROFILE '.agent-logger' # marketplace-isolation: allow legacy compatibility root
}
if (
    -not (Test-Path -LiteralPath $modeRunner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runtimeResolver -PathType Leaf) -or
    -not (Test-Path -LiteralPath $installer -PathType Leaf)
) {
    [Console]::Error.WriteLine(
        '[agent-logger] installation-context runtime support is unavailable.'
    )
    Exit-LoggerEntry 126 entrypoint-unavailable
}

$hostExe = (Get-Process -Id $PID).Path
if (-not $hostExe) {
    [Console]::Error.WriteLine('[agent-logger] PowerShell host executable is unavailable.')
    Exit-LoggerEntry 126 entrypoint-unavailable
}

$runtimeRoot = $legacyRoot
$context = ''
$installationId = ''
$serviceSuffix = ''
$statusArgs = @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
    'status',
    '-PayloadRoot', $payloadRoot,
    '-PluginId', 'agent-logger',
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
        '[agent-logger] installation context could not be resolved.'
    )
    Exit-LoggerEntry 126
}
try {
    $resolution = ($resolutionJson -join "`n") | ConvertFrom-Json
} catch {
    [Console]::Error.WriteLine(
        '[agent-logger] installation context returned malformed status.'
    )
    Exit-LoggerEntry 126
}

$resolutionStatus = [string]$resolution.status
$resolutionReason = [string]$resolution.reason
$actualMode = [string]$resolution.actualMode
$desiredMode = [string]$resolution.desiredMode
$installGeneration = [string]$resolution.installGeneration
$policy = Join-Path $env:USERPROFILE '.copilot-extensions\installation-mode.json'
$policyPresent = (
    (Test-Path -LiteralPath $policy) -or
    $null -ne (Get-Item -LiteralPath $policy -Force -ErrorAction SilentlyContinue)
)
$legacyUntransferred = (
    $null -ne $resolution.legacy -and
    [string]$resolution.legacy.disposition -ceq 'active' -and
    $null -ne $resolution.legacy.PSObject.Properties['tombstone'] -and
    $null -eq $resolution.legacy.tombstone
)
$simplePolicyLegacy = $false
if (
    -not $env:COPILOT_EXTENSIONS_CONTEXT -and
    -not $policyPresent -and
    $resolutionStatus -ceq 'provenance-blocked' -and
    $legacyUntransferred -and
    [string]$resolution.policy.state -ceq 'missing' -and
    $resolution.policy.enabled -is [bool] -and
    -not $resolution.policy.enabled -and
    [string]$resolution.policy.reason -ceq 'policy-default-false'
) {
    $simplePolicyLegacy = $true
}
elseif (
    -not $env:COPILOT_EXTENSIONS_CONTEXT -and
    $resolutionStatus -ceq 'provenance-blocked' -and
    $policyPresent -and
    $legacyUntransferred -and
    [string]$resolution.policy.state -ceq 'valid' -and
    $resolution.policy.enabled -is [bool] -and
    -not $resolution.policy.enabled
) {
    try {
        $policyDocument = Get-Content -LiteralPath $policy -Raw |
            ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            '[agent-logger] installation policy could not be read.'
        )
        Exit-LoggerEntry 126
    }
    if ($policyDocument -isnot [pscustomobject]) {
        [Console]::Error.WriteLine(
            '[agent-logger] installation context blocks invocation: invalid policy document.'
        )
        Exit-LoggerEntry 126
    }
    $installationMode = $policyDocument.PSObject.Properties['installationMode']
    if (
        $null -ne $installationMode -and
        $installationMode.Value -isnot [pscustomobject]
    ) {
        [Console]::Error.WriteLine(
            '[agent-logger] installation context blocks invocation: invalid installation mode.'
        )
        Exit-LoggerEntry 126
    }
    $enabled = if ($null -ne $installationMode) {
        $installationMode.Value.PSObject.Properties['enabled']
    } else { $null }
    $marketplaces = if ($null -ne $installationMode) {
        $installationMode.Value.PSObject.Properties['marketplaces']
    } else { $null }
    $simplePolicyLegacy = (
        (
            $null -eq $enabled -or
            ($enabled.Value -is [bool] -and -not $enabled.Value)
        ) -and
        (
            $null -eq $marketplaces -or
            (
                $marketplaces.Value -is [pscustomobject] -and
                @($marketplaces.Value.PSObject.Properties).Count -eq 0
            )
        )
    )
}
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
            '[agent-logger] requested installation context is not active.'
        )
        Exit-LoggerEntry 126
    }
    $runtimeRoot = [string]$resolution.legacy.root
    if (-not $runtimeRoot -or -not [IO.Path]::IsPathRooted($runtimeRoot)) {
        [Console]::Error.WriteLine('[agent-logger] installation context is missing the canonical legacy root.')
        Exit-LoggerEntry 126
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
            "[agent-logger] installation context blocks invocation: " +
            "status=$resolutionStatus reason=$resolutionReason."
        )
        Exit-LoggerEntry 126
    }
    $context = [string]$resolution.context
    $marketplaceId = [string]$resolution.marketplaceId
    if (-not $context -or -not $marketplaceId) {
        [Console]::Error.WriteLine(
            '[agent-logger] active installation context is incomplete.'
        )
        Exit-LoggerEntry 126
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
        '-ExpectedPluginId', 'agent-logger',
        '-ExpectedPayloadRoot', $payloadRoot
    )
    $validationJson = @(& $hostExe @validationArgs)
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine(
            '[agent-logger] installation context validation failed.'
        )
        Exit-LoggerEntry 126
    }
    try {
        $validatedContext = ($validationJson -join "`n") | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            '[agent-logger] installation context validation was malformed.'
        )
        Exit-LoggerEntry 126
    }
    if (
        $installGeneration -and
        [string]$validatedContext.generation -cne $installGeneration
    ) {
        [Console]::Error.WriteLine(
            '[agent-logger] installation context generation does not match governance.'
        )
        Exit-LoggerEntry 126
    }
    $runtimeRoot = [string]$validatedContext.pluginRoot
    if (-not $runtimeRoot) {
        [Console]::Error.WriteLine(
            '[agent-logger] active installation context is missing the plugin root.'
        )
        Exit-LoggerEntry 126
    }
    $normalizedRoot = [IO.Path]::GetFullPath($runtimeRoot).ToLowerInvariant()
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $serviceSuffix = (
            [BitConverter]::ToString(
                $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($normalizedRoot))
            )
        ).Replace('-', '').Substring(0, 12).ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
    $installationId = "$marketplaceId/agent-logger"
}
else {
    [Console]::Error.WriteLine(
        "[agent-logger] installation context blocks invocation: " +
        "status=$resolutionStatus reason=$resolutionReason."
    )
    Exit-LoggerEntry 126
}

function Resolve-RuntimePython {
    param([string]$TraceMode = 'ready')
    $script:AgentRtPy = $null
    $env:AGENT_RT_ROOT = $runtimeRoot
    if (-not (Select-String -LiteralPath $runtimeResolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
        throw 'Read-only runtime resolver is unavailable; update or repair the owning payload.'
    }
    . $runtimeResolver -TraceMode $TraceMode
    if ($env:AGENT_RT_ROOT) { $script:runtimeRoot = $env:AGENT_RT_ROOT }
    return $AgentRtPy
}

function Set-RuntimeEnvironment {
    $env:AGENT_LOGGER_HOME = $runtimeRoot
    if ($installationId) {
        $env:AGENT_LOGGER_INSTALLATION_ID = $installationId
        $env:AGENT_LOGGER_TIMER_NAME = "agent-logger-sync-$serviceSuffix"
        $env:AGENT_LOGGER_TASK_NAME = "Agent Logger Session Sync - $serviceSuffix" # marketplace-isolation: allow cell-derived-suffix
    } else {
        Remove-Item Env:AGENT_LOGGER_INSTALLATION_ID -ErrorAction SilentlyContinue
        Remove-Item Env:AGENT_LOGGER_TIMER_NAME -ErrorAction SilentlyContinue
        Remove-Item Env:AGENT_LOGGER_TASK_NAME -ErrorAction SilentlyContinue
    }
    if ($context) {
        $env:COPILOT_EXTENSIONS_CONTEXT = $context
    } else {
        Remove-Item Env:COPILOT_EXTENSIONS_CONTEXT -ErrorAction SilentlyContinue
    }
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
        [Console]::Error.WriteLine("[agent-logger] application runtime admission failed: $($_.Exception.Message)")
        Exit-LoggerEntry 126 python-unavailable
    }
}

function Invoke-Runtime {
    param([Parameter(Mandatory)][string]$Python)
    $Python = Get-AdmittedRuntimePython $Python
    Set-RuntimeEnvironment
    # Relax EAP for just this forwarding call: the wrapped module's own
    # exit code is the only contract this dispatcher relays, so a
    # legitimate stderr diagnostic from a non-zero exit must never become
    # a terminating exception here (copilot-extensions#5494).
    $argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    if ($PSVersionTable.PSVersion -lt [version]'7.3') { $argumentMode = 'Legacy' }
    $entryArchive = Join-Path $scriptDir 'command-errors.pyz'
    $nativeArgs = @('-m', $moduleName) + $forwardArgs
    if (Test-Path -LiteralPath $entryArchive -PathType Leaf) {
        $nativeArgs = @(
            $entryArchive, 'run', 'agent-logger', 'agent-logger-runtime', $moduleName, '--'
        ) + $forwardArgs
    } else {
        [Console]::Error.WriteLine('[agent-logger] command evidence support unavailable; original command continues.')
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
    Exit-LoggerEntry $LASTEXITCODE native-command-failed
}

$runtimePython = Resolve-RuntimePython
if ($runtimePython) {
    Invoke-Runtime -Python $runtimePython
}

if ($env:AGENT_LOGGER_NO_SELFPROVISION) {
    [Console]::Error.WriteLine(
        "[$commandName] runtime not provisioned (AGENT_LOGGER_NO_SELFPROVISION set)."
    )
    Exit-LoggerEntry 1 python-unavailable
}

if (Test-Path Env:AGENT_LOGGER_PINNED_CONTEXT) {
    [Console]::Error.WriteLine('[agent-logger] pinned invocation requires a prepared owning runtime; provision independently.')
    Exit-LoggerEntry 126 python-unavailable
}
$defaultRoot = Join-Path $env:USERPROFILE '.agent-logger'
if ($context -or $runtimeRoot -ine $defaultRoot -or
    (Test-Path Env:AGENT_LOGGER_INSTALLATION_ID)) {
    [Console]::Error.WriteLine('[agent-logger] cold namespaced/custom-root provisioning requires explicit installation management.')
    Exit-LoggerEntry 126 bootstrap-failed
}
if (Test-Path Env:UPDATE_DRIVER_WITNESS) {
    [Console]::Error.WriteLine('[agent-logger] nested first-use submission is unsupported; retain the current installation owner.')
    Exit-LoggerEntry 126 bootstrap-failed
}
$location = Get-Location
if ($location.Provider.Name -cne 'FileSystem') {
    throw 'Invocation requires a filesystem project location.'
}
$firstUse = Join-Path $payloadRoot 'libs\update-driver\scripts\first-use.ps1'
if (-not (Test-Path -LiteralPath $firstUse -PathType Leaf) -or -not (
    Select-String -LiteralPath $firstUse -SimpleMatch `
        '# Installation driver lifecycle contract: logger-command-v1' -Quiet
)) {
    throw 'The packaged installation driver lacks the Logger command contract.'
}
$executionRoot = Join-Path $env:USERPROFILE '.copilot-extensions\update-driver'
$previousEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $nativeShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    & $nativeShell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $firstUse `
        -Root $executionRoot -Payload $payloadRoot -RuntimeRoot $runtimeRoot `
        -Project $location.ProviderPath -InstallerAction provision -Wait
    $code = $LASTEXITCODE
} finally { $ErrorActionPreference = $previousEap }
if ($code -ne 0) { Exit-LoggerEntry $code bootstrap-failed }
$runtimePython = Resolve-RuntimePython
if ($runtimePython) { Invoke-Runtime -Python $runtimePython }
[Console]::Error.WriteLine("[$commandName] driver completed without a resolvable runtime.")
Exit-LoggerEntry 1 bootstrap-failed
