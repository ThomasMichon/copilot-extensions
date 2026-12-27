function Test-CENativeBootstrapRecord {
    param([hashtable]$Record, [switch]$AllowExpired)
    if ($Record.bootstrap_protocol -cne '1' -or $Record.bootstrap_phase -cnotin @('native', 'prepared') -or
        $Record.bootstrap_clock -cne 'windows-qpc-v1' -or
        $Record.runtime_identity_kind -cne 'windows-ntfs-index64' -or $Record.lifecycle -cne 'finite-worker' -or
        $Record.artifact_count -cne '0' -or
        $Record.state -cnotin @('reserved', 'bound', 'running', 'finished')) {
        throw 'Unsupported native bootstrap instance record.'
    }
    $started = Read-CENativeBootstrapNumber $Record 'bootstrap_started_monotonic'
    $deadline = Read-CENativeBootstrapNumber $Record 'bootstrap_deadline_monotonic'
    $lease = Read-CENativeBootstrapNumber $Record 'bootstrap_lease_deadline_monotonic'
    $hard = Read-CENativeBootstrapNumber $Record 'bootstrap_lease_hard_monotonic'
    if ($started -lt 0 -or $deadline -le $started -or $deadline -gt $started + 7200) {
        throw 'Invalid native bootstrap operation bound.'
    }
    if ($Record.purpose -ceq 'production') {
        if ($lease -ne 0 -or $hard -ne 0) { throw 'Production bootstrap cannot declare a test lease.' }
    } elseif ($Record.purpose -cin @('unattended-test', 'interactive-test')) {
        $ttl = Read-CENativeBootstrapNumber $Record 'ttl'
        $wallDeadline = Read-CENativeBootstrapNumber $Record 'deadline'
        $wallHard = Read-CENativeBootstrapNumber $Record 'hard_deadline'
        if ($lease -lt $started -or $lease -gt $hard -or $hard -le $started -or
            $ttl -le 0 -or $wallDeadline -le 0 -or $wallDeadline -gt $wallHard) {
            throw 'Invalid native bootstrap test lease.'
        }
    } else { throw 'Unknown native bootstrap purpose.' }
    $effective = if ($hard) { [Math]::Min($hard, $deadline) } else { $deadline }
    $now = Get-CENativeBootstrapMonotonic
    if (-not $AllowExpired -and ($now -ge $effective -or
        ($hard -and ($now -ge $lease -or (Get-CENativeBootstrapWall) -ge $wallDeadline)))) {
        throw 'Native bootstrap lifetime has expired.'
    }
    return @{hard=$effective; lease=$lease}
}

function Test-CENativeBootstrapCustody {
    param([hashtable]$Record, [hashtable]$Frozen)
    foreach ($key in @(
        'bootstrap_clock', 'bootstrap_started_monotonic', 'bootstrap_deadline_monotonic',
        'bootstrap_lease_hard_monotonic',
        'purpose', 'owner_pid', 'owner_birth', 'runtime_root', 'runtime_device', 'runtime_inode',
        'runtime_identity_kind', 'lifecycle', 'service', 'source', 'source_member', 'run_id', 'ttl',
        'hard_deadline', 'pid', 'birth')) {
        if ($Record[$key] -cne $Frozen[$key]) { throw 'Native bootstrap immutable custody changed.' }
    }
}

function Invoke-CENativeBootstrapMonitor {
    param([hashtable]$State)
    $frozen = $State.record
    try {
        $next = if ($frozen.purpose -ceq 'production') { $State.hard } else {
            [Math]::Min($State.hard, (Read-CENativeBootstrapNumber $frozen 'bootstrap_lease_deadline_monotonic'))
        }
        $wallDeadline = if ($frozen.purpose -ceq 'production') { 0 } else {
            Read-CENativeBootstrapNumber $frozen 'deadline'
        }
        $State.ready.Set()
        while ($true) {
            $wait = [Math]::Max(0, [Math]::Min(1000,
                [Math]::Ceiling(1000 * ($next - (Get-CENativeBootstrapMonotonic)))))
            if ($State.stop.Wait([int]$wait)) { return }
            if ((Get-CENativeBootstrapMonotonic) -ge $State.hard) { break }
            try {
                $record = Invoke-CENativeBootstrapRecord $State.receipt {
                    param($path)
                    Read-CENativeBootstrapRecord $path $State.receipt.instance_id
                } -Nonblocking
            } catch [IO.IOException] {
                if (($_.Exception.HResult -band 65535) -in @(5, 32, 33)) {
                    if ((Get-CENativeBootstrapMonotonic) -ge $next -or
                        ($wallDeadline -and (Get-CENativeBootstrapWall) -ge $wallDeadline)) { break }
                    continue
                }
                throw
            } catch [UnauthorizedAccessException] {
                if ((Get-CENativeBootstrapMonotonic) -ge $next -or
                    ($wallDeadline -and (Get-CENativeBootstrapWall) -ge $wallDeadline)) { break }
                continue
            }
            Test-CENativeBootstrapCustody $record $frozen
            if ($record.state -ceq 'finished') { return }
            if ($record.state -cne 'running') { throw 'Native bootstrap running record changed.' }
            $observed = Test-CENativeBootstrapRecord $record
            $next = if ($observed.lease) { [Math]::Min($State.hard, $observed.lease) } else { $State.hard }
            $wallDeadline = if ($observed.lease) { Read-CENativeBootstrapNumber $record 'deadline' } else { 0 }
        }
        if ($State.stop.IsSet) { return }
    } catch { $State.failure = $_.Exception.Message }
    $State.process.Kill()
    throw 'Native bootstrap self-retirement did not terminate the original process.'
}

