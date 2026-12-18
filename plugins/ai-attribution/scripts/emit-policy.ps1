# Emit the ai-attribution ambient policy for the session-start repository.

$ErrorActionPreference = 'SilentlyContinue'
$script:PluginVersion = '0.1.0-dev16' # fallback; Invoke-Policy prefers plugin.json's own version
$script:MaxPayloadBytes = 65536
$script:MaxConfigBytes = 65536
$script:MaxConfigLines = 200
$script:MaxCustomDirsLength = 65536
$script:MaxCustomDirsEntries = 128
$script:MaxJsonDepth = 64
$script:Disclosure = 'third-party'
$script:OwnedAccounts = @()
$script:InternalHosts = @()
$script:ContributionGuides = @()
$script:RepoRoot = ''
$script:IsWindowsPlatform = $env:OS -eq 'Windows_NT'

function Write-Diagnostic([string] $Message) {
    [Console]::Error.WriteLine("[ai-attribution] $Message")
}

function Emit-Empty {
    [Console]::Out.Write('{}')
    exit 0
}

function Test-Host([string] $Value) {
    if ($Value.Length -lt 1 -or $Value.Length -gt 253 -or $Value -cnotmatch '^[A-Za-z0-9.-]+$') {
        return $false
    }
    foreach ($Label in $Value.Split('.')) {
        if ($Label.Length -lt 1 -or $Label.Length -gt 63 -or
            $Label -cnotmatch '^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$') {
            return $false
        }
    }
    return $true
}

function Test-Owner([string] $Value) {
    return $Value -cmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
}

function Test-Account([string] $Value) {
    $Parts = $Value.Split('/')
    return $Parts.Count -eq 2 -and (Test-Host $Parts[0]) -and (Test-Owner $Parts[1])
}

function Test-AbsolutePath([string] $Value) {
    if ($script:IsWindowsPlatform) {
        return $Value -cmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)'
    }
    return $Value.StartsWith('/')
}

function Test-PathContainsReparsePoint([string] $Path) {
    try {
        $Full = [IO.Path]::GetFullPath($Path)
        $Root = [IO.Path]::GetPathRoot($Full)
        $Current = $Root
        $Remainder = $Full.Substring($Root.Length)
        foreach ($Segment in ($Remainder -split '[\\/]')) {
            if (-not $Segment) { continue }
            $Current = Join-Path $Current $Segment
            if (Test-Path -LiteralPath $Current) {
                $Item = Get-Item -LiteralPath $Current -Force -ErrorAction Stop
                if (($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    return $true
                }
            }
        }
        return $false
    } catch {
        return $true
    }
}

# Read the authoritative version from this plugin's own plugin.json, rather
# than a hardcoded literal here, so the embedded `[owner: ai-attribution@...]`
# marker tracks the version the release-promotion tooling actually bumps
# (plugin.json, the marketplace entry, and projection owner tags) without
# needing its own, easily-forgotten bump step. Bounded and reparse-point-safe
# to match this hook's dependency-free, defensive-parsing style; the caller
# falls back to the compiled-in literal on any unreadable/malformed manifest.
function Get-PluginManifestVersion([string] $ManifestPath) {
    try {
        if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) { return '' }
        if (Test-PathContainsReparsePoint $ManifestPath) { return '' }
        $File = Get-Item -LiteralPath $ManifestPath -Force -ErrorAction Stop
        if ($File.Length -gt 4096) { return '' }
        $Raw = [IO.File]::ReadAllText($ManifestPath, [Text.Encoding]::UTF8)
        if ($Raw -match '"version"\s*:\s*"([0-9]+\.[0-9]+\.[0-9]+(?:-dev[0-9]+)?)"') {
            return $Matches[1]
        }
        return ''
    } catch {
        return ''
    }
}

function Test-ContributionGuide([string] $Value) {
    if ($Value.Length -gt 160 -or $Value -cnotmatch '^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$') {
        return $false
    }
    $CurrentPath = $script:RepoRoot
    foreach ($Segment in $Value.Split('/')) {
        if ($Segment -eq '.' -or $Segment -eq '..') { return $false }
        $CurrentPath = Join-Path $CurrentPath $Segment
        if (Test-PathContainsReparsePoint $CurrentPath) { return $false }
    }
    $GuidePath = Join-Path $script:RepoRoot $Value
    return Test-Path -LiteralPath $GuidePath -PathType Leaf
}

