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
#
# $AwFenced is $null unless a footprint migration's copy-window fence outlasted
# the bounded wait below; it then names that migration and $AwPy is $null on
# purpose. A caller that would treat an empty $AwPy as a missing install
# (self-provisioning, a PATH-python fallback) must exit 75 instead.
param([ValidateSet('normal', 'read-only', 'ready')][string]$TraceMode = 'normal')

$AwPy = $null
$AwFenced = $null
$_awDeferredTrace = [System.Collections.Generic.List[string]]::new()
function _Aw-FollowSame([string]$left, [string]$right) {
  try {
    $a = [IO.Path]::GetFullPath($left).TrimEnd('\', '/')
    $b = [IO.Path]::GetFullPath($right).TrimEnd('\', '/')
  } catch { return $false }
  $mode = [StringComparison]::OrdinalIgnoreCase
  if ($PSVersionTable.PSVersion.Major -ge 6 -and -not $IsWindows) { $mode = [StringComparison]::Ordinal }
  return [string]::Equals($a, $b, $mode)
}

$_awHome = if ($env:USERPROFILE) {
  $env:USERPROFILE
} else {
  $env:HOME
}

$_awExplicitRoot = [bool]$env:AGENT_RT_ROOT
$_awr = if ($_awExplicitRoot) {
  $env:AGENT_RT_ROOT
} elseif ($PSScriptRoot -and (Split-Path -Leaf $PSScriptRoot) -ceq 'bin' -and $_awHome) {
  $_awSelfRoot = Split-Path -Parent $PSScriptRoot
  $_awCandidateApp = [IO.Path]::Combine($_awHome, '.copilot-extensions', 'apps', 'agent-worktrees')
  if (_Aw-FollowSame $_awSelfRoot $_awCandidateApp) {
    $_awSelfRoot
  } else {
    Join-Path $_awHome '.agent-worktrees' # footprint-path: allow legacy-fallback
  }
} else {
  Join-Path $_awHome '.agent-worktrees' # footprint-path: allow legacy-fallback
}

# footprint-follow: 1
# After `worktree-manager footprint migrate` switches footprints, live sessions
# keep calling this resolver with the outgoing root. Once the migration has
# published its follow record (suite footprint-migration\selected.json), the
# install-footprint selector alone picks the side: resolve the selected
# footprint's slot; its code reads and writes the selected state roots, so
# sessions need no restart. The record is published before the selector is
# committed, and the migration's fence holds callers (up to 60s) from before the
# copy until the selector is settled; if it is still up, nothing resolves
# (callers no-op) rather than write a side the copy already read.
# AGENT_RT_FOLLOW=0 opts out (the installer's slot probe).

function _Aw-FollowSelector([string]$path) {
  if (-not [IO.File]::Exists($path)) { return 'legacy' }
  try {
    $item = Get-Item -LiteralPath $path -Force -ErrorAction Stop
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 64) { return '' }
    $raw = [IO.File]::ReadAllText($path)
  } catch { return '' }
  foreach ($word in @('new', 'legacy')) {
    if ($raw -ceq $word -or $raw -ceq "$word`n" -or $raw -ceq "$word`r`n") { return $word }
  }
  return ''
}

function _Aw-FollowRecord([string]$directory) {
  try {
    $record = [IO.File]::ReadAllText((Join-Path $directory 'selected.json')) | ConvertFrom-Json -ErrorAction Stop
  } catch { return $false }
  return ($record -is [pscustomobject] -and [string]$record.schema -ceq 'copilot-extensions.footprint-follow')
}

function _Aw-ProcessStarted {
  # This process's start in the migration census's units (Windows creation
  # FILETIME ticks, Linux /proc stat field 22), or '-' when unknown.
  try {
    if ($PSVersionTable.PSVersion.Major -lt 6 -or $IsWindows) {
      return [string][Diagnostics.Process]::GetCurrentProcess().StartTime.ToFileTimeUtc()
    }
    if ($IsLinux) {
      $stat = [IO.File]::ReadAllText("/proc/$PID/stat")
      return [string][long]($stat.Substring($stat.LastIndexOf(')') + 2).Split(' ')[19])
    }
  } catch {}
  return '-'
}

function _Aw-FenceActive([string]$path) {
  # A fence being replaced can be briefly unreadable on Windows; one that stays
  # unreadable holds this caller ('?') rather than reading as no fence.
  $parts = $null
  for ($i = 0; $i -lt 50 -and $null -eq $parts; $i++) {
    try {
      $attrs = [IO.File]::GetAttributes($path)
      if (($attrs -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) -or
          [IO.FileInfo]::new($path).Length -gt 4096) { return '?' }
      $stream = [IO.File]::OpenRead($path)
      try { $bytes = [IO.BinaryReader]::new($stream).ReadBytes(4097) } finally { $stream.Dispose() }
      if ($bytes.Length -gt 4096) { return '?' }
      foreach ($byte in $bytes) {
        if ($byte -notin @(9, 10, 13) -and ($byte -lt 32 -or $byte -gt 126)) { return '?' }
      }
      $parts = [Text.Encoding]::ASCII.GetString($bytes).Split([char[]]" `t`r`n", [StringSplitOptions]::RemoveEmptyEntries)
    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
      return ''
    } catch {
      Start-Sleep -Milliseconds 10
    }
  }
  $fencePid = 0
  $fenceExpiry = 0L
  if ($null -eq $parts -or $parts.Count -ne 3 -or
      $parts[0] -cnotmatch '^[0-9]+$' -or -not [int]::TryParse($parts[0], [ref]$fencePid) -or $fencePid -le 0 -or
      $parts[1] -cnotmatch '^[0-9]+$' -or -not [long]::TryParse($parts[1], [ref]$fenceExpiry)) { return '?' }
  if ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -ge $fenceExpiry) { return '' }
  # The migration's own children (its lifecycle verbs) are never fenced.
  if ($env:COPILOT_FOOTPRINT_FENCE_OWNER -ceq $parts[2]) { return '' }
  if (-not (Get-Process -Id $fencePid -ErrorAction SilentlyContinue)) { return '' }
  return $parts[2]
}

