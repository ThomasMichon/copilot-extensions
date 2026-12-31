$ErrorActionPreference = 'Stop'
function Write-EntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    $savedCode = $global:LASTEXITCODE
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-machines -Source agent-machines-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (Machines entry); inspect command-error discovery') } catch {}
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
$forwardArgs = @($args)
$configurationEntry = $forwardArgs.Count -gt 0 -and $forwardArgs[0] -ceq 'installation-configuration'
$healthRunEntry = $forwardArgs.Count -gt 1 -and $forwardArgs[0] -ceq 'health' -and $forwardArgs[1] -cin @('run', 'prepare-job', 'job')
$readOnlyRuntimeEntry = $configurationEntry -or $healthRunEntry

$payloadRoot = [Environment]::GetEnvironmentVariable(
    'AGENT_MACHINES_PAYLOAD_ROOT',
    'Process'
)
if (-not $payloadRoot -or -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    [Console]::Error.WriteLine('[agent-machines] owning payload root is unavailable.')
    Exit-Entry 126 entrypoint-unavailable
}
$payloadRoot = (Resolve-Path -LiteralPath $payloadRoot).Path
$scriptDir = Join-Path $payloadRoot 'scripts'
$modeRunner = Join-Path $scriptDir 'installation-context\installation-context.ps1'
$runtimeResolver = Join-Path $scriptDir 'resolve-runtime.ps1'
$legacyRoot = Join-Path $env:USERPROFILE '.agent-machines' # marketplace-isolation: allow legacy compatibility root
if (
    -not (Test-Path -LiteralPath $modeRunner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runtimeResolver -PathType Leaf)
) {
    [Console]::Error.WriteLine(
        '[agent-machines] installation-context runtime resolver is unavailable.'
    )
    Exit-Entry 126 entrypoint-unavailable
}

$runtimeRoot = $legacyRoot
$context = ''
$marketplaceId = ''
$resolutionStatus = 'ready'
$resolutionReason = 'policy-default-false'
$actualMode = 'legacy'
$desiredMode = 'legacy'
$policy = Join-Path $env:USERPROFILE '.copilot-extensions\installation-mode.json'
$policyPresent = (
    (Test-Path -LiteralPath $policy) -or
    $null -ne (Get-Item -LiteralPath $policy -Force -ErrorAction SilentlyContinue)
)
$hostExe = (Get-Process -Id $PID).Path
if (-not $hostExe) {
    [Console]::Error.WriteLine('[agent-machines] PowerShell host executable is unavailable.')
    Exit-Entry 126 entrypoint-unavailable
}

    $statusArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $modeRunner,
        'status',
        '-PayloadRoot', $payloadRoot,
        '-PluginId', 'agent-machines',
        '-LegacyRoot', $legacyRoot
    )
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        $statusArgs += @('-Context', $env:COPILOT_EXTENSIONS_CONTEXT)
        $contextDurableHome = $env:COPILOT_EXTENSIONS_CONTEXT
        1..5 | ForEach-Object {
            $contextDurableHome = Split-Path -Parent $contextDurableHome
        }
        $statusArgs += @('-DurableHome', $contextDurableHome)
    }
    $resolutionJson = @(& $hostExe @statusArgs)
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine(
            '[agent-machines] installation context could not be resolved.'
        )
        Exit-Entry 126
    }
    try {
        $resolution = ($resolutionJson -join "`n") | ConvertFrom-Json
    } catch {
        [Console]::Error.WriteLine(
            '[agent-machines] installation context returned malformed status.'
        )
        Exit-Entry 126
    }
    $resolutionStatus = [string]$resolution.status
    $resolutionReason = [string]$resolution.reason
    $actualMode = [string]$resolution.actualMode
    $desiredMode = [string]$resolution.desiredMode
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
            $policyDocument = Get-Content -LiteralPath $policy -Raw |
                ConvertFrom-Json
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
                '[agent-machines] requested installation context is not active.'
            )
            Exit-Entry 126
        }
        $runtimeRoot = $legacyRoot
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
                "[agent-machines] installation context blocks invocation: " +
                "status=$resolutionStatus reason=$resolutionReason."
            )
            Exit-Entry 126
        }
        $runtimeRoot = [string]$resolution.runtimeRoot
        $context = [string]$resolution.context
        $marketplaceId = [string]$resolution.marketplaceId
        if (-not $runtimeRoot -or -not $context -or -not $marketplaceId) {
            [Console]::Error.WriteLine(
                '[agent-machines] active installation context is incomplete.'
            )
            Exit-Entry 126
        }
    }
    else {
        [Console]::Error.WriteLine(
            "[agent-machines] installation context blocks invocation: " +
            "status=$resolutionStatus reason=$resolutionReason."
        )
        Exit-Entry 126
    }

