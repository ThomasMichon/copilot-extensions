# Canonical agent-worktrees runtime resolver -- dot-sourced by the Windows hooks
# and binstubs. Sets $AwPy and the payload-invocation contract's $AgentRtPy to
# the runtime slot python resolved via the
# junction-free `current-version` marker (the single source of truth; #1106):
#
#   %USERPROFILE%\.agent-worktrees\current-version -> versions\<ver>\Scripts\python.exe
#
# Nothing resolves through the retired `.venv` junction (a reparse point blocked
# by RedirectionGuard, WinError 448/3, and prone to drift). Both variables are
# $null when no runtime slot is installed (callers degrade gracefully / no-op).
#
# Resolution order (#742): the marker is written atomically (temp + rename), so
# it is never observed half-written or transiently absent during a swap. When it
# IS absent, the fallback prefers the `last-known-good` version (the last version
# the installer activated) over a newest-slot guess, and only guesses the newest
# slot on a true first-run (no marker and no last-known-good). The hot path (a
# present, resolvable marker) is unchanged: last-known-good is read only when the
# marker fails.
#
# Application slots contain a physical .venv; historical direct-slot
# environments remain supported. Compatible with PowerShell 5.1+ and pwsh 7+.
param([ValidateSet('normal', 'read-only', 'ready')][string]$TraceMode = 'normal')

$AwPy = $null
$_awDeferredTrace = [System.Collections.Generic.List[string]]::new()
$_awr = if ($env:AGENT_RT_ROOT) {
  $env:AGENT_RT_ROOT
} else {
  Join-Path $env:USERPROFILE '.agent-worktrees'
}
$_awTraceSource = ''
$_awTraceVersion = ''
$_awBootTracePlugin = if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN) {
  $env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN
} else {
  (Split-Path -Leaf $_awr).TrimStart('.')
}
$_awBootTraceLogPath = if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH) {
  $env:COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH
} else {
  Join-Path $_awr 'logs\activity.jsonl'
}

function _Aw-BootTraceIsoTimestamp {
  return [DateTimeOffset]::UtcNow.ToString('yyyy-MM-ddTHH:mm:sszzz')
}

