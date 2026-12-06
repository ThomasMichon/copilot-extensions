# Installation driver lifecycle contract: vault-stamp-v1
# Installation driver lifecycle contract: logger-install-v1
# Installation driver lifecycle contract: bridge-install-v1
# Installation driver lifecycle contract: ssh-command-v1
# Installation driver lifecycle contract: logger-command-v1
# Installation driver lifecycle contract: bridge-command-v1
# Installation driver lifecycle contract: mcp-recipes-v1
# Installation driver lifecycle contract: budget-install-v1
# Installation driver lifecycle contract: dispatch-first-use-v1
param(
    [Parameter(Mandatory)][string]$Root,
    [Parameter(Mandatory)][string]$Payload,
    [Parameter(Mandatory)][string]$RuntimeRoot,
    [Parameter(Mandatory)][string]$Project,
    [ValidateSet('launch', 'owner')][string]$Mode = 'launch',
    [string]$ExpectedSource,
    [string]$ReceiptLog,
    [ValidateSet('default', 'client-only')][string]$ServiceMode = 'default',
    [ValidateSet('provision', 'stamp', 'stamp-provision', 'install')][string]$InstallerAction = 'provision',
    [switch]$Wait
)
$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$Mode = $Mode.ToLowerInvariant()
$ServiceMode = $ServiceMode.ToLowerInvariant()
$InstallerAction = $InstallerAction.ToLowerInvariant()
if ($InstallerAction -cne 'provision' -and $ServiceMode -cne 'default') {
    throw 'Client-only selection requires the provision action.'
}
if (Test-Path Env:UPDATE_DRIVER_WITNESS) {
    throw 'Nested first-use submission is unsupported; retain the current installation owner.'
}
if ($env:OS -ne 'Windows_NT' -or $PSVersionTable.PSEdition -ne 'Desktop' -or $PSVersionTable.PSVersion -lt [version]'5.1') {
    throw 'Native first-use admission requires stock Windows PowerShell 5.1.'
}
$foundation = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
. (Join-Path $foundation 'src\update_driver\foundation.ps1')
foreach ($path in @($Payload, $Project)) {
    $null = [CopilotExtensions.NativeFoundationState]::CheckPath($path, $true, $false)
}
$null = [CopilotExtensions.NativeFoundationState]::CheckPath($RuntimeRoot, $true, $true)
foreach ($path in @($Payload, $RuntimeRoot)) {
    if ([StringComparer]::OrdinalIgnoreCase.Equals($Root, $path) -or
        $Root.StartsWith($path.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -or
        $path.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Execution root must be separate from owning payload and installation.'
    }
}
$invocation = [IO.File]::ReadAllText((Join-Path $Payload 'payload-invocation.json')) | ConvertFrom-Json
$identity = [IO.File]::ReadAllText((Join-Path $Payload 'plugin.json')) | ConvertFrom-Json
$plugin = $identity.name
switch -CaseSensitive ($plugin) {
    'agent-vault' { $prefix = 'AGENT_VAULT' }
    'agent-pull-requests' { $prefix = 'AGENT_PULL_REQUESTS' }
    'agent-ssh' { $prefix = 'AGENT_SSH' }
    'agent-codespaces' { $prefix = 'AGENT_CODESPACES' }
    'agent-logger' { $prefix = 'AGENT_LOGGER' }
    'agent-bridge' { $prefix = 'AGENT_BRIDGE' }
    'agent-mcp' { $prefix = 'AGENT_MCP' }
    'budget-guidance' { $prefix = 'BUDGET_GUIDANCE' }
    'agent-dispatch' { $prefix = 'AGENT_DISPATCH' }
    default { throw 'Owning payload does not declare the fixed first-use provision recipe.' }
}
if ($InstallerAction -ceq 'stamp-provision' -and $plugin -cne 'agent-ssh') {
    throw 'Stamp-to-selected-snapshot provisioning requires SSH.'
}
if ($InstallerAction -ceq 'install' -and $plugin -cnotin @('agent-logger', 'agent-bridge', 'budget-guidance')) {
    throw 'Fixed install action requires Logger, Bridge or Budget.'
}
if ($plugin -ceq 'budget-guidance' -and (
    $RuntimeRoot -ine (Join-Path $env:USERPROFILE '.budget-guidance') -or
    [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($Payload)) -ine
        (Join-Path $env:USERPROFILE '.copilot\installed-plugins') -or
    [IO.Path]::GetFileName($Payload) -cne 'budget-guidance'
)) { throw 'Budget first use requires its canonical installed payload and default legacy root.' }
if ($plugin -ceq 'agent-logger') {
    foreach ($helper in @(
        'command_binding.py', 'command_lifecycle.py', 'installer_engine.py',
        'installation-context\installation_context.py'
    )) {
        if (-not [IO.File]::Exists((Join-Path $Payload "scripts\$helper"))) {
            throw 'Logger first use requires its complete materialized installation and lifecycle helpers.'
        }
    }
}
if ($plugin -cin @('agent-bridge', 'agent-dispatch')) {
    $label = if ($plugin -ceq 'agent-bridge') { 'Bridge' } else { 'Dispatch' }
    foreach ($helper in @(
        'installer-engine.ps1', 'installer-engine.sh',
        'installer_engine.py', 'installer_engine_process.py', 'runtime_launcher.py',
        'installer_wheel_inputs.py', 'installer_wheel_snapshot.py', 'installer_wheel_acquisition.py',
        'installer_dependency_policy.py', 'installer_dependency_config.py', 'installer_dependency_arguments.py',
        'installation-context\installation_context.py',
        'installation-context\installation-context.ps1', 'installation-context\installation-context.sh',
        'install.ps1', 'install.sh',
        'versioned_runtime_native.ps1', 'versioned_runtime.py',
        'versioned_runtime_construction.py', 'versioned_runtime_source.py',
        'versioned_runtime_publication.py', 'versioned_runtime_leases.py'
    )) {
        if (-not [IO.File]::Exists((Join-Path $Payload "scripts\$helper"))) {
            throw "$label first use requires its complete materialized installation helpers."
        }
    }
    $ownHelpers = if ($plugin -ceq 'agent-bridge') {
        @('repair-scheduled-task.ps1', 'installer_engine_health.py')
    } else {
        @('installer_provider_roots.py', 'versioned_runtime_identity.py',
          'installation-context\cold-first-use.ps1',
          'bootstrap-uv.ps1', 'bootstrap-uv.sh', 'installer-instance-python-version.txt',
          'installer_driver.py', 'installer-instance-reconcile.ps1', 'installer-instance-reconcile.sh',
          'installer_instance_reconcile.py', 'installer_engine_health.py', 'installer_retained_content.py',
          'installer_source_build.py', 'installer_source_wheel_cache.py',
          'versioned_runtime_cache.py', 'daemon_instance_runtime.pyz',
          'source-runtime.ps1', 'source-runtime.sh', 'supervisor-lifecycle.ps1', 'base-python.ps1',
          'runtime-gate.ps1', 'runtime-gate.sh', 'resolve-runtime.ps1', 'resolve-runtime.sh')
    }
    foreach ($helper in $ownHelpers) {
        if (-not [IO.File]::Exists((Join-Path $Payload "scripts\$helper"))) {
            throw "$label first use requires its complete materialized installation helpers."
        }
    }
    if ($plugin -ceq 'agent-dispatch') {
        if (-not [IO.File]::Exists((Join-Path $Payload 'src\agent_dispatch\windows-scheduling.ps1')) -or
            ((Test-Path -LiteralPath (Join-Path $RuntimeRoot 'action-controls.json')) -and
             -not [IO.File]::Exists((Join-Path $Payload 'scripts\action_controls.py')))) {
            throw 'Dispatch first use requires its complete materialized installation helpers.'
        }
        if (Test-Path Env:AGENT_DISPATCH_INSTALLATION_CONFIG) {
            throw 'Dispatch first use requires its default installation policy.'
        }
        foreach ($control in @('COPILOT_PLUGIN_INSTALL_SMOKE', 'COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP',
            'COPILOT_PLUGIN_INSTALL_SMOKE_GRANDCHILD')) {
            if (Test-Path ("Env:" + $control)) {
                throw 'Dispatch first use does not support installer smoke controls.'
            }
        }
    }
}
if ($plugin -ceq 'agent-mcp') {
    if ($invocation.installerLifecycle -isnot [bool] -or -not $invocation.installerLifecycle -or
        $invocation.inProcessCatalog -isnot [bool] -or -not $invocation.inProcessCatalog -or
        $invocation.windowsCatalogShim -isnot [string] -or $invocation.windowsCatalogShim -cne 'cmd') {
        throw 'MCP first use requires its native installer lifecycle and CMD catalog.'
    }
    foreach ($helper in @(
        'init.ps1', 'init.sh', 'installer-engine.ps1', 'installer-engine.sh',
        'installer_engine.py', 'installer_engine_process.py', 'runtime_launcher.py',
        'installer_wheel_inputs.py', 'installer_wheel_snapshot.py', 'installer_wheel_acquisition.py',
        'installer_dependency_policy.py', 'installer_dependency_config.py', 'installer_dependency_arguments.py',
        'installer_source_build.py', 'installer_source_wheel_cache.py',
        'installation-context\installation_context.py',
        'installation-context\installation-context.ps1', 'installation-context\installation-context.sh',
        'installer-instance-reconcile.ps1', 'installer-instance-reconcile.sh',
        'installer_instance_reconcile.py', 'command_binding.py', 'command_lifecycle.py',
        'versioned_runtime_native.ps1', 'versioned_runtime.py',
        'versioned_runtime_construction.py', 'versioned_runtime_source.py',
        'versioned_runtime_publication.py', 'versioned_runtime_leases.py', 'uninstall-profile.json'
    )) {
        if (-not [IO.File]::Exists((Join-Path $Payload "scripts\$helper"))) {
            throw 'MCP first use requires its complete materialized installation helpers.'
        }
    }
}
if ($plugin -ceq 'agent-dispatch' -and (
    $invocation.installerLifecycle -isnot [bool] -or -not $invocation.installerLifecycle -or
    $invocation.windowsCatalogShim -isnot [string] -or $invocation.windowsCatalogShim -cne 'cmd'
)) {
    throw 'Dispatch first use requires its native lifecycle and CMD catalog declaration.'
}
if ($plugin -cin @('agent-ssh', 'agent-codespaces', 'agent-logger', 'agent-bridge', 'agent-mcp', 'agent-dispatch')) {
    $label = @{ 'agent-ssh' = 'SSH'; 'agent-codespaces' = 'CodeSpaces'; 'agent-logger' = 'Logger'; 'agent-bridge' = 'Bridge'; 'agent-mcp' = 'MCP'; 'agent-dispatch' = 'Dispatch' }[$plugin]
    $sshDeclaration = @{
        legacyRuntimeRoot = '.' + $plugin
        payloadRootEnv = $prefix + '_PAYLOAD_ROOT'
    }
    if ($plugin -cne 'agent-logger') { $sshDeclaration.module = $plugin.Replace('-', '_') }
    foreach ($field in $sshDeclaration.GetEnumerator()) {
        $value = $invocation.PSObject.Properties[$field.Key]
        if ($null -eq $value -or $value.Value -isnot [string] -or $value.Value -cne $field.Value) {
            throw "$label first use requires its declared native runtime gate."
        }
    }
    if ($invocation.payloadDispatcher -isnot [PSCustomObject] -or
        $invocation.payloadDispatcher.posix -isnot [string] -or
        $invocation.payloadDispatcher.windows -isnot [string] -or
        $invocation.payloadDispatcher.posix -cne 'scripts/runtime-gate.sh' -or
        $invocation.payloadDispatcher.windows -cne 'scripts/runtime-gate.ps1' -or
        @($invocation.payloadDispatcher.PSObject.Properties).Count -ne 2) {
        throw "$label first use requires its declared native runtime gate."
    }
}
if ($plugin -cin @('agent-codespaces', 'agent-logger', 'agent-bridge', 'agent-mcp', 'agent-dispatch') -and (
    (Test-Path ("Env:" + $prefix + '_INSTALLATION_ID')) -or
    $RuntimeRoot -ine (Join-Path $env:USERPROFILE ('.' + $plugin)) -or
    -not (
        ([IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($Payload)) -ieq
            (Join-Path $env:USERPROFILE '.copilot\installed-plugins') -and
            [IO.Path]::GetFileName($Payload) -ceq $plugin) -or
        ($plugin -cin @('agent-logger', 'agent-bridge') -and $InstallerAction -ceq 'provision' -and
            [IO.Path]::GetDirectoryName($Payload) -ieq (Join-Path $RuntimeRoot 'snapshots'))
    ))) {
    throw "$label first use requires its canonical installed payload and default legacy root."
}
if ($plugin -cin @('agent-pull-requests', 'agent-ssh', 'agent-logger', 'agent-bridge')) {
    $label = @{ 'agent-ssh' = 'SSH'; 'agent-logger' = 'Logger'; 'agent-bridge' = 'Bridge'; 'agent-pull-requests' = 'Pull Requests' }[$plugin]
    $installed = [IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($Payload)) -ieq
        (Join-Path $env:USERPROFILE '.copilot\installed-plugins') -and
        ($plugin -ceq 'agent-pull-requests' -or [IO.Path]::GetFileName($Payload) -ceq $plugin)
    $snapshot = [IO.Path]::GetDirectoryName($Payload) -ieq (Join-Path $RuntimeRoot 'snapshots')
    if ($RuntimeRoot -ine (Join-Path $env:USERPROFILE ('.' + $plugin)) -or
        -not ($installed -or $snapshot)) {
        throw "$label first use requires its canonical installed payload or selected legacy snapshot."
    }
    if ($snapshot) {
        $receiptPath = Join-Path $Payload 'snapshot-provenance.json'
        $null = [CopilotExtensions.NativeFoundationState]::CheckPath($receiptPath, $false, $false)
        $receipt = [IO.File]::ReadAllText($receiptPath) | ConvertFrom-Json
        if ($receipt.schema -cne 'copilot-extensions.legacy-snapshot-source') {
            throw "$label first use requires canonical selected snapshot provenance."
        }
        if ($plugin -ceq 'agent-bridge') {
            $sourcePath = Join-Path $Payload 'runtime-source.json'
            $null = [CopilotExtensions.NativeFoundationState]::CheckPath($sourcePath, $false, $false)
            $selectedSource = [IO.File]::ReadAllText($sourcePath) | ConvertFrom-Json
            if ($selectedSource.schema -cne 'copilot-extensions.runtime-source' -or
                $selectedSource.plugin -cne $plugin -or
                $selectedSource.package_version -cne $identity.version -or
                $selectedSource.runtime_version -cne [IO.Path]::GetFileName($Payload)) {
                throw 'Bridge first use requires its source-qualified selected snapshot.'
            }
        }
    }
}
if ($ServiceMode -ceq 'client-only' -and $plugin -cne 'agent-vault') {
    throw 'Client-only selection is unsupported by the owning installer.'
}
$noSelf = $prefix + '_NO_SELFPROVISION'
if ([Environment]::GetEnvironmentVariable($noSelf) -or
    ($plugin -ceq 'agent-pull-requests' -and (Test-Path ("Env:" + $noSelf))) -or
    (Test-Path ("Env:" + $prefix + '_PINNED_CONTEXT'))) {
    throw 'Owning plugin first-use provisioning is disabled for this invocation.'
}
$installer = if ($null -eq $invocation.PSObject.Properties['installer']) {
    'install'
} else { $invocation.installer }
$recipe = @{
    schema = 'copilot-extensions.payload-invocation'
    noSelfProvisionEnv = $noSelf
    installationContext = 'required'
}
if ($plugin -ceq 'budget-guidance') {
    $recipe.Remove('installationContext')
    $recipe.module = 'budget_guidance'
    $recipe.runtimeRoot = '.budget-guidance'
    $recipe.pythonLauncher = 'uv'
    $recipe.installer = 'install'
    if ($invocation.bootstrapPython -isnot [string] -or
        $invocation.bootstrapPython -cnotmatch '\A3\.[0-9]+\.[0-9]+\z' -or
        $invocation.installerLifecycle -isnot [bool] -or -not $invocation.installerLifecycle) {
        throw 'Budget first use requires its fixed V1 installation declaration.'
    }
    foreach ($field in @('installationContext', 'provisionMode', 'payloadDispatcher', 'commands')) {
        if ($null -ne $invocation.PSObject.Properties[$field]) {
            throw 'Budget first use requires its fixed V1 installation declaration.'
        }
    }
}
if ($plugin -ceq 'agent-logger') {
    $loggerCommands = @(
        @('agent-logger', 'agent_logger'),
        @('collate-session', 'agent_logger.segmenter.collate'),
        @('read-session-digest', 'agent_logger.segmenter.read_digest'),
        @('prepare-session-log', 'agent_logger.segmenter.prepare_log'),
        @('ramp-up-session', 'agent_logger.segmenter.ramp_up'),
        @('session-sync', 'agent_logger.sync.engine')
    )
    if ($invocation.plugin -isnot [string] -or $invocation.plugin -cne $plugin -or
        $invocation.installerLifecycle -isnot [bool] -or -not $invocation.installerLifecycle -or
        $null -ne $invocation.PSObject.Properties['command'] -or
        $null -ne $invocation.PSObject.Properties['module'] -or
        $null -ne $invocation.PSObject.Properties['provisionMode'] -or
        $invocation.commands -isnot [array] -or $invocation.commands.Count -ne $loggerCommands.Count) {
        throw 'Logger first use requires its fixed six-command lifecycle declaration.'
    }
    for ($index = 0; $index -lt $loggerCommands.Count; $index++) {
        $item = $invocation.commands[$index]
        if ($item -isnot [PSCustomObject] -or
            $item.command -isnot [string] -or $item.command -cne $loggerCommands[$index][0] -or
            $item.module -isnot [string] -or $item.module -cne $loggerCommands[$index][1]) {
            throw 'Logger first use requires its fixed six-command lifecycle declaration.'
        }
    }
} else { $recipe.command = $plugin }
$provisionMode = $invocation.PSObject.Properties['provisionMode']
if ($plugin -cin @('agent-ssh', 'agent-codespaces')) {
    if ($null -ne $provisionMode -and
        ($provisionMode.Value -isnot [string] -or $provisionMode.Value -cne 'snapshot')) {
        throw 'Owning payload does not declare the fixed first-use provision recipe.'
    }
} elseif ($plugin -cnotin @('agent-logger', 'budget-guidance') -and ($null -eq $provisionMode -or
    $provisionMode.Value -isnot [string] -or $provisionMode.Value -cne 'direct')) {
    throw 'Owning payload does not declare the fixed first-use provision recipe.'
}
foreach ($field in $recipe.GetEnumerator()) {
    $value = $invocation.PSObject.Properties[$field.Key]
    if ($null -eq $value -or $value.Value -isnot [string] -or $value.Value -cne $field.Value) {
        throw 'Owning payload does not declare the fixed first-use provision recipe.'
    }
}
$expectedInstaller = if ($plugin -ceq 'agent-mcp') { 'init' } else { 'install' }
$expectedVersion = if ($plugin -ceq 'budget-guidance') { 1 } else { 2 }
if ($identity.name -isnot [string] -or
    ($invocation.version -isnot [int] -and $invocation.version -isnot [long]) -or
    $invocation.version -ne $expectedVersion -or $installer -isnot [string] -or $installer -cne $expectedInstaller) {
    throw 'Owning payload does not declare the fixed first-use provision recipe.'
}
# MCP batches read-only SDK queries, retaining the canonical caller-owned adapter.
$modeRunner = Join-Path $Payload 'scripts\installation-context\installation-context.ps1'
$previousPayload = $env:COPILOT_PLUGIN_ROOT
try {
    $env:COPILOT_PLUGIN_ROOT = $Payload
    $cold = $null
    if ($plugin -ceq 'agent-dispatch') {
        $coldHelper = Join-Path $Payload 'scripts\installation-context\cold-first-use.ps1'
        if (-not [IO.File]::Exists($coldHelper)) {
            throw 'Dispatch first use requires its complete materialized installation helpers.'
        }
        $document = @(& $coldHelper -PayloadRoot $Payload -PluginId $plugin `
            -LegacyRoot $RuntimeRoot -ProjectRoot $Project)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw 'Owning installation refused first-use publication.' }
        $cold = ($document -join "`n") | ConvertFrom-Json
    }
    if ($null -ne $cold -and $cold.supported) {
        $admission = $cold.admission
        $provenance = $cold.provenance
    } elseif ($plugin -ceq 'agent-mcp') {
        $worker = Join-Path $PSScriptRoot 'mcp-admission.py'
        if (-not [IO.File]::Exists($worker)) { throw 'Packaged MCP admission support is unavailable.' }
        $packet = @{
            payload = $Payload; runtime = $RuntimeRoot; project = $Project
        }
        $document = @(& (Join-Path $Payload 'scripts\installation-context\shell-caller-owned.ps1') `
            -Worker $worker -Request $packet -DiagnosticPrefix installation-context)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw 'Owning installation refused first-use publication.' }
        $inspection = ($document -join "`n") | ConvertFrom-Json
        $admission = $inspection.admission
        $provenance = $inspection.provenance
    } else {
        $document = @(& $modeRunner -Action probe-plugin-publication `
            -PayloadRoot $Payload -PluginId $plugin -LegacyRoot $RuntimeRoot -ProjectRoot $Project)
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw 'Owning installation refused first-use publication.' }
        $sourceDocument = @(& $modeRunner -Action resolve `
            -PayloadRoot $Payload -PluginId $plugin -ProjectRoot $Project)
        if ($LASTEXITCODE -ne 0) { throw 'Owning payload provenance could not be resolved.' }
        $admission = ($document -join "`n") | ConvertFrom-Json
        $provenance = ($sourceDocument -join "`n") | ConvertFrom-Json
    }
} finally {
    if ($null -eq $previousPayload) {
        Remove-Item Env:COPILOT_PLUGIN_ROOT -ErrorAction SilentlyContinue
    } else { $env:COPILOT_PLUGIN_ROOT = $previousPayload }
}
if ($code -ne 0) { throw 'Owning installation refused first-use publication.' }
$selectedRoot = if ($admission.runtimeRoot) { $admission.runtimeRoot } else { $admission.legacy.root }
if ($admission.status -cne 'ready' -or $admission.actualMode -cne 'legacy' -or
    $admission.deployment.allowPluginPublication -isnot [bool] -or
    -not $admission.deployment.allowPluginPublication -or
    [string]$selectedRoot -cne $RuntimeRoot -or
    [string]$provenance.sourceFingerprint -cnotmatch '\Asha256:[0-9a-f]{64}\z' -or
    [string]$provenance.marketplaceId -cne [string]$admission.marketplaceId) {
    throw 'Owning first-use publication admission is incomplete or names another installation.'
}
$source = [string]$provenance.sourceFingerprint
if ($ExpectedSource -and $ExpectedSource -cne $source) {
    throw 'Owning source changed after native first-use admission.'
}

if ($Mode -ceq 'launch') {
    [CopilotExtensions.NativeFoundationState]::CheckExecutionRoot($Root, $foundation)
    . (Join-Path $foundation 'src\update_driver\directory.ps1')
    $processOwner = Join-Path ([IO.Path]::GetDirectoryName($foundation)) 'agent-procutil\src\agent_procutil'
    if ($null -ne $cold -and $cold.supported) {
        . (Join-Path $processOwner 'native_bootstrap_launch.ps1')
    } else { . (Join-Path $processOwner 'native_daemon.ps1') }
    New-NativeExecutionDirectory -Root $Root
    $log = Join-Path $Root ('first-use-' + [Guid]::NewGuid().ToString('N') + '.log')
    $diagnosticLog = Join-Path $Root ('process-' + [IO.Path]::GetFileName($log))
    foreach ($path in @($log, $diagnosticLog)) {
        if ($null -ne $cold -and $cold.supported) {
            $stream = Open-CEPrivateFile $path
            $stream.Dispose()
        } else {
            [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read).Dispose()
        }
    }
    $launch = @{
        Script=$PSCommandPath; Arguments=@(
        $Root, $Payload, $RuntimeRoot, $Project, 'owner', $source, $log, $ServiceMode, $InstallerAction
        ); WorkingDirectory=$Project; LogPath=$diagnosticLog
    }
    if ($null -ne $cold -and $cold.supported) {
        $worker = Start-CENativeBootstrapProcess @launch -BudgetSeconds 840
    } else { $worker = Start-NativeDaemon @launch }
    try {
        $acknowledgement = @{
            launched = $true; log = $log; diagnostic_log = $diagnosticLog; pid = $worker.Id
            created = $worker.StartTime.ToUniversalTime().ToFileTimeUtc()
        } | ConvertTo-Json -Compress
        if ($Wait) {
            [Console]::Error.WriteLine("[installation-driver] launch acknowledgement: $acknowledgement")
            $worker.WaitForExit()
            $code = $worker.ExitCode
            Get-Content -LiteralPath @($log, $diagnosticLog) -Encoding UTF8 |
                ForEach-Object { [Console]::Error.WriteLine($_) }
            exit $code
        }
        # This is launch acknowledgement, never a durable ordinary-request receipt.
        [Console]::Out.WriteLine($acknowledgement)
    } finally { $worker.Dispose() }
    exit 0
}

$nativeBootstrap = $null -ne $cold -and $cold.supported
if ($nativeBootstrap -and -not [AppDomain]::CurrentDomain.GetData('copilot-native-bootstrap-v1')) {
    throw 'Cold first-use ownership requires its native launch admission.'
}
Remove-Item Env:UV_PYTHON_PREFERENCE, Env:UV_NO_MANAGED_PYTHON -ErrorAction SilentlyContinue
$env:UV_MANAGED_PYTHON = '1'
$producer = Start-NativeFoundationProducer -Root $Root -Plugin $foundation -NativeBootstrap:$nativeBootstrap
try {
    $null = $producer.Handle
    if (-not $producer.WaitForExit(1200000)) {
        throw 'Foundation readiness timed out; inspect its durable progress before retrying.'
    }
    if ($producer.ExitCode -ne 0) { throw 'Foundation construction failed; inspect its durable progress.' }
} finally { $producer.Dispose() }
$progress = Get-NativeFoundationProgress -Root $Root | ConvertFrom-Json
if (-not $progress -or $progress.state -cne 'completed') {
    throw 'Foundation did not publish a completed operation.'
}
$target = Join-Path $Root 'foundation'
$selector = Join-Path $target 'current-version'
$null = [CopilotExtensions.NativeFoundationState]::CheckPath($selector, $false, $false)
if ((Get-Item -LiteralPath $selector).Length -gt 128) { throw 'Malformed foundation selector.' }
$selected = [IO.File]::ReadAllText($selector).Trim()
if ($selected -cne ('foundation-' + $progress.source_hash)) {
    throw 'Selected foundation differs from its completed construction.'
}
function Set-DispatchFoundationEnvironment {
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][object]$Progress)
    $bootstrap = Join-Path $Root ('bootstrap\' + $progress.operation_id)
    $prerequisitePath = Join-Path $bootstrap 'prerequisites.json'
    $null = [CopilotExtensions.NativeFoundationState]::CheckPath($prerequisitePath, $false, $false)
    if ((Get-Item -LiteralPath $prerequisitePath).Length -gt 4096) {
        throw 'Oversized foundation prerequisite result.'
    }
    $prerequisites = [IO.File]::ReadAllText($prerequisitePath) | ConvertFrom-Json
    $fields = @($prerequisites.PSObject.Properties.Name | Sort-Object)
    if (($fields -join ',') -cne 'operation_id,python,schema,source_hash,uv,version' -or
        $prerequisites.schema -cne 'copilot-extensions.foundation-prerequisites' -or
        $prerequisites.version -ne 1 -or
        $prerequisites.operation_id -cne $progress.operation_id -or
        $prerequisites.source_hash -cne $progress.source_hash -or
        $prerequisites.python -cne (Join-Path $bootstrap 'venv\Scripts\python.exe') -or
        $prerequisites.uv -isnot [string] -or
        -not [IO.Path]::IsPathRooted($prerequisites.uv) -or
        -not [IO.File]::Exists($prerequisites.uv)) {
        throw 'Foundation prerequisites are unavailable or differ from the completed operation.'
    }
    $ownedPython = Join-Path $bootstrap 'python'
    if ([IO.Directory]::Exists($ownedPython)) {
        $null = [CopilotExtensions.NativeFoundationState]::CheckPath($ownedPython, $true, $false)
        $ownedCache = Join-Path $bootstrap 'cache'
        $null = [CopilotExtensions.NativeFoundationState]::CheckPath($ownedCache, $true, $true)
        $env:UV_PYTHON_INSTALL_DIR = $ownedPython
        $env:UV_CACHE_DIR = $ownedCache
    }
    $env:PATH = [IO.Path]::GetDirectoryName($prerequisites.uv) + ';' + $env:PATH
}
if ($plugin -ceq 'agent-dispatch') {
    Set-DispatchFoundationEnvironment -Root $Root -Progress $progress
}
$slot = Join-Path $target ('versions\' + $selected)
$python = Join-Path $slot 'Scripts\python.exe'
$launcher = Join-Path $slot '.runtime-bootstrap\runtime_launcher.py'
foreach ($path in @($python, $launcher, (Join-Path $slot '.install-complete.json'))) {
    $null = [CopilotExtensions.NativeFoundationState]::CheckPath($path, $false, $false)
}
if ($nativeBootstrap) { $null = Complete-CENativeBootstrapGuard -Python $python }
if (-not $ReceiptLog -or [IO.Path]::GetDirectoryName($ReceiptLog) -cne $Root -or
    [IO.Path]::GetFileName($ReceiptLog) -cnotmatch '\Afirst-use-[0-9a-f]{32}\.log\z') {
    throw 'Native first-use receipt log does not belong to this execution root.'
}
$null = [CopilotExtensions.NativeFoundationState]::CheckPath($ReceiptLog, $false, $true)
$previousEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $submit = @(
        '-I', '-S', '-B', '-X', 'utf8', $launcher, '-m', 'update_driver.first_use', 'submit',
        '--payload', $Payload, '--runtime-root', $RuntimeRoot, '--project', $Project,
        '--root', $Root, '--expected-source', $source, '--wait'
    )
    if ($ServiceMode -ceq 'client-only') { $submit += '--client-only' }
    if ($InstallerAction -cne 'provision') { $submit += @('--installer-action', $InstallerAction) }
    & $python @submit 2>&1 |
        ForEach-Object {
            try {
                [IO.File]::AppendAllText($ReceiptLog, ([string]$_ + "`n"), (New-Object Text.UTF8Encoding($false)))
            } catch { throw 'First-use receipt diagnostics could not be persisted.' }
        }
    $code = $LASTEXITCODE
} finally { $ErrorActionPreference = $previousEap }
exit $code
