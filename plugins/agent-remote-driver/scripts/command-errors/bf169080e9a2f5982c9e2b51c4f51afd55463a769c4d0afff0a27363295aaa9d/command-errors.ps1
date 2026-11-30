# Dot-source by the provider-qualified path. Import starts no process or storage work.
function Write-CECommandEvidenceRecord {
    param(
        [Collections.IDictionary]$Record, [string]$Directory,
        [string]$PermissionsPath, [double]$LockWaitSeconds = 0
    )
    $lock = $null
    $data = $null
    try {
        . $PermissionsPath
        if (-not $Directory) {
            $Directory = Join-Path $env:USERPROFILE '.copilot-extensions\logs\diagnostics\commands'
        }
        Initialize-CEPrivateDirectory $Directory
        $lock = Open-CEPrivateFile (Join-Path $Directory '.command-errors.lock') -TokenOwner
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while ($true) {
            try { $lock.Lock(1073741824, 1); break }
            catch [IO.IOException] {
                if ($clock.Elapsed.TotalSeconds -ge $LockWaitSeconds) { throw }
                [Threading.Thread]::Sleep(5)
            }
        }
        $active = Join-Path $Directory 'command-errors.jsonl'
        $data = Open-CEPrivateFile $active
        $now = [DateTime]::UtcNow
        $id = [Guid]::NewGuid().ToString('N')
        $rotate = $data.Length -ge 5000000
        if ($data.Length -gt 0) {
            [void]$data.Seek(-1, [IO.SeekOrigin]::End)
            if ($data.ReadByte() -ne 10) { $rotate = $true }
            [void]$data.Seek(0, [IO.SeekOrigin]::Begin)
            $buffer = [byte[]]::new([int][Math]::Min(4096, $data.Length))
            $count = $data.Read($buffer, 0, $buffer.Length)
            $first = [Text.Encoding]::UTF8.GetString($buffer, 0, $count).Split([char]10, 2)[0]
            $day = $now.ToString('yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
            if ($first -cnotmatch ('"ts"\s*:\s*"' + $day + 'T')) { $rotate = $true }
        }
        if ($rotate) {
            $data.Dispose(); $data = $null
            $stamp = $now.ToString('yyyyMMddTHHmmssffffffZ', [Globalization.CultureInfo]::InvariantCulture)
            [IO.File]::Move($active, (Join-Path $Directory ("command-errors.$stamp-$id.jsonl")))
            $data = Open-CEPrivateFile $active
        }
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($Record | ConvertTo-Json -Compress) + "`n")
        [void]$data.Seek(0, [IO.SeekOrigin]::End)
        $data.Write($bytes, 0, $bytes.Length)
        $data.Flush()
    } finally {
        $closeError = $null
        foreach ($stream in @($data, $lock)) {
            if ($null -ne $stream) {
                try { $stream.Dispose() } catch { $closeError = $_ }
            }
        }
        if ($null -ne $closeError) { throw $closeError }
    }
}

