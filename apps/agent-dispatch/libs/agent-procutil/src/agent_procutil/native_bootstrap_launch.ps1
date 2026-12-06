. (Join-Path $PSScriptRoot 'daemon_instance_bootstrap.ps1')
$script:CENativeBootstrapEntry = Join-Path $PSScriptRoot '_native_bootstrap_entry.ps1'

function Start-CENativeBootstrapProcess {
    param(
        [Parameter(Mandatory)][string]$Script,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Arguments,
        [Parameter(Mandatory)][string]$WorkingDirectory,
        [Parameter(Mandatory)][string]$LogPath,
        [Parameter(Mandatory)][double]$BudgetSeconds,
        [string]$RegistryRoot=$env:COPILOT_EXTENSIONS_DAEMON_REGISTRY
    )
    $capability = Get-CENativeBootstrapCapabilities
    if (-not $capability.supported) { throw $capability.reason }
    $entry = Get-CENativeBootstrapPath $script:CENativeBootstrapEntry -File
    $source = Get-CENativeBootstrapPath $Script -File
    $working = Get-CENativeBootstrapPath $WorkingDirectory
    $log = Get-CENativeBootstrapPath $LogPath -File -AllowMissing
    Initialize-CEPrivateDirectory ([IO.Path]::GetDirectoryName($log))
    $stream = Open-CEPrivateFile $log
    $stream.Dispose()
    $shell = Join-Path $PSHOME 'powershell.exe'
    if (-not [IO.File]::Exists($shell)) { throw 'Native bootstrap requires stock PowerShell.' }
    $contained = $env:COPILOT_EXTENSIONS_TEST_CONTAINED -ceq '1'
    $environment = @{}
    foreach ($item in [Environment]::GetEnvironmentVariables().GetEnumerator()) {
        $environment[[string]$item.Key] = [string]$item.Value
    }
    if (-not $contained) { $environment.Remove('COPILOT_EXTENSIONS_OWNED_JOB_SCOPES') }
    $receipt = New-CENativeBootstrapReservation -Service ([IO.Path]::GetFileNameWithoutExtension($source)) `
        -RuntimeRoot $working -Source $source -BudgetSeconds $BudgetSeconds -RegistryRoot $RegistryRoot
    $process = $null
    $hostProcess = $null
    $hostVerified = $false
    $created = $false
    $attempted = $false
    $verified = $false
    $admission = $false
    try {
        $nonce = [Guid]::NewGuid().ToString('N')
        $reserved = Invoke-CENativeBootstrapRecord $receipt {
            param($path)
            Read-CENativeBootstrapRecord $path $receipt.instance_id
        }
        $description = @{
            version=1; nonce=$nonce; script=$source; arguments=@($Arguments)
            working=$working; log=$log; receipt=$receipt
            deadline=$reserved.bootstrap_deadline_monotonic
        } | ConvertTo-Json -Compress -Depth 6
        $bytes = [Text.Encoding]::UTF8.GetBytes($description)
        if ($bytes.Length -gt 65536) { throw 'Native bootstrap launch packet exceeds its bound.' }
        $memory = [IO.MemoryStream]::new()
        try {
            $compress = [IO.Compression.DeflateStream]::new(
                $memory, [IO.Compression.CompressionMode]::Compress, $true)
            try { $compress.Write($bytes, 0, $bytes.Length) } finally { $compress.Dispose() }
            $packet = [Convert]::ToBase64String($memory.ToArray())
        } finally { $memory.Dispose() }
        $body = "& '" + $entry.Replace("'", "''") + "' -Packet '$packet' -Nonce '$nonce'"
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($body))
        $argumentsText = "-NoLogo -NoProfile -NonInteractive -EncodedCommand $encoded"
        $command = '"' + $shell + '" ' + $argumentsText
        if ($command.Length -ge 32767) { throw 'Native bootstrap command exceeds the Windows bound.' }
        $clock = [Diagnostics.Stopwatch]::StartNew()
        if ($contained) {
            $start = [Diagnostics.ProcessStartInfo]::new()
            $start.FileName=$shell; $start.Arguments=$argumentsText; $start.WorkingDirectory=$working
            $start.UseShellExecute=$false; $start.CreateNoWindow=$true
            $start.EnvironmentVariables.Clear()
            foreach ($key in $environment.Keys) { $start.EnvironmentVariables[$key]=$environment[$key] }
            $attempted=$true
            $process=[Diagnostics.Process]::Start($start)
            $created=$true
            [void]$process.Handle
            $verified=$true
        } else {
            # Explicit cold queued-bootstrap ownership, never a failed-spawn fallback.
            $console = Join-Path ([Environment]::GetFolderPath('System')) 'conhost.exe'
            if (-not [IO.File]::Exists($console)) { throw 'Native bootstrap headless console is unavailable.' }
            $launchCommand = '"' + $console + '" --headless ' + $command
            $block = [string[]]@($environment.GetEnumerator() | ForEach-Object { $_.Key + '=' + $_.Value })
            $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
                ShowWindow=[uint16]0; CreateFlags=[uint32]0x01000008; EnvironmentVariables=$block
            }
            $attempted=$true
            $result = Invoke-CimMethod -ClassName Win32_Process `
                -MethodName Create -Arguments @{
                    CommandLine=$launchCommand; CurrentDirectory=$working; ProcessStartupInformation=$startup
                } -OperationTimeoutSec 10
            if ($result.ReturnValue -ne 0) {
                $attempted=$false
                throw ('Native bootstrap creation was refused (WMI status ' + $result.ReturnValue + ').')
            }
            $created=$true
            $hostProcess=[Diagnostics.Process]::GetProcessById([int]$result.ProcessId)
            [void]$hostProcess.Handle
            $actual = Get-CimInstance -ClassName Win32_Process `
                -Filter ("ProcessId=" + $hostProcess.Id) -OperationTimeoutSec 10
            if ($hostProcess.HasExited -or -not $actual -or $actual.CommandLine -cne $launchCommand) {
                throw 'Native bootstrap console creation identity is unconfirmed; its reservation is retained.'
            }
            $hostVerified=$true
            $childCommands=@($command, ($shell + ' ' + $argumentsText))
            while ($clock.ElapsedMilliseconds -lt 15000) {
                $children = @(Get-CimInstance -ClassName Win32_Process `
                    -Filter ("ParentProcessId=" + $hostProcess.Id) -OperationTimeoutSec 3 |
                    Where-Object { $_.CommandLine -cin $childCommands })
                if ($children.Count -gt 1) { throw 'Native bootstrap console offered duplicate children.' }
                if ($children.Count -eq 1) {
                    $process=[Diagnostics.Process]::GetProcessById([int]$children[0].ProcessId)
                    [void]$process.Handle
                    $actual = Get-CimInstance -ClassName Win32_Process `
                        -Filter ("ProcessId=" + $process.Id) -OperationTimeoutSec 3
                    if ($hostProcess.HasExited -or $process.HasExited -or -not $actual -or
                        $actual.ParentProcessId -ne $hostProcess.Id -or
                        $actual.CommandLine -cnotin $childCommands) {
                        throw 'Native bootstrap child creation identity is unconfirmed.'
                    }
                    break
                }
                if ($hostProcess.HasExited) { throw 'Native bootstrap console exited before creating its child.' }
                [Threading.Thread]::Sleep(25)
            }
            if (-not $process) { throw 'Native bootstrap console did not offer its original child.' }
            $verified=$true
        }
        Set-CENativeBootstrapProcess $receipt $process
        $admission=$true
        while ($clock.ElapsedMilliseconds -lt 25000) {
            # Only a record read after observed exit can classify that exit.
            $exited = $process.HasExited
            $record = Invoke-CENativeBootstrapRecord $receipt {
                param($path)
                Read-CENativeBootstrapRecord $path $receipt.instance_id
            }
            $identity = Get-CENativeBootstrapProcess $process
            if ($record.pid -cne $identity.pid -or $record.birth -cne $identity.birth) {
                throw 'Native bootstrap admission process changed.'
            }
            if (($record.state -ceq 'running' -and -not $process.HasExited) -or
                ($record.state -ceq 'finished' -and -not $record.ContainsKey('spawn_failure'))) {
                if ($hostProcess) { $hostProcess.Dispose(); $hostProcess=$null }
                return $process
            }
            if ($exited) { throw 'Native bootstrap exited before its running acknowledgement.' }
            [Threading.Thread]::Sleep(25)
        }
        throw 'Native bootstrap running acknowledgement timed out; inspect its original instance.'
    } catch {
        $failure = $_.Exception
        $settled = $false
        try {
            if (-not $attempted -and -not $created) {
                $settled = Complete-CENativeBootstrapFailedLaunch $receipt -CreationRefused
            } elseif ($verified -and $process) {
                if (-not $admission -and -not $process.HasExited) {
                    $process.Kill()
                    if (-not $process.WaitForExit(3000)) { throw 'Native bootstrap cleanup is unconfirmed.' }
                }
                if ($process.HasExited) {
                    $settled = Complete-CENativeBootstrapFailedLaunch $receipt `
                        -Process $process -AdmissionPossible $admission
                }
            }
        } catch { $failure.Data['SettlementError']=$_.Exception.Message }
        if ($hostProcess) {
            if ($hostVerified -and -not $admission) {
                try {
                    if (-not $hostProcess.WaitForExit(3000)) {
                        $hostProcess.Kill()
                        if (-not $hostProcess.WaitForExit(3000)) { throw 'Native bootstrap console exit is unconfirmed.' }
                    }
                } catch { $failure.Data['ConsoleSettlementError']=$_.Exception.Message }
            }
            $hostProcess.Dispose()
        }
        $failure.Data['InstanceReceipt']=$receipt
        $failure.Data['AdmissionPossible']=$admission
        $failure.Data['ReservationSettled']=$settled
        if ($process) { $process.Dispose() }
        throw $failure
    }
}
