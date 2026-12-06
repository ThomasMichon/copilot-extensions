$script:CENativeBootstrapPlatform = $null
$script:CENativeBootstrapUtf8 = [Text.UTF8Encoding]::new($false, $true)

function Get-CENativeBootstrapPlatform {
    if ($script:CENativeBootstrapPlatform) { return $script:CENativeBootstrapPlatform }
    if ($env:OS -cne 'Windows_NT' -or $PSVersionTable.PSEdition -cne 'Desktop' -or
        $PSVersionTable.PSVersion -lt [version]'5.1') {
        throw 'Native bootstrap requires stock Windows PowerShell 5.1.'
    }
    $flags = [Reflection.BindingFlags]'Static,Public,NonPublic'
    $native = [object].Assembly.GetType('Microsoft.Win32.Win32Native', $true)
    $creator = $native.GetMethod('CreateFile', $flags)
    $longName = @($native.GetMethods($flags) | Where-Object {
        $_.Name -ceq 'GetLongPathName' -and $_.GetParameters().Count -eq 3 -and
        $_.GetParameters()[1].ParameterType -eq [Text.StringBuilder]
    })
    $provider = [Microsoft.PowerShell.Commands.FileSystemProvider].Assembly.GetType(
        'Microsoft.PowerShell.Commands.InternalSymbolicLinkLinkCodeMethods', $true)
    $query = $provider.GetMethod('GetFileInformationByHandle', $flags)
    if (-not $creator -or -not $query -or $longName.Count -ne 1) {
        throw 'Native bootstrap filesystem identity is unavailable.'
    }
    $resultType = $query.GetParameters()[1].ParameterType.GetElementType()
    $fields = @{}
    foreach ($name in @('VolumeSerialNumber', 'FileIndexHigh', 'FileIndexLow', 'FileAttributes')) {
        $field = $resultType.GetField($name, [Reflection.BindingFlags]'Instance,Public,NonPublic')
        if (-not $field) { throw 'Native bootstrap filesystem identity is incomplete.' }
        $fields[$name] = $field
    }
    $script:CENativeBootstrapPlatform = @{
        creator=$creator; longName=$longName[0]; query=$query; resultType=$resultType; fields=$fields
    }
    return $script:CENativeBootstrapPlatform
}

