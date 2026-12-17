# Canonical versioned-runtime resolver (PowerShell) -- the single, uniform way a
# binstub, hook, or service launcher resolves a plugin's versioned interpreter.
# Dot-source it after setting the service root; it sets $AgentRtPy:
#
#   $env:AGENT_RT_ROOT = Join-Path $env:USERPROFILE '.agent-<svc>'
#   . <path>\resolve-runtime.ps1
#   if ($AgentRtPy) { & $AgentRtPy -m <module> @args }
#
# Junction-free and identical everywhere: resolves SOLELY the versioned slot
# python via the `current-version` marker, then `last-known-good`, then the
# newest installed slot. It NEVER resolves through a `venv`/`.venv` junction (a
# reparse point RedirectionGuard blocks, WinError 448/3) and NEVER falls back to
# a PATH python -- $AgentRtPy is $null when no runtime is installed, so the
# caller degrades deliberately (self-provision) instead of silently binding the
# system interpreter. Compatible with PowerShell 5.1+ and pwsh 7+.
# Trace contract: normal/read-only/ready-v1
param([ValidateSet('normal', 'read-only', 'ready')][string]$TraceMode = 'normal')

$AgentRtPy = $null
$_rtRoot = $env:AGENT_RT_ROOT
if ($_rtRoot -and $env:AGENT_RT_FOLLOW -ne '0' -and -not $env:COPILOT_EXTENSIONS_CONTEXT) {
  $_rtProf = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
  if ($_rtProf) {
    $_rtProfNorm = $_rtProf.TrimEnd('\', '/')
    $_rtRootNorm = $_rtRoot.TrimEnd('\', '/')
    $_rtParent = (Split-Path -Parent $_rtRootNorm)
    $_rtLeaf = Split-Path -Leaf $_rtRootNorm
    if (
      $_rtParent -and $_rtLeaf -and $_rtLeaf.StartsWith('.') -and
      $_rtLeaf -ine '.agent-ssh' -and $_rtLeaf -ine '.agent-ssh-service' -and
      [string]::Equals(
        $_rtParent.TrimEnd('\', '/').Replace('/', '\'),
        $_rtProfNorm.Replace('/', '\'),
        [StringComparison]::OrdinalIgnoreCase
      )
    ) {
      $_rtSuite = Join-Path $_rtProfNorm '.copilot-extensions'
      $_rtSelPath = Join-Path $_rtSuite 'install-footprint'
      $_rtSel = ''
      $_rtSelItem = Get-Item -LiteralPath $_rtSelPath -Force -ErrorAction SilentlyContinue
      if ($_rtSelItem -and -not $_rtSelItem.PSIsContainer -and -not ($_rtSelItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        try { $_rtSel = [IO.File]::ReadAllText($_rtSelPath) } catch { $_rtSel = '' }
      }
      if ($_rtSel -ceq 'new' -or $_rtSel -ceq "new`n" -or $_rtSel -ceq "new`r`n") {
        $_rtAppCandidate = Join-Path (Join-Path $_rtSuite 'apps') $_rtLeaf.Substring(1)
        if ([IO.File]::Exists((Join-Path $_rtAppCandidate 'current-version'))) {
          $_rtRoot = $_rtAppCandidate
          $env:AGENT_RT_ROOT = $_rtAppCandidate
        }
      }
    }
  }
}
if ($_rtRoot) {
  $_rtDeferredTrace = [System.Collections.Generic.List[string]]::new()
  $_rtTraceSource = ''
  $_rtTraceVersion = ''
  $_rtBootTracePlugin = if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN) {
    $env:COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN
  } else {
    (Split-Path -Leaf $_rtRoot).TrimStart('.')
  }
  $_rtBootTraceLogPath = if ($env:COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH) {
    $env:COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH
  } else {
    Join-Path $_rtRoot 'logs\boot-trace.jsonl'
  }

  function _Rt-BootTraceIsoTimestamp {
    return [DateTimeOffset]::UtcNow.ToString('yyyy-MM-ddTHH:mm:sszzz')
  }

  function _Rt-EscapeBootTraceJson([string]$value) {
    if ($null -eq $value) { return '' }
    return $value.Replace('\', '\\').Replace('"', '\"')
  }

  function _Rt-WriteBootTraceRecord(
    [string]$phase,
    [long]$timestampMs,
    [string]$resolutionSource = '',
    [string]$result = '',
    [string]$version = ''
  ) {
    if ($TraceMode -eq 'read-only') { return }
    if (-not $_rtBootTraceLogPath) { return }
    # Never create the runtime root purely to log a resolve phase: this
    # resolver is read-only and never provisions anything itself.
    # Regression (Copilot review, PR #3310): unconditionally creating the
    # log directory made even a read-only probe (e.g.
    # `installer-readiness.ps1`, which asserts the plugin home directory
    # is untouched when the runtime is absent) create `$AGENT_RT_ROOT` as
    # a side effect of logging, breaking that read-only invariant.
    if (-not (Test-Path -LiteralPath $_rtRoot -PathType Container)) { return }
    try {
      $parts = [System.Collections.Generic.List[string]]::new()
      [void]$parts.Add('"ts":"' + (_Rt-EscapeBootTraceJson (_Rt-BootTraceIsoTimestamp)) + '"')
      [void]$parts.Add('"event":"boot_trace"')
      [void]$parts.Add('"plugin":"' + (_Rt-EscapeBootTraceJson $_rtBootTracePlugin) + '"')
      [void]$parts.Add('"phase":"' + (_Rt-EscapeBootTraceJson $phase) + '"')
      [void]$parts.Add('"t_ms":' + $timestampMs)
      [void]$parts.Add('"pid":' + $PID)
      $hostName = [Environment]::MachineName
      if ($hostName) {
        [void]$parts.Add('"host":"' + (_Rt-EscapeBootTraceJson $hostName) + '"')
      }
      [void]$parts.Add('"source":"resolver"')
      if ($resolutionSource) {
        [void]$parts.Add('"resolution_source":"' + (_Rt-EscapeBootTraceJson $resolutionSource) + '"')
      }
      if ($result) {
        [void]$parts.Add('"result":"' + (_Rt-EscapeBootTraceJson $result) + '"')
      }
      if ($version) {
        [void]$parts.Add('"version":"' + (_Rt-EscapeBootTraceJson $version) + '"')
      }
      $line = '{' + ($parts -join ',') + '}'
      if ($TraceMode -eq 'ready') {
        $_rtDeferredTrace.Add($line)
        return
      }
      [IO.Directory]::CreateDirectory((Split-Path -Parent $_rtBootTraceLogPath)) | Out-Null
      # See `powershell-shim.tmpl`'s own identical `AppendAllText` comment
      # for the full synchronous-write-latency rationale (Copilot review,
      # PR #3310): a real, bounded tradeoff, never a fire-and-forget
      # guarantee, kept synchronous deliberately rather than backgrounded.
      [IO.File]::AppendAllText(
        $_rtBootTraceLogPath,
        $line + [Environment]::NewLine,
        [Text.UTF8Encoding]::new($false)
      )
    } catch {}
  }

  function _Rt-WriteBootTrace(
    [string]$phase,
    [string]$resolutionSource = '',
    [string]$result = '',
    [string]$version = ''
  ) {
    $timestampMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    _Rt-WriteBootTraceRecord $phase $timestampMs $resolutionSource $result $version
    if (-not $env:COPILOT_EXTENSIONS_BOOT_TRACE) { return }
    $extras = [System.Collections.Generic.List[string]]::new()
    if ($resolutionSource) { [void]$extras.Add("source=$resolutionSource") }
    if ($result) { [void]$extras.Add("result=$result") }
    if ($version) { [void]$extras.Add("version=$version") }
    $line = "::boot-trace:: plugin=$_rtBootTracePlugin phase=$phase t=$timestampMs"
    if ($extras.Count) { $line += " " + ($extras -join ' ') }
    [Console]::Error.WriteLine($line)
  }

  function _Rt-MarkerValid([string]$slot, [string]$ver) {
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
  function _Rt-TrySlot([string]$ver) {
    if (-not $ver) { return $null }
    $slot = Join-Path $_rtRoot ("versions\$ver")
    if (-not (_Rt-MarkerValid $slot $ver)) { return $null }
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

  function _Rt-ReadSelector([string]$path) {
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

  function _Rt-VersionKey([string]$ver) {
    $packageVersion = $ver -creplace '[+.]repair\.[0-9a-f]{32}$', ''
    if ($packageVersion -cmatch '^(\d+)\.(\d+)\.(\d+)(?:[.-]dev(\d+))?(?:\+([A-Za-z0-9][A-Za-z0-9._-]*))?$') {
      $phase = if ($Matches[4]) { '0' } else { '1' }
      $dev = if ($Matches[4]) { $Matches[4] } else { '0' }
      return '0:{0}.{1}.{2}.{3}.{4}.{5}!{6}' -f
        $Matches[1].PadLeft(20, '0'),
        $Matches[2].PadLeft(20, '0'),
        $Matches[3].PadLeft(20, '0'),
        $phase,
        $dev.PadLeft(20, '0'),
        ([string]$Matches[5]).ToLowerInvariant(),
        $ver.ToLowerInvariant()
    }
    return '1:' + [regex]::Replace(
      $ver.ToLowerInvariant(), '\d+',
      { param($m) $m.Value.PadLeft(20, '0') }
    )
  }

  # Tier 1: the `current-version` marker (source of truth; atomically written).
  _Rt-WriteBootTrace 'resolver-marker-start' 'current-version'
  $_rtVer = _Rt-ReadSelector (Join-Path $_rtRoot 'current-version')
  if ($_rtVer) { $AgentRtPy = _Rt-TrySlot $_rtVer }
  if ($AgentRtPy) {
    $_rtTraceSource = 'current-version'
    $_rtTraceVersion = $_rtVer
    _Rt-WriteBootTrace 'resolver-marker-result' 'current-version' 'hit' $_rtVer
  } else {
    _Rt-WriteBootTrace 'resolver-marker-result' 'current-version' 'miss'
  }

  # Tier 2: marker absent/stale -> the last version the installer activated.
  if (-not $AgentRtPy) {
    _Rt-WriteBootTrace 'resolver-marker-start' 'last-known-good'
    $_rtLkg = _Rt-ReadSelector (Join-Path $_rtRoot 'last-known-good')
    if ($_rtLkg) { $AgentRtPy = _Rt-TrySlot $_rtLkg }
    if ($AgentRtPy) {
      $_rtTraceSource = 'last-known-good'
      $_rtTraceVersion = $_rtLkg
      _Rt-WriteBootTrace 'resolver-marker-result' 'last-known-good' 'hit' $_rtLkg
    } else {
      _Rt-WriteBootTrace 'resolver-marker-result' 'last-known-good' 'miss'
    }
  }

  # Tier 3: true first-run (no marker, no last-known-good) -> newest complete
  # slot, matching versioned_runtime.resolve_python. Sorted version-aware (each
  # numeric run zero-padded so 0.1.0-dev185 > 0.1.0-dev50, not lexicographic).
  if (-not $AgentRtPy) {
    $_rtSlots = @(Get-ChildItem (Join-Path $_rtRoot 'versions') -Directory -ErrorAction SilentlyContinue)
    $_rtSourceSlots = @($_rtSlots | Where-Object {
      $_.Name -cmatch '[+.]source\.|\.profile\.[0-9a-f]{16}(?:[.+]repair\.[0-9a-f]{32})?$'
    })
    if ($_rtSourceSlots.Count) {
      $_rtKind = if (@($_rtSourceSlots | Where-Object { $_.Name -cmatch '[+.]source\.' }).Count) { 'source' } else { 'profile' }
      [Console]::Error.WriteLine("Qualified runtime recovery requires an exact current-version or last-known-good selector; refusing unordered $_rtKind fallback")
    } else {
        foreach ($_rtSlot in ($_rtSlots | Sort-Object { _Rt-VersionKey $_.Name })) {
          $p = _Rt-TrySlot $_rtSlot.Name
          if ($p) {
            $AgentRtPy = $p
            $_rtTraceSource = 'newest'
            $_rtTraceVersion = $_rtSlot.Name
          }
        }
    }
  }
  if ($AgentRtPy) {
    _Rt-WriteBootTrace 'resolver-slot-result' $_rtTraceSource 'resolved' $_rtTraceVersion
  } else {
    _Rt-WriteBootTrace 'resolver-slot-result' 'none' 'miss'
  }
  if ($TraceMode -eq 'ready' -and $AgentRtPy -and $_rtDeferredTrace.Count) {
    try {
      [IO.Directory]::CreateDirectory((Split-Path -Parent $_rtBootTraceLogPath)) | Out-Null
      [IO.File]::AppendAllText(
        $_rtBootTraceLogPath,
        ($_rtDeferredTrace -join [Environment]::NewLine) + [Environment]::NewLine,
        [Text.UTF8Encoding]::new($false)
      )
    } catch {}
  }
}
