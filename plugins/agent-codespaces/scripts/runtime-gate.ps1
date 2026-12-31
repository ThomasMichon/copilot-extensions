$ErrorActionPreference = 'Stop'
function Write-EntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    $savedCode = $global:LASTEXITCODE
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-codespaces -Source agent-codespaces-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (Codespaces entry); inspect command-error discovery') } catch {}
    } finally { $global:LASTEXITCODE = $savedCode }
}
function Exit-Entry {
    param([int]$Code, [string]$Cause = 'runtime-selection-failed')
    if ($Code -ne 0) { Write-EntryError $Code $Cause }
    exit $Code
}
trap { Write-EntryError $null explicit-error; break }
$hasPipelineInput = $MyInvocation.ExpectingInput
$pipelineInput = if ($hasPipelineInput) { @($input) } else { @() }
$env:PYTHONUTF8 = '1'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
$OutputEncoding = [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)

$forwardArgs = [string[]]@($args)
$readinessProbe = $false
$skipProject = $false
$projectOptions = @('--p', '--pr', '--pro', '--proj', '--proje', '--projec', '--project')
foreach ($argument in $forwardArgs) {
    if ($skipProject) { $skipProject = $false; continue }
    $optionName = ([string]$argument -split '=', 2)[0]
    if ($argument -ceq '-p' -or $argument -cin $projectOptions) {
        $skipProject = $true
    } elseif ($argument -cmatch '^-v+p(.*)$') {
        $skipProject = $Matches[1] -ceq ''
    } elseif ($optionName -cin $projectOptions -or $argument -clike '-p?*' -or
              $argument -cmatch '^-v+$' -or
              $argument -cin @('--v', '--ve', '--ver', '--verb', '--verbo', '--verbos', '--verbose')) {
        continue
    } elseif ($argument -cin @('installer-readiness', 'invocation-contract')) {
        $readinessProbe = $true
        break
    } else { break }
}
$payloadRoot = [Environment]::GetEnvironmentVariable('AGENT_CODESPACES_PAYLOAD_ROOT', 'Process')
if (-not $payloadRoot -or -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    [Console]::Error.WriteLine('[agent-codespaces] owning payload root is unavailable.')
    Exit-Entry 126 entrypoint-unavailable
}
$payloadRoot = (Resolve-Path -LiteralPath $payloadRoot).Path
$scriptDir = Join-Path $payloadRoot 'scripts'
$modeRunner = Join-Path $scriptDir 'installation-context\installation-context.ps1'
$portableModeRunner = Join-Path $scriptDir 'installation-context\installation_context.py'
$bootstrapHelper = Join-Path $scriptDir 'bootstrap-python.ps1'
$runtimeResolver = Join-Path $scriptDir 'resolve-runtime.ps1'
$installer = Join-Path $scriptDir 'install.ps1'
$legacyRoot = if ($env:AGENT_CODESPACES_HOME) {
    $env:AGENT_CODESPACES_HOME
} else {
    Join-Path $env:USERPROFILE '.agent-codespaces' # marketplace-isolation: allow legacy compatibility root
}
if (
    -not (Test-Path -LiteralPath $modeRunner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runtimeResolver -PathType Leaf) -or
    -not (Test-Path -LiteralPath $installer -PathType Leaf)
) {
    [Console]::Error.WriteLine(
        '[agent-codespaces] installation-context runtime support is unavailable.'
    )
    Exit-Entry 126 entrypoint-unavailable
}
if (-not (Select-String -LiteralPath $runtimeResolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
    [Console]::Error.WriteLine('[agent-codespaces] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.')
    Exit-Entry 126 entrypoint-unavailable
}

$hostExe = (Get-Process -Id $PID).Path
if (-not $hostExe) {
    [Console]::Error.WriteLine('[agent-codespaces] PowerShell host executable is unavailable.')
    Exit-Entry 126 entrypoint-unavailable
}

$runtimeRoot = $legacyRoot
$context = ''
$userHomePath = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
$copilotHome = Join-Path $userHomePath '.copilot'
$durableHome = Join-Path $userHomePath '.copilot-extensions'
if ($env:COPILOT_EXTENSIONS_CONTEXT) {
    $durableHome = $env:COPILOT_EXTENSIONS_CONTEXT
    1..5 | ForEach-Object { $durableHome = Split-Path -Parent $durableHome }
}
if (-not (Test-Path -LiteralPath $bootstrapHelper -PathType Leaf) -or
    -not (Test-Path -LiteralPath $portableModeRunner -PathType Leaf)) {
    [Console]::Error.WriteLine('[agent-codespaces] payload Python evaluator is unavailable; update the owning plugin.')
    Exit-Entry 126 python-unavailable
}
. $bootstrapHelper
$bootstrap = Resolve-EvaluatorBootstrapPython
if ($bootstrap.Status -ceq 'unavailable') {
    [Console]::Error.WriteLine(
        '[agent-codespaces] Python 3.10+ must be available as python on PATH. ' +
        'Run the harness Python prerequisite setup, or install the standalone prerequisite, then retry.'
    )
    Exit-Entry 126 python-unavailable
}
if ($bootstrap.Status -cne 'selected') {
    if ($null -ne $bootstrap.Guard) { $bootstrap.Guard.Dispose() }
    throw 'Evaluator bootstrap returned an invalid selection status.'
}
$nativePathSemantics = @($legacyRoot, $durableHome) | Where-Object {
    $_.Contains('%') -or
    ($_ -match '^[A-Za-z]:(?![\\/])') -or ($_ -match '^[\\/](?![\\/])')
}

function Invoke-ContextRead {
    param([string[]]$NativeArguments, [string[]]$PortableArguments)
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 126
        if ($nativePathSemantics) {
            & $hostExe @NativeArguments
        } else {
            & $bootstrap.Python -I -S -B -X utf8 $portableModeRunner @PortableArguments
        }
        $script:ContextReadCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousEap
    }
}