function Read-PolicyConfig([string] $Path, [string] $Authority) {
    if (-not (Test-Path -LiteralPath $Path) -and -not (Test-PathContainsReparsePoint $Path)) { return }
    if ((Test-PathContainsReparsePoint $Path) -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        Write-Diagnostic 'could not safely read config; safe defaults remain active'
        return
    }

    try {
        $File = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if ($File.Length -gt $script:MaxConfigBytes) {
            Write-Diagnostic 'config exceeds the 65536-byte limit; safe defaults remain active'
            return
        }
        $Stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        try {
            $Buffer = New-Object byte[] ($script:MaxPayloadBytes + 1)
            $Count = 0
            while ($Count -lt $Buffer.Length) {
                $Read = $Stream.Read($Buffer, $Count, $Buffer.Length - $Count)
                if ($Read -eq 0) { break }
                $Count += $Read
            }
        } finally {
            $Stream.Dispose()
        }
        if ($Count -gt $script:MaxConfigBytes) {
            Write-Diagnostic 'config exceeds the 65536-byte limit; safe defaults remain active'
            return
        }
        $Utf8 = New-Object Text.UTF8Encoding($false, $true)
        try {
            $Content = $Utf8.GetString($Buffer, 0, $Count)
        } catch {
            Write-Diagnostic 'config is not valid UTF-8; safe defaults remain active'
            return
        }
        if ($Content.Contains([char]0)) {
            Write-Diagnostic 'config contains NUL; safe defaults remain active'
            return
        }
        $Lines = $Content -split '\r\n|\n|\r'
        $LineCount = ([regex]::Matches($Content, '\r\n|\n|\r')).Count
        if ($Content.Length -gt 0 -and
            -not ($Content.EndsWith("`r") -or $Content.EndsWith("`n"))) {
            $LineCount += 1
        }
    } catch {
        Write-Diagnostic 'could not safely read config; safe defaults remain active'
        return
    }
    if ($LineCount -gt $script:MaxConfigLines) {
        Write-Diagnostic 'config exceeds the 200-line limit; safe defaults remain active'
        return
    }

    foreach ($Raw in $Lines) {
        $Line = $Raw.Trim()
        if (-not $Line -or $Line.StartsWith('#')) { continue }
        $Equals = $Line.IndexOf('=')
        if ($Equals -lt 0) {
            Write-Diagnostic 'ignored malformed line (expected key=value)'
            continue
        }
        $Key = $Line.Substring(0, $Equals).Trim()
        $Value = $Line.Substring($Equals + 1).Trim()
        if (-not $Key -or -not $Value) {
            Write-Diagnostic 'ignored malformed line (key and value are required)'
            continue
        }

        switch -CaseSensitive ($Key) {
            'disclosure' {
                if ($Authority -ceq 'repo') {
                    Write-Diagnostic "ignored non-repo-delegable key 'disclosure'"
                } elseif ($Value -ceq 'always') {
                    $script:Disclosure = 'always'
                } elseif ($Value -ceq 'third-party') {
                    if ($script:Disclosure -ceq 'always') {
                        Write-Diagnostic 'ignored disclosure=third-party because earlier policy requires always'
                    }
                } else {
                    Write-Diagnostic 'ignored invalid disclosure value'
                }
            }
            'owned_account' {
                if ($Authority -ceq 'repo') {
                    Write-Diagnostic "ignored non-repo-delegable key 'owned_account'"
                } elseif (Test-Account $Value) {
                    $script:OwnedAccounts += $Value
                } else {
                    Write-Diagnostic 'ignored invalid owned_account value'
                }
            }
            'internal_host' {
                if ($Authority -ceq 'repo') {
                    Write-Diagnostic "ignored non-repo-delegable key 'internal_host'"
                } elseif (Test-Host $Value) {
                    $script:InternalHosts += $Value
                } else {
                    Write-Diagnostic 'ignored invalid internal_host value'
                }
            }
            'contribution_guide' {
                if ($Authority -cne 'repo') {
                    Write-Diagnostic "ignored repo-only key 'contribution_guide'"
                } elseif (-not (Test-ContributionGuide $Value)) {
                    Write-Diagnostic 'ignored invalid contribution_guide path'
                } elseif ($script:ContributionGuides.Count -ge 4) {
                    Write-Diagnostic 'ignored contribution_guide beyond the four-entry limit'
                } else {
                    $script:ContributionGuides += $Value
                }
            }
            default {
                Write-Diagnostic 'ignored unknown config key'
            }
        }
    }
}