function Write-CommandErrorEvidence {
    param(
        [string]$Command, [string]$Source, [string]$Cause,
        [Nullable[long]]$ExitCode = $null, [string]$Directory
    )
    try {
        if ($Command -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\z' -or
            $Source -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\z' -or
            $Cause -cnotmatch '^[a-z][a-z-]{0,63}\z') { throw 'Invalid native evidence identity.' }
        $support = [IO.Path]::GetDirectoryName($MyInvocation.MyCommand.ScriptBlock.File)
        $message = $null
        $catalog = Join-Path $support 'command-causes.tsv'
        if ([IO.FileInfo]::new($catalog).Length -gt 8192) { throw 'Native cause catalog exceeds its bound.' }
        foreach ($line in [IO.File]::ReadAllLines($catalog)) {
            $pair = $line.Split([char]9, 2)
            if ($pair.Length -eq 2 -and $pair[0] -ceq $Cause) { $message = $pair[1]; break }
        }
        if (-not $message -or $message.Length -gt 1600 -or $message -cmatch '[^\x20-\x7e]') {
            throw 'Unknown native evidence cause.'
        }
        $record = [ordered]@{
            schema='command-error.v1'
            ts=[DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff'+00:00'", [Globalization.CultureInfo]::InvariantCulture)
            command=$Command; source=$Source; phase='entry'; code=$Cause; message=$message
            exit_code=$ExitCode; correlation_id=[Guid]::NewGuid().ToString('N')
            completeness='producer-shaped'; pid=$PID
        }
        Write-CECommandEvidenceRecord -Record $record -Directory $Directory `
            -PermissionsPath (Join-Path $support 'private-paths.ps1') -LockWaitSeconds 2
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (native writer); inspect command-error discovery') }
        catch {}
    }
}

function Write-CommandTraceEvidence {
    param(
        [string]$Command, [string]$Source, [string]$CorrelationId,
        [long]$Sequence, [string]$Code, [Collections.IDictionary]$Links = @{},
        [string]$ParentId, [Nullable[long]]$ExitCode = $null, [double]$ElapsedMs = 0,
        [DateTime]$ObservedAt = [DateTime]::UtcNow,
        [string]$Directory, [string]$PermissionsPath
    )
    try {
        foreach ($identity in @($Command, $Source, $CorrelationId) + @($Links.Values)) {
            if ($identity -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\z') {
                throw 'Invalid trace identity.'
            }
        }
        foreach ($key in $Links.Keys) {
            if ($key -cnotin @('attempt_id', 'resolution_id', 'operation_id', 'launch_id', 'worktree_id')) {
                throw 'Invalid trace link.'
            }
        }
        if ($ParentId -and $ParentId -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\z') {
            throw 'Invalid trace parent.'
        }
        if ($Sequence -lt 0 -or $ElapsedMs -lt 0 -or
            [double]::IsNaN($ElapsedMs) -or [double]::IsInfinity($ElapsedMs)) {
            throw 'Invalid trace observation.'
        }
        $definition = switch -CaseSensitive ($Code) {
            'launcher-start' { @('start', 'entry', 'Native launcher started.') }
            'resolve-start' { @('stage', 'application', 'Launch resolution started.') }
            'resolve-returned' { @('stage', 'application', 'Launch plan returned.') }
            'target-admitted' { @('stage', 'application', 'Execution target admitted.') }
            'setup-start' { @('start', 'child', 'Automatic setup submission started.') }
            'setup-returned' { @('finish', 'child', 'Automatic setup submission returned.') }
            'setup-spawn-failed' { @('finish', 'child', 'Automatic setup process could not start.') }
            'launcher-unknown' { @('unknown', 'completion', 'Native launcher outcome is unconfirmed.') }
            'launcher-returned' { @('finish', 'completion', 'Native launcher returned.') }
            default { throw 'Unknown native trace code.' }
        }
        if ($null -ne $ExitCode -and $Code -cnotin @(
            'launcher-returned', 'launcher-unknown', 'setup-returned', 'setup-spawn-failed'
        )) { throw 'Unobserved trace result.' }
        $record = [ordered]@{
            schema='command-trace.v1'
            ts=$ObservedAt.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff'+00:00'", [Globalization.CultureInfo]::InvariantCulture)
            command=$Command; source=$Source; correlation_id=$CorrelationId; pid=$PID
            sequence=$Sequence; event=$definition[0]; phase=$definition[1]
            code=$Code; message=$definition[2]; exit_code=$ExitCode; elapsed_ms=$ElapsedMs
            completeness='metadata-only'
        }
        if ($ParentId) { $record.parent_id = $ParentId }
        if ($Code -ceq 'launcher-unknown') { $record.completeness = 'incomplete' }
        foreach ($key in $Links.Keys) { $record[$key] = $Links[$key] }
        if (-not $PermissionsPath) {
            $support = [IO.Path]::GetDirectoryName($MyInvocation.MyCommand.ScriptBlock.File)
            $PermissionsPath = Join-Path $support 'private-paths.ps1'
        }
        Write-CECommandEvidenceRecord -Record $record -Directory $Directory -PermissionsPath $PermissionsPath
        return $true
    } catch {
        # Optional success-path evidence must never block on a full stderr pipe.
        return $false
    }
}