try {
    $statusArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
        'status',
        '-PayloadRoot', $payloadRoot,
        '-PluginId', 'agent-codespaces',
        '-LegacyRoot', $legacyRoot
    )
    $portableStatusArgs = @(
        'status', '--copilot-home', $copilotHome,
        '--payload-root', $payloadRoot, '--plugin-id', 'agent-codespaces',
        '--legacy-root', $legacyRoot
    )
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        $statusArgs += @('-Context', $env:COPILOT_EXTENSIONS_CONTEXT)
        $statusArgs += @('-DurableHome', $durableHome)
        $portableStatusArgs += @('--context', $env:COPILOT_EXTENSIONS_CONTEXT, '--durable-home', $durableHome)
    }
    $resolutionJson = @(Invoke-ContextRead -NativeArguments $statusArgs -PortableArguments $portableStatusArgs)
    if ($ContextReadCode -ne 0) {
        [Console]::Error.WriteLine(
            '[agent-codespaces] installation context could not be resolved.'
        )
        Exit-Entry 126
    }
    try {
        $resolution = ($resolutionJson -join "`n") | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            '[agent-codespaces] installation context returned malformed status.'
        )
        Exit-Entry 126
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
                '[agent-codespaces] requested installation context is not active.'
            )
            Exit-Entry 126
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
                "[agent-codespaces] installation context blocks invocation: " +
                "status=$resolutionStatus reason=$resolutionReason."
            )
            Exit-Entry 126
        }
        $runtimeRoot = [string]$resolution.runtimeRoot
        $context = [string]$resolution.context
        if (-not $runtimeRoot -or -not $context) {
            [Console]::Error.WriteLine(
                '[agent-codespaces] active installation context is incomplete.'
            )
            Exit-Entry 126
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
            '-ExpectedPluginId', 'agent-codespaces',
            '-ExpectedPayloadRoot', $payloadRoot
        )
        $portableValidationArgs = @(
            'validate', '--copilot-home', $copilotHome,
            '--context', $context, '--durable-home', $validationDurableHome,
            '--expected-plugin-id', 'agent-codespaces', '--expected-payload-root', $payloadRoot
        )
        $validationJson = @(Invoke-ContextRead -NativeArguments $validationArgs -PortableArguments $portableValidationArgs)
        if ($ContextReadCode -ne 0) {
            [Console]::Error.WriteLine(
                '[agent-codespaces] installation context validation failed.'
            )
            Exit-Entry 126
        }
        try {
            $validatedContext = ($validationJson -join "`n") | ConvertFrom-Json
        } catch {
            [Console]::Error.WriteLine(
                '[agent-codespaces] installation context validation was malformed.'
            )
            Exit-Entry 126
        }
        if ([string]$validatedContext.generation -cne $installGeneration) {
            [Console]::Error.WriteLine(
                '[agent-codespaces] installation context generation does not match governance.'
            )
            Exit-Entry 126
        }
    }
    else {
        [Console]::Error.WriteLine(
            "[agent-codespaces] installation context blocks invocation: " +
            "status=$resolutionStatus reason=$resolutionReason."
        )
        Exit-Entry 126
    }

    if (-not $context) {
        $runtimeRoot = [string]$resolution.legacy.root
        if (-not $runtimeRoot -or -not [IO.Path]::IsPathRooted($runtimeRoot)) {
            [Console]::Error.WriteLine('[agent-codespaces] installation context is missing the canonical legacy root.')
            Exit-Entry 126
        }
    }
} finally {
    if ($null -ne $bootstrap.Guard) { $bootstrap.Guard.Dispose() }
}

