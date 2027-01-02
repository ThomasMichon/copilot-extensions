#Requires -Version 7.0
<#
.SYNOPSIS
    Install, persist, and manage a dtssh host running as the interactive user.
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'update', 'uninstall', 'start', 'stop', 'status')]
    [string]$Action = 'status',
    [string]$Alias = "$(($env:COMPUTERNAME).ToLowerInvariant())",
    [int]$Port = 2222,
    [string]$Tunnel,
    [string]$User,
    [switch]$NoStart,
    [switch]$SkipLogin,
    [switch]$ForegroundLauncher,
    [string]$DtsshVersion,
    [string]$HostKeyBackupRoot,

    # Preview mode for the 'uninstall' action: print what WOULD be removed
    # without touching the launcher, Startup shortcut, or dispatch config.
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# === install-contract:test-persistent-environment -- keep byte-identical across installers ===
function Get-CopilotPersistentEnvironmentVariable {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][ValidateSet('User', 'Machine')][string]$Target
    )
    $testMode = $env:COPILOT_EXTENSIONS_TEST_CONTAINED -eq '1' -or [bool]$env:PYTEST_CURRENT_TEST
    $effectiveTarget = if ($testMode) { 'Process' } else { $Target }
    return [Environment]::GetEnvironmentVariable($Name, $effectiveTarget)
}

function Set-CopilotPersistentEnvironmentVariable {
    param(
        [Parameter(Mandatory)][string]$Name,
        [AllowNull()][string]$Value,
        [Parameter(Mandatory)][ValidateSet('User', 'Machine')][string]$Target
    )
    $testMode = $env:COPILOT_EXTENSIONS_TEST_CONTAINED -eq '1' -or [bool]$env:PYTEST_CURRENT_TEST
    $effectiveTarget = if ($testMode) { 'Process' } else { $Target }
    [Environment]::SetEnvironmentVariable($Name, $Value, $effectiveTarget)
}
# === end install-contract:test-persistent-environment ===
$InstallRelease = 'https://raw.githubusercontent.com/bmiddha/devtunnel-ssh/main/scripts/install-release.ps1' # marketplace-isolation: allow third-party-installer-url
$InstallDir = Join-Path $env:LOCALAPPDATA 'agent-ssh-dtssh'
$DtsshDir = Join-Path $env:LOCALAPPDATA 'dtssh\bin'
$DtsshExe = Join-Path $DtsshDir 'dtssh.exe'
$OpenSSHDir = Join-Path $env:LOCALAPPDATA 'OpenSSH-Win64'
$ValidationOpenSSHDir = Join-Path $InstallDir 'validation-OpenSSH'
$InstallerSrc = $PSCommandPath
$InstallerDst = Join-Path $InstallDir 'install-host.ps1'
$OpenSSHPrerequisitesSrc = Join-Path $PSScriptRoot 'openssh-prerequisites.ps1'
$LauncherSrc = Join-Path $PSScriptRoot 'dtssh-host-launcher.ps1'
$LauncherDst = Join-Path $InstallDir 'dtssh-host-launcher.ps1'
$CompanionConfigPath = Join-Path $InstallDir 'dispatch-companion.json'
$StartupLnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'agent-ssh-dtssh-host.lnk'
# Task names are machine-wide even when trigger and principal name one user: the SID keeps
# each account's launcher its own (another account can neither replace nor remove it).
$LogonTaskName = "agent-ssh-dtssh-host-$([Security.Principal.WindowsIdentity]::GetCurrent().User.Value)"
$HostStateDir = Join-Path $env:LOCALAPPDATA 'dtssh\host'

function Resolve-DurableHostIdentityRoot {
    if ($HostKeyBackupRoot) {
        return [System.IO.Path]::GetFullPath(
            [Environment]::ExpandEnvironmentVariables($HostKeyBackupRoot)
        )
    }
    if ($env:AGENT_SSH_DTSSH_HOST_KEY_BACKUP_ROOT) {
        return [System.IO.Path]::GetFullPath(
            [Environment]::ExpandEnvironmentVariables(
                $env:AGENT_SSH_DTSSH_HOST_KEY_BACKUP_ROOT
            )
        )
    }
    if ($env:OneDriveCommercial -and (Test-Path -LiteralPath $env:OneDriveCommercial)) {
        return Join-Path $env:OneDriveCommercial '.agent-ssh\dtssh-host-identities' # marketplace-isolation: allow durable-host-identity-backup
    }
    return Join-Path $InstallDir 'host-identities'
}

function Get-HostIdentityDirectory {
    $safeAlias = [regex]::Replace(
        $Alias.ToLowerInvariant(),
        '[^a-z0-9._-]',
        '_'
    )
    if ([string]::IsNullOrWhiteSpace($safeAlias)) {
        throw 'The dtssh alias cannot produce an empty host-identity key.'
    }
    return Join-Path (Resolve-DurableHostIdentityRoot) $safeAlias
}

function Protect-PrivateKey {
    param([Parameter(Mandatory)][string]$Path)

    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $isDirectory = Test-Path -LiteralPath $Path -PathType Container
    $icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'
    & $icacls $Path '/inheritance:r' | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Cannot disable inherited permissions on private host-key path $Path."
    }
    $otherIdentities = @((Get-Acl -LiteralPath $Path).Access |
        ForEach-Object {
            try {
                $_.IdentityReference.Translate(
                    [Security.Principal.SecurityIdentifier]
                ).Value
            } catch {
                $_.IdentityReference.Value
            }
        } |
        Where-Object { $_ -ne $identity } |
        Sort-Object -Unique)
    foreach ($otherIdentity in $otherIdentities) {
        & $icacls $Path '/remove:g' "*$otherIdentity" '/remove:d' "*$otherIdentity" |
            Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Cannot remove an unrelated permission from private host-key path $Path."
        }
    }
    $grant = if ($isDirectory) { "*${identity}:(OI)(CI)F" } else { "*${identity}:F" }
    & $icacls $Path '/grant:r' $grant | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Cannot grant the current user access to private host-key path $Path."
    }
}

function Protect-DurableHostIdentityDirectory {
    param([Parameter(Mandatory)][string]$Path)

    $currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $owner = (Get-Acl -LiteralPath $Path).Owner
    try {
        $ownerSid = ([Security.Principal.NTAccount]$owner).Translate(
            [Security.Principal.SecurityIdentifier]
        ).Value
    } catch {
        $ownerSid = $owner
    }
    if ($ownerSid -ne $currentSid) {
        throw "The durable dtssh host-identity directory is not owned by the current user: $Path"
    }
    Protect-PrivateKey -Path $Path
}

function Get-PublicKeyCore {
    param([Parameter(Mandatory)][string]$Path)

    $parts = @((Get-Content -LiteralPath $Path -Raw).Trim() -split '\s+')
    if ($parts.Count -lt 2 -or -not $parts[0] -or -not $parts[1]) {
        throw "Invalid SSH public key: $Path"
    }
    return "$($parts[0]) $($parts[1])"
}