function Resolve-AgentMachinesRuntime {
    $AgentRtPy = $null
    $env:AGENT_RT_ROOT = $runtimeRoot
    if ($readOnlyRuntimeEntry) { . $runtimeResolver -TraceMode read-only }
    else { . $runtimeResolver }
    if ($env:AGENT_RT_ROOT) { $script:runtimeRoot = $env:AGENT_RT_ROOT }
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
        [Console]::Error.WriteLine("[agent-machines] application runtime admission failed: $($_.Exception.Message)")
        Exit-Entry 126
    }
}

function Invoke-AgentMachinesRuntime([string]$Python) {
    $Python = Get-AdmittedRuntimePython $Python
    if ($context) { $env:COPILOT_EXTENSIONS_CONTEXT = $context }
    # Relax EAP for just this forwarding call: the wrapped module's own
    # exit code is the only contract this dispatcher relays, so a
    # legitimate stderr diagnostic from a non-zero exit must never become
    # a terminating exception here (copilot-extensions#5494).
    $previousEap = $ErrorActionPreference
    $argumentMode = Get-Variable PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    $pythonFlags = @()
    $entryPath = ''
    $entryArgs = @($forwardArgs | ForEach-Object { [string]$_ })
    if ($healthRunEntry) {
        $pythonFlags = @('-I')
        $entryPath = Join-Path $scriptDir 'health-collection-entry.py'
    } elseif ($forwardArgs.Count -gt 0 -and $forwardArgs[0] -in @('installer-readiness', 'invocation-contract')) {
        $pythonFlags = @('-I', '-B', '-X', 'utf8')
        $entryPath = Join-Path $scriptDir 'versioned_runtime_probe.py'
        $entryArgs = @('--plugin', 'agent-machines', '--module', 'agent_machines', '--') + $entryArgs
    } else {
        $entryArchive = Join-Path $scriptDir 'command-errors.pyz'
        if (Test-Path -LiteralPath $entryArchive -PathType Leaf) {
            $entryPath = $entryArchive
            $entryArgs = @('run', 'agent-machines', 'agent-machines-runtime', 'agent_machines', '--') + $entryArgs
        } else {
            [Console]::Error.WriteLine('[agent-machines] command evidence support unavailable; original command continues.')
        }
    }
    $ErrorActionPreference = 'Continue'
    try {
        if ($PSVersionTable.PSVersion -lt [version]'7.3' -or
            -not $argumentMode -or $argumentMode -eq 'Legacy') {
            $json = ConvertTo-Json -InputObject @($entryPath, $entryArgs) -Depth 4 -Compress
            $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
            $runtimeBootstrap = "import base64,json,runpy,sys;path,args=json.loads(base64.b64decode(sys.argv[1]));sys.argv=[path or 'agent_machines']+args;runpy.run_path(path,run_name='__main__') if path else runpy.run_module('agent_machines',run_name='__main__',alter_sys=True)"
            if ($hasPipelineInput) { $pipelineInput | & $Python @pythonFlags -c $runtimeBootstrap $encoded }
            else { & $Python @pythonFlags -c $runtimeBootstrap $encoded }
        } elseif ($entryPath) {
            if ($hasPipelineInput) { $pipelineInput | & $Python @pythonFlags $entryPath @entryArgs }
            else { & $Python @pythonFlags $entryPath @entryArgs }
        } else {
            if ($hasPipelineInput) { $pipelineInput | & $Python -m agent_machines @forwardArgs }
            else { & $Python -m agent_machines @forwardArgs }
        }
    } finally {
        $ErrorActionPreference = $previousEap
    }
    exit $LASTEXITCODE
}

