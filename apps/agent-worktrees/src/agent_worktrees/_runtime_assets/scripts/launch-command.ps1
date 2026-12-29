# agent-worktrees:startup-manifest-v1
$ErrorActionPreference = 'Stop'

if ($args.Count -ge 1 -and $args[0] -eq '--startup-manifest') {
    $startupStream = $null
    $startupReader = $null
    $startupDocument = $null
    try {
        if ($args.Count -lt 2) { throw 'Missing startup manifest.' }
        $startupStream = [IO.FileStream]::new(
            [string]$args[1], [IO.FileMode]::Open, [IO.FileAccess]::Read,
            [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose
        )
        $startupReader = [IO.StreamReader]::new($startupStream)
        $startupDocument = [System.Text.Json.JsonDocument]::Parse($startupReader.ReadToEnd())
        $startupHandoff = $startupDocument.RootElement
        $startupVersion = $startupHandoff.GetProperty('version')
        $startupWrapper = $startupHandoff.GetProperty('wrapper')
        $startupArgv = $startupHandoff.GetProperty('argv')
        if (
            $startupVersion.ValueKind -ne [System.Text.Json.JsonValueKind]::Number -or
            $startupVersion.GetInt32() -ne 1 -or
            $startupWrapper.ValueKind -ne [System.Text.Json.JsonValueKind]::String -or
            -not [string]::Equals(
                [IO.Path]::GetFullPath($startupWrapper.GetString()),
                [IO.Path]::GetFullPath($PSCommandPath),
                [StringComparison]::OrdinalIgnoreCase
            ) -or
            $startupArgv.ValueKind -ne [System.Text.Json.JsonValueKind]::Array -or
            $startupArgv.GetArrayLength() -eq 0
        ) { throw 'Invalid startup manifest.' }
        $startupValues = [Collections.Generic.List[string]]::new()
        foreach ($startupArgument in $startupArgv.EnumerateArray()) {
            if ($startupArgument.ValueKind -ne [System.Text.Json.JsonValueKind]::String) {
                throw 'Invalid startup argument.'
            }
            $startupValues.Add($startupArgument.GetString())
        }
        # Pane seeding can append an interactive prompt after serialization.
        # Merge appended arguments at the prepared native boundary so a
        # serialized default-setup.ps1 -NativeArgumentsJson envelope stays intact.
        if ($args.Count -gt 2) {
            $appendedStartupArgs = [string[]]$args[2..($args.Count - 1)]
            $unpacked = $startupValues.ToArray()
            $nativeValueOptions = [Collections.Generic.HashSet[string]]::new(
                [string[]]@(
                    '-C', '-i', '--interactive', '-p', '--prompt', '--model', '--reasoning-effort',
                    '--fusion-tier', '--context', '--auto-tier', '--agent', '-n', '--name', '--session-id',
                    '--log-dir', '--extension-sdk-path', '--log-level', '--stream', '--output-format',
                    '--add-dir', '--attachment', '--disable-mcp-server', '--add-github-mcp-toolset',
                    '--add-github-mcp-tool', '--plugin-dir', '--additional-mcp-config', '--mcp-github-auth',
                    '--max-autopilot-continues', '--mode', '--environment-host', '--environment-compute-id',
                    '--dynamic-retrieval', '--enable-mcp-server', '--max-ai-credits', '--usage-output-file'
                ),
                [StringComparer]::Ordinal
            )
            $insertNative = {
                param([string[]]$Arguments, [string[]]$Extra)
                $idx = 0
                while ($idx -lt $Arguments.Count) {
                    $tok = $Arguments[$idx]
                    if ($tok -ceq '--') { break }
                    if ($nativeValueOptions.Contains($tok)) {
                        if ($idx + 1 -ge $Arguments.Count) { throw 'Invalid prepared native option.' }
                        $idx += 2
                    } else {
                        $idx += 1
                    }
                }
                $out = [Collections.Generic.List[string]]::new($Arguments.Count + $Extra.Count)
                for ($j = 0; $j -lt $idx; $j++) { $out.Add($Arguments[$j]) }
                foreach ($item in $Extra) { $out.Add($item) }
                for ($j = $idx; $j -lt $Arguments.Count; $j++) { $out.Add($Arguments[$j]) }
                return ,([string[]]$out.ToArray())
            }
            $mergedStartup = $false
            $setupIdx = -1
            for ($i = 1; $i -lt $unpacked.Count; $i++) {
                if (
                    [string]::Equals($unpacked[$i - 1], '-File', [StringComparison]::OrdinalIgnoreCase) -and
                    [string]::Equals([IO.Path]::GetFileName($unpacked[$i]), 'default-setup.ps1', [StringComparison]::OrdinalIgnoreCase)
                ) {
                    $setupIdx = $i
                    break
                }
            }
            if ($setupIdx -ge 0) {
                for ($k = $setupIdx + 1; $k -lt $unpacked.Count; $k++) {
                    if ([string]::Equals($unpacked[$k], '-NativeArgumentsJson', [StringComparison]::OrdinalIgnoreCase)) {
                        if ($k + 1 -ge $unpacked.Count) { throw 'Missing native argument envelope.' }
                        $envDoc = [System.Text.Json.JsonDocument]::Parse($unpacked[$k + 1])
                        try {
                            if ($envDoc.RootElement.ValueKind -ne [System.Text.Json.JsonValueKind]::Object) {
                                throw 'Invalid native argument envelope.'
                            }
                            $argsProp = $envDoc.RootElement.GetProperty('args')
                            if ($argsProp.ValueKind -ne [System.Text.Json.JsonValueKind]::Array) {
                                throw 'Invalid native argument envelope.'
                            }
                            $nativeList = [Collections.Generic.List[string]]::new()
                            foreach ($el in $argsProp.EnumerateArray()) {
                                if ($el.ValueKind -ne [System.Text.Json.JsonValueKind]::String) {
                                    throw 'Invalid native argument envelope.'
                                }
                                $nativeList.Add($el.GetString())
                            }
                            [string[]]$updated = & $insertNative $nativeList.ToArray() $appendedStartupArgs
                            $ms = [IO.MemoryStream]::new()
                            $writer = [System.Text.Json.Utf8JsonWriter]::new($ms)
                            try {
                                $writer.WriteStartObject()
                                foreach ($prop in $envDoc.RootElement.EnumerateObject()) {
                                    if ($prop.Name -ceq 'args') {
                                        $writer.WritePropertyName('args')
                                        $writer.WriteStartArray()
                                        foreach ($item in $updated) { $writer.WriteStringValue($item) }
                                        $writer.WriteEndArray()
                                    } else {
                                        $prop.WriteTo($writer)
                                    }
                                }
                                $writer.WriteEndObject()
                                $writer.Flush()
                                $unpacked[$k + 1] = [Text.Encoding]::UTF8.GetString($ms.ToArray())
                            } finally {
                                $writer.Dispose()
                                $ms.Dispose()
                            }
                        } finally {
                            $envDoc.Dispose()
                        }
                        $args = $unpacked
                        $mergedStartup = $true
                        break
                    }
                }
            }
            if (-not $mergedStartup) {
                for ($i = 0; $i -lt $unpacked.Count; $i++) {
                    $stem = [IO.Path]::GetFileNameWithoutExtension($unpacked[$i])
                    if (-not (
                        [string]::Equals($stem, 'pwsh', [StringComparison]::OrdinalIgnoreCase) -or
                        [string]::Equals($stem, 'powershell', [StringComparison]::OrdinalIgnoreCase)
                    )) { continue }
                    for ($t = $i + 1; $t -lt ($unpacked.Count - 1); $t++) {
                        if ([string]::Equals($unpacked[$t], '-File', [StringComparison]::OrdinalIgnoreCase)) { break }
                        if (
                            [string]::Equals($unpacked[$t], '-Command', [StringComparison]::OrdinalIgnoreCase) -or
                            [string]::Equals($unpacked[$t], '-c', [StringComparison]::OrdinalIgnoreCase)
                        ) {
                            if ($unpacked[$t + 1].StartsWith('& ')) {
                                $source = $unpacked[$t + 1]
                                $tokenMatches = [regex]::Matches($source, "'((?:[^']|'')*)'")
                                $vals = [Collections.Generic.List[string]]::new()
                                foreach ($m in $tokenMatches) {
                                    $vals.Add(($m.Groups[1].Value -replace "''", "'"))
                                }
                                $rebuilt = '& ' + (($vals | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ' ')
                                if ($vals.Count -eq 0 -or $rebuilt -cne $source) { throw 'Invalid prepared PowerShell invocation.' }
                                $tail = if ($vals.Count -gt 1) { [string[]]$vals.GetRange(1, $vals.Count - 1).ToArray() } else { [string[]]@() }
                                [string[]]$updatedTail = & $insertNative $tail $appendedStartupArgs
                                $all = @($vals[0]) + $updatedTail
                                $unpacked[$t + 1] = '& ' + (($all | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ' ')
                                $args = $unpacked
                                $mergedStartup = $true
                            }
                            break
                        }
                    }
                    if ($mergedStartup) { break }
                }
            }
            if (-not $mergedStartup) {
                $start = 0
                if ($unpacked.Count -gt $start -and $unpacked[$start] -ceq '--recovery') { $start++ }
                if ($unpacked.Count -gt $start -and $unpacked[$start] -ceq '--') { $start++ }
                while ($start -lt $unpacked.Count) {
                    $hostStem = [IO.Path]::GetFileNameWithoutExtension($unpacked[$start])
                    if (-not (
                        [string]::Equals($hostStem, 'pwsh', [StringComparison]::OrdinalIgnoreCase) -or
                        [string]::Equals($hostStem, 'powershell', [StringComparison]::OrdinalIgnoreCase)
                    )) { break }
                    $fileIdx = -1
                    for ($j = $start + 1; $j -lt ($unpacked.Count - 1); $j++) {
                        if ([string]::Equals($unpacked[$j], '-File', [StringComparison]::OrdinalIgnoreCase)) {
                            $fileIdx = $j + 1
                            break
                        }
                        if (
                            [string]::Equals($unpacked[$j], '-Command', [StringComparison]::OrdinalIgnoreCase) -or
                            [string]::Equals($unpacked[$j], '-c', [StringComparison]::OrdinalIgnoreCase)
                        ) { break }
                    }
                    if (
                        $fileIdx -lt 0 -or
                        -not [string]::Equals([IO.Path]::GetFileName($unpacked[$fileIdx]), 'launch-command.ps1', [StringComparison]::OrdinalIgnoreCase)
                    ) { break }
                    $next = $fileIdx + 1
                    if ($next -lt $unpacked.Count -and $unpacked[$next] -ceq '--recovery') { $next++ }
                    if ($next -lt $unpacked.Count -and $unpacked[$next] -ceq '--') {
                        $start = $next + 1
                        continue
                    }
                    break
                }
                if (
                    $start -lt $unpacked.Count -and
                    [string]::Equals([IO.Path]::GetFileNameWithoutExtension($unpacked[$start]), 'copilot', [StringComparison]::OrdinalIgnoreCase)
                ) {
                    $tail = if ($start + 1 -lt $unpacked.Count) { [string[]]$unpacked[($start + 1)..($unpacked.Count - 1)] } else { [string[]]@() }
                    [string[]]$updatedTail = & $insertNative $tail $appendedStartupArgs
                    $args = [string[]](@($unpacked[0..$start]) + $updatedTail)
                } else {
                    foreach ($startupArgument in $appendedStartupArgs) {
                        $startupValues.Add([string]$startupArgument)
                    }
                    $args = $startupValues.ToArray()
                }
            }
        } else {
            $args = $startupValues.ToArray()
        }
    } catch {
        [Console]::Error.WriteLine('ERROR: Could not consume startup argument handoff.')
        exit 3
    } finally {
        if ($startupDocument) { $startupDocument.Dispose() }
        if ($startupReader) { $startupReader.Dispose() }
        if ($startupStream) { $startupStream.Dispose() }
    }
}

$offset = 0
if ($args.Count -gt $offset -and $args[$offset] -eq '--recovery') {
    $offset++
}
if ($args.Count -gt $offset -and $args[$offset] -eq '--') {
    $offset++
}
if ($args.Count -le $offset) {
    [Console]::Error.WriteLine('ERROR: launch-command.ps1 requires a command.')
    exit 2
}

$executable = [string]$args[$offset]
[string[]]$remainingArgs = @()
if ($args.Count -gt ($offset + 1)) {
    $remainingArgs = $args[($offset + 1)..($args.Count - 1)]
}

Get-ChildItem Env:AGENT_WORKTREES_IDENTITY_VAULT_* -ErrorAction SilentlyContinue |
    Remove-Item -ErrorAction SilentlyContinue

$usesDefaultSetup = $false
# The fast path below runs default-setup.ps1 IN THIS HOST PROCESS, so it is
# only behavior-preserving when the requested invocation is actually
# equivalent to this host: the requested executable resolves to the SAME
# binary currently hosting this process -- not merely the same basename.
# An explicit, alternate `pwsh`/`powershell` install (a pinned version, a
# different architecture) must still get exactly that binary, never
# silently run under whatever happens to host launch-command.ps1. The host
# options before `-File` must also be EXACTLY the fixed `-NoProfile
# -NoLogo` pair this wrapper's own host was itself started with (not
# merely a subset -- this process already has no profile loaded, so a
# requested child that OMITS -NoProfile, signaling the caller actually
# wants one loaded, must not be silently coerced into this already-
# profile-less host; any other unrecognized option, e.g.
# -ExecutionPolicy/-WindowStyle/-Mta/-Sta, would otherwise be silently
# dropped instead of applied). AND the resolved script is genuinely THIS
# plugin's own canonical default-setup.ps1 -- not merely a same-named
# file. A repo's authoritative launch template can point at its OWN
# custom script that merely happens to share the 'default-setup.ps1'
# basename; dot-sourcing isn't generally equivalent to `pwsh -File` for
# arbitrary script content (e.g. $MyInvocation.InvocationName and
# top-level `return` semantics differ), so only this plugin's own,
# known-compatible script qualifies. Anything else falls through to the
# original spawn-and-wait, which honors the requested executable/
# options/script exactly as before.
$ownDefaultSetupScript = Join-Path $PSScriptRoot 'default-setup.ps1'
# This whole optimization is Windows-specific (copilot-extensions#5579): on
# POSIX, Python's own launch layer already uses a real os.execvp (no extra
# process at all), so there is nothing to collapse here, and binary-path
# identity resolution below (Process.MainModule.FileName vs Get-Command)
# has been observed to disagree on Linux even for the SAME nominal `pwsh`
# (e.g. a symlink resolving differently), which would silently -- and
# harmlessly, since it only ever degrades to the pre-existing
# spawn-and-wait -- skip the optimization there anyway. Gate on Windows
# explicitly rather than relying on that incidental mismatch. `$IsWindows`
# does not exist in Windows PowerShell 5.1 (Desktop edition, always
# Windows), only in PowerShell 7+ (Core, cross-platform).
$onWindows = ($PSVersionTable.PSEdition -eq 'Desktop') -or $IsWindows
$currentHostExecutablePath = $null
if ($onWindows) {
    try {
        $currentHostExecutablePath = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    } catch { }
    $requestedExecutablePath = $null
    try {
        if ([IO.Path]::IsPathRooted($executable)) {
            $requestedExecutablePath = [IO.Path]::GetFullPath($executable)
        } else {
            $resolvedCommand = Get-Command $executable -CommandType Application -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($resolvedCommand) { $requestedExecutablePath = $resolvedCommand.Source }
        }
    } catch { }
    $isCurrentHostExecutable = (
        $currentHostExecutablePath -and $requestedExecutablePath -and
        [string]::Equals($requestedExecutablePath, $currentHostExecutablePath, [StringComparison]::OrdinalIgnoreCase)
    )
    if ($isCurrentHostExecutable) {
        for ($index = 0; $index -lt ($remainingArgs.Count - 1); $index++) {
            if (
                [string]::Equals(
                    $remainingArgs[$index],
                    '-File',
                    [StringComparison]::OrdinalIgnoreCase
                )
            ) {
                $requestedScript = $remainingArgs[$index + 1]
                $isOwnScript = $false
                try {
                    $isOwnScript = [string]::Equals(
                        [IO.Path]::GetFullPath($requestedScript),
                        [IO.Path]::GetFullPath($ownDefaultSetupScript),
                        [StringComparison]::OrdinalIgnoreCase
                    )
                } catch { }
                if ($isOwnScript) {
                    $precedingHostOptions = if ($index -gt 0) { $remainingArgs[0..($index - 1)] } else { @() }
                    $hasNoProfile = @($precedingHostOptions | Where-Object {
                        [string]::Equals($_, '-NoProfile', [StringComparison]::OrdinalIgnoreCase)
                    }).Count -eq 1
                    $hasNoLogo = @($precedingHostOptions | Where-Object {
                        [string]::Equals($_, '-NoLogo', [StringComparison]::OrdinalIgnoreCase)
                    }).Count -eq 1
                    $exactlyInertOptions = $hasNoProfile -and $hasNoLogo -and $precedingHostOptions.Count -eq 2
                    if ($exactlyInertOptions) {
                        $usesDefaultSetup = $true
                    }
                }
                break
            }
        }
    }
}
if ($usesDefaultSetup) {
    # Collapse the common session-launch path (copilot-extensions#5579):
    # dot-source default-setup.ps1 directly in THIS process instead of
    # relaunching it in a brand-new pwsh.exe. Same interpreter, same working
    # directory, same environment -- this script has nothing left to do
    # afterward anyway, so default-setup.ps1's own top-level `exit` calls
    # terminating this host process is exactly the desired final behavior.
    # Windows has no real exec(), but dot-sourcing a script achieves the
    # equivalent (no new process, no new console) without changing what
    # default-setup.ps1 itself does. `$index` is the `-File` token found by
    # the detection loop above; the script path follows it directly, and
    # everything after that path is the script's own argument list (pwsh's
    # `-File` consumes the rest of argv as script args, never further host
    # flags).
    $defaultSetupScript = $remainingArgs[$index + 1]
    $defaultSetupArgs = @()
    if ($remainingArgs.Count -gt ($index + 2)) {
        $defaultSetupArgs = $remainingArgs[($index + 2)..($remainingArgs.Count - 1)]
    }

    # A plain array splat (`@defaultSetupArgs`) binds PowerShell parameters
    # POSITIONALLY ONLY (see about_Splatting) -- it does NOT re-parse a
    # '-Machine' element as a named-parameter token the way a native exe's
    # reconstructed command line, or a literal `-Machine value` typed in
    # source, does. That silently mis-binds default-setup.ps1's own named
    # parameters (confirmed: `-Machine testbox` ends up with $Machine ==
    # '-Machine'). Re-parse the forwarded tokens the same way the PowerShell
    # parser would: build a textual command line, quoting every token except
    # genuine single-dash flag names (so they're recognized as parameter
    # syntax, exactly like typing them literally), then compile and
    # dot-source that as a script block -- still zero new processes, and
    # with no coupling to default-setup.ps1's current parameter names.
    function ConvertTo-ForwardableToken([string]$Token) {
        if ($Token -match '^-[A-Za-z][\w-]*$') { return $Token }
        return "'" + ($Token -replace "'", "''") + "'"
    }
    $forwardedTokens = @(ConvertTo-ForwardableToken $defaultSetupScript)
    $forwardedTokens += $defaultSetupArgs | ForEach-Object { ConvertTo-ForwardableToken $_ }
    $forwardedCommandLine = ". " + ($forwardedTokens -join ' ')
    . ([scriptblock]::Create($forwardedCommandLine))
    exit $LASTEXITCODE
}

# Stage 3 (copilot_invoked): the config-driven launch-template and legacy
# tools/setup/setup.ps1 paths never reach default-setup.ps1's own precise
# exec-point emitter, so this wrapper -- the one seam EVERY resolved
# command passes through -- emits a coarser "attempted" mark for them
# instead (best-effort/detached; distinct from the confirmed event
# default-setup.ps1 emits for its own path).
try {
    $awPy = $null
    # Honor a contextual/cell launch's validated runtime root before the
    # legacy per-user fallback (same precedence as default-setup.ps1 /
    # launch-session.ps1).
    $runtimeRoot = if ($env:AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT) {
        $env:AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT
    } elseif ($env:AGENT_RT_ROOT) {
        $env:AGENT_RT_ROOT
    } else {
        $_fpH = @(
            (Join-Path $PSScriptRoot 'footprint-paths.ps1'),
            (Join-Path $PSScriptRoot '..\bin\footprint-paths.ps1')
        ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        if ($_fpH) {
            . $_fpH
            Resolve-CopilotExtensionRoot -Name 'agent-worktrees'
        } else {
            $_fpSel = Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'install-footprint'
            $_fpNew = $false
            if (Test-Path -LiteralPath $_fpSel -PathType Leaf) {
                try {
                    $_fpItem = Get-Item -LiteralPath $_fpSel -Force -ErrorAction Stop
                    if (-not ($_fpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $_fpItem.Length -le 64) {
                        $_fs = [IO.File]::Open($_fpSel, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                        try {
                            $_buf = New-Object byte[] 65; $_read = 0
                            while ($_read -lt $_buf.Length) {
                                $_n = $_fs.Read($_buf, $_read, $_buf.Length - $_read); if ($_n -eq 0) { break }; $_read += $_n
                            }
                        } finally { $_fs.Dispose() }
                        if ($_read -le 64) {
                            $_fpNew = ((New-Object Text.UTF8Encoding($false, $true)).GetString($_buf, 0, $_read) -cmatch '^new(?:\r?\n)?\z')
                        }
                    }
                } catch { }
            }
            if ($_fpNew) {
                Join-Path $env:USERPROFILE '.copilot-extensions\apps\agent-worktrees'
            } else {
                Join-Path $env:USERPROFILE '.agent-worktrees' # footprint-path: allow standalone-fallback
            }
        }
    }
    $resolver = Join-Path $runtimeRoot 'bin\resolve-runtime.ps1'
    if (Test-Path -LiteralPath $resolver) {
        $_prevRt = $env:AGENT_RT_ROOT
        try { $env:AGENT_RT_ROOT = $runtimeRoot; . $resolver; $awPy = $AwPy } finally {
            if ($null -eq $_prevRt) { Remove-Item Env:AGENT_RT_ROOT -ErrorAction SilentlyContinue } else { $env:AGENT_RT_ROOT = $_prevRt }
        }
    }
    if ($awPy -and (Test-Path -LiteralPath $awPy)) {
        $wtId = & $awPy -I -m agent_worktrees get worktree-id 2>$null
        if ($wtId) {
            Start-Process -FilePath 'conhost.exe' -ArgumentList (@('--headless', "`"$awPy`"",
                '-I', '-m', 'agent_worktrees', 'activity-log', 'copilot_invocation_attempted',
                '--worktree-id', $wtId, '--source', 'launcher')) `
                -WindowStyle Hidden -ErrorAction Stop | Out-Null
        }
    }
} catch { }

& $executable @remainingArgs
exit $LASTEXITCODE