$_awFollowBlocked = $false
if ($env:AGENT_RT_FOLLOW -ne '0' -and $_awHome) {
  $_awSuite = Join-Path $_awHome '.copilot-extensions'
  $_awFollowDir = Join-Path $_awSuite 'footprint-migration'
  $_awLegacyRoot = Join-Path $_awHome '.agent-worktrees' # footprint-path: allow legacy-fallback
  $_awAppRoot = [IO.Path]::Combine($_awSuite, 'apps', 'agent-worktrees')
  $_awIsLegacy = _Aw-FollowSame $_awr $_awLegacyRoot
  $_awIsApp = (-not $_awIsLegacy) -and (_Aw-FollowSame $_awr $_awAppRoot)
  if (($_awIsLegacy -or $_awIsApp) -and [IO.Directory]::Exists($_awFollowDir)) {
    $_awFence = Join-Path $_awFollowDir 'fence'
    $_awFenceId = _Aw-FenceActive $_awFence
    if ($_awFenceId) {
      # Registered so the migration's drain does not count this caller as a writer;
      # bound to the migration and this process incarnation, never a reused PID.
      $_awWaiter = Join-Path $_awFollowDir "fence-waiters\$PID"
      try {
        [IO.Directory]::CreateDirectory((Split-Path -Parent $_awWaiter)) | Out-Null
        [IO.File]::WriteAllText($_awWaiter, "$_awFenceId $(_Aw-ProcessStarted)`n")
      } catch {}
      # AGENT_RT_FENCE_WAIT may only shorten the 60s hold (diagnostics, tests).
      $_awFenceWait = 60
      if ($env:AGENT_RT_FENCE_WAIT -cmatch '^\d{1,2}$' -and [int]$env:AGENT_RT_FENCE_WAIT -lt 60) {
        $_awFenceWait = [int]$env:AGENT_RT_FENCE_WAIT
      }
      $_awDeadline = [DateTime]::UtcNow.AddSeconds($_awFenceWait)
      try {
        while ($_awFenceId -and [DateTime]::UtcNow -lt $_awDeadline) {
          Start-Sleep -Milliseconds 250
          $_awFenceId = _Aw-FenceActive $_awFence
        }
      } finally {
        try { [IO.File]::Delete($_awWaiter) } catch {}
      }
      if ($_awFenceId) {
        if ($_awFenceId -ceq '?') {
          [Console]::Error.WriteLine("footprint migration write fence is unreadable or invalid; inspect with 'worktree-manager footprint migrate --status'")
        } else {
          [Console]::Error.WriteLine("footprint migration $_awFenceId is copying state; retry shortly")
        }
        $_awFollowBlocked = $true
        $AwFenced = $_awFenceId
      }
    }
    if (-not $_awFollowBlocked) {
      try {
        $null = [IO.File]::GetAttributes((Join-Path $_awFollowDir 'reconciliation-hold'))
        $_awFollowBlocked = $true
      } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
      } catch {
        $_awFollowBlocked = $true
      }
      if ($_awFollowBlocked) {
        [Console]::Error.WriteLine("footprint migration reconciliation holds writers until the pending exchange is settled")
        $AwFenced = '?'
      }
    }
    $_awSelected = _Aw-FollowSelector (Join-Path $_awSuite 'install-footprint')
    # A failed rollback that left the selector unreadable holds callers until it is repaired.
    $_awRecovery = Join-Path $_awFollowDir 'recovery'
    if (-not $_awSelected -and -not $_awFollowBlocked -and [IO.File]::Exists($_awRecovery)) {
      $_awRecoveryId = '?'
      try { $_awRecoveryId = ([IO.File]::ReadAllText($_awRecovery)).Trim() } catch {}
      if (-not $_awRecoveryId) { $_awRecoveryId = '?' }
      [Console]::Error.WriteLine("footprint migration $_awRecoveryId left the install-footprint selector unreadable; repair it before retrying")
      $_awFollowBlocked = $true
      $AwFenced = $_awRecoveryId
    }
    if ($_awSelected -and (_Aw-FollowRecord $_awFollowDir)) {
      if ($_awSelected -ceq 'new' -and $_awIsLegacy) {
        $_awr = $_awAppRoot
      } elseif ($_awSelected -ceq 'legacy' -and $_awIsApp) {
        $_awr = $_awLegacyRoot
      }
    } elseif (-not $_awFollowBlocked -and -not $_awExplicitRoot -and $_awIsLegacy -and $_awSelected -ceq 'new') {
      $_awr = $_awAppRoot
    }
  } elseif (-not $_awExplicitRoot -and $_awIsLegacy) {
    if ((_Aw-FollowSelector (Join-Path $_awSuite 'install-footprint')) -ceq 'new') {
      $_awr = $_awAppRoot
    }
  }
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
if ($_awv -and -not $_awFollowBlocked) { $AwPy = _Aw-TrySlot $_awv }
if ($AwPy) {
  $_awTraceSource = 'current-version'
  $_awTraceVersion = $_awv
  _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'current-version' 'hit' $_awv
} else {
  _Aw-WriteBootTrace 'resolver-marker-result' 'resolver' 'current-version' 'miss'
}

# Tier 2: marker absent/stale -> the last version the installer activated
# (`last-known-good`), preferred over a newest-slot guess. Read only here.
if (-not $AwPy -and -not $_awFollowBlocked) {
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
if (-not $AwPy -and -not $_awFollowBlocked) {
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