function Get-CurrentBranch([string] $RepositoryRoot) {
    $Branch = (& git -C $RepositoryRoot symbolic-ref --quiet --short HEAD 2>$null | Select-Object -First 1)
    return $Branch
}

function Get-GitConfigValue([string] $RepositoryRoot, [string] $Key) {
    return (& git -C $RepositoryRoot config --get $Key 2>$null | Select-Object -First 1)
}

function Get-RemoteName([string] $RepositoryRoot) {
    # Mirror git's OWN effective-push-remote resolution order -- `origin` is
    # only the last-resort fallback, not the authoritative push target. A
    # triangular workflow (fetch from one remote, push to another via
    # branch.<name>.pushRemote or the repo-wide remote.pushDefault) means
    # origin can be configured internal while a real `git push` on this
    # branch actually publishes somewhere else entirely.
    $Branch = Get-CurrentBranch $RepositoryRoot
    if ($Branch) {
        $PushRemote = Get-GitConfigValue $RepositoryRoot "branch.$Branch.pushRemote"
        if ($PushRemote) { return $PushRemote }
    }
    $PushDefault = Get-GitConfigValue $RepositoryRoot 'remote.pushDefault'
    if ($PushDefault) { return $PushDefault }
    if ($Branch) {
        $BranchRemote = Get-GitConfigValue $RepositoryRoot "branch.$Branch.remote"
        if ($BranchRemote) { return $BranchRemote }
    }
    & git -C $RepositoryRoot remote get-url origin 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { return 'origin' }
    # Fail closed, not guess: without a configured push remote, push
    # default, branch tracking, or origin, plain `git push` itself has no
    # configured destination and refuses to run -- it does not auto-select
    # a sole remaining remote. Leaving this unresolved means the
    # internal_host exemption cannot apply (safe default: require
    # disclosure); per operator policy, an unresolved/ambiguous remote is
    # never treated as a safe path to waive it.
    return ''
}

function Get-RemoteUrl([string] $RepositoryRoot) {
    # Resolve the PUSH target, not the fetch source: a remote with a
    # separate pushurl configured (e.g. an internal fetch mirror of an
    # externally-hosted repo) must be classified by where contributions
    # actually get published. `git remote get-url --push` already falls
    # back to the fetch URL when no explicit pushurl is configured.
    $Name = Get-RemoteName $RepositoryRoot
    if (-not $Name) { return '' }
    return (& git -C $RepositoryRoot remote get-url --push $Name 2>$null | Select-Object -First 1)
}

function Get-RemotePushUrlsAll([string] $RepositoryRoot, [string] $Name) {
    return (& git -C $RepositoryRoot remote get-url --push --all $Name 2>$null)
}

function Test-InternalHostForEveryPushUrl([string] $RepositoryRoot) {
    # A remote can mirror to several push destinations at once (`git remote
    # set-url --add --push`). The internal_host exemption must never apply
    # unless EVERY effective push target is configured internal -- one
    # external destination among several means content can still reach a
    # non-internal host, and the blanket exemption would silently suppress
    # disclosure there.
    $Name = Get-RemoteName $RepositoryRoot
    if (-not $Name) { return $false }
    $Urls = Get-RemotePushUrlsAll $RepositoryRoot $Name
    $Found = $false
    foreach ($Url in $Urls) {
        if (-not $Url) { continue }
        $Found = $true
        $UrlHost = Get-RemoteHostOf $Url
        if (-not (Test-InternalHost $UrlHost)) { return $false }
    }
    return $Found
}