function Invoke-AgentMachinesInstaller([string]$InstallerPath, [string]$Action) {
    $installerArgs = @(
        '-NoProfile', '-OutputFormat', 'Text',
        '-ExecutionPolicy', 'Bypass', '-File', "`"$InstallerPath`"",
        '-Action', $Action
    )
    if ($Action -ceq 'cell-provision') {
        $installerArgs += @(
            '-Context', "`"$context`"",
            '-ExpectedMarketplaceId', $marketplaceId
        )
    }
    $stdoutPath = $null
    $stderrPath = $null
    $process = $null
    $readers = @($null, $null)
    $decoders = @($null, $null)
    $characters = @($null, $null)
    $prefixes = @([Collections.Generic.List[byte]]::new(), [Collections.Generic.List[byte]]::new())
    $pending = @([Text.StringBuilder]::new(), [Text.StringBuilder]::new())
    $boms = @(
        @{ Bytes = [byte[]](0xFF, 0xFE, 0, 0); Encoding = [Text.Encoding]::UTF32 },
        @{ Bytes = [byte[]](0, 0, 0xFE, 0xFF); Encoding = [Text.UTF32Encoding]::new($true, $true) },
        @{ Bytes = [byte[]](0xEF, 0xBB, 0xBF); Encoding = [Text.Encoding]::UTF8 },
        @{ Bytes = [byte[]](0xFF, 0xFE); Encoding = [Text.Encoding]::Unicode },
        @{ Bytes = [byte[]](0xFE, 0xFF); Encoding = [Text.Encoding]::BigEndianUnicode }
    )

    function Write-InstallerBytes([int]$Index, [byte[]]$Bytes, [int]$Offset, [int]$Count, [bool]$Final) {
        $count = $decoders[$Index].GetChars($Bytes, $Offset, $Count, $characters[$Index], 0, $Final)
        if ($count -eq 0) { return }
        $text = [string]::new($characters[$Index], 0, $count)
        $boundary = $text.LastIndexOfAny([char[]]"`r`n")
        if ($boundary -ge 0) {
            $null = $pending[$Index].Append($text.Substring(0, $boundary + 1))
            [Console]::Error.Write($pending[$Index].ToString())
            $null = $pending[$Index].Clear()
        }
        $null = $pending[$Index].Append($text.Substring($boundary + 1))
    }

    function Initialize-InstallerDecoder([int]$Index, [bool]$Final) {
        $prefix = $prefixes[$Index].ToArray()
        $encoding = [Console]::OutputEncoding
        $skip = 0
        foreach ($bom in $boms) {
            $matches = $true
            for ($j = 0; $j -lt [Math]::Min($prefix.Length, $bom.Bytes.Length); $j++) {
                if ($prefix[$j] -ne $bom.Bytes[$j]) { $matches = $false; break }
            }
            if (-not $matches) { continue }
            if ($prefix.Length -lt $bom.Bytes.Length) {
                if (-not $Final) { return $false }
                continue
            }
            $encoding = $bom.Encoding
            $skip = $bom.Bytes.Length
            break
        }
        $decoders[$Index] = $encoding.GetDecoder()
        $characters[$Index] = New-Object char[] ($encoding.GetMaxCharCount(4096))
        Write-InstallerBytes $Index $prefix $skip ($prefix.Length - $skip) $false
        return $true
    }

    try {
        $stdoutPath = [IO.Path]::GetTempFileName()
        $stderrPath = [IO.Path]::GetTempFileName()
        # File redirection bypasses PS5's native-stream CLIXML/ErrorRecord parser.
        $process = Start-Process -FilePath $hostExe -ArgumentList $installerArgs `
            -NoNewWindow -PassThru `
            -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath
        # PS5's non-waiting Start-Process needs a retained handle to expose ExitCode.
        $null = $process.Handle
        $paths = @($stdoutPath, $stderrPath)
        # This is a transfer buffer, not an output limit. Drain both streams fairly.
        $buffer = New-Object byte[] 4096
        while ($true) {
            # Observe exit before draining so the final pass includes all child output.
            $exited = $process.HasExited
            $readCount = 0
            for ($i = 0; $i -lt $paths.Count; $i++) {
                if (-not $readers[$i] -and (Get-Item -LiteralPath $paths[$i]).Length -gt 0) {
                    $readers[$i] = [IO.File]::Open(
                        $paths[$i], [IO.FileMode]::Open, [IO.FileAccess]::Read,
                        ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
                    )
                }
                if ($readers[$i]) {
                    $count = $readers[$i].Read($buffer, 0, $buffer.Length)
                    if ($count -gt 0) {
                        $offset = 0
                        if (-not $decoders[$i]) {
                            while ($offset -lt $count -and $prefixes[$i].Count -lt 4) {
                                $prefixes[$i].Add($buffer[$offset++])
                            }
                            $null = Initialize-InstallerDecoder $i $false
                        }
                        if ($decoders[$i] -and $offset -lt $count) {
                            Write-InstallerBytes $i $buffer $offset ($count - $offset) $false
                        }
                    }
                    $readCount += $count
                }
            }
            if ($exited -and $readCount -eq 0) {
                # A growing file's temporary EOF must not flush an incomplete character.
                for ($i = 0; $i -lt $paths.Count; $i++) {
                    if (-not $decoders[$i] -and $prefixes[$i].Count -gt 0) {
                        $null = Initialize-InstallerDecoder $i $true
                    }
                    if ($decoders[$i]) { Write-InstallerBytes $i ([byte[]]@()) 0 0 $true }
                }
                foreach ($text in $pending) { [Console]::Error.Write($text.ToString()) }
                break
            }
            if ($readCount -eq 0) { Start-Sleep -Milliseconds 50 }
        }
        $process.WaitForExit()
        return $process.ExitCode
    } finally {
        if ($process) {
            try {
                if (-not $process.HasExited) {
                    # Match the installer's watchdog: do not leave a staged child behind.
                    & "$env:SystemRoot\System32\taskkill.exe" /PID $process.Id /T /F 2>&1 |
                        ForEach-Object { [Console]::Error.WriteLine($_) }
                    if ($LASTEXITCODE -ne 0 -and -not $process.HasExited) {
                        throw "taskkill failed with exit code $LASTEXITCODE"
                    }
                }
            } catch {
                [Console]::Error.WriteLine(
                    "[agent-machines] installer cleanup warning: $($_.Exception.Message)"
                )
            }
        }
        foreach ($resource in @($readers) + @($process)) {
            if ($resource) {
                try { $resource.Dispose() } catch {
                    [Console]::Error.WriteLine(
                        "[agent-machines] capture cleanup warning: $($_.Exception.Message)"
                    )
                }
            }
        }
        foreach ($path in @($stdoutPath, $stderrPath)) {
            if ($path) {
                try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop } catch {
                    [Console]::Error.WriteLine(
                        "[agent-machines] could not remove capture '$path': $($_.Exception.Message)"
                    )
                }
            }
        }
    }
}