function Resolve-RuntimePython {
    param([string]$TraceMode = 'ready')
    $script:AgentRtPy = $null
    $env:AGENT_RT_ROOT = $runtimeRoot
    . $runtimeResolver -TraceMode $TraceMode
    if ($env:AGENT_RT_ROOT) { $script:runtimeRoot = $env:AGENT_RT_ROOT }
    return $AgentRtPy
}

function Set-RuntimeEnvironment {
    $env:AGENT_CODESPACES_HOME = $runtimeRoot
    $env:AGENT_CODESPACES_PAYLOAD_ROOT = $payloadRoot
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
        [Console]::Error.WriteLine("[agent-codespaces] application runtime admission failed: $($_.Exception.Message)")
        Exit-Entry 126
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
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $pythonOptions = @()
        $probeEntry = ''
        if ($readinessProbe) {
            $pythonOptions = @('-I', '-B', '-X', 'utf8')
            $probeEntry = Join-Path $payloadRoot 'scripts\versioned_runtime_probe.py'
        }
        $entryArchive = Join-Path $scriptDir 'command-errors.pyz'
        $entryArgs = @($forwardArgs)
        if ($probeEntry) {
            $entryArgs = @('--plugin', 'agent-codespaces', '--module', 'agent_codespaces', '--') + $entryArgs
        } elseif (Test-Path -LiteralPath $entryArchive -PathType Leaf) {
            $probeEntry = $entryArchive
            $entryArgs = @('run', 'agent-codespaces', 'agent-codespaces-runtime', 'agent_codespaces', '--') + $entryArgs
        } else {
            [Console]::Error.WriteLine('[agent-codespaces] command evidence support unavailable; original command continues.')
        }
        if ($PSVersionTable.PSVersion -lt [version]'7.3' -or
            (Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue) -eq 'Legacy') {
            # Legacy native argument passing retokenizes embedded quotes.
            if ($probeEntry) {
                $json = ConvertTo-Json -InputObject @{
                    entry = $probeEntry
                    arguments = @($entryArgs)
                } -Compress
                $bootstrap = "import base64,json,runpy,sys;p=json.loads(base64.b64decode(sys.argv[1]));sys.argv=[p['entry']]+p['arguments'];runpy.run_path(p['entry'],run_name='__main__')"
            } else {
                $json = ConvertTo-Json -InputObject @($forwardArgs) -Compress
                $bootstrap = "import base64,json,runpy,sys;sys.argv=['agent_codespaces']+json.loads(base64.b64decode(sys.argv[1]));runpy.run_module('agent_codespaces',run_name='__main__',alter_sys=True)"
            }
            $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
            if ($hasPipelineInput) { $pipelineInput | & $Python @pythonOptions -c $bootstrap $encoded }
            else { & $Python @pythonOptions -c $bootstrap $encoded }
        } elseif ($probeEntry) {
            if ($hasPipelineInput) { $pipelineInput | & $Python @pythonOptions $probeEntry @entryArgs }
            else { & $Python @pythonOptions $probeEntry @entryArgs }
        } else {
            if ($hasPipelineInput) { $pipelineInput | & $Python @pythonOptions -m agent_codespaces @forwardArgs }
            else { & $Python @pythonOptions -m agent_codespaces @forwardArgs }
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
    exit $LASTEXITCODE
}

$runtimePython = Resolve-RuntimePython
if ($runtimePython) {
    Invoke-Runtime -Python $runtimePython
}

if ($env:AGENT_CODESPACES_NO_SELFPROVISION) {
    [Console]::Error.WriteLine(
        '[agent-codespaces] runtime not provisioned (AGENT_CODESPACES_NO_SELFPROVISION set).'
    )
    Exit-Entry 1 python-unavailable
}

$publicationArgs = @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
    'probe-plugin-publication', '-PayloadRoot', $payloadRoot,
    '-PluginId', 'agent-codespaces', '-LegacyRoot', $runtimeRoot
)
if ($context) {
    $publicationArgs += @('-Context', $context, '-DurableHome', $validationDurableHome)
}
$publicationJson = @(& $hostExe @publicationArgs)
$publicationCode = $LASTEXITCODE
try {
    $publication = ($publicationJson -join "`n") | ConvertFrom-Json -ErrorAction Stop
    $publicationRoot = if ($context) {
        [string]$publication.runtimeRoot
    } else { [string]$publication.legacy.root }
    if ($publicationCode -ne 0 -or
        $publication.deployment.allowPluginPublication -isnot [bool] -or
        -not $publication.deployment.allowPluginPublication -or
        $publicationRoot -cne $runtimeRoot -or
        [string]$publication.deployment.path -cne
            (Join-Path $runtimeRoot 'runtime-deployment.json')) {
        throw ($publicationJson -join ' ')
    }
} catch {
    [Console]::Error.WriteLine(
        "[agent-codespaces] Runtime publication refused: $($_.Exception.Message) " +
        'Use explicit installation management to install or repair this runtime.'
    )
    Exit-Entry 3 runtime-selection-failed
}
$runtimePython = Resolve-RuntimePython -TraceMode normal
if ($runtimePython) {
    Invoke-Runtime -Python $runtimePython
}
New-Item -ItemType Directory -Force -Path $runtimeRoot | Out-Null
$statusPath = Join-Path $runtimeRoot '.provision-status'
$_lockPath = Join-Path $runtimeRoot '.provision.lock'
$_lock = $null
while (-not $_lock) {
    try {
        $_lock = [IO.File]::Open(
            $_lockPath,
            [IO.FileMode]::OpenOrCreate,
            [IO.FileAccess]::ReadWrite,
            [IO.FileShare]::None
        )
    } catch {
        Start-Sleep -Milliseconds 200
    }
}