function Get-RemoteHostOf([string] $Url) {
    if (-not $Url) { return '' }
    $HostName = ''
    if ($Url -match '^[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@]+@)?([^/]+)/(.*)$') {
        $HostName = $Matches[1]
        $ColonIndex = $HostName.IndexOf(':')
        if ($ColonIndex -ge 0) { $HostName = $HostName.Substring(0, $ColonIndex) }
    } elseif ($Url -match '^[^@]+@([^:]+):(.*)$') {
        $HostName = $Matches[1]
    } elseif ($Url -match '^[A-Za-z]:[\\/]') {
        # Windows local drive path (e.g. C:\repo or C:/repo), not an scp-style remote.
        return ''
    } elseif ($Url -match '^([^/\\@:]+):(.*)$') {
        # scp-like syntax with an optional user: host:path (no explicit user@).
        $HostName = $Matches[1]
    } else {
        return ''
    }
    if (-not (Test-Host $HostName)) { return '' }
    return $HostName.ToLowerInvariant()
}

function Get-RemoteAccount([string] $RepositoryRoot) {
    $Url = Get-RemoteUrl $RepositoryRoot
    if (-not $Url) { return '' }

    $HostName = ''
    $Path = ''
    if ($Url -match '^[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@]+@)?([^/]+)/(.*)$') {
        $HostName = $Matches[1]
        $ColonIndex = $HostName.IndexOf(':')
        if ($ColonIndex -ge 0) { $HostName = $HostName.Substring(0, $ColonIndex) }
        $Path = $Matches[2]
    } elseif ($Url -match '^[^@]+@([^:]+):(.*)$') {
        $HostName = $Matches[1]
        $Path = $Matches[2]
    } elseif ($Url -match '^[A-Za-z]:[\\/]') {
        # Windows local drive path (e.g. C:\repo or C:/repo), not an scp-style remote.
        return ''
    } elseif ($Url -match '^([^/\\@:]+):(.*)$') {
        # scp-like syntax with an optional user: host:path (no explicit user@).
        $HostName = $Matches[1]
        $Path = $Matches[2]
    } else {
        return ''
    }
    $Path = $Path.TrimStart('/')
    if (-not $Path.Contains('/')) { return '' }
    $Owner = $Path.Split('/')[0]
    if (-not (Test-Host $HostName) -or -not (Test-Owner $Owner)) {
        Write-Diagnostic 'remote host or owner is invalid; ownership remains unresolved'
        return ''
    }
    return $HostName.ToLowerInvariant() + '/' + $Owner
}

