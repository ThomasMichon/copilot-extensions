param(
    [Parameter(Mandatory)][string]$Packet,
    [Parameter(Mandatory)][string]$Nonce
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$code = 125
$writer = $null
$guard = $null
$startup = $null
try {
    if ($Nonce -cnotmatch '\A[a-f0-9]{32}\z' -or $Packet.Length -gt 65536) {
        throw 'Invalid native bootstrap launch envelope.'
    }
    $memory = [IO.MemoryStream]::new([Convert]::FromBase64String($Packet))
    try {
        $inflate = [IO.Compression.DeflateStream]::new($memory, [IO.Compression.CompressionMode]::Decompress)
        try {
            $bytes = [byte[]]::new(65537)
            $count = 0
            while ($count -lt $bytes.Length) {
                $read = $inflate.Read($bytes, $count, $bytes.Length - $count)
                if (-not $read) { break }
                $count += $read
            }
            if ($count -gt 65536) { throw 'Native bootstrap launch packet exceeds its bound.' }
            $d = [Text.Encoding]::UTF8.GetString($bytes, 0, $count) | ConvertFrom-Json
        } finally { $inflate.Dispose() }
    } finally { $memory.Dispose() }
    if ($d.version -cne 1 -or $d.nonce -cne $Nonce) {
        throw 'Native bootstrap launch correlation changed.'
    }
    $deadline=[double]::Parse([string]$d.deadline, [Globalization.CultureInfo]::InvariantCulture)
    $remaining=$deadline - ([double][Diagnostics.Stopwatch]::GetTimestamp() / [Diagnostics.Stopwatch]::Frequency)
    if ([double]::IsNaN($remaining) -or [double]::IsInfinity($remaining) -or $remaining -le 0) {
        throw 'Native bootstrap startup deadline has expired.'
    }
    $startup=@{
        process=[Diagnostics.Process]::GetCurrentProcess()
        stop=[Threading.ManualResetEventSlim]::new($false)
        wait=[int][Math]::Min(20000, [Math]::Ceiling($remaining * 1000))
        shell=[PowerShell]::Create()
        invocation=$null
    }
    [void]$startup.shell.AddScript(
        'param($s); if (-not $s.stop.Wait($s.wait)) { $s.process.Kill() }'
    ).AddArgument($startup)
    $startup.invocation=$startup.shell.BeginInvoke()
    . (Join-Path $PSScriptRoot 'private_paths.ps1')
    Test-CEPrivatePath $d.log -File
    $stream = [IO.File]::Open($d.log, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
    $writer = [IO.StreamWriter]::new($stream, [Text.UTF8Encoding]::new($false))
    $writer.AutoFlush=$true
    [Console]::SetOut($writer)
    [Console]::SetError($writer)
    [Environment]::CurrentDirectory=$d.working
    Set-Location -LiteralPath $d.working
    . (Join-Path $PSScriptRoot 'daemon_instance_bootstrap.ps1')
    $null = Get-CENativeBootstrapPath $d.script -File
    $writer.WriteLine('native-bootstrap-stage:waiting-for-binding')
    $self=[Diagnostics.Process]::GetCurrentProcess()
    try {
        $identity=Get-CENativeBootstrapProcess $self
        $waiting=[Diagnostics.Stopwatch]::StartNew()
        while ($true) {
            $record = Invoke-CENativeBootstrapRecord $d.receipt {
                param($path)
                Read-CENativeBootstrapRecord $path $d.receipt.instance_id
            }
            $null=Test-CENativeBootstrapRecord $record
            if ($record.state -ceq 'bound') {
                if ($record.pid -cne $identity.pid -or $record.birth -cne $identity.birth) {
                    throw 'Native bootstrap binding names another process.'
                }
                break
            }
            if ($record.state -cne 'reserved' -or $waiting.ElapsedMilliseconds -ge 20000) {
                throw 'Native bootstrap binding was not received before its startup deadline.'
            }
            [Threading.Thread]::Sleep(25)
        }
    } finally { $self.Dispose() }
    $guard=Enter-CENativeBootstrapGuard $d.receipt
    $startup.stop.Set()
    if (-not $startup.invocation.AsyncWaitHandle.WaitOne(3000)) {
        $startup.process.Kill()
        throw 'Native bootstrap startup monitor settlement is unconfirmed.'
    }
    $writer.WriteLine('native-bootstrap-stage:running')
    $global:LASTEXITCODE=0
    $forward=[string[]]$d.arguments
    $completion=@{code=125}
    & {
        & $d.script @forward
        $completion.code=[int]$global:LASTEXITCODE
    } *>&1 | ForEach-Object { $writer.WriteLine([string]$_) }
    $code=$completion.code
    $writer.WriteLine('native-bootstrap-stage:target-returned:' + $code)
} catch {
    if ($writer) { $writer.WriteLine(($_ | Out-String)) }
    $code=125
} finally {
    if ($startup) {
        $startup.stop.Set()
        try {
            if ($startup.invocation) {
                if (-not $startup.invocation.AsyncWaitHandle.WaitOne(3000)) { $startup.process.Kill() }
                [void]$startup.shell.EndInvoke($startup.invocation)
            }
        } catch { $startup.process.Kill() }
        finally {
            if ($startup.invocation) { $startup.invocation.AsyncWaitHandle.Dispose() }
            $startup.shell.Dispose()
            $startup.stop.Dispose()
            $startup.process.Dispose()
        }
    }
    if ($guard) {
        try { Exit-CENativeBootstrapGuard }
        catch {
            if ($writer) { $writer.WriteLine(($_ | Out-String)) }
            $code=125
        }
    }
    if ($writer) { $writer.Flush() }
}
[Environment]::Exit($code)
