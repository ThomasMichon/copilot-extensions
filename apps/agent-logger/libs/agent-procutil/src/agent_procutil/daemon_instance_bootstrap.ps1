if ('CopilotExtensions.DaemonInstanceNative' -as [type]) {
    throw 'Existing compiled instance custody cannot migrate into native bootstrap admission.'
}
$script:CENativeBootstrapRoot = $PSScriptRoot
. (Join-Path $PSScriptRoot 'daemon_instances.ps1')
. (Join-Path $PSScriptRoot 'private_paths.ps1')
. (Join-Path $PSScriptRoot '_daemon_instance_bootstrap_io.ps1')
. (Join-Path $PSScriptRoot '_daemon_instance_bootstrap_guard.ps1')

function Get-CENativeBootstrapCapabilities {
    try {
        $null = Get-CENativeBootstrapPlatform
        $path = Get-CENativeBootstrapPath (
            Join-Path $script:CENativeBootstrapRoot 'daemon_instance_runtime.pyz') -File
        if ([IO.FileInfo]::new($path).Length -gt 33554432) {
            throw 'Native bootstrap receiver archive exceeds its bound.'
        }
        [void][Reflection.Assembly]::Load(
            'System.IO.Compression, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089')
        $stream = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]7)
        try {
            $archive = [IO.Compression.ZipArchive]::new(
                $stream, [IO.Compression.ZipArchiveMode]::Read, $true)
            try {
                foreach ($name in @('_daemon_instance_bootstrap.py', '_daemon_instance_bootstrap_identity.py')) {
                    if (-not $archive.GetEntry('agent_procutil/' + $name)) {
                        throw 'Native bootstrap prepared receiver is incomplete.'
                    }
                }
                $entry = $archive.GetEntry('agent_procutil/_daemon_instance_bootstrap_contract.py')
                if (-not $entry -or $entry.Length -gt 128) {
                    throw 'Native bootstrap prepared receiver contract is unavailable.'
                }
                $input = $entry.Open()
                try {
                    $bytes = [byte[]]::new(129)
                    $count = 0
                    while ($count -lt $bytes.Length) {
                        $read = $input.Read($bytes, $count, $bytes.Length - $count)
                        if (-not $read) { break }
                        $count += $read
                    }
                    $contract = $script:CENativeBootstrapUtf8.GetString($bytes, 0, $count)
                    if ($count -gt 128 -or $contract.Replace("`r`n", "`n") -cne
                            ('"""copilot-daemon-native-bootstrap-v1"""' +
                                "`nfrom __future__ import annotations`n")) {
                        throw 'Native bootstrap prepared receiver contract is unsupported.'
                    }
                } finally { $input.Dispose() }
            } finally { $archive.Dispose() }
        } finally { $stream.Dispose() }
        return @{version=1; supported=$true; archive=$path}
    } catch { return @{version=1; supported=$false; reason=$_.Exception.Message} }
}

function Get-CENativeBootstrapTestContext {
    $encoded = $env:COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT
    if (-not $encoded) { return $null }
    if ($encoded.Length -gt 8192) { throw 'Native bootstrap test declaration exceeds its bound.' }
    $text = $script:CENativeBootstrapUtf8.GetString([Convert]::FromBase64String($encoded))
    $context = @{}
    foreach ($line in $text.Split([char]10)) {
        if (-not $line) { continue }
        $fields = $line.Split([char]9)
        if ($fields.Count -ne 2 -or $fields[0] -cnotmatch '\A[a-z][a-z0-9_]{0,63}\z' -or
            $context.ContainsKey($fields[0])) { throw 'Invalid native bootstrap test declaration.' }
        $context[$fields[0]] = $script:CENativeBootstrapUtf8.GetString(
            [Convert]::FromBase64String($fields[1]))
    }
    if (-not $context.ContainsKey('native_bootstrap') -or $context.native_bootstrap -cne '1' -or
        $context.purpose -cnotin @('unattended-test', 'interactive-test') -or
        $context.run_id -cnotmatch '\A[a-f0-9]{32}\z') {
        throw 'Native bootstrap requires its renewable test-lifecycle owner.'
    }
    $ttl = Read-CENativeBootstrapNumber $context 'ttl'
    $maximum = Read-CENativeBootstrapNumber $context 'max_lifetime'
    if ($ttl -le 0 -or $maximum -lt $ttl -or -not $context.owner -or
        $context.owner.Length -gt 200 -or $context.owner -match '[\x00-\x1f]') {
        throw 'Invalid native bootstrap test lease.'
    }
    $owner = [Diagnostics.Process]::GetProcessById([int]$context.pid)
    try {
        $identity = Get-CENativeBootstrapProcess $owner
        if ($owner.HasExited -or $identity.birth -cne $context.birth) {
            throw 'Native bootstrap test owner identity changed.'
        }
    } finally { $owner.Dispose() }
    return $context
}

