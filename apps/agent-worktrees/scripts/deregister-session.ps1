$ErrorActionPreference = 'Stop'

function Invoke-NativeSessionEnd {
    param(
        [Parameter(Mandatory = $true)][string]$RuntimeRoot,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$RawPayload,
        [Parameter(Mandatory = $true)][Text.UTF8Encoding]$Utf8,
        [Parameter(Mandatory = $true)][Diagnostics.Stopwatch]$HookTimer
    )
    $stream = $null
    $socket = $null
    $response = $null
    try {
        # Keep warm resident IPC bounded inside the 1.5 s sessionEnd shutdown ceiling.
        $totalBudgetMs = 900
        $ipcCapMs = 500
        $connectCapMs = 250
        if ($HookTimer.ElapsedMilliseconds -ge $totalBudgetMs) { return $false }
        $lockPath = [IO.Path]::Combine($RuntimeRoot, 'status-monitor.lock')
        $null = Get-PreparedWorktreesPath $lockPath
        if (-not [IO.File]::Exists($lockPath)) { return $false }
        $lockInfo = [IO.FileInfo]::new($lockPath)
        if (-not $lockInfo.Exists -or
            ($lockInfo.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            ($lockInfo.Attributes -band [IO.FileAttributes]::Directory) -or
            $lockInfo.Length -gt 16384) { return $false }
        $stream = [IO.FileStream]::new(
            $lockPath, [IO.FileMode]::Open, [IO.FileAccess]::Read,
            [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
        $openedLength = $stream.Length
        if ($openedLength -gt 16384) { return $false }
        $lockBytes = [byte[]]::new([int]$openedLength + 1)
        $lockRead = 0
        while ($lockRead -lt $lockBytes.Length) {
            $n = $stream.Read($lockBytes, $lockRead, $lockBytes.Length - $lockRead)
            if ($n -eq 0) { break }
            $lockRead += $n
        }
        if ($lockRead -eq $lockBytes.Length) { return $false }
        $lockText = $Utf8.GetString($lockBytes, 0, $lockRead).TrimStart([char]0xfeff)
        $lock = ConvertFrom-ManagedWorktreesJson $lockText
        if ($lock -isnot [Collections.IDictionary]) { return $false }
        foreach ($ctxKey in @('installReceipt', 'marketplaceId', 'pluginRoot')) {
            if ($lock.ContainsKey($ctxKey) -and $null -ne $lock[$ctxKey] -and "$($lock[$ctxKey])".Trim()) {
                return $false
            }
        }
        if (-not $lock.ContainsKey('hook_transport') -or $lock['hook_transport'] -cne 'tcp' -or
            -not $lock.ContainsKey('hook_endpoint') -or $lock['hook_endpoint'] -isnot [string] -or
            $lock['hook_endpoint'] -cnotmatch '^127\.0\.0\.1:([0-9]+)$' -or
            -not $lock.ContainsKey('hook_token') -or $lock['hook_token'] -isnot [string] -or
            [string]::IsNullOrEmpty($lock['hook_token'])) { return $false }
        $port = 0
        if (-not [int]::TryParse($Matches[1], [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
            return $false
        }
        $lockCaps = $null
        if ($lock.ContainsKey('hook_capabilities')) { $lockCaps = $lock['hook_capabilities'] }
        if ($lockCaps -isnot [Collections.IList] -or $lockCaps -cnotcontains 'session-end-source-v1') {
            [Console]::Error.WriteLine('[agent-worktrees] Resident native sessionEnd is unqualified here.')
            return $true
        }
        $eventObj = if ([string]::IsNullOrWhiteSpace($RawPayload)) {
            @{}
        } else {
            ConvertFrom-ManagedWorktreesJson $RawPayload
        }
        if ($eventObj -isnot [Collections.IDictionary]) { return $false }
        if (-not ($eventObj.ContainsKey('_agentWorktrees') -and
                  $eventObj['_agentWorktrees'] -is [Collections.IDictionary])) {
            $bindEnv = @{}
            foreach ($envKey in @(
                'AGENT_WORKTREES_BIND_PROJECT',
                'AGENT_WORKTREES_BIND_WORKTREE_ID',
                'AGENT_WORKTREES_BIND_SESSION_ID'
            )) {
                $envVal = [Environment]::GetEnvironmentVariable($envKey)
                if ($null -ne $envVal) { $bindEnv[$envKey] = $envVal }
            }
            $eventObj['_agentWorktrees'] = @{
                nativeSource = @{
                    version = 1
                    qualified = $false
                    reason = 'native-source-unavailable'
                }
                environment = $bindEnv
            }
        }
        $elapsedNow = [int]$HookTimer.ElapsedMilliseconds
        $ipcDeadlineMs = [Math]::Min($totalBudgetMs, $elapsedNow + $ipcCapMs)
        $remAtStart = $ipcDeadlineMs - $elapsedNow
        if ($remAtStart -le 0) { return $false }
        $connectDeadlineMs = [Math]::Min($ipcDeadlineMs, $elapsedNow + $connectCapMs)
        $requestObj = @{
            version = 1
            token = $lock['hook_token']
            kind = 'sessionEnd'
            payload = $eventObj
            deadline = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 + ($remAtStart / 1000.0)
        }
        $frameBytes = $Utf8.GetBytes((ConvertTo-PreparedWorktreesJson -InputObject $requestObj -Depth 20) + "`n")
        if ($frameBytes.Length -gt 1048576) { return $false }
        $socket = [Net.Sockets.Socket]::new(
            [Net.Sockets.AddressFamily]::InterNetwork,
            [Net.Sockets.SocketType]::Stream,
            [Net.Sockets.ProtocolType]::Tcp)
        $socket.NoDelay = $true
        $socket.Blocking = $false
        try {
            $socket.Connect([Net.IPAddress]::Loopback, $port)
        } catch {
            $failure = $_.Exception.GetBaseException()
            if ($failure -isnot [Net.Sockets.SocketException] -or
                $failure.SocketErrorCode -notin @(
                    [Net.Sockets.SocketError]::WouldBlock,
                    [Net.Sockets.SocketError]::InProgress,
                    [Net.Sockets.SocketError]::AlreadyInProgress)) { return $false }
        }
        $connectRem = $connectDeadlineMs - [int]$HookTimer.ElapsedMilliseconds
        if ($connectRem -le 0 -or
            -not $socket.Poll($connectRem * 1000, [Net.Sockets.SelectMode]::SelectWrite) -or
            [int]$socket.GetSocketOption(
                [Net.Sockets.SocketOptionLevel]::Socket,
                [Net.Sockets.SocketOptionName]::Error) -ne 0) {
            return $false
        }
        $offset = 0
        while ($offset -lt $frameBytes.Length) {
            $rem = $ipcDeadlineMs - [int]$HookTimer.ElapsedMilliseconds
            if ($rem -le 0 -or -not $socket.Poll($rem * 1000, [Net.Sockets.SelectMode]::SelectWrite)) {
                return $false
            }
            try {
                $sent = $socket.Send(
                    $frameBytes, $offset, $frameBytes.Length - $offset, [Net.Sockets.SocketFlags]::None)
            } catch {
                $failure = $_.Exception.GetBaseException()
                if ($failure -is [Net.Sockets.SocketException] -and
                    $failure.SocketErrorCode -eq [Net.Sockets.SocketError]::WouldBlock) { continue }
                return $false
            }
            if ($sent -le 0) { return $false }
            $offset += $sent
        }
        $response = [IO.MemoryStream]::new()
        $buffer = [byte[]]::new(4096)
        $complete = $false
        while ($response.Length -lt 65536 -and -not $complete) {
            $rem = $ipcDeadlineMs - [int]$HookTimer.ElapsedMilliseconds
            if ($rem -le 0 -or -not $socket.Poll($rem * 1000, [Net.Sockets.SelectMode]::SelectRead)) {
                return $false
            }
            try {
                $count = $socket.Receive(
                    $buffer, 0, [int][Math]::Min($buffer.Length, 65536 - $response.Length),
                    [Net.Sockets.SocketFlags]::None)
            } catch {
                $failure = $_.Exception.GetBaseException()
                if ($failure -is [Net.Sockets.SocketException] -and
                    $failure.SocketErrorCode -eq [Net.Sockets.SocketError]::WouldBlock) { continue }
                return $false
            }
            if ($count -eq 0) { break }
            for ($idx = 0; $idx -lt $count; $idx++) {
                if ($buffer[$idx] -eq 10) {
                    $count = $idx
                    $complete = $true
                    break
                }
            }
            $response.Write($buffer, 0, $count)
        }
        if (-not $complete -or $response.Length -eq 0) { return $false }
        $reply = ConvertFrom-ManagedWorktreesJson $Utf8.GetString($response.ToArray())
        if ($reply -isnot [Collections.IDictionary] -or
            -not $reply.ContainsKey('version') -or
            ($reply['version'] -isnot [int] -and $reply['version'] -isnot [long]) -or
            $reply['version'] -ne 1 -or
            ($reply.ContainsKey('fallback') -and $reply['fallback'] -eq $true)) { return $false }
        $replyCaps = $null
        if ($reply.ContainsKey('capabilities')) { $replyCaps = $reply['capabilities'] }
        if ($replyCaps -isnot [Collections.IList] -or $replyCaps -cnotcontains 'session-end-source-v1') {
            [Console]::Error.WriteLine('[agent-worktrees] Resident native sessionEnd is unqualified here.')
            return $true
        }
        $res = $null
        if ($reply.ContainsKey('result')) { $res = $reply['result'] }
        if ($res -is [Collections.IDictionary] -and $res.ContainsKey('_stderr')) {
            $diag = $res['_stderr']
            if ($null -ne $diag -and "$diag") { [Console]::Error.Write("$diag") }
        }
        return $true
    } catch {
        return $false
    } finally {
        if ($null -ne $response) { $response.Dispose() }
        if ($null -ne $socket) { $socket.Dispose() }
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

try {
    $hookTimer = [Diagnostics.Stopwatch]::StartNew()
    $utf8 = [Text.UTF8Encoding]::new($false, $true)
    $OutputEncoding = $utf8
    [Console]::OutputEncoding = $utf8
    $reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8, $false)
    try { $payload = $reader.ReadToEnd() } finally { $reader.Dispose() }
    $admission = [IO.Path]::Combine($PSScriptRoot, 'managed-session.ps1')
    if (-not [IO.File]::Exists($admission)) { exit 0 }
    . $admission
    if (-not (Test-ManagedWorktreesSession -Raw $payload)) { exit 0 }
    $runtimeRoot = Get-ManagedWorktreesRuntimeRoot
    if (-not $env:COPILOT_EXTENSIONS_CONTEXT -and
        (Invoke-NativeSessionEnd -RuntimeRoot $runtimeRoot -RawPayload $payload -Utf8 $utf8 -HookTimer $hookTimer)) {
        exit 0
    }
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        $pointer = $env:COPILOT_EXTENSIONS_CONTEXT
    }
    $previousRoot = $env:AGENT_RT_ROOT
    try {
        $env:AGENT_RT_ROOT = $runtimeRoot
        . ([IO.Path]::Combine($PSScriptRoot, 'resolve-runtime.ps1')) -TraceMode read-only
        $python = $AwPy
    } finally {
        if ($null -eq $previousRoot) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue }
        else { $env:AGENT_RT_ROOT = $previousRoot }
    }
    if (-not $python) { throw 'Selected runtime unavailable' }
    if ($env:COPILOT_EXTENSIONS_CONTEXT) {
        # Bootstrap only the owning SDK, without slot site code, before admitting the client.
        $owner = if ($env:AGENT_WORKTREES_PAYLOAD_ROOT) { $env:AGENT_WORKTREES_PAYLOAD_ROOT }
                 elseif ($env:COPILOT_PLUGIN_ROOT) { $env:COPILOT_PLUGIN_ROOT }
                 else { [IO.Path]::GetDirectoryName($PSScriptRoot) }
        $durableHome = $pointer
        for ($i = 0; $i -lt 5; $i++) { $durableHome = [IO.Path]::GetDirectoryName($durableHome) }
        $validator = [IO.Path]::Combine($PSScriptRoot, 'installation-context', 'installation_context.py')
        $validation = @(& $python -I -S -B -X utf8 $validator validate `
            --context $pointer --durable-home $durableHome `
            --expected-plugin-id agent-worktrees --expected-payload-root $owner)
        if ($LASTEXITCODE -ne 0) { throw 'Invalid installation context' }
        $context = ConvertFrom-ManagedWorktreesJson ($validation -join "`n")
        if ($context['pluginRoot'] -isnot [string] -or
            [IO.Path]::GetFullPath($context['pluginRoot']) -ine $runtimeRoot) {
            throw 'Invalid installation-context runtime root'
        }
    }
    $payload | & $python -I -B -X utf8 ([IO.Path]::Combine($PSScriptRoot, 'hook_client.py')) sessionEnd
    if ($LASTEXITCODE -ne 0) { throw 'SessionEnd client failed' }
} catch {
    [Console]::Error.WriteLine('[agent-worktrees] SessionEnd client unavailable; closure is unconfirmed.')
}
exit 0