function Enter-CENativeBootstrapGuard {
    param([Parameter(Mandatory)]$Receipt)
    $key = 'copilot-native-bootstrap-v1'
    if ([AppDomain]::CurrentDomain.GetData($key) -or
        [AppDomain]::CurrentDomain.GetData('copilot-daemon-instance-shell-v1')) {
        throw 'Native bootstrap requires fresh original process custody.'
    }
    $capability = Get-CENativeBootstrapCapabilities
    if (-not $capability.supported) { throw $capability.reason }
    $process = [Diagnostics.Process]::GetCurrentProcess()
    $admission = @{possible=$false}
    try {
        $identity = Get-CENativeBootstrapProcess $process
        $record = Invoke-CENativeBootstrapRecord $Receipt {
            param($path)
            $row = Read-CENativeBootstrapRecord $path $Receipt.instance_id
            $null = Test-CENativeBootstrapRecord $row
            if ($row.state -cne 'bound' -or $row.bootstrap_phase -cne 'native' -or
                $row.pid -cne $identity.pid -or $row.birth -cne $identity.birth -or
                $row.service -cne $Receipt.service -or
                (Get-CENativeBootstrapPath $Receipt.source -File) -cne $row.source -or
                (Get-CENativeBootstrapPath $Receipt.runtime_root) -cne $row.runtime_root) {
                throw 'Native bootstrap admission differs from its original reservation.'
            }
            $runtime = Get-CENativeBootstrapIdentity $row.runtime_root
            if ($runtime.device -cne $row.runtime_device -or $runtime.inode -cne $row.runtime_inode) {
                throw 'Native bootstrap runtime identity changed.'
            }
            $row.state='running'
            $row.updated=(ConvertTo-CENativeBootstrapNumber (Get-CENativeBootstrapWall))
            $admission.possible=$true
            Write-CENativeBootstrapRecord $path $row
            return $row
        }
        $bounds = Test-CENativeBootstrapRecord $record
        $state = [hashtable]::Synchronized(@{
            receipt=$Receipt; record=$record; hard=$bounds.hard; process=$process
            ready=[Threading.ManualResetEventSlim]::new($false)
            stop=[Threading.ManualResetEventSlim]::new($false)
            shell=$null; invocation=$null; closed=$false; prepared=$null; prepared_python=$null; failure=$null
        })
        [AppDomain]::CurrentDomain.SetData($key, $state)
        $shell = [PowerShell]::Create()
        $state.shell = $shell
        [void]$shell.AddScript(
            'param($module,$state); $ErrorActionPreference="Stop"; . $module; Invoke-CENativeBootstrapMonitor $state'
        ).AddArgument((Join-Path $script:CENativeBootstrapRoot 'daemon_instance_bootstrap.ps1')).AddArgument($state)
        $state.invocation = $shell.BeginInvoke()
        if (-not $state.ready.Wait(3000) -or $state.invocation.IsCompleted) {
            throw 'Native bootstrap lifetime monitor did not enter custody.'
        }
        [Environment]::SetEnvironmentVariable(
            'COPILOT_EXTENSIONS_DAEMON_INSTANCE', [Management.Automation.Language.NullString]::Value, 'Process')
        [Environment]::SetEnvironmentVariable(
            'COPILOT_EXTENSIONS_DAEMON_REGISTRY', [Management.Automation.Language.NullString]::Value, 'Process')
        return $state
    } catch {
        if ($admission.possible) { $process.Kill() }
        else { $process.Dispose() }
        throw
    }
}