$python = Resolve-AgentMachinesRuntime
if ($python) { Invoke-AgentMachinesRuntime $python }
if ($readOnlyRuntimeEntry) {
    $operation = if ($healthRunEntry) { 'Health collection' } else { 'Configuration' }
    [Console]::Error.WriteLine(
        "[agent-machines] $operation requires an already provisioned runtime; use the native setup owner."
    )
    Exit-Entry 1 python-unavailable
}
if ($env:AGENT_MACHINES_NO_SELFPROVISION) {
    [Console]::Error.WriteLine(
        '[agent-machines] runtime not provisioned ' +
        '(AGENT_MACHINES_NO_SELFPROVISION set).'
    )
    Exit-Entry 1 python-unavailable
}

$installer = Join-Path $scriptDir 'init.ps1'
if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
    [Console]::Error.WriteLine(
        "[agent-machines] payload installer not found: $installer"
    )
    Exit-Entry 127 entrypoint-unavailable
}
[Console]::Error.WriteLine(
    '[agent-machines] runtime not provisioned -- provisioning from the owning payload.'
)
[Console]::Error.WriteLine(
    '::agent-provisioning:: plugin=agent-machines eta_seconds=120 reason=first-use'
)
if ($actualMode -ceq 'namespaced') {
    if (
        $resolutionStatus -cne 'ready' -or
        $resolutionReason -cne 'namespaced-active'
    ) {
        [Console]::Error.WriteLine(
            '[agent-machines] deactivation-pending installation cannot ' +
            'provision a new runtime.'
        )
        Exit-Entry 126
    }
    $provisionStatus = Invoke-AgentMachinesInstaller $installer 'cell-provision'
    if ($provisionStatus -ne 0) { Exit-Entry $provisionStatus bootstrap-failed }
    $python = Resolve-AgentMachinesRuntime
    if ($python) { Invoke-AgentMachinesRuntime $python }
    [Console]::Error.WriteLine(
        '[agent-machines] provisioning completed without a resolvable runtime.'
    )
    Exit-Entry 1 bootstrap-failed
}

if (-not (Test-Path -LiteralPath $runtimeRoot)) {
    New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
}
$lockPath = Join-Path $runtimeRoot '.provision.lock'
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

try {
    $python = Resolve-AgentMachinesRuntime
    if ($python) { Invoke-AgentMachinesRuntime $python }

    $provisionStatus = Invoke-AgentMachinesInstaller $installer 'stamp'
    if ($provisionStatus -ne 0) { Exit-Entry $provisionStatus bootstrap-failed }
    $snapshot = ''
    try {
        $snapshot = ([IO.File]::ReadAllText(
            (Join-Path $legacyRoot 'payload-dir')
        )).Trim()
    } catch {}
    $snapshotInstaller = if ($snapshot) {
        Join-Path $snapshot 'scripts\init.ps1'
    } else {
        ''
    }
    if (
        -not $snapshotInstaller -or
        -not (Test-Path -LiteralPath $snapshotInstaller -PathType Leaf)
    ) {
        [Console]::Error.WriteLine(
            "[agent-machines] stamped snapshot installer not found: " +
            $snapshotInstaller
        )
        Exit-Entry 127 entrypoint-unavailable
    }
    $provisionStatus = Invoke-AgentMachinesInstaller $snapshotInstaller 'provision'
    if ($provisionStatus -ne 0) { Exit-Entry $provisionStatus bootstrap-failed }

    $python = Resolve-AgentMachinesRuntime
    if ($python) { Invoke-AgentMachinesRuntime $python }
} finally {
    if ($lock) { $lock.Dispose() }
}
[Console]::Error.WriteLine(
    '[agent-machines] provisioning completed without a resolvable runtime.'
)
Exit-Entry 1 bootstrap-failed