function New-CENativeBootstrapReservation {
    param(
        [Parameter(Mandatory)][string]$Service,
        [Parameter(Mandatory)][string]$RuntimeRoot,
        [Parameter(Mandatory)][string]$Source,
        [Parameter(Mandatory)][double]$BudgetSeconds,
        [double]$Deadline=0,
        [string]$RegistryRoot=$env:COPILOT_EXTENSIONS_DAEMON_REGISTRY
    )
    $capability = Get-CENativeBootstrapCapabilities
    if (-not $capability.supported) { throw $capability.reason }
    if (-not $Service -or $Service.Length -gt 200 -or $Service -match '[\x00-\x1f]' -or
        [double]::IsNaN($BudgetSeconds) -or [double]::IsInfinity($BudgetSeconds) -or
        $BudgetSeconds -le 0 -or $BudgetSeconds -gt 7200) {
        throw 'Native bootstrap requires a bounded service and finite operation budget.'
    }
    $runtime = Get-CENativeBootstrapPath $RuntimeRoot
    $sourcePath = Get-CENativeBootstrapPath $Source -File
    $context = Get-CENativeBootstrapTestContext
    if ($context) { $RegistryRoot = $context.registry_root }
    if (-not $RegistryRoot) {
        $RegistryRoot = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) `
            'copilot-extensions\daemon-instances'
    }
    $root = Get-CENativeBootstrapPath $RegistryRoot -AllowMissing
    $clock = Get-CENativeBootstrapMonotonic
    $hard = $clock + $BudgetSeconds
    $parent = [AppDomain]::CurrentDomain.GetData('copilot-native-bootstrap-v1')
    if ($parent -and -not $parent.closed) { $hard = [Math]::Min($hard, $parent.hard) }
    if ($Deadline) {
        if ([double]::IsNaN($Deadline) -or [double]::IsInfinity($Deadline)) {
            throw 'Invalid native bootstrap operation deadline.'
        }
        $hard = [Math]::Min($hard, $Deadline)
    }
    if ($hard -le $clock) { throw 'Native bootstrap operation deadline has expired.' }
    $current = [Diagnostics.Process]::GetCurrentProcess()
    try { $launcher = Get-CENativeBootstrapProcess $current }
    finally { $current.Dispose() }
    $identity = Get-CENativeBootstrapIdentity $runtime
    $now = Get-CENativeBootstrapWall
    $record = @{
        schema='1'; instance_id=[Guid]::NewGuid().ToString('N'); state='reserved'
        service=$Service; purpose='production'; lifecycle='finite-worker'; owner=('process:' + $launcher.pid)
        owner_pid=$launcher.pid; owner_birth=$launcher.birth
        launcher_pid=$launcher.pid; launcher_birth=$launcher.birth
        runtime_root=$runtime; runtime_device=$identity.device; runtime_inode=$identity.inode
        runtime_identity_kind='windows-ntfs-index64'; source=$sourcePath; source_member=''
        created=(ConvertTo-CENativeBootstrapNumber $now); updated=(ConvertTo-CENativeBootstrapNumber $now)
        artifact_count='0'; ttl='0'; deadline='0'; hard_deadline='0'; run_id=''; protected='0'
        bootstrap_protocol='1'; bootstrap_phase='native'; bootstrap_clock='windows-qpc-v1'
        bootstrap_started_monotonic=(ConvertTo-CENativeBootstrapNumber $clock)
        bootstrap_deadline_monotonic=(ConvertTo-CENativeBootstrapNumber $hard)
        bootstrap_lease_deadline_monotonic='0'; bootstrap_lease_hard_monotonic='0'
    }
    if ($context) {
        $ttl = Read-CENativeBootstrapNumber $context 'ttl'
        $maximum = Read-CENativeBootstrapNumber $context 'max_lifetime'
        $record.purpose=$context.purpose; $record.owner=$context.owner
        $record.owner_pid=$context.pid; $record.owner_birth=$context.birth; $record.run_id=$context.run_id
        $record.ttl=(ConvertTo-CENativeBootstrapNumber $ttl)
        $record.deadline=(ConvertTo-CENativeBootstrapNumber ($now + $ttl))
        $record.hard_deadline=(ConvertTo-CENativeBootstrapNumber ($now + $maximum))
        $record.bootstrap_lease_deadline_monotonic=(ConvertTo-CENativeBootstrapNumber ($clock + $ttl))
        $record.bootstrap_lease_hard_monotonic=(ConvertTo-CENativeBootstrapNumber ($clock + $maximum))
    }
    $receipt = [pscustomobject]@{
        instance_id=$record.instance_id; registry_root=$root; source=$sourcePath
        runtime_root=$runtime; service=$Service; bootstrap_protocol=1
        record_path=[IO.Path]::Combine($root, $record.instance_id + '.instance')
    }
    Initialize-CEPrivateDirectory $root
    Invoke-CENativeBootstrapRecord $receipt {
        param($path)
        if ([IO.File]::Exists($path)) { throw 'Native bootstrap reservation already exists.' }
        Write-CENativeBootstrapRecord $path $record
    }
    return $receipt
}

function Set-CENativeBootstrapProcess {
    param(
        [Parameter(Mandatory)]$Receipt,
        [Parameter(Mandatory)][Diagnostics.Process]$Process
    )
    $identity = Get-CENativeBootstrapProcess $Process
    $current = [Diagnostics.Process]::GetCurrentProcess()
    try { $launcher = Get-CENativeBootstrapProcess $current }
    finally { $current.Dispose() }
    if ($Process.HasExited) { throw 'Native bootstrap child exited before binding.' }
    Invoke-CENativeBootstrapRecord $Receipt {
        param($path)
        $record = Read-CENativeBootstrapRecord $path $Receipt.instance_id
        $null = Test-CENativeBootstrapRecord $record
        if ($record.launcher_pid -cne $launcher.pid -or $record.launcher_birth -cne $launcher.birth -or
            $record.state -cnotin @('reserved', 'bound') -or $record.bootstrap_phase -cne 'native' -or
            ($record.ContainsKey('pid') -and
                ($record.pid -cne $identity.pid -or $record.birth -cne $identity.birth))) {
            throw 'Native bootstrap reservation belongs to another launch.'
        }
        $record.state='bound'; $record.pid=$identity.pid; $record.birth=$identity.birth
        $record.updated=(ConvertTo-CENativeBootstrapNumber (Get-CENativeBootstrapWall))
        Write-CENativeBootstrapRecord $path $record
    }
}

function Complete-CENativeBootstrapFailedLaunch {
    param(
        [Parameter(Mandatory)]$Receipt,
        [switch]$CreationRefused,
        [Diagnostics.Process]$Process,
        [bool]$AdmissionPossible=$false
    )
    $current = [Diagnostics.Process]::GetCurrentProcess()
    try { $launcher = Get-CENativeBootstrapProcess $current }
    finally { $current.Dispose() }
    $identity = if ($Process) { Get-CENativeBootstrapProcess $Process } else { $null }
    return Invoke-CENativeBootstrapRecord $Receipt {
        param($path)
        $record = Read-CENativeBootstrapRecord $path $Receipt.instance_id
        $null = Test-CENativeBootstrapRecord $record -AllowExpired
        if ($record.launcher_pid -cne $launcher.pid -or $record.launcher_birth -cne $launcher.birth) {
            throw 'Native bootstrap failed launch belongs to another process.'
        }
        if ($CreationRefused) {
            if ($Process -or $AdmissionPossible -or $record.state -cne 'reserved' -or
                $record.bootstrap_phase -cne 'native' -or
                $record.ContainsKey('pid') -or $record.artifact_count -cne '0' -or
                $record.protected -cne '0') { throw 'Native bootstrap creation was not positively refused.' }
            [IO.File]::Delete($path)
            return $true
        }
        if (-not $Process -or -not $Process.HasExited -or
            ($record.ContainsKey('pid') -and
                ($record.pid -cne $identity.pid -or $record.birth -cne $identity.birth))) {
            throw 'Native bootstrap failed launch requires original exited process custody.'
        }
        $record.pid=$identity.pid; $record.birth=$identity.birth
        if (-not $AdmissionPossible -and $record.state -cin @('reserved', 'bound') -and
            $record.artifact_count -ceq '0' -and $record.protected -ceq '0' -and
            -not $record.ContainsKey('spawn_admission_possible') -and
            -not $record.ContainsKey('spawn_failure')) {
            [IO.File]::Delete($path)
            return $true
        }
        $record.state='finished'; $record.spawn_failure='exit-confirmed-effects-held'
        $record.updated=(ConvertTo-CENativeBootstrapNumber (Get-CENativeBootstrapWall))
        Write-CENativeBootstrapRecord $path $record
        return $false
    }
}