function _Aw-EscapeBootTraceJson([string]$value) {
  if ($null -eq $value) { return '' }
  return $value.Replace('\', '\\').Replace('"', '\"')
}

function _Aw-WriteBootTraceRecord(
  [string]$phase,
  [long]$timestampMs,
  [string]$emitter,
  [string]$resolutionSource = '',
  [string]$result = '',
  [string]$version = '',
  [string]$dispatchPath = ''
) {
  if ($TraceMode -eq 'read-only') { return }
  if (-not $_awBootTraceLogPath) { return }
  if (-not [IO.Directory]::Exists($_awr)) { return }
  try {
    $parts = [System.Collections.Generic.List[string]]::new()
    $parts.Add('"ts":"' + (_Aw-EscapeBootTraceJson (_Aw-BootTraceIsoTimestamp)) + '"')
    $parts.Add('"event":"boot_trace"')
    $parts.Add('"plugin":"' + (_Aw-EscapeBootTraceJson $_awBootTracePlugin) + '"')
    $parts.Add('"phase":"' + (_Aw-EscapeBootTraceJson $phase) + '"')
    $parts.Add('"t_ms":' + $timestampMs)
    $parts.Add('"pid":' + $PID)
    $hostName = [Environment]::MachineName
    if ($hostName) {
      $parts.Add('"host":"' + (_Aw-EscapeBootTraceJson $hostName) + '"')
    }
    $parts.Add('"source":"' + (_Aw-EscapeBootTraceJson $emitter) + '"')
    if ($resolutionSource) {
      $parts.Add('"resolution_source":"' + (_Aw-EscapeBootTraceJson $resolutionSource) + '"')
    }
    if ($result) {
      $parts.Add('"result":"' + (_Aw-EscapeBootTraceJson $result) + '"')
    }
    if ($version) {
      $parts.Add('"version":"' + (_Aw-EscapeBootTraceJson $version) + '"')
    }
    if ($dispatchPath) {
      $parts.Add('"path":"' + (_Aw-EscapeBootTraceJson $dispatchPath) + '"')
    }
    $line = '{' + ($parts -join ',') + '}'
    if ($TraceMode -eq 'ready') {
      $_awDeferredTrace.Add($line)
      return
    }
    [IO.Directory]::CreateDirectory((Split-Path -Parent $_awBootTraceLogPath)) | Out-Null
    [IO.File]::AppendAllText(
      $_awBootTraceLogPath,
      $line + [Environment]::NewLine,
      [Text.UTF8Encoding]::new($false)
    )
  } catch {}
}

function _Aw-WriteBootTrace(
  [string]$phase,
  [string]$emitter = 'resolver',
  [string]$resolutionSource = '',
  [string]$result = '',
  [string]$version = '',
  [string]$dispatchPath = ''
) {
  $timestampMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
  _Aw-WriteBootTraceRecord $phase $timestampMs $emitter $resolutionSource $result $version $dispatchPath
  if (-not $env:COPILOT_EXTENSIONS_BOOT_TRACE) { return }
  $extras = [System.Collections.Generic.List[string]]::new()
  if ($resolutionSource) { $extras.Add("source=$resolutionSource") }
  if ($result) { $extras.Add("result=$result") }
  if ($version) { $extras.Add("version=$version") }
  if ($dispatchPath) { $extras.Add("path=$dispatchPath") }
  $line = "::boot-trace:: plugin=$_awBootTracePlugin phase=$phase t=$timestampMs"
  if ($extras.Count) { $line += " " + ($extras -join ' ') }
  [Console]::Error.WriteLine($line)
}

function _Aw-MarkerValid([string]$slot, [string]$ver) {
  if (-not $ver) { return $false }
  try {
    $raw = [IO.File]::ReadAllText((Join-Path $slot '.install-complete.json'))
    if ($raw -cnotmatch '^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (0|[1-9][0-9]*)(, "payload_hash": "[^"\\]+")?\}$') {
      return $false
    }
    $marker = $raw | ConvertFrom-Json -ErrorAction Stop
    return ($marker -is [pscustomobject]) -and ([string]$marker.version -ceq $ver)
  } catch {
    return $false
  }
}

# -- helper: return a complete version's slot python, else $null --
function _Aw-TrySlot([string]$ver) {
  if (-not $ver) { return $null }
  $slot = Join-Path $_awr ("versions\$ver")
  if (-not (_Aw-MarkerValid $slot $ver)) { return $null }
  $nested = Get-Item -LiteralPath (Join-Path $slot '.venv') -Force -ErrorAction SilentlyContinue
  if ($nested -and ($nested.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    return $null
  }
  foreach ($environment in @((Join-Path $slot '.venv'), $slot)) {
    foreach ($sub in @('Scripts\python.exe', 'bin\python')) {
      $p = Join-Path $environment $sub
      if (Test-Path -LiteralPath $p -PathType Leaf) { return $p }
    }
  }
  return $null
}

function _Aw-ReadSelector([string]$path) {
  if ($PSVersionTable.PSVersion.Major -ge 6 -and -not $IsWindows) {
    try { return ([IO.File]::ReadAllText($path)).Trim() } catch { return '' }
  }
  $stream = $null
  $reader = $null
  try {
    $share = [IO.FileShare]([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
    $stream = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
    $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8, $true)
    return $reader.ReadToEnd().Trim()
  } catch {
    $cause = $_.Exception
    while ($cause.InnerException) { $cause = $cause.InnerException }
    if ($cause -is [IO.FileNotFoundException] -or $cause -is [IO.DirectoryNotFoundException]) { return '' }
    throw
  } finally {
    if ($reader) { $reader.Dispose() } elseif ($stream) { $stream.Dispose() }
  }
}

function _Aw-VersionKey([string]$ver) {
  $packageVersion = $ver -creplace '[+.]repair\.[0-9a-f]{32}$', ''
  if ($packageVersion -cmatch '^(\d+)\.(\d+)\.(\d+)(?:[.-]dev(\d+))?(?:\+[a-z0-9][a-z0-9.-]*)?$') {
    $phase = if ($Matches[4]) { '0' } else { '1' }
    $dev = if ($Matches[4]) { $Matches[4] } else { '0' }
    return '0:{0}.{1}.{2}.{3}.{4}:{5}' -f
      $Matches[1].PadLeft(20, '0'),
      $Matches[2].PadLeft(20, '0'),
      $Matches[3].PadLeft(20, '0'),
      $phase,
      $dev.PadLeft(20, '0'),
      $ver.ToLowerInvariant()
  }
  return '1:' + [regex]::Replace(
    $ver.ToLowerInvariant(), '\d+',
    { param($m) $m.Value.PadLeft(20, '0') }
  )
}

# Tier 1: the `current-version` marker (source of truth; atomically written).
_Aw-WriteBootTrace 'resolver-marker-start' 'resolver' 'current-version'
$_awv = _Aw-ReadSelector (Join-Path $_awr 'current-version')
if ($_awv) { $AwPy = _Aw-TrySlot $_awv }
if ($AwPy) {
  $_awTraceSource = 'current-version'
  $_awTraceVersion = $_awv
  _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'current-version' 'hit' $_awv
} else {
  _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'current-version' 'miss'
}

# Tier 2: marker absent/stale -> the last version the installer activated
# (`last-known-good`), preferred over a newest-slot guess. Read only here.
if (-not $AwPy) {
  _Aw-WriteBootTrace 'resolver-marker-start' 'resolver' 'last-known-good'
  $_awlkg = _Aw-ReadSelector (Join-Path $_awr 'last-known-good')
  if ($_awlkg) { $AwPy = _Aw-TrySlot $_awlkg }
  if ($AwPy) {
    $_awTraceSource = 'last-known-good'
    $_awTraceVersion = $_awlkg
    _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'last-known-good' 'hit' $_awlkg
  } else {
    _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'last-known-good' 'miss'
  }
}

# Tier 3: true first-run -> newest complete installed slot.
if (-not $AwPy) {
  $_awSlots = @(Get-ChildItem (Join-Path $_awr 'versions') -Directory -ErrorAction SilentlyContinue)
  if (@($_awSlots | Where-Object { $_.Name -cmatch '[+.]source\.|\.profile\.[0-9a-f]{16}(?:[.+]repair\.[0-9a-f]{32})?$' }).Count) {
    $_awKind = if (@($_awSlots | Where-Object { $_.Name -cmatch '[+.]source\.' }).Count) { 'source' } else { 'profile' }
    [Console]::Error.WriteLine("Qualified runtime recovery requires an exact current-version or last-known-good selector; refusing unordered $_awKind fallback")
  } else {
    $AwPy = $_awSlots |
      Sort-Object { _Aw-VersionKey $_.Name } |
      ForEach-Object {
        $resolved = _Aw-TrySlot $_.Name
        if ($resolved) {
          $_awTraceSource = 'newest'
          $_awTraceVersion = $_.Name
        }
        $resolved
      } |
      Where-Object { $_ } | Select-Object -Last 1
  }
}
if ($AwPy) {
  _Aw-WriteBootTrace 'resolver-slot-result' 'resolver' $_awTraceSource 'resolved' $_awTraceVersion
} else {
  _Aw-WriteBootTrace 'resolver-slot-result' 'resolver' 'none' 'miss'
}

$AgentRtPy = $AwPy
if ($TraceMode -eq 'ready' -and $AwPy -and $_awDeferredTrace.Count) {
  try {
    [IO.Directory]::CreateDirectory((Split-Path -Parent $_awBootTraceLogPath)) | Out-Null
    [IO.File]::AppendAllText(
      $_awBootTraceLogPath,
      ($_awDeferredTrace -join [Environment]::NewLine) + [Environment]::NewLine,
      [Text.UTF8Encoding]::new($false)
    )
  } catch {}
}