function Close-CENativeBootstrapMonitor {
    param([hashtable]$State)
    $State.stop.Set()
    if (-not $State.invocation.AsyncWaitHandle.WaitOne(3000)) {
        $State.process.Kill()
        throw 'Native bootstrap monitor settlement is unconfirmed.'
    }
    [void]$State.shell.EndInvoke($State.invocation)
    $State.invocation.AsyncWaitHandle.Dispose()
    $State.shell.Dispose()
    $State.ready.Dispose()
    $State.stop.Dispose()
}

function Complete-CENativeBootstrapGuard {
    param([Parameter(Mandatory)][string]$Python)
    $state = [AppDomain]::CurrentDomain.GetData('copilot-native-bootstrap-v1')
    if (-not $state -or $state.closed) { throw 'Native bootstrap handoff has no original guard.' }
    $selected = Get-CENativeBootstrapPath $Python -File
    if ($state.prepared) {
        if ($selected -ine $state.prepared_python) {
            throw 'Prepared native bootstrap custody uses another interpreter.'
        }
        return $state.prepared
    }
    $saved = @{}
    foreach ($name in @(
        'COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON',
        'COPILOT_EXTENSIONS_DAEMON_INSTANCE', 'COPILOT_EXTENSIONS_DAEMON_REGISTRY')) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    try {
        [Environment]::SetEnvironmentVariable('COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON', $selected, 'Process')
        [Environment]::SetEnvironmentVariable('COPILOT_EXTENSIONS_DAEMON_INSTANCE', $state.receipt.instance_id, 'Process')
        [Environment]::SetEnvironmentVariable('COPILOT_EXTENSIONS_DAEMON_REGISTRY', $state.receipt.registry_root, 'Process')
        $support = Invoke-DaemonInstanceRequest @{command='native-bootstrap-contract'}
        if ($support.version -cne 1 -or $support.same_process -cne $true -or
            $support.absolute_clock -cne $true -or $support.clock -cne 'windows-qpc-v1') {
            throw 'Prepared receiver lacks same-process native bootstrap support.'
        }
        $prepared = Invoke-DaemonInstanceRequest @{command='native-bootstrap-enter'; parameters=@{
            service=$state.record.service; runtime_root=$state.record.runtime_root; source=$state.record.source
        }}
        if ($prepared.instance_id -cne $state.receipt.instance_id -or
            $prepared.registry_root -cne $state.receipt.registry_root -or -not $prepared.guard_token -or
            -not $prepared.job_scopes) {
            throw 'Native bootstrap prepared handoff is uncorrelated.'
        }
        $record = Invoke-CENativeBootstrapRecord $state.receipt {
            param($path)
            Read-CENativeBootstrapRecord $path $state.receipt.instance_id
        }
        Test-CENativeBootstrapCustody $record $state.record
        $null = Test-CENativeBootstrapRecord $record
        if ($record.state -cne 'running' -or $record.bootstrap_phase -cne 'prepared') {
            throw 'Native bootstrap prepared handoff did not retain running custody.'
        }
        $state.prepared = $prepared
        $state.prepared_python = $selected
        Close-CENativeBootstrapMonitor $state
        [Environment]::SetEnvironmentVariable('COPILOT_EXTENSIONS_OWNED_JOB_SCOPES', $prepared.job_scopes, 'Process')
        return $prepared
    } finally {
        foreach ($name in $saved.Keys) {
            $value = $saved[$name]
            if ($null -eq $value) { $value = [Management.Automation.Language.NullString]::Value }
            [Environment]::SetEnvironmentVariable($name, $value, 'Process')
        }
    }
}

function Exit-CENativeBootstrapGuard {
    $key = 'copilot-native-bootstrap-v1'
    $state = [AppDomain]::CurrentDomain.GetData($key)
    if (-not $state -or $state.closed) { return }
    if ($state.prepared) {
        Exit-DaemonInstance $state.prepared
    } else {
        Invoke-CENativeBootstrapRecord $state.receipt {
            param($path)
            $record = Read-CENativeBootstrapRecord $path $state.receipt.instance_id
            $null = Test-CENativeBootstrapRecord $record
            if ($record.pid -cne $state.record.pid -or $record.birth -cne $state.record.birth -or
                $record.state -cne 'running') { throw 'Native bootstrap completion custody changed.' }
            $record.state='finished'
            $record.updated=(ConvertTo-CENativeBootstrapNumber (Get-CENativeBootstrapWall))
            Write-CENativeBootstrapRecord $path $record
        }
        Close-CENativeBootstrapMonitor $state
    }
    $state.closed = $true
    $state.process.Dispose()
    [AppDomain]::CurrentDomain.SetData($key, $null)
}