function Get-CENativeBootstrapPath {
    param([string]$Path, [switch]$File, [switch]$AllowMissing)
    $platform = Get-CENativeBootstrapPlatform
    if ($Path -notmatch '^[A-Za-z]:\\' -or $Path.Length -gt 8192 -or
        $Path -match '(^|\\)\.\.?(\\|$)' -or
        -not [StringComparer]::OrdinalIgnoreCase.Equals([IO.Path]::GetFullPath($Path), $Path)) {
        throw 'Native bootstrap paths must be fully qualified and normalized.'
    }
    if ([IO.DriveInfo]::new([IO.Path]::GetPathRoot($Path)).DriveFormat -cne 'NTFS') {
        throw 'Native bootstrap file-index identity requires NTFS.'
    }
    $pending = [Collections.Generic.List[string]]::new()
    $current = $Path
    while (-not [IO.File]::Exists($current) -and -not [IO.Directory]::Exists($current)) {
        if (-not $AllowMissing -or $pending.Count -ge 64) { throw 'Native bootstrap path is unavailable.' }
        $pending.Add([IO.Path]::GetFileName($current))
        $current = [IO.Path]::GetDirectoryName($current)
        if (-not $current) { throw 'Native bootstrap path is unavailable.' }
    }
    if ($pending.Count -and -not [IO.Directory]::Exists($current)) {
        throw 'Native bootstrap parent is not a directory.'
    }
    $buffer = [Text.StringBuilder]::new(32768)
    $length = $platform.longName.Invoke($null, @($current, $buffer, [int]32768))
    if ($length -le 0 -or $length -ge 32768) { throw 'Native bootstrap path expansion failed.' }
    $resolved = $buffer.ToString()
    $ancestor = $resolved
    for ($depth = 0; $ancestor; $depth++) {
        if ($depth -ge 64 -or
            ([IO.File]::GetAttributes($ancestor) -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Native bootstrap path is redirected or exceeds its depth bound.'
        }
        $ancestor = [IO.Path]::GetDirectoryName($ancestor)
    }
    for ($index = $pending.Count - 1; $index -ge 0; $index--) {
        $resolved = [IO.Path]::Combine($resolved, $pending[$index])
    }
    if (-not $pending.Count) {
        $directory = [bool]([IO.File]::GetAttributes($resolved) -band [IO.FileAttributes]::Directory)
        if ($directory -eq [bool]$File) { throw 'Native bootstrap path has the wrong kind.' }
    }
    return $resolved
}

function Get-CENativeBootstrapHandleIdentity {
    param([Microsoft.Win32.SafeHandles.SafeFileHandle]$Handle)
    $platform = Get-CENativeBootstrapPlatform
    if ($Handle.IsInvalid -or $Handle.IsClosed) { throw 'Native bootstrap identity handle is unavailable.' }
    $arguments = [object[]]@(
        $Handle.DangerousGetHandle(), [Activator]::CreateInstance($platform.resultType, $true))
    if (-not $platform.query.Invoke($null, $arguments)) { throw 'Native bootstrap identity query failed.' }
    $value = $arguments[1]
    $attributes = [uint32]$platform.fields.FileAttributes.GetValue($value)
    if ($attributes -band 0x400) { throw 'Native bootstrap identity refuses indirection.' }
    $high = [decimal]$platform.fields.FileIndexHigh.GetValue($value)
    $low = [decimal]$platform.fields.FileIndexLow.GetValue($value)
    return @{
        device=([uint32]$platform.fields.VolumeSerialNumber.GetValue($value)).ToString(
            [Globalization.CultureInfo]::InvariantCulture)
        inode=($high * [decimal]4294967296 + $low).ToString(
            [Globalization.CultureInfo]::InvariantCulture)
    }
}

function Get-CENativeBootstrapIdentity {
    param([string]$Path)
    $platform = Get-CENativeBootstrapPlatform
    $handle = $platform.creator.Invoke($null, @(
        $Path, [int]0x80, [IO.FileShare]7, $null, [IO.FileMode]::Open,
        [int]0x02200000, [IntPtr]::Zero))
    try { return Get-CENativeBootstrapHandleIdentity $handle }
    finally { if ($handle) { $handle.Dispose() } }
}

function Get-CENativeBootstrapMonotonic {
    return [double][Diagnostics.Stopwatch]::GetTimestamp() / [Diagnostics.Stopwatch]::Frequency
}

function Get-CENativeBootstrapWall {
    return [double][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000
}

function ConvertTo-CENativeBootstrapNumber {
    param([double]$Value)
    if ([double]::IsNaN($Value) -or [double]::IsInfinity($Value)) {
        throw 'Native bootstrap clock must be finite.'
    }
    return $Value.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
}

function Read-CENativeBootstrapNumber {
    param([hashtable]$Record, [string]$Name)
    $value = [double]::Parse([string]$Record[$Name], [Globalization.CultureInfo]::InvariantCulture)
    if ([double]::IsNaN($value) -or [double]::IsInfinity($value)) {
        throw 'Native bootstrap clock must be finite.'
    }
    return $value
}

function Get-CENativeBootstrapProcess {
    param([Diagnostics.Process]$Process)
    [void]$Process.Handle
    $birth = 'windows:' + $Process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(
        [Globalization.CultureInfo]::InvariantCulture)
    return @{pid=$Process.Id.ToString(); birth=$birth}
}

function Read-CENativeBootstrapRecord {
    param([string]$Path, [string]$Instance)
    Test-CEPrivatePath $Path -File -TokenOwner
    $expected = Get-CENativeBootstrapIdentity $Path
    $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]7)
    try {
        $actual = Get-CENativeBootstrapHandleIdentity $stream.SafeFileHandle
        if ($actual.device -cne $expected.device -or $actual.inode -cne $expected.inode) {
            throw 'Native bootstrap record was replaced.'
        }
        $bytes = [byte[]]::new(65537)
        $count = 0
        while ($count -lt $bytes.Length) {
            $read = $stream.Read($bytes, $count, $bytes.Length - $count)
            if (-not $read) { break }
            $count += $read
        }
        if ($count -gt 65536) { throw 'Native bootstrap record exceeds its bound.' }
        $text = $script:CENativeBootstrapUtf8.GetString($bytes, 0, $count)
    } finally { $stream.Dispose() }
    $record = @{}
    $lines = $text.Split([char]10)
    for ($index = 0; $index -lt $lines.Count; $index++) {
        if ($index -eq $lines.Count - 1 -and $lines[$index] -ceq '') { continue }
        $line = $lines[$index].TrimEnd([char]13)
        $fields = $line.Split([char]9)
        if ($fields.Count -ne 2 -or $fields[0] -cnotmatch '\A[a-z][a-z0-9_]{0,63}\z' -or
            $record.ContainsKey($fields[0]) -or $fields[1] -cnotmatch '\A[A-Za-z0-9+/]*={0,2}\z') {
            throw 'Native bootstrap record has an invalid field.'
        }
        $record[$fields[0]] = $script:CENativeBootstrapUtf8.GetString(
            [Convert]::FromBase64String($fields[1]))
    }
    if ($record.schema -cne '1' -or $record.instance_id -cne $Instance) {
        throw 'Native bootstrap record identity changed.'
    }
    return $record
}

