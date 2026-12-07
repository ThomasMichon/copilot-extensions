[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$PayloadRoot,
    [Parameter(Mandatory = $true)][string]$PluginId,
    [Parameter(Mandatory = $true)][string]$LegacyRoot,
    [Parameter(Mandatory = $true)][string]$ProjectRoot
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
$utf8 = New-Object Text.UTF8Encoding($false, $true)
$OutputEncoding = $utf8
[Console]::OutputEncoding = $utf8
$script:ColdRequiresSdk = $false

function Assert-ColdJsonSyntax([string]$Text) {
    # Framework's JSON/XML reader accepts trailing documents, commas and
    # non-JSON numbers. Fence its grammar before using its string decoder.
    $pattern = '\G(?:[ \t\r\n]+|"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?=[ \t\r\n,\]}]|\z)|(?:true|false|null)(?=[ \t\r\n,\]}]|\z)|[{}\[\],:])'
    $lexer = New-Object Text.RegularExpressions.Regex($pattern,
        [Text.RegularExpressions.RegexOptions]::CultureInvariant, [TimeSpan]::FromSeconds(1))
    $frames = New-Object 'Collections.Generic.List[object]'
    $frames.Add(@{ kind = 'root'; state = 'value' })
    $offset = 0
    $tokens = 0
    while ($offset -lt $Text.Length) {
        $match = $lexer.Match($Text, $offset)
        if (-not $match.Success) { throw 'Native cold settings require strict JSON syntax.' }
        $offset += $match.Length
        $token = $match.Value
        if ($token[0] -cin @(' ', "`t", "`r", "`n")) { continue }
        $tokens++
        if ($tokens -gt 32768 -or $frames.Count -gt 32) {
            $script:ColdRequiresSdk = $true
            return
        }
        $frame = $frames[$frames.Count - 1]
        if ($frame.state -cin @('key', 'key-or-end')) {
            if ($token -ceq '}' -and $frame.state -ceq 'key-or-end') {
                $frames.RemoveAt($frames.Count - 1)
            } elseif ($token[0] -ceq '"') {
                $frame.state = 'colon'
            } else { throw 'Native cold settings require a JSON object key.' }
        } elseif ($frame.state -ceq 'colon') {
            if ($token -cne ':') { throw 'Native cold settings require a JSON colon.' }
            $frame.state = 'value'
        } elseif ($frame.state -ceq 'comma-or-end') {
            $closing = if ($frame.kind -ceq 'object') { '}' } else { ']' }
            if ($token -ceq $closing) {
                $frames.RemoveAt($frames.Count - 1)
            } elseif ($token -ceq ',') {
                $frame.state = if ($frame.kind -ceq 'object') { 'key' } else { 'value' }
            } else { throw 'Native cold settings require a JSON delimiter.' }
        } elseif ($frame.state -cin @('value', 'value-or-end')) {
            if ($token -ceq ']' -and $frame.state -ceq 'value-or-end') {
                $frames.RemoveAt($frames.Count - 1)
                continue
            }
            $frame.state = if ($frame.kind -ceq 'root') { 'end' } else { 'comma-or-end' }
            if ($token -ceq '{') {
                $frames.Add(@{ kind = 'object'; state = 'key-or-end' })
            } elseif ($token -ceq '[') {
                $frames.Add(@{ kind = 'array'; state = 'value-or-end' })
            } elseif ($token -cin @('}', ']', ',', ':')) {
                throw 'Native cold settings require a JSON value.'
            }
        } else { throw 'Native cold settings contain trailing JSON input.' }
    }
    if ($frames.Count -ne 1 -or $frames[0].state -cne 'end') {
        throw 'Native cold settings contain incomplete JSON.'
    }
}

function Get-ColdPath([string]$Path) {
    if ($Path -cnotmatch '\A[A-Za-z]:[\\/]') {
        throw 'Native cold admission requires an absolute DOS path.'
    }
    $result = [IO.Path]::GetFullPath($Path)
    $cursor = $result
    while ($cursor) {
        try {
            $attributes = [IO.File]::GetAttributes($cursor)
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Native cold admission does not follow reparse points.'
            }
        } catch [IO.FileNotFoundException] {
        } catch [IO.DirectoryNotFoundException] {
        }
        $parent = [IO.Path]::GetDirectoryName($cursor)
        if ($parent -ceq $cursor) { break }
        $cursor = $parent
    }
    if ($result.Length -eq [IO.Path]::GetPathRoot($result).Length) { return $result }
    return $result.TrimEnd('\')
}

function Test-ColdEntry([string]$Path) {
    $null = Get-ColdPath $Path
    try {
        $null = [IO.File]::GetAttributes($Path)
        return $true
    } catch [IO.FileNotFoundException] {
        return $false
    } catch [IO.DirectoryNotFoundException] {
        return $false
    }
}

function ConvertFrom-ColdJsonNode([Xml.XmlElement]$Node) {
    # Framework promotes a leading __type key to an attribute, hiding it from
    # ordinary duplicate-key inspection. The full SDK owns that document shape.
    if ($Node.HasAttribute('__type')) { $script:ColdRequiresSdk = $true }
    switch -CaseSensitive ($Node.GetAttribute('type')) {
        'object' {
            $result = New-Object 'Collections.Generic.Dictionary[string,object]' ([StringComparer]::Ordinal)
            $names = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
            $foldedNames = New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
            foreach ($child in $Node.ChildNodes) {
                $name = if ($child.NamespaceURI -ceq 'item') {
                    $child.GetAttribute('item')
                } else { $child.LocalName }
                if ($name -cmatch '[^\x20-\x7e]') { $script:ColdRequiresSdk = $true }
                if (-not $names.Add($name)) {
                    throw 'Native cold admission refuses duplicate JSON keys.'
                }
                if ($name -cnotmatch '[^\x20-\x7e]' -and -not $foldedNames.Add($name)) {
                    throw 'Native cold admission refuses case-conflicting JSON keys.'
                }
                $result.Add($name, (ConvertFrom-ColdJsonNode $child))
            }
            return ,$result
        }
        'array' {
            $result = @($Node.ChildNodes | ForEach-Object { ConvertFrom-ColdJsonNode $_ })
            return ,$result
        }
        'string' { return $Node.InnerText }
        'number' { return ,$Node }
        'boolean' { return $Node.InnerText -ceq 'true' }
        'null' { return $null }
        default { throw 'Native cold admission requires ordinary JSON.' }
    }
}

function Read-ColdSettings([string]$Path) {
    $null = Get-ColdPath $Path
    $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try {
        $null = Get-ColdPath $Path
        if ($stream.Length -gt 1048576) { throw 'Native cold settings exceed the one MiB bound.' }
        $reader = New-Object IO.StreamReader($stream, $utf8, $false)
        try { $text = $reader.ReadToEnd() } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
    Assert-ColdJsonSyntax $text
    if ($script:ColdRequiresSdk) { return $null }
    $bytes = $utf8.GetBytes($text)
    $quotas = New-Object Xml.XmlDictionaryReaderQuotas
    $quotas.MaxDepth = 32
    $quotas.MaxStringContentLength = 1048576
    $quotas.MaxArrayLength = 1048576
    $reader = [Runtime.Serialization.Json.JsonReaderWriterFactory]::CreateJsonReader($bytes, $quotas)
    try {
        $document = New-Object Xml.XmlDocument
        $document.XmlResolver = $null
        try { $document.Load($reader) }
        catch [Runtime.Serialization.SerializationException] {
            $script:ColdRequiresSdk = $true
            return $null
        } catch [Xml.XmlException] {
            $script:ColdRequiresSdk = $true
            return $null
        }
        return ,(ConvertFrom-ColdJsonNode $document.DocumentElement)
    } finally { $reader.Dispose() }
}

function Test-ColdProperty($Object, [string]$Name) {
    foreach ($candidate in $Object.Keys) {
        if ($candidate -cne $Name -and [StringComparer]::OrdinalIgnoreCase.Equals($candidate, $Name)) {
            throw 'Native cold admission refuses case-conflicting source fields.'
        }
    }
    return $Object.ContainsKey($Name)
}

function Get-ColdString($Object, [string]$Name) {
    if (-not (Test-ColdProperty $Object $Name) -or $null -eq $Object[$Name]) { return '' }
    if ($Object[$Name] -isnot [string]) { throw 'Native cold source fields must be strings.' }
    if ($Object[$Name].IndexOf([char]0) -ge 0) { throw 'Native cold source fields may not contain NUL.' }
    return $Object[$Name]
}

function Get-ColdGithubSource($Descriptor) {
    if ($Descriptor -isnot [Collections.Generic.Dictionary[string,object]]) { return $null }
    $kind = Get-ColdString $Descriptor 'kind'
    if (-not $kind) { $kind = Get-ColdString $Descriptor 'source' }
    if ($kind.Trim().ToLowerInvariant() -cne 'github') { return $null }
    $canonical = Get-ColdString $Descriptor 'canonical'
    if ($canonical) {
        if (-not $canonical.StartsWith('github:', [StringComparison]::Ordinal)) { return $null }
        $repository = $canonical.Substring(7)
    } else {
        $repository = Get-ColdString $Descriptor 'repo'
        if (-not $repository) { $repository = Get-ColdString $Descriptor 'url' }
    }
    $repository = $repository.Trim() -ireplace '\A(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)', ''
    $repository = $repository.Trim('/') -ireplace '\.git\z', ''
    if ($repository -cnotmatch '\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\z') { return $null }
    return @{
        kind = 'github'
        canonical = 'github:' + $repository.ToLowerInvariant()
        ref = Get-ColdString $Descriptor 'ref'
    }
}

try {
    if ($env:OS -cne 'Windows_NT' -or $PSVersionTable.PSEdition -cne 'Desktop') {
        throw 'Native cold admission requires stock Windows PowerShell.'
    }
    [void][Reflection.Assembly]::Load(
        'System.Runtime.Serialization, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089'
    )
    $profile = Get-ColdPath $env:USERPROFILE
    $payload = Get-ColdPath $PayloadRoot
    $project = Get-ColdPath $ProjectRoot
    $legacy = Get-ColdPath $LegacyRoot
    $copilot = Get-ColdPath $(if ($env:COPILOT_HOME) { $env:COPILOT_HOME } else {
        Join-Path $profile '.copilot'
    })
    if (-not [IO.Directory]::Exists($payload) -or -not [IO.Directory]::Exists($project) -or
        $PluginId -cnotmatch '\A[a-z0-9]+(?:-[a-z0-9]+)*\z') {
        throw 'Native cold admission requires an existing payload/project and an exact plugin id.'
    }
    $supported = -not $env:COPILOT_EXTENSIONS_CONTEXT
    if ($env:COPILOT_PLUGIN_ROOT -and
        -not [StringComparer]::OrdinalIgnoreCase.Equals((Get-ColdPath $env:COPILOT_PLUGIN_ROOT), $payload)) {
        throw 'COPILOT_PLUGIN_ROOT conflicts with the native cold payload.'
    }
    $profileDurable = Join-Path $profile '.copilot-extensions'
    $durable = Get-ColdPath $(if ($env:COPILOT_EXTENSIONS_DURABLE_HOME) { $env:COPILOT_EXTENSIONS_DURABLE_HOME } else {
        $profileDurable
    })
    # Absence proves the standalone default. Existing governance stays with the
    # full SDK; this entry neither parses policy nor acquires its interpreter.
    foreach ($path in @(
        (Join-Path $profileDurable 'installation-mode.json'),
        (Join-Path $profileDurable 'maintenance'),
        (Join-Path $durable 'installation-mode.json'),
        (Join-Path $durable 'marketplaces'),
        (Join-Path $durable 'maintenance'),
        (Join-Path $legacy '.installation-ownership.json'),
        (Join-Path $legacy 'runtime-deployment.json')
    )) {
        if (Test-ColdEntry $path) { $supported = $false }
    }
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals($legacy, (Join-Path $profile ('.' + $PluginId)))) {
        $supported = $false
    }
    $marketplace = [IO.Path]::GetDirectoryName($payload)
    $key = [IO.Path]::GetFileName($marketplace)
    if (-not [StringComparer]::OrdinalIgnoreCase.Equals(
        [IO.Path]::GetDirectoryName($marketplace), (Join-Path $copilot 'installed-plugins')
    ) -or [IO.Path]::GetFileName($payload) -cne $PluginId) {
        $supported = $false
    }
    if (-not $supported) {
        @{ supported = $false } | ConvertTo-Json -Compress
        exit 0
    }
    $declarations = @()
    $selected = $null
    $paths = @(
        @((Join-Path $copilot 'settings.json'), 'user'),
        @((Join-Path $copilot 'settings.local.json'), 'user-local')
    )
    foreach ($relative in @(
        '.claude\settings.json', '.claude\settings.local.json',
        '.github\copilot\settings.json', '.github\copilot\settings.local.json'
    )) { $paths += ,@((Join-Path $project $relative), ('project:' + $project)) }
    foreach ($entry in $paths) {
        if (-not (Test-ColdEntry $entry[0])) { continue }
        $settings = Read-ColdSettings $entry[0]
        if ($script:ColdRequiresSdk) {
            @{ supported = $false } | ConvertTo-Json -Compress
            exit 0
        }
        if ($settings -isnot [Collections.Generic.Dictionary[string,object]]) {
            throw 'Native cold settings must be a JSON object.'
        }
        if (-not (Test-ColdProperty $settings 'extraKnownMarketplaces')) { continue }
        $marketplaces = $settings['extraKnownMarketplaces']
        if ($marketplaces -isnot [Collections.Generic.Dictionary[string,object]]) { continue }
        foreach ($candidate in $marketplaces.Keys) {
            if ($candidate -cne $key -and [StringComparer]::OrdinalIgnoreCase.Equals($candidate, $key)) {
                throw 'Native cold marketplace keys require exact case.'
            }
        }
        if (-not $marketplaces.ContainsKey($key)) { continue }
        $declaration = $marketplaces[$key]
        if ($declaration -isnot [Collections.Generic.Dictionary[string,object]] -or
            -not (Test-ColdProperty $declaration 'source')) {
            throw 'Native cold marketplace declaration has no source.'
        }
        $source = Get-ColdGithubSource $declaration['source']
        if ($null -eq $source) {
            @{ supported = $false } | ConvertTo-Json -Compress
            exit 0
        }
        if ($null -ne $selected -and (
            $selected.canonical -cne $source.canonical -or $selected.ref -cne $source.ref
        )) { throw 'Conflicting marketplace source declarations.' }
        $selected = $source
        $declarations += $entry[1]
    }
    if ($null -eq $selected) { throw 'No installed marketplace source declaration found.' }
    $record = "version:1:1`nkind:6:github`nsource:$($utf8.GetByteCount($selected.canonical)):$($selected.canonical)`nref:$($utf8.GetByteCount($selected.ref)):$($selected.ref)`n"
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($record))).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
    $slug = ($key -creplace '[^A-Za-z0-9]+', '-').Trim('-').ToLowerInvariant()
    if (-not $slug) { $slug = 'marketplace' }
    $marketplaceId = $slug + '--' + $digest.Substring(0, 16)
    $provenance = @{
        source = @{ kind = 'github'; canonical = $selected.canonical; ref = $selected.ref; record = $record }
        sourceFingerprint = 'sha256:' + $digest
        marketplaceId = $marketplaceId; pluginId = $PluginId; payloadRoot = $payload
        locator = @{
            kind = 'installed'; copilotHome = $copilot; marketplaceKey = $key; declaredIn = @($declarations)
        }
    }
    @{
        supported = $true
        provenance = $provenance
        admission = @{
            status = 'ready'; actualMode = 'legacy'; runtimeRoot = $legacy; marketplaceId = $marketplaceId
            deployment = @{ allowPluginPublication = $true }
        }
    } | ConvertTo-Json -Depth 10 -Compress
    exit 0
} catch {
    [Console]::Error.WriteLine("installation-context: native cold admission: $($_.Exception.Message)")
    exit 1
}