function Get-SshKeygenExe {
    foreach ($candidate in @(
        (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source,
        (Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe'),
        (Join-Path $OpenSSHDir 'ssh-keygen.exe'),
        (Join-Path $ValidationOpenSSHDir 'ssh-keygen.exe')
    )) {
        if ($candidate -and (Test-Path $candidate)) { return $candidate }
    }
    return $null
}

function Get-ValidatedHostIdentity {
    param([Parameter(Mandatory)][string]$Directory)

    if (-not (Test-Path -LiteralPath $Directory -PathType Container)) {
        return @()
    }
    $privateKeys = @(Get-ChildItem -LiteralPath $Directory -File |
        Where-Object { $_.Name -match '^ssh_host_.+_key$' } |
        Sort-Object Name)
    $publicKeys = @(Get-ChildItem -LiteralPath $Directory -File |
        Where-Object { $_.Name -match '^ssh_host_.+_key\.pub$' } |
        Sort-Object Name)
    if ($privateKeys.Count -eq 0 -and $publicKeys.Count -eq 0) {
        return @()
    }
    if ($privateKeys.Count -eq 0 -or $privateKeys.Count -ne $publicKeys.Count) {
        throw "Incomplete dtssh host identity in $Directory."
    }

    $sshKeygen = Get-SshKeygenExe
    if (-not $sshKeygen) {
        throw 'ssh-keygen is required to validate the dtssh host identity.'
    }

    $pairs = @()
    foreach ($privateKey in $privateKeys) {
        $publicPath = "$($privateKey.FullName).pub"
        if (-not (Test-Path -LiteralPath $publicPath -PathType Leaf)) {
            throw "Missing public key for dtssh host identity file $($privateKey.Name)."
        }
        Protect-PrivateKey -Path $privateKey.FullName
        $derivedOutput = @(& $sshKeygen -y -f $privateKey.FullName 2>&1)
        $keygenExitCode = $LASTEXITCODE
        if ($keygenExitCode -ne 0) {
            $reason = ($derivedOutput | Out-String).Trim()
            throw "ssh-keygen could not read dtssh private host key $($privateKey.Name): $reason"
        }
        $derived = ($derivedOutput | Select-Object -First 1 | Out-String).Trim()
        if (-not $derived) {
            throw "ssh-keygen returned no public key for $($privateKey.Name)."
        }
        $derivedParts = @($derived -split '\s+')
        if ($derivedParts.Count -lt 2) {
            throw "ssh-keygen returned an invalid public key for $($privateKey.Name)."
        }
        $derivedCore = "$($derivedParts[0]) $($derivedParts[1])"
        if ($derivedCore -ne (Get-PublicKeyCore -Path $publicPath)) {
            throw "Mismatched dtssh host key pair: $($privateKey.Name)."
        }
        $pairs += [pscustomobject]@{
            Name = $privateKey.Name
            PrivatePath = $privateKey.FullName
            PublicPath = $publicPath
            PublicCore = $derivedCore
        }
    }
    return $pairs
}

function Assert-MatchingHostIdentity {
    param(
        [Parameter(Mandatory)][array]$LocalIdentity,
        [Parameter(Mandatory)][array]$BackupIdentity
    )

    if ($LocalIdentity.Count -ne $BackupIdentity.Count) {
        throw 'The local and durable dtssh host identities contain different key sets.'
    }
    $backupByName = @{}
    foreach ($pair in $BackupIdentity) { $backupByName[$pair.Name] = $pair.PublicCore }
    foreach ($pair in $LocalIdentity) {
        if (-not $backupByName.ContainsKey($pair.Name) -or
            $backupByName[$pair.Name] -ne $pair.PublicCore) {
            throw 'The local dtssh host identity differs from its durable backup.'
        }
    }
}

function Save-DurableHostIdentity {
    param(
        [Parameter(Mandatory)][array]$LocalIdentity,
        [Parameter(Mandatory)][string]$BackupDirectory
    )

    $root = Split-Path $BackupDirectory -Parent
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    Protect-DurableHostIdentityDirectory -Path $root
    $staging = "$BackupDirectory.staging-$PID-$([guid]::NewGuid().ToString('N'))"
    try {
        New-Item -ItemType Directory -Path $staging | Out-Null
        Protect-PrivateKey -Path $staging
        foreach ($pair in $LocalIdentity) {
            $privateTarget = Join-Path $staging $pair.Name
            Copy-Item -LiteralPath $pair.PrivatePath -Destination $privateTarget
            Copy-Item -LiteralPath $pair.PublicPath -Destination "$privateTarget.pub"
            Protect-PrivateKey -Path $privateTarget
        }
        $stagedIdentity = @(Get-ValidatedHostIdentity -Directory $staging)
        Assert-MatchingHostIdentity `
            -LocalIdentity $LocalIdentity `
            -BackupIdentity $stagedIdentity
        if (Test-Path -LiteralPath $BackupDirectory -PathType Container) {
            Remove-Item -LiteralPath $BackupDirectory -Recurse -Force
        }
        Move-Item -LiteralPath $staging -Destination $BackupDirectory
        Write-Host "Backed up dtssh host identity to $BackupDirectory"
    } finally {
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Restore-DurableHostIdentity {
    param([Parameter(Mandatory)][array]$BackupIdentity)

    New-Item -ItemType Directory -Force -Path $HostStateDir | Out-Null
    $stagedPairs = @()
    try {
        foreach ($pair in $BackupIdentity) {
            $suffix = ".restore-$PID-$([guid]::NewGuid().ToString('N'))"
            $privateStage = Join-Path $HostStateDir "$($pair.Name)$suffix"
            $publicStage = "$privateStage.pub"
            Copy-Item -LiteralPath $pair.PrivatePath -Destination $privateStage
            Copy-Item -LiteralPath $pair.PublicPath -Destination $publicStage
            Protect-PrivateKey -Path $privateStage
            $stagedPairs += [pscustomobject]@{
                Name = $pair.Name
                PrivatePath = $privateStage
                PublicPath = $publicStage
            }
        }
        foreach ($pair in $stagedPairs) {
            Move-Item -LiteralPath $pair.PrivatePath `
                -Destination (Join-Path $HostStateDir $pair.Name) -Force
            Move-Item -LiteralPath $pair.PublicPath `
                -Destination (Join-Path $HostStateDir "$($pair.Name).pub") -Force
        }
    } finally {
        foreach ($pair in $stagedPairs) {
            foreach ($stagedPath in @($pair.PrivatePath, $pair.PublicPath)) {
                if (Test-Path -LiteralPath $stagedPath) {
                    Remove-Item -LiteralPath $stagedPath -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }
    $restoredIdentity = @(Get-ValidatedHostIdentity -Directory $HostStateDir)
    Assert-MatchingHostIdentity `
        -LocalIdentity $restoredIdentity `
        -BackupIdentity $BackupIdentity
    Write-Host "Restored dtssh host identity from $(Get-HostIdentityDirectory)"
}

function Sync-DtsshHostIdentity {
    param([switch]$RequireIdentity)

    $backupDirectory = Get-HostIdentityDirectory
    if (Test-Path -LiteralPath $backupDirectory -PathType Container) {
        Protect-DurableHostIdentityDirectory -Path (Split-Path $backupDirectory -Parent)
        Protect-DurableHostIdentityDirectory -Path $backupDirectory
    }
    $backupIdentity = @(Get-ValidatedHostIdentity -Directory $backupDirectory)
    try {
        $localIdentity = @(Get-ValidatedHostIdentity -Directory $HostStateDir)
    } catch {
        if ($backupIdentity.Count -eq 0) { throw }
        Get-ChildItem -LiteralPath $HostStateDir -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match '^ssh_host_.+_key(?:\.pub)?$' } |
            Remove-Item -Force
        Restore-DurableHostIdentity -BackupIdentity $backupIdentity
        return
    }

    if ($localIdentity.Count -eq 0 -and $backupIdentity.Count -eq 0) {
        if ($RequireIdentity) {
            throw 'dtssh did not create a host identity after launch.'
        }
        return
    }
    if ($localIdentity.Count -eq 0) {
        Restore-DurableHostIdentity -BackupIdentity $backupIdentity
        return
    }
    if ($backupIdentity.Count -eq 0) {
        Save-DurableHostIdentity `
            -LocalIdentity $localIdentity `
            -BackupDirectory $backupDirectory
        return
    }
    Assert-MatchingHostIdentity `
        -LocalIdentity $localIdentity `
        -BackupIdentity $backupIdentity
}

function Wait-DtsshHostIdentity {
    param([int]$TimeoutSeconds = 120)

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        try {
            Sync-DtsshHostIdentity -RequireIdentity
            return
        } catch {
            if ($_.Exception.Message -notmatch 'did not create|Incomplete dtssh host identity') {
                throw
            }
        }
        if (-not (Get-HostProcess)) {
            throw "dtssh stopped before creating its host identity; check $InstallDir\dtssh-host.log"
        }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "dtssh did not create a complete host identity within $TimeoutSeconds seconds."
}

function Add-UserPath([string]$PathToAdd) {
    $userPath = Get-CopilotPersistentEnvironmentVariable -Name 'Path' -Target 'User'
    if ($userPath -notlike "*$PathToAdd*") {
        Set-CopilotPersistentEnvironmentVariable -Name 'Path' -Value "$PathToAdd;$userPath" -Target 'User'
    }
    if ($env:Path -notlike "*$PathToAdd*") { $env:Path = "$PathToAdd;$env:Path" }
}

function Write-DispatchCompanionConfig {
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $payload = [ordered]@{
        schema_version = 1
        alias = $Alias
        port = $Port
        tunnel = if ($Tunnel) { $Tunnel } else { $null }
        user = if ($User) { $User } else { $null }
        host_key_backup_root = Resolve-DurableHostIdentityRoot
    } | ConvertTo-Json
    $temporary = "$CompanionConfigPath.$PID.tmp"
    $backup = "$CompanionConfigPath.$PID.bak"
    [IO.File]::WriteAllText(
        $temporary,
        $payload,
        [Text.UTF8Encoding]::new($false)
    )
    try {
        if (Test-Path -LiteralPath $CompanionConfigPath) {
            [IO.File]::Replace($temporary, $CompanionConfigPath, $backup, $true)
        } else {
            try {
                [IO.File]::Move($temporary, $CompanionConfigPath)
            } catch [IO.IOException] {
                if (-not (Test-Path -LiteralPath $CompanionConfigPath)) { throw }
                [IO.File]::Replace($temporary, $CompanionConfigPath, $backup, $true)
            }
        }
    } finally {
        Remove-Item -LiteralPath $temporary, $backup -Force `
            -ErrorAction SilentlyContinue
    }
}

function Remove-DispatchCompanionConfig {
    Remove-Item -LiteralPath $CompanionConfigPath -Force -ErrorAction SilentlyContinue
}

function Install-Dtssh {
    <#
      Install dtssh, or -- on -Force (the `update` action) -- REPLACE an
      already-installed binary. Guarding the install on `-not Test-Path` alone
      made `update` a silent no-op that kept the old binary (dotfiles#850).

      The running host locks dtssh.exe, but Windows permits *renaming* a running
      image, so rename the current binary aside, let install-release.ps1 drop a
      fresh one, then clean up (or restore it on failure so the host is never
      bricked). The self-healing launcher relaunches the host child on the new
      binary after Start-HostLauncher. $DtsshVersion (script param) pins the
      release via install-release.ps1's $env:VERSION; unset = latest.
    #>
    param([switch]$Force)
    if (-not $Force -and (Test-Path $DtsshExe)) { Add-UserPath $DtsshDir; return }

    $asideName = $null
    if (Test-Path $DtsshExe) {
        Write-Host "Updating dtssh binary$(if ($DtsshVersion) { " to $DtsshVersion" })..."
        $asideName = "$DtsshExe.old-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
        try { Rename-Item $DtsshExe $asideName -ErrorAction Stop } catch { $asideName = $null }
    } else {
        Write-Host "Installing dtssh..."
    }

    $ProgressPreference = 'SilentlyContinue'
    $hadVersion = Test-Path Env:\VERSION
    $prevVersion = if ($hadVersion) { $env:VERSION } else { $null }
    if ($DtsshVersion) { $env:VERSION = $DtsshVersion }
    try {
        Invoke-RestMethod $InstallRelease | Invoke-Expression | Out-Null
    } finally {
        if ($DtsshVersion) {
            if ($hadVersion) { $env:VERSION = $prevVersion } else { Remove-Item Env:\VERSION -ErrorAction SilentlyContinue }
        }
    }

    if (-not (Test-Path $DtsshExe)) {
        if ($asideName -and (Test-Path $asideName)) { Rename-Item $asideName $DtsshExe }
        throw "dtssh install did not produce $DtsshExe"
    }
    # New binary confirmed; drop the aside copy (best-effort -- may still be locked
    # by a host left running under -NoStart; a later update sweeps stale *.old-*).
    if ($asideName -and (Test-Path $asideName)) { Remove-Item $asideName -Force -ErrorAction SilentlyContinue }
    Add-UserPath $DtsshDir
}

function Get-SshdExe {
    foreach ($candidate in @(
        (Get-Command sshd.exe -ErrorAction SilentlyContinue).Source,
        (Join-Path $env:WINDIR 'System32\OpenSSH\sshd.exe'),
        (Join-Path $OpenSSHDir 'sshd.exe')
    )) {
        if ($candidate -and (Test-Path $candidate)) { return $candidate }
    }
    return $null
}

function Install-HostIdentityValidationTools {
    if (Get-SshKeygenExe) { return }

    Write-Host 'Installing a private ssh-keygen for dtssh host-identity validation...'
    [IO.Directory]::CreateDirectory($InstallDir) | Out-Null
    . $OpenSSHPrerequisitesSrc
    $null = Install-AgentSshOpenSSH -Destination $ValidationOpenSSHDir
    if (-not (Get-SshKeygenExe)) {
        throw 'ssh-keygen.exe is not available after the validation-tool install'
    }
}

function Install-OpenSSHBinaries {
    $sshd = Get-SshdExe
    $sshKeygen = Get-SshKeygenExe
    if (-not $sshd -or -not $sshKeygen) {
        Write-Host "Installing no-admin Win32-OpenSSH binaries for dtssh's dedicated sshd..."
        . $OpenSSHPrerequisitesSrc
        $null = Install-AgentSshOpenSSH -Destination $OpenSSHDir
        $sshd = Get-SshdExe
        $sshKeygen = Get-SshKeygenExe
    }
    if (-not $sshd -or -not $sshKeygen) {
        throw 'sshd.exe and ssh-keygen.exe are required after the OpenSSH install'
    }
    Add-UserPath (Split-Path $sshd -Parent)
}

function Get-DevTunnelExe {
    <#
      Resolve the devtunnel CLI. dtssh does NOT bundle devtunnel next to
      dtssh.exe (it downloads it to the WinGet package path), so never assume
      it sits in the dtssh bin dir. Prefer a sibling devtunnel.exe if present,
      else fall back to PATH. Returns $null if it cannot be found.
    #>
    param([string]$DtsshPath = $DtsshExe)
    $sibling = Join-Path (Split-Path $DtsshPath -Parent) 'devtunnel.exe'
    if (Test-Path $sibling) { return $sibling }
    $cmd = Get-Command devtunnel -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Install-ShimFreeDevTunnel {
    <#
      Put a real devtunnel.exe beside dtssh.exe when devtunnel otherwise only
      resolves through a reparse point (the WinGet Links symlink). Windows
      RedirectionGuard on hardened hosts (for example Dev Box) refuses to start
      such a link from a non-interactive SSH or service logon ("untrusted mount
      point"), which breaks every `ssh <alias>` ProxyCommand on the machine.
      dtssh resolves devtunnel from PATH and the dtssh bin dir is on the User
      PATH, so the sibling copy wins. Returns the sibling path when it is
      current, otherwise $null. Never throws: a locked or missing target warns.
    #>
    param([Parameter(Mandatory)][string]$BinDir)
    $sibling = Join-Path $BinDir 'devtunnel.exe'
    $existing = if (Test-Path -LiteralPath $sibling) { $sibling } else { $null }
    $other = @(Get-Command devtunnel -CommandType Application -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -and -not [string]::Equals($_.Source, $sibling, [StringComparison]::OrdinalIgnoreCase) }) |
        Select-Object -First 1
    if (-not $other) { return $existing }
    $item = Get-Item -LiteralPath $other.Source -Force -ErrorAction SilentlyContinue
    if (-not $item -or -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $existing }
    # Follow the link text hop by hop: resolving the final target in one call
    # traverses the link, which RedirectionGuard refuses as well.
    $target = $item
    for ($hop = 0; $target -and ($target.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $hop -lt 8; $hop++) {
        $text = $target.LinkTarget
        if (-not $text) { $target = $null; break }
        if (-not [IO.Path]::IsPathRooted($text)) { $text = Join-Path (Split-Path -Parent $target.FullName) $text }
        $target = Get-Item -LiteralPath $text -Force -ErrorAction SilentlyContinue
    }
    if (-not $target -or -not $target.Exists -or ($target.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Write-Warning "devtunnel resolves only through the link $($item.FullName) and its real binary was not found; over-SSH dtssh connections can fail with 'untrusted mount point'."
        return $existing
    }
    try {
        # Hashing reads both files, so it stays inside the recoverable boundary:
        # a failure warns and keeps the existing copy instead of aborting.
        if ($existing -and (Get-FileHash -LiteralPath $sibling -ErrorAction Stop).Hash -eq (Get-FileHash -LiteralPath $target.FullName -ErrorAction Stop).Hash) {
            return $sibling
        }
        New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
        Copy-Item -LiteralPath $target.FullName -Destination $sibling -Force
        Write-Host "Copied devtunnel.exe beside dtssh.exe from $($target.FullName) so it does not run through a WinGet Links link."
        return $sibling
    } catch {
        Write-Warning "Could not refresh devtunnel.exe at ${sibling}: $($_.Exception.Message)"
        return $existing
    }
}
function Get-LauncherStatusPath {
    param(
        [string]$Directory = $InstallDir,
        [string]$AliasName = $Alias,
        [int]$ListenPort = $Port
    )
    $safe = ($AliasName -replace '[^A-Za-z0-9._-]', '_')
    if (-not $safe) { $safe = 'default' }
    return Join-Path $Directory "launcher-status-$safe-$ListenPort.json"
}

function Test-DevTunnelAuthError {
    param([string]$Text)
    if (-not $Text) { return $false }
    return ($Text -match '(?i)(Entra ID login required|Unauthorized tunnel creation access|Anonymous does not have ''(?:create|host)'' access scope|\bLogin required\b|\bNot logged in\b|devtunnel user login|authentication (?:has )?expired|sign-?in (?:is )?required)')
}

function Get-DevTunnelAuthState {
    # dtssh has no `login --status` subcommand; query the bundled devtunnel CLI.
    param([Parameter(Mandatory)][string]$DtsshPath)
    $devtunnel = Get-DevTunnelExe -DtsshPath $DtsshPath
    if (-not $devtunnel) { return [pscustomobject]@{ State = 'unknown'; Detail = 'devtunnel CLI not found' } }
    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $raw = @(& $devtunnel user show --json 2>&1)
        $exitCode = $LASTEXITCODE
    } catch {
        return [pscustomobject]@{ State = 'unknown'; Detail = "$_" }
    } finally {
        $ErrorActionPreference = $prevPref
    }
    $text = ($raw | ForEach-Object { "$_" }) -join "`n"
    try {
        $parsed = $text | ConvertFrom-Json -ErrorAction Stop
        if ($parsed -and $parsed.PSObject.Properties['status']) {
            $st = "$($parsed.status)".Trim()
            if ($st -ceq 'Logged in') { return [pscustomobject]@{ State = 'authenticated'; Detail = 'Logged in' } }
            if ($st -ceq 'Not logged in') { return [pscustomobject]@{ State = 'auth_required'; Detail = 'Not logged in' } }
        }
    } catch { }
    if ($exitCode -ne 0 -and (Test-DevTunnelAuthError -Text $text)) {
        $single = (($text -replace '[\r\n]+', ' ') -replace '\s+', ' ').Trim()
        return [pscustomobject]@{ State = 'auth_required'; Detail = $single }
    }
    return [pscustomobject]@{ State = 'unknown'; Detail = '' }
}

function Read-LiveLauncherStatus {
    $statusPath = Get-LauncherStatusPath
    if (-not (Test-Path -LiteralPath $statusPath -PathType Leaf)) { return $null }
    try {
        $status = Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $null
    }
    $isLive = $false
    if ($status -and $status.PSObject.Properties['launcher_pid'] -and $status.launcher_pid) {
        try {
            $proc = Get-Process -Id ([int]$status.launcher_pid) -ErrorAction Stop
            if ($proc -and -not $proc.HasExited) {
                $recordedTicks = if ($status.PSObject.Properties['launcher_start_ticks']) { "$($status.launcher_start_ticks)" } else { '' }
                if ($recordedTicks) {
                    $actualTicks = $proc.StartTime.ToUniversalTime().Ticks.ToString()
                    $isLive = ($actualTicks -ceq $recordedTicks)
                }
            }
        } catch { $isLive = $false }
    }
    return [pscustomobject]@{
        Path   = $statusPath
        Status = $status
        IsLive = $isLive
    }
}

function Test-DevTunnelLogin {
    param([Parameter(Mandatory)][string]$DtsshPath)
    return ((Get-DevTunnelAuthState -DtsshPath $DtsshPath).State -eq 'authenticated')
}

function Assert-Login {
    if ($SkipLogin) { return }
    if (-not (Test-DevTunnelLogin -DtsshPath $DtsshExe)) {
        Write-Host "Starting dtssh login. Complete the Entra/WAM prompt, then return here."
        & $DtsshExe login
    }
}

function Get-HostProcess {
    $aliasPattern = [regex]::Escape($Alias)
    $portPattern = [regex]::Escape("$Port")
    $hosts = @(Get-CimInstance Win32_Process -Filter "Name='dtssh.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match '\bhost\b' })
    $exact = @($hosts |
        Where-Object {
            $_.CommandLine -match "(?:^|\s)--alias(?:\s+|=)`"?$aliasPattern(?:`"|\s|$)" -and
            $_.CommandLine -match "(?:^|\s)--port(?:\s+|=)`"?$portPattern(?:`"|\s|$)"
        })
    if ($exact.Count -gt 0) { return $exact }
    if ($hosts.Count -eq 1) { return $hosts }
    return @()
}

function Get-DaemonInstanceHelperRoot {
    $payloadScripts = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..\scripts'))
    $roots = @($PSScriptRoot)
    $manifest = Join-Path (Split-Path $payloadScripts -Parent) 'plugin.json'
    $expectedSource = Join-Path (Split-Path $payloadScripts -Parent) 'transports\dtssh\scripts'
    if ([IO.Path]::GetFullPath($expectedSource) -eq [IO.Path]::GetFullPath($PSScriptRoot) -and
        (Test-Path -LiteralPath $manifest -PathType Leaf) -and
        -not ([IO.File]::GetAttributes($manifest) -band [IO.FileAttributes]::ReparsePoint) -and
        ((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).name -ceq 'agent-ssh')) {
        $roots += $payloadScripts
    }
    foreach ($root in $roots) {
        $valid = $true
        foreach ($name in @('daemon_instances.ps1', 'daemon_instance_runtime.pyz', 'installer-instance-reconcile.ps1')) {
            $path = Join-Path $root $name
            if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or
                ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
                $valid = $false
                break
            }
        }
        if ($valid) { return $root }
    }
    throw 'Native daemon-instance helpers are unavailable; update the owning payload.'
}

function Install-Shortcut {
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $helperRoot = Get-DaemonInstanceHelperRoot
    foreach ($name in @('daemon_instances.ps1', 'daemon_instance_runtime.pyz', 'installer-instance-reconcile.ps1')) {
        $source = Join-Path $helperRoot $name
        $destination = Join-Path $InstallDir $name
        if ([IO.Path]::GetFullPath($source) -ne [IO.Path]::GetFullPath($destination)) {
            Copy-Item -LiteralPath $source -Destination $destination -Force
        }
    }
    Copy-Item $LauncherSrc $LauncherDst -Force
    $prerequisitesDst = Join-Path $InstallDir 'openssh-prerequisites.ps1'
    if ([IO.Path]::GetFullPath($OpenSSHPrerequisitesSrc) -ne [IO.Path]::GetFullPath($prerequisitesDst)) {
        Copy-Item -LiteralPath $OpenSSHPrerequisitesSrc -Destination $prerequisitesDst -Force
    }
    if ([System.IO.Path]::GetFullPath($InstallerSrc) -ne
        [System.IO.Path]::GetFullPath($InstallerDst)) {
        Copy-Item $InstallerSrc $InstallerDst -Force
    }
    $pwsh = (Get-Command pwsh).Source
    $launcherArgs = @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', "`"$InstallerDst`"", 'start', '-Alias', "`"$Alias`"", '-Port', "$Port")
    if ($Tunnel) { $launcherArgs += @('-Tunnel', "`"$Tunnel`"") }
    if ($User) { $launcherArgs += @('-User', "`"$User`"") }
    if ($HostKeyBackupRoot) {
        $launcherArgs += @('-HostKeyBackupRoot', "`"$HostKeyBackupRoot`"")
    }
    # Point the Startup shortcut at conhost --headless, not pwsh directly: a .lnk
    # whose TargetPath is pwsh.exe flashes a console window at logon even with
    # WindowStyle 7 / -WindowStyle Hidden, both of which the DefTerm handoff ignores.
    # conhost --headless gives the launcher a windowless console (matches the runtime
    # Start-HostLauncher path + the agent-bridge task pattern; windows-launch-hardening #786).
    $conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
    $arguments = "--headless `"$pwsh`" " + ($launcherArgs -join ' ')
    if (Register-LogonTask -Execute $conhost -Argument $arguments) {
        # One logon trigger: a leftover shortcut would only start a second, later launch.
        if (Test-Path $StartupLnk) { Remove-Item $StartupLnk -Force }
        return
    }
    $ws = New-Object -ComObject WScript.Shell
    $shortcut = $ws.CreateShortcut($StartupLnk)
    $shortcut.TargetPath = $conhost
    $shortcut.Arguments = $arguments
    $shortcut.WorkingDirectory = $InstallDir
    $shortcut.WindowStyle = 7
    $shortcut.Description = 'agent-ssh-dtssh host launcher'
    $shortcut.Save()
}

function Register-LogonTask {
    <#
      Start the launcher at this user's logon from a per-user scheduled task
      (or at boot + logon under S4U when opted in via per-machine
      ~/.copilot-extensions/windows-task-policy.json).
    #>
    param([Parameter(Mandatory)][string]$Execute, [Parameter(Mandatory)][string]$Argument)
    try {
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $logonType = 'Interactive'
        $dtsshPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
            $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
        } elseif ($env:USERPROFILE) {
            Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
        } else { '' }
        if ($dtsshPolicyPath -and (Test-Path -LiteralPath $dtsshPolicyPath)) {
            $dpItem = Get-Item -LiteralPath $dtsshPolicyPath -Force -ErrorAction Stop
            if ($dpItem.PSIsContainer -or ($dpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $dpItem.Length -gt 16384) {
                throw 'Windows task policy must be a bounded ordinary file'
            }
            $dpDoc = [IO.File]::ReadAllText($dpItem.FullName) | ConvertFrom-Json -ErrorAction Stop
            if ($dpDoc.schema -cne 'copilot-extensions.windows-task-policy' -or
                $dpDoc.version -ne 1 -or
                ($dpDoc.version -isnot [int] -and $dpDoc.version -isnot [long])) {
                throw 'Unsupported windows-task-policy document'
            }
            $dpVal = ([string]$dpDoc.logon_type).Trim().ToLowerInvariant()
            if ($dpVal -ceq 's4u') { $logonType = 'S4U' }
            elseif ($dpVal -ceq 'interactive') { $logonType = 'Interactive' }
            else { throw "Unsupported windows-task-policy logon_type: $($dpDoc.logon_type)" }
        }
        if ($logonType -ceq 'S4U') {
            $trigger = @((New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -AtLogOn -User $user))
            $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
        } else {
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
            $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        }
        $task = @{
            TaskName  = $LogonTaskName
            Action    = New-ScheduledTaskAction -Execute $Execute -Argument $Argument -WorkingDirectory $InstallDir
            Trigger   = $trigger
            Principal = $principal
            Settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
            Description = 'agent-ssh-dtssh host launcher'
        }
        Register-ScheduledTask @task -Force -ErrorAction Stop | Out-Null
        return $true
    } catch {
        $reason = $_.Exception.Message.Trim()
        try {
            $existing = Get-LogonTask
        } catch {
            throw "Could not register the logon task '$LogonTaskName' ($reason). $($_.Exception.Message) Not falling back to the Startup shortcut while an old task may still fire; rerun once Task Scheduler responds."
        }
        # Re-registering an identical task can be refused where creating it once was
        # allowed; the registered one still starts the same launcher, so keep it.
        if ($existing -and (Test-LogonTaskCurrent -Task $existing -Execute $Execute -Argument $Argument)) {
            return $true
        }
        # A task this install registered before would still fire at logon beside the
        # shortcut, with whatever alias, port and tunnel it was given then.
        if ($existing) {
            try {
                Unregister-ScheduledTask -TaskName $LogonTaskName -Confirm:$false -ErrorAction Stop
            } catch {
                throw "Could not update the logon task '$LogonTaskName' ($reason) or remove it ($($_.Exception.Message.Trim())); remove it, then rerun."
            }
        }
        Write-Warning "Could not register the logon task '$LogonTaskName' ($reason); using the Startup-folder shortcut, which can start late on a busy logon."
        return $false
    }
}

function Test-LogonTaskCurrent {
    # Whether a registered task already runs exactly this launcher at this user's logon.
    param([Parameter(Mandatory)]$Task, [Parameter(Mandatory)][string]$Execute, [Parameter(Mandatory)][string]$Argument)
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    # Task Scheduler reports a bare or qualified account name: compare the SIDs they resolve to.
    $isMe = {
        param($name)
        if (-not $name) { return $false }
        try { return ([Security.Principal.NTAccount]"$name").Translate([Security.Principal.SecurityIdentifier]).Value -eq $sid }
        catch { return "$name" -eq $sid }
    }
    $actions = @($Task.Actions)
    $triggers = @($Task.Triggers)
    $desiredLogon = 'Interactive'
    $dtsshPolicyPath = if ($env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY) {
        $env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY.Trim()
    } elseif ($env:USERPROFILE) {
        Join-Path (Join-Path $env:USERPROFILE '.copilot-extensions') 'windows-task-policy.json'
    } else { '' }
    if ($dtsshPolicyPath -and (Test-Path -LiteralPath $dtsshPolicyPath)) {
        $dpItem = Get-Item -LiteralPath $dtsshPolicyPath -Force -ErrorAction Stop
        if (-not $dpItem.PSIsContainer -and -not ($dpItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $dpItem.Length -le 16384) {
            $dpDoc = [IO.File]::ReadAllText($dpItem.FullName) | ConvertFrom-Json -ErrorAction Stop
            if ($dpDoc.schema -ceq 'copilot-extensions.windows-task-policy' -and $dpDoc.version -eq 1 -and
                (([string]$dpDoc.logon_type).Trim().ToLowerInvariant() -ceq 's4u')) {
                $desiredLogon = 'S4U'
            }
        }
    }
    $logonTrigger = @($triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' -and $_.Enabled })
    $bootTrigger = @($triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' -and $_.Enabled })
    $triggersMatch = if ($desiredLogon -ceq 'S4U') {
        $triggers.Count -eq 2 -and $logonTrigger.Count -eq 1 -and $bootTrigger.Count -eq 1 -and (& $isMe $logonTrigger[0].UserId)
    } else {
        $triggers.Count -eq 1 -and $logonTrigger.Count -eq 1 -and (& $isMe $logonTrigger[0].UserId)
    }
    return $Task.Settings.Enabled -and $triggersMatch -and
        $actions.Count -eq 1 -and $actions[0].Execute -eq $Execute -and $actions[0].Arguments -eq $Argument -and
        $actions[0].WorkingDirectory -eq $InstallDir -and
        (& $isMe $Task.Principal.UserId) -and
        "$($Task.Principal.LogonType)" -eq $desiredLogon
}

function Get-LogonTask {
    # Where the ScheduledTasks module is unavailable, a Startup-only install stays manageable.
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return $null }
    # Only a genuine not-found means "no task"; any other failure leaves it unknown and throws,
    # so no caller falls back to the shortcut beside a task that may still fire.
    try {
        return Get-ScheduledTask -TaskName $LogonTaskName -ErrorAction Stop
    } catch {
        if ($_.CategoryInfo.Category -eq 'ObjectNotFound') { return $null }
        throw "Could not tell whether the logon task '$LogonTaskName' exists: $($_.Exception.Message.Trim())"
    }
}

function Unregister-LogonTask {
    if (Get-LogonTask) { Unregister-ScheduledTask -TaskName $LogonTaskName -Confirm:$false }
}

function Start-DetachedHostLauncher {
    <#
      Start the watchdog launcher outside the caller's lifetime. Win32_Process.Create
      re-parents it under the WMI provider host, so neither the installer's Job (an
      SSH session's, an updater's) nor the session that ran the installer takes the
      host down when it ends -- a Start-Process child stays in that Job. conhost
      --headless keeps it windowless; it runs from $InstallDir, never the payload.
      A WMI child would otherwise get the provider's environment, so this process's
      complete environment (PATH, LOCALAPPDATA and any override) is passed through
      Win32_ProcessStartup, exactly as Start-Process would inherit it.
      Returns the new pid, or $null.
    #>
    param([Parameter(Mandatory)][string[]]$LauncherArgs)
    $conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
    $pwsh = (Get-Command pwsh).Source
    $commandLine = "`"$conhost`" --headless `"$pwsh`" " + ($LauncherArgs -join ' ')
    try {
        $environment = [string[]]@(
            [Environment]::GetEnvironmentVariables().GetEnumerator() |
                ForEach-Object { "$($_.Key)=$($_.Value)" }
        )
        $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -ErrorAction Stop `
            -Property @{ EnvironmentVariables = $environment }
        $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -ErrorAction Stop `
            -Arguments @{
                CommandLine = $commandLine
                CurrentDirectory = $InstallDir
                ProcessStartupInformation = $startup
            }
        if ($r.ReturnValue -eq 0 -and $r.ProcessId) { return [int]$r.ProcessId }
        Write-Warning "Win32_Process.Create returned $($r.ReturnValue) for the dtssh host launcher"
    } catch {
        Write-Warning "Win32_Process.Create failed for the dtssh host launcher: $($_.Exception.Message)"
    }
    return $null
}

function Assert-HostLauncherPython {
    # The launcher runs a Python daemon-instance helper. Check up front so a box
    # without Python fails here with the remedy, not as a host that exits before
    # writing any log. The Microsoft Store alias stub is not an interpreter.
    $python = Get-Command -Name python -All -CommandType Application -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notmatch '[\\/]WindowsApps[\\/]' } | Select-Object -First 1
    if ($python) {
        # Same isolation flags as the daemon-instance helper, so a stale PYTHONHOME can't fail a usable interpreter.
        & $python.Source -I -S -B -X utf8 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>$null
        if ($LASTEXITCODE -eq 0) { return }
    }
    throw 'The dtssh host launcher needs Python 3.10+ available as python on PATH (the Microsoft Store alias stub does not count). Install Python for this user, then rerun.'
}

function Start-HostLauncher {
    param([switch]$Foreground)
    $script:LauncherWaitingForAuth = $false
    if (Get-HostProcess) { Write-Host "dtssh host already running"; return }
    # Every SSH session inherits the host's environment. An agent shell's
    # GIT_EXEC_PATH can name a bundled git without the https remote helper,
    # which would break every git fetch/clone/push over SSH.
    Remove-Item Env:GIT_EXEC_PATH -ErrorAction SilentlyContinue
    Assert-HostLauncherPython
    if (-not (Test-Path $LauncherDst)) { throw "Launcher not installed: $LauncherDst" }
    $args = @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', "`"$LauncherDst`"", '-Alias', $Alias, '-Port', "$Port")
    if ($Tunnel) { $args += @('-Tunnel', $Tunnel) }
    if ($User) { $args += @('-User', $User) }
    if ($Foreground) {
        # The caller IS the supervisor here (the dispatch companion): it owns the
        # launcher's lifetime and waits on it.
        # conhost --headless: -WindowStyle Hidden alone is ignored by the DefTerm
        # handoff and can flash a console (windows-launch-hardening #786).
        # daemon-spawn: allow the foreground supervisor waits on this child and owns its lifetime
        $launcherProc = Start-Process -FilePath 'conhost.exe' `
            -ArgumentList (@('--headless', 'pwsh') + $args) `
            -WorkingDirectory $InstallDir `
            -WindowStyle Hidden `
            -PassThru
        $deadline = (Get-Date).AddSeconds(40)
        $authWaitNoted = $false
        while ($true) {
            if ($launcherProc.HasExited) {
                throw "dtssh host did not stay running; check $InstallDir\dtssh-host.log"
            }
            if (Get-HostProcess) {
                Wait-DtsshHostIdentity
                $launcherProc.WaitForExit()
                return
            }
            $liveStatus = Read-LiveLauncherStatus
            $waitingForAuth = ($liveStatus -and $liveStatus.IsLive -and $liveStatus.Status.state -ceq 'auth_required')
            if ($waitingForAuth) {
                if (-not $authWaitNoted) {
                    Write-Warning "dtssh host launcher is alive and waiting for Dev Tunnels sign-in; run 'dtssh login' to restore remote SSH access"
                    $authWaitNoted = $true
                }
                $deadline = (Get-Date).AddSeconds(40)
                Start-Sleep -Seconds 2
                continue
            }
            if ((Get-Date) -ge $deadline) { break }
            Start-Sleep -Seconds 2
        }
        try {
            if (-not $launcherProc.HasExited) {
                Stop-Process -Id $launcherProc.Id -Force -ErrorAction SilentlyContinue
            }
        } catch { }
        throw "dtssh host did not stay running; check $InstallDir\dtssh-host.log"
    }
    if (-not (Start-DetachedHostLauncher -LauncherArgs $args)) {
        # daemon-spawn: allow last resort when WMI is unavailable; the host then lives only as long as this caller
        Start-Process -FilePath 'conhost.exe' -ArgumentList (@('--headless', 'pwsh') + $args) `
            -WorkingDirectory $InstallDir -WindowStyle Hidden | Out-Null
        Write-Warning 'dtssh host launcher started inside this process tree; it stops when this session ends'
    }
    # Poll instead of a single fixed-delay check: a binary that `Install-Dtssh`
    # just downloaded/replaced, or a cold tunnel negotiation, can take longer
    # than a blind 8s wait to report a running host process -- which produced a
    # false "did not stay running" warning even though the host (or its
    # independent watchdog) came up moments later (dotfiles#2070). Poll every 2s
    # up to 40s total and return as soon as the process is observed; only warn
    # once that whole window is exhausted.
    $deadline = (Get-Date).AddSeconds(40)
    do {
        if (Get-HostProcess) { Write-Host "dtssh host started for $Alias on port $Port"; return }
        $liveStatus = Read-LiveLauncherStatus
        if ($liveStatus -and $liveStatus.IsLive -and $liveStatus.Status.state -ceq 'auth_required') {
            $script:LauncherWaitingForAuth = $true
            Write-Warning "dtssh host launcher is waiting for Dev Tunnels sign-in; run 'dtssh login' (host will start automatically once signed in)"
            return
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    Write-Warning "dtssh host did not stay running; check $InstallDir\dtssh-host.log"
}

function Stop-HostLauncher {
    $procs = @(Get-HostProcess)
    foreach ($proc in $procs) { Stop-Process -Id $proc.ProcessId -Force }
    $listeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($listenerPid in @($listeners.OwningProcess | Sort-Object -Unique | Where-Object { $_ })) {
        $process = Get-Process -Id $listenerPid -ErrorAction SilentlyContinue
        if ($process -and $process.Name -eq 'sshd') { Stop-Process -Id $listenerPid -Force }
    }
}

function Stop-Launcher {
    <#
      Retire the self-healing watchdog launcher pwsh so (a) `update` reloads new
      launcher code instead of the old watchdog continuing to run, and (b) a box
      migrating off the LEGACY dotfiles host doesn't leave a competing watchdog
      fighting for the port/tunnel (dotfiles#401). Stops:
        - this plugin's launcher   (%LOCALAPPDATA%\agent-ssh-dtssh\dtssh-host-launcher.ps1)
        - the legacy dotfiles one  (%LOCALAPPDATA%\dtssh-service\dtssh-host-launcher.ps1)
      and removes the legacy `dtssh-host.lnk` Startup shortcut. Never touches the
      current process (matched by path, and $PID-guarded).
    #>
    $legacyLnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'dtssh-host.lnk'
    if (Test-Path $legacyLnk) {
        Remove-Item $legacyLnk -Force -ErrorAction SilentlyContinue
        Write-Host "Retired legacy Startup shortcut: dtssh-host.lnk"
    }
    $watchdogs = Get-CimInstance Win32_Process -Filter "Name='pwsh.exe'" -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and $_.CommandLine -and (
            $_.CommandLine -like '*agent-ssh-dtssh\dtssh-host-launcher.ps1*' -or
            $_.CommandLine -like '*dtssh-service\dtssh-host-launcher.ps1*'
        )
    }
    foreach ($w in @($watchdogs)) {
        try {
            Stop-Process -Id $w.ProcessId -Force -ErrorAction SilentlyContinue
            Write-Host "Stopped launcher watchdog (pid $($w.ProcessId))"
        } catch { }
    }
}

switch ($Action) {
    { $_ -in @('install', 'update') } {
        $helperRoot = Get-DaemonInstanceHelperRoot
        . (Join-Path $helperRoot 'installer-instance-reconcile.ps1')
        Invoke-InstallerInstanceReconcile -HelperRoot $helperRoot -RuntimeRoot $InstallDir
        # Validation requires ssh-keygen. Provision it while the existing host
        # is still running so a rebuilt machine can restore before any outage.
        Install-HostIdentityValidationTools
        # Preserve or restore the host identity before stopping anything. This
        # keeps client pins stable even when dtssh recreates its state directory.
        Sync-DtsshHostIdentity
        # Retire any legacy/own watchdog + host child FIRST: this frees the locked
        # dtssh.exe so `update` can replace the binary, prevents double-hosting on a
        # migration off the legacy dotfiles host (dotfiles#401), and makes `update`
        # reload new launcher code. No-op on a clean first install. Skipped under
        # -NoStart, where Install-Dtssh's rename-aside still lets the binary be
        # swapped under a still-running host.
        if (-not $NoStart) {
            Stop-Launcher
            Stop-HostLauncher
        }
        Install-Dtssh -Force:($Action -eq 'update')
        Install-OpenSSHBinaries
        Install-ShimFreeDevTunnel -BinDir $DtsshDir | Out-Null
        Assert-Login
        Install-Shortcut
        Write-DispatchCompanionConfig
        if (-not $NoStart) { Start-HostLauncher }
        # A fresh install creates its host key during first launch. Persist it
        # immediately so the next convergence can restore the same identity,
        # unless the detached launcher is explicitly waiting for Dev Tunnels sign-in.
        if (-not $NoStart -and -not $script:LauncherWaitingForAuth) { Wait-DtsshHostIdentity }
        Write-Host "Done. On clients: dtssh discover; ssh $Alias"
    }
    'uninstall' {
        if ($DryRun) {
            Write-Host '(dry run -- nothing will be changed)' -ForegroundColor Yellow
            Write-Host '[dry-run] would stop launcher + host launcher'
            try {
                if (Get-LogonTask) { Write-Host "[dry-run] would remove logon task: $LogonTaskName" }
            } catch { Write-Host "[dry-run] would refuse: $($_.Exception.Message)" }
            if (Test-Path $StartupLnk) { Write-Host "[dry-run] would remove Startup shortcut: $StartupLnk" }
            if (Test-Path $CompanionConfigPath) { Write-Host "[dry-run] would remove dispatch companion config: $CompanionConfigPath" }
            Write-Host "[dry-run] existing dtssh tunnel/client state would be left intact"
            Write-Host 'dtssh host uninstall dry run complete -- nothing was changed' -ForegroundColor Yellow
        } else {
            Stop-Launcher
            Stop-HostLauncher
            Unregister-LogonTask
            if (Test-Path $StartupLnk) { Remove-Item $StartupLnk -Force }
            Remove-DispatchCompanionConfig
            Write-Host "Removed launcher. Existing dtssh tunnel/client state is left intact."
        }
    }
    'start' {
        Install-HostIdentityValidationTools
        Sync-DtsshHostIdentity
        Install-OpenSSHBinaries
        Write-DispatchCompanionConfig
        if ($ForegroundLauncher) {
            Start-HostLauncher -Foreground
        } else {
            Start-HostLauncher
            if (-not $script:LauncherWaitingForAuth) { Wait-DtsshHostIdentity }
        }
    }
    'stop' { Stop-Launcher; Stop-HostLauncher }
    'status' {
        if (Test-Path $DtsshExe) { Write-Host "dtssh: $(& $DtsshExe version 2>&1 | Select-Object -First 1)" } else { Write-Warning 'dtssh not installed' }
        $authState = Get-DevTunnelAuthState -DtsshPath $DtsshExe
        $launcherStatus = Read-LiveLauncherStatus
        $tid = if ($Tunnel -and $Tunnel.Trim()) {
            $Tunnel.Trim()
        } else {
            $rec = Join-Path $env:LOCALAPPDATA "dtssh\host\service-$Alias.tunnel"
            if (Test-Path $rec) { (Get-Content $rec -Raw -ErrorAction SilentlyContinue).Trim() } else { '' }
        }
        $showAuthError = $false
        $tunnelStatusLine = $null
        if ($tid) {
            $devtunnel = Get-DevTunnelExe -DtsshPath $DtsshExe
            if ($devtunnel) {
                $prevPref = $ErrorActionPreference
                try {
                    $ErrorActionPreference = 'Continue'
                    $showRaw = @(& $devtunnel show $tid 2>&1)
                    $showCode = $LASTEXITCODE
                } finally {
                    $ErrorActionPreference = $prevPref
                }
                $showText = ($showRaw | ForEach-Object { "$_" }) -join "`n"
                if ($showCode -ne 0 -and (Test-DevTunnelAuthError -Text $showText)) {
                    $showAuthError = $true
                    $tunnelStatusLine = "tunnel ${tid}: sign-in required (run 'dtssh login')"
                } elseif ($showCode -eq 0 -and $showText -match 'Host connections\s*:\s*(\d+)') {
                    $tunnelStatusLine = "tunnel ${tid}: $($Matches[1]) host connection(s)"
                } else {
                    $tunnelStatusLine = "tunnel: $tid"
                }
            } else {
                $tunnelStatusLine = "tunnel: $tid (devtunnel CLI not found; cannot report host connections)"
            }
        }
        $authRequired = (
            $authState.State -ceq 'auth_required' -or
            $showAuthError -or
            ($launcherStatus -and $launcherStatus.IsLive -and $launcherStatus.Status.auth_required -eq $true)
        )
        if ($authRequired) {
            $authDetail = if ($authState.State -ceq 'auth_required' -and $authState.Detail) {
                $authState.Detail
            } elseif ($launcherStatus -and $launcherStatus.IsLive -and $launcherStatus.Status.reason) {
                "$($launcherStatus.Status.reason)"
            } elseif ($showAuthError) {
                'devtunnel show reported login required'
            } else {
                'sign-in expired or missing'
            }
            $retryHint = if ($launcherStatus -and $launcherStatus.IsLive -and $launcherStatus.Status.next_retry_at) {
                "; next launcher check at $($launcherStatus.Status.next_retry_at)"
            } else { '' }
            Write-Warning "devtunnel sign-in required ($authDetail): run 'dtssh login' to restore remote SSH access$retryHint"
        } elseif ($authState.State -ceq 'authenticated') {
            Write-Host 'devtunnel auth: logged in'
        }
        $sshd = Get-SshdExe; if ($sshd) { Write-Host "sshd: $sshd" } else { Write-Warning 'sshd not found' }
        $running = @(Get-HostProcess); if ($running) { Write-Host "host running: $(@($running).ProcessId -join ',')" } elseif ($authRequired) { Write-Warning "host not running (waiting for Dev Tunnels sign-in; run 'dtssh login')" } else { Write-Warning 'host not running' }
        $sshdUp = $false
        $c = $null
        try {
            $c = [System.Net.Sockets.TcpClient]::new()
            $iar = $c.BeginConnect('127.0.0.1', $Port, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(3000)) {
                $c.EndConnect($iar)
                if ($c.Connected) {
                    # Read the SSH banner, not just the TCP connect: a wedged sshd
                    # (pre-auth slots saturated past MaxStartups) still accepts TCP
                    # but never banners, so a connect-only check falsely reports
                    # healthy while remote reach is broken. Accumulate >= 4 bytes so
                    # a banner split across TCP segments isn't a false negative.
                    $s = $c.GetStream(); $s.ReadTimeout = 3000
                    $buf = [byte[]]::new(64); $got = 0
                    while ($got -lt 4) {
                        $n = $s.Read($buf, $got, $buf.Length - $got)
                        if ($n -le 0) { break }
                        $got += $n
                    }
                    $sshdUp = ($got -ge 4) -and [System.Text.Encoding]::ASCII.GetString($buf, 0, $got).StartsWith('SSH-')
                }
            }
        } catch { $sshdUp = $false } finally { if ($c) { $c.Dispose() } }
        if ($sshdUp) { Write-Host "sshd serving: 127.0.0.1:$Port (SSH banner OK)" }
        elseif ($authRequired -and -not $running) {
            Write-Warning "sshd NOT serving on :$Port -- dtssh host is paused until Dev Tunnels sign-in is restored (run 'dtssh login')"
        } else {
            $est = @(Get-NetTCPConnection -LocalPort $Port -State Established -ErrorAction SilentlyContinue).Count
            Write-Warning "sshd NOT serving on :$Port -- accepts TCP but no SSH banner (dead sshd child #576, or a MaxStartups wedge: $est established pre-auth connection(s)). Remote reach is broken even if the tunnel shows connected; restart the host (install-host.ps1 stop; start)."
        }
        $wd = @(Get-CimInstance Win32_Process -Filter "Name='pwsh.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*agent-ssh-dtssh\dtssh-host-launcher.ps1*' })
        if ($wd) { Write-Host "watchdog running: $($wd.ProcessId -join ',')" } else { Write-Warning 'watchdog not running (host will not self-heal or restart on child exit)' }
        if ($launcherStatus) {
            if ($launcherStatus.IsLive) {
                Write-Host "launcher status: $($launcherStatus.Path) (state=$($launcherStatus.Status.state))"
            } else {
                Write-Host "launcher status: $($launcherStatus.Path) (stale/exited; last state=$($launcherStatus.Status.state))"
            }
        }
        if ($tunnelStatusLine) { Write-Host $tunnelStatusLine }
        if (Test-Path $CompanionConfigPath) {
            Write-Host "dispatch companion config: $CompanionConfigPath"
        } else {
            Write-Warning 'dispatch companion launch config missing'
        }
        $logonTask = $null; $logonTaskError = $null
        try { $logonTask = Get-LogonTask } catch { $logonTaskError = $_.Exception.Message }
        if ($logonTaskError) {
            Write-Warning "logon task: unknown ($logonTaskError)"
        } elseif ($logonTask) {
            Write-Host "logon task: $LogonTaskName"
        } elseif (Test-Path $StartupLnk) {
            Write-Host "startup shortcut: $StartupLnk (can start late on a busy logon; rerun install to switch to a logon task)"
        } else {
            Write-Warning 'logon launcher missing (dispatch companion supervision can still restore launcher presence)'
        }
        $backupDirectory = Get-HostIdentityDirectory
        if (Test-Path -LiteralPath $backupDirectory -PathType Container) {
            Write-Host "durable host identity: $backupDirectory"
        } else {
            Write-Host "durable host identity: pending first successful host launch ($backupDirectory)"
        }
    }
}