function Write-CENativeBootstrapRecord {
    param([string]$Path, [hashtable]$Record)
    $builder = [Text.StringBuilder]::new()
    foreach ($key in @($Record.Keys | Sort-Object -CaseSensitive)) {
        if ($key -cnotmatch '\A[a-z][a-z0-9_]{0,63}\z') { throw 'Invalid native bootstrap field.' }
        [void]$builder.Append($key).Append("`t").Append(
            [Convert]::ToBase64String($script:CENativeBootstrapUtf8.GetBytes([string]$Record[$key]))
        ).Append("`n")
    }
    $bytes = $script:CENativeBootstrapUtf8.GetBytes($builder.ToString())
    if ($bytes.Length -gt 65536) { throw 'Native bootstrap record exceeds its bound.' }
    $pending = $Path + '.' + [Guid]::NewGuid().ToString('N') + '.pending'
    $stream = $null
    try {
        $stream = [IO.FileStream]::new($pending, [IO.FileMode]::CreateNew,
            [Security.AccessControl.FileSystemRights]::FullControl, [IO.FileShare]7,
            4096, [IO.FileOptions]::None, (New-CEPrivateSecurity))
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush($true)
        $stream.Dispose()
        $stream = $null
        if ([IO.File]::Exists($Path)) {
            Test-CEPrivatePath $Path -File -TokenOwner
            [IO.File]::Replace($pending, $Path, [Management.Automation.Language.NullString]::Value)
        } else { [IO.File]::Move($pending, $Path) }
    } finally {
        if ($stream) { $stream.Dispose() }
        if ([IO.File]::Exists($pending)) { [IO.File]::Delete($pending) }
    }
}

function Invoke-CENativeBootstrapRecord {
    param($Receipt, [scriptblock]$Action, [switch]$Nonblocking)
    if ($Receipt.instance_id -cnotmatch '\A[a-f0-9]{32}\z') {
        throw 'Invalid native bootstrap instance id.'
    }
    $ceRoot = Get-CENativeBootstrapPath $Receipt.registry_root
    Test-CEPrivatePath $ceRoot
    $cePath = [IO.Path]::Combine($ceRoot, $Receipt.instance_id + '.instance')
    $ceLockPath = [IO.Path]::ChangeExtension($cePath, '.lock')
    $ceStream = Open-CEPrivateFile $ceLockPath -TokenOwner
    $ceLocked = $false
    try {
        $ceIdentity = Get-CENativeBootstrapHandleIdentity $ceStream.SafeFileHandle
        $ceClock = [Diagnostics.Stopwatch]::StartNew()
        while (-not $ceLocked) {
            try { $ceStream.Lock(1073741824, 1); $ceLocked = $true }
            catch [IO.IOException] {
                if ($Nonblocking -or $ceClock.ElapsedMilliseconds -ge 1000) { throw }
                [Threading.Thread]::Sleep(5)
            }
        }
        $ceCurrent = Get-CENativeBootstrapIdentity $ceLockPath
        if ($ceIdentity.device -cne $ceCurrent.device -or $ceIdentity.inode -cne $ceCurrent.inode) {
            throw 'Native bootstrap mutation lock was replaced.'
        }
        & $Action $cePath
    } finally {
        try { if ($ceLocked) { $ceStream.Unlock(1073741824, 1) } }
        finally { $ceStream.Dispose() }
    }
}