$_provisionedPy = $null
$_provisionRc = 0
try {
    $_provisionedPy = Resolve-RuntimePython
    if (-not $_provisionedPy) {
        [Console]::Error.WriteLine(
            '[agent-codespaces] runtime not provisioned -- provisioning on first use (may take ~30-120s: acquires uv + builds a venv). Do not kill; extend your timeout.'
        )
        [Console]::Error.WriteLine(
            "::agent-provisioning:: plugin=agent-codespaces eta_seconds=120 reason=first-use status=$statusPath"
        )
        try {
            "provisioning $((Get-Date).ToUniversalTime().ToString('s'))Z" |
                Set-Content -LiteralPath $statusPath -Encoding utf8
        } catch {}

        Set-RuntimeEnvironment
        $previousEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $hostExe -NoProfile -ExecutionPolicy Bypass -File $installer provision -InstallDir $runtimeRoot 2>&1 |
                ForEach-Object { [Console]::Error.WriteLine($_) }
        } finally {
            $ErrorActionPreference = $previousEap
        }
        $_provisionRc = $LASTEXITCODE
        if ($_provisionRc -eq 0) {
            $_provisionedPy = Resolve-RuntimePython
        }
    }
} finally {
    if ($_lock) { $_lock.Dispose() }
}
if ($_provisionRc -ne 0) {
    try {
        "failed rc=$_provisionRc $((Get-Date).ToUniversalTime().ToString('s'))Z" |
            Set-Content -LiteralPath $statusPath -Encoding utf8
    } catch {}
    Exit-Entry $_provisionRc bootstrap-failed
}
if ($_provisionedPy) {
    try {
        "ready $((Get-Date).ToUniversalTime().ToString('s'))Z" |
            Set-Content -LiteralPath $statusPath -Encoding utf8
    } catch {}
    Invoke-Runtime -Python $_provisionedPy
}
try {
    "failed rc=1 $((Get-Date).ToUniversalTime().ToString('s'))Z" |
        Set-Content -LiteralPath $statusPath -Encoding utf8
} catch {}
[Console]::Error.WriteLine('[agent-codespaces] provisioning completed without a resolvable runtime.')
Exit-Entry 1 bootstrap-failed