function Test-OwnedAccount([string] $Candidate) {
    foreach ($Account in $script:OwnedAccounts) {
        if ($Candidate.Equals($Account, [StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Test-InternalHost([string] $Candidate) {
    if ([string]::IsNullOrEmpty($Candidate)) { return $false }
    foreach ($HostEntry in $script:InternalHosts) {
        if ($Candidate.Equals($HostEntry, [StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function ConvertTo-JsonString([string] $Value) {
    $Builder = New-Object Text.StringBuilder
    foreach ($Character in $Value.ToCharArray()) {
        $Code = [int][char]$Character
        if ($Code -eq 34) {
            [void]$Builder.Append('\"')
        } elseif ($Code -eq 92) {
            [void]$Builder.Append('\\')
        } elseif ($Code -eq 8) {
            [void]$Builder.Append('\b')
        } elseif ($Code -eq 9) {
            [void]$Builder.Append('\t')
        } elseif ($Code -eq 10) {
            [void]$Builder.Append('\n')
        } elseif ($Code -eq 12) {
            [void]$Builder.Append('\f')
        } elseif ($Code -eq 13) {
            [void]$Builder.Append('\r')
        } elseif ($Code -lt 32) {
            [void]$Builder.Append(('\u{0:x4}' -f $Code))
        } else {
            [void]$Builder.Append($Character)
        }
    }
    return $Builder.ToString()
}

function Resolve-ConfigDirectory([string] $Configured) {
    $Value = $Configured.Trim()
    if ($Value -eq '~') {
        $Value = $HOME
    } elseif ($Value.StartsWith('~/') -or $Value.StartsWith('~\')) {
        $Value = Join-Path $HOME $Value.Substring(2)
    }
    if (-not (Test-AbsolutePath $Value)) { return '' }
    try {
        $Full = [IO.Path]::GetFullPath($Value)
        if (Test-PathContainsReparsePoint $Full) { return '' }
        $Resolved = (Resolve-Path -LiteralPath $Full -ErrorAction Stop).ProviderPath
        if (-not (Test-Path -LiteralPath $Resolved -PathType Container)) { return '' }
        return [IO.Path]::GetFullPath($Resolved)
    } catch {
        return ''
    }
}

function Test-PayloadLexicalSafety([string] $PayloadText) {
    $Depth = 0
    $CwdCount = 0
    for ($Index = 0; $Index -lt $PayloadText.Length; $Index++) {
        $Character = $PayloadText[$Index]
        if ($Character -eq [char]0) { return $false }
        if ($Character -eq '"') {
            $StringDepth = $Depth
            $Builder = New-Object Text.StringBuilder
            $Closed = $false
            for ($Index += 1; $Index -lt $PayloadText.Length; $Index++) {
                $Character = $PayloadText[$Index]
                if ($Character -eq [char]0 -or [int]$Character -lt 32) {
                    return $false
                }
                if ($Character -eq '"') {
                    $Closed = $true
                    break
                }
                if ($Character -ne '\') {
                    [void]$Builder.Append($Character)
                    continue
                }
                $Index += 1
                if ($Index -ge $PayloadText.Length) { return $false }
                $Escape = $PayloadText[$Index]
                if ($Escape -eq 'u') {
                    if ($Index + 4 -ge $PayloadText.Length) { return $false }
                    $Hex = $PayloadText.Substring($Index + 1, 4)
                    if ($Hex -cnotmatch '^[0-9A-Fa-f]{4}$') { return $false }
                    $Code = [Convert]::ToInt32($Hex, 16)
                    if ($Code -eq 0) { return $false }
                    [void]$Builder.Append([char]$Code)
                    $Index += 4
                } else {
                    [void]$Builder.Append($Escape)
                }
            }
            if (-not $Closed) { return $false }
            $Lookahead = $Index + 1
            while ($Lookahead -lt $PayloadText.Length -and
                [char]::IsWhiteSpace($PayloadText[$Lookahead])) {
                $Lookahead += 1
            }
            if ($StringDepth -eq 1 -and
                $Lookahead -lt $PayloadText.Length -and
                $PayloadText[$Lookahead] -eq ':' -and
                $Builder.ToString() -ceq 'cwd') {
                $CwdCount += 1
                if ($CwdCount -gt 1) { return $false }
            }
            continue
        }
        if ($Character -eq '{' -or $Character -eq '[') {
            $Depth += 1
            if ($Depth -gt $script:MaxJsonDepth) { return $false }
        } elseif ($Character -eq '}' -or $Character -eq ']') {
            $Depth -= 1
            if ($Depth -lt 0) { return $false }
        }
    }
    return $true
}

function Test-PathAtOrBelow([string] $Candidate, [string] $Root) {
    $Comparison = if ($script:IsWindowsPlatform) {
        [StringComparison]::OrdinalIgnoreCase
    } else {
        [StringComparison]::Ordinal
    }
    if ($Candidate.Equals($Root, $Comparison)) { return $true }
    $Prefix = $Root.TrimEnd([char[]]@('\', '/')) + [IO.Path]::DirectorySeparatorChar
    return $Candidate.StartsWith($Prefix, $Comparison)
}

function Read-CustomInstructionConfigs {
    $RawDirectories = [string]$env:COPILOT_CUSTOM_INSTRUCTIONS_DIRS
    if ($RawDirectories.Length -gt $script:MaxCustomDirsLength) {
        Write-Diagnostic 'ignored custom instruction directories beyond the 65536-character limit'
        return
    }
    $SeparatorPattern = '[,' + [Regex]::Escape([string][IO.Path]::PathSeparator) + ']'
    $ConfiguredDirectories = @($RawDirectories -split $SeparatorPattern)
    if ($ConfiguredDirectories.Count -gt $script:MaxCustomDirsEntries) {
        Write-Diagnostic 'ignored custom instruction directories beyond the 128-entry limit'
        return
    }
    foreach ($ConfiguredDir in $ConfiguredDirectories) {
        if (-not $ConfiguredDir.Trim()) { continue }
        $ResolvedDir = Resolve-ConfigDirectory $ConfiguredDir
        if (-not $ResolvedDir) {
            Write-Diagnostic 'ignored unresolved or reparse-point custom instruction directory'
        } elseif (Test-PathAtOrBelow $ResolvedDir $script:RepoRoot) {
            Write-Diagnostic 'ignored custom instruction directory at or beneath the session-start repository'
        } else {
            Read-PolicyConfig (Join-Path $ResolvedDir 'ai-attribution.conf') 'operator'
        }
    }
}

function Read-OperatorConfig(
    [string] $ConfiguredDirectory,
    [string] $RelativePath
) {
    $ResolvedDirectory = Resolve-ConfigDirectory $ConfiguredDirectory
    if (-not $ResolvedDirectory) { return }
    if (Test-PathAtOrBelow $ResolvedDirectory $script:RepoRoot) {
        Write-Diagnostic 'ignored operator config path at or beneath the session-start repository'
        return
    }
    Read-PolicyConfig (Join-Path $ResolvedDirectory $RelativePath) 'operator'
}

# Leaf-only presence: a file, or a link (even a dangling one) at the path.
function Test-ConfigPresent([string] $Path) {
    if (Test-Path -LiteralPath $Path) { return $true }
    try {
        $Attributes = [int](New-Object IO.FileInfo $Path).Attributes
        if ($Attributes -eq -1) { return $false }
        return ($Attributes -band [int][IO.FileAttributes]::ReparsePoint) -ne 0
    } catch {
        return $false
    }
}

# The repository config lives under .copilot-extensions/; the retired
# .github/ location is still read, with a deprecation diagnostic, only when the
# canonical file is absent. A present but unsafe canonical file never falls
# back to the legacy one.
function Read-RepoConfig {
    $Canonical = Join-Path $script:RepoRoot '.copilot-extensions/ai-attribution/config.conf'
    $Legacy = Join-Path $script:RepoRoot '.github/ai-attribution.conf'
    if (Test-ConfigPresent $Canonical) {
        Read-PolicyConfig $Canonical 'repo'
    } elseif (Test-ConfigPresent $Legacy) {
        Write-Diagnostic 'deprecated .github/ai-attribution.conf; move it to .copilot-extensions/ai-attribution/config.conf'
        Read-PolicyConfig $Legacy 'repo'
    }
}

function Invoke-Policy {
    try {
        if ($PSScriptRoot) {
            $PluginRoot = Split-Path -Parent $PSScriptRoot
            $ManifestVersion = Get-PluginManifestVersion (Join-Path $PluginRoot 'plugin.json')
            if ($ManifestVersion) { $script:PluginVersion = $ManifestVersion }
        }
    } catch {
        # Keep the compiled-in fallback version on any resolution failure.
    }
    try {
        $Stream = [Console]::OpenStandardInput()
        $Buffer = New-Object byte[] ($script:MaxConfigBytes + 1)
        $Count = 0
        while ($Count -lt $Buffer.Length) {
            $Read = $Stream.Read($Buffer, $Count, $Buffer.Length - $Count)
            if ($Read -eq 0) { break }
            $Count += $Read
        }
        if ($Count -gt $script:MaxPayloadBytes) { throw 'oversized payload' }
        $Utf8 = New-Object Text.UTF8Encoding($false, $true)
        $PayloadText = $Utf8.GetString($Buffer, 0, $Count)
        if ($PayloadText.Length -gt $script:MaxPayloadBytes -or
            -not (Test-PayloadLexicalSafety $PayloadText)) {
            throw 'oversized or nul payload'
        }
        if (-not $PayloadText.Trim()) { throw 'missing payload' }
        $Payload = $PayloadText | ConvertFrom-Json -ErrorAction Stop
        if ($Payload -isnot [pscustomobject] -or
            -not ($Payload.PSObject.Properties.Name -ccontains 'cwd') -or
            $Payload.cwd -isnot [string] -or
            -not $Payload.cwd) {
            throw 'missing cwd'
        }
        if ($Payload.cwd.Contains([char]0) -or
            $Payload.cwd.Contains("`r") -or
            $Payload.cwd.Contains("`n")) {
            throw 'invalid cwd control'
        }
        if (-not (Test-AbsolutePath $Payload.cwd)) {
            throw 'relative cwd'
        }
        $PayloadCwd = [IO.Path]::GetFullPath(
            (Resolve-Path -LiteralPath $Payload.cwd -ErrorAction Stop).ProviderPath
        )
        if (-not (Test-Path -LiteralPath $PayloadCwd -PathType Container)) {
            throw 'cwd is not a directory'
        }
    } catch {
        Write-Diagnostic 'missing or malformed sessionStart payload; no policy context emitted'
        Emit-Empty
    }

    $RawRepoRoot = (& git -C $PayloadCwd rev-parse --show-toplevel 2>$null | Select-Object -First 1)
    if (-not $RawRepoRoot) { Emit-Empty }
    try {
        $script:RepoRoot = [IO.Path]::GetFullPath(
            (Resolve-Path -LiteralPath $RawRepoRoot -ErrorAction Stop).ProviderPath
        )
    } catch {
        Emit-Empty
    }

    Read-OperatorConfig (Join-Path $HOME '.copilot') 'ai-attribution.conf'
    if ($env:XDG_CONFIG_HOME) {
        $ConfigHome = $env:XDG_CONFIG_HOME
    } elseif ($script:IsWindowsPlatform -and $env:APPDATA) {
        $ConfigHome = $env:APPDATA
    } else {
        $ConfigHome = Join-Path $HOME '.config'
    }
    Read-OperatorConfig (Join-Path $ConfigHome 'ai-attribution') 'config.conf'

    if ($env:COPILOT_CUSTOM_INSTRUCTIONS_DIRS) {
        Read-CustomInstructionConfigs
    }

    Read-RepoConfig

    $Kernel = "[owner: ai-attribution@$script:PluginVersion] Before publishing, determine the audience of this specific contribution and the repository's host. "

    $Account = Get-RemoteAccount $script:RepoRoot
    if ($script:Disclosure -eq 'always') {
        $Kernel += 'Operator policy requires a prominent one-line italicized AI-assistance disclosure at the top of every contribution, including a self-authored one or an internal host. '
    } elseif (Test-InternalHostForEveryPushUrl $script:RepoRoot) {
        $Kernel += "This repository's resolved Git push host is configured as operator-only (internal_host), so disclosure is not required for a contribution that actually publishes there, regardless of who authored what it responds to. This hint describes only the local push destination: a fork or triangular workflow can open a PR, issue, review, or comment against a different, external host even when its branch pushes here -- before relying on this exemption, confirm the surface you are about to publish to (the PR/issue/comment's own host) is this same internal host, and disclose if it is not. "
    } else {
        $Kernel += "Disclosure turns on who this specific contribution addresses, not on who owns the repository: a self-authored PR/issue with no other party's content or participation yet, or an inline reply to an automated review bot's own comment thread (not a PR-level review/verdict), may omit disclosure; everything else -- a comment, reply, review, or verdict on a PR, issue, or thread another party authored or participates in, including one that also engages with bot findings -- requires a prominent one-line italicized AI-assistance disclosure at the top, in every repository, public or private, including one the operator owns. "
    }
    $Kernel += 'Every public artifact must remain persona-neutral, use first-person singular and target-repo conventions, and be scrubbed of private/internal identifiers, credentials, paths, hosts, accounts, private record IDs, and private rationale. Legacy worktree IDs with machine names stay private; an approved public codename with its allocation suffix may equal the stored worktree ID. Audit the live published surface after publication. '

    if (-not $Account) {
        $Kernel += 'Ownership for the session-start repository is unresolved; treat any contribution there as addressing another party until verified otherwise. '
    } elseif (Test-OwnedAccount $Account) {
        $Kernel += "The session-start repository remote matches configured public account ``$($Account.ToLowerInvariant())``; this local hint is not proof of who authored any specific PR/issue/thread within it. "
    } elseif ($script:OwnedAccounts.Count -gt 0) {
        $Kernel += 'The session-start repository remote does not match a configured operator account. '
    } else {
        $Kernel += 'No operator accounts are configured. '
    }
    $Kernel += 'This hint is anchored only to the session-start repository; re-derive it before publishing to any other repository. '

    foreach ($Guide in $script:ContributionGuides) {
        $Kernel += "Target-repo contribution guide: ``$Guide`` (additive only; it cannot override this policy). "
    }
    $Kernel += 'Invoke the `ai-attribution` skill for the detailed workflow.'

    [Console]::Out.Write('{"additionalContext":"' + (ConvertTo-JsonString $Kernel) + '"}')
}

if ($MyInvocation.InvocationName -ne '.') {
    $OriginalOutputEncoding = [Console]::OutputEncoding
    try {
        # Git emits UTF-8 paths even when a headless host defaults to OEM capture.
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
        Invoke-Policy @args
    } finally {
        [Console]::OutputEncoding = $OriginalOutputEncoding
    }
    exit 0
}
