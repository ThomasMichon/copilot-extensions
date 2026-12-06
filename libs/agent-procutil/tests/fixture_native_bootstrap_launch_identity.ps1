param([string]$Receiver, [string]$Directory, [string]$Stage)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
. (Join-Path ([IO.Path]::GetDirectoryName($Receiver)) 'native_bootstrap_launch.ps1')
$env:COPILOT_EXTENSIONS_TEST_CONTAINED = $null
$script:fixtureKills = [Collections.Generic.List[string]]::new()
$script:fixtureLaunchCommand = $null
$script:fixtureChildCommand = $null
$script:fixtureCreationFlags = $null

function Start-IdentityFixture {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = Join-Path $PSHOME 'powershell.exe'
    $start.Arguments = '-NoLogo -NoProfile -NonInteractive -Command [void][Console]::In.ReadLine()'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $process = [Diagnostics.Process]::Start($start)
    [void]$process.Handle
    return @{
        process=$process
        output=$process.StandardOutput.ReadToEndAsync()
        errors=$process.StandardError.ReadToEndAsync()
    }
}

function Stop-IdentityFixture {
    param($Fixture)
    $process = $Fixture.process
    try {
        if (-not $process.HasExited) {
            $process.StandardInput.WriteLine('exit')
            $process.StandardInput.Close()
            if (-not $process.WaitForExit(3000)) {
                $process.Kill()
                if (-not $process.WaitForExit(3000)) { throw 'Fixture process exit is unconfirmed.' }
            }
        }
        $null = $Fixture.output.GetAwaiter().GetResult()
        $null = $Fixture.errors.GetAwaiter().GetResult()
    } finally { $process.Dispose() }
}

function Invoke-IdentityFixtureKill {
    param([string]$Kind, [Diagnostics.Process]$Process)
    $script:fixtureKills.Add($Kind + ':' + $Process.Id)
    $Process.Kill()
}

# Real process handles are retained; only the WMI creation/discovery snapshots are controlled.
function New-CimInstance {
    param($ClassName, [switch]$ClientOnly, $Property)
    return [pscustomobject]$Property
}

function Invoke-CimMethod {
    param($ClassName, $MethodName, $Arguments, $OperationTimeoutSec)
    $script:fixtureLaunchCommand = $Arguments.CommandLine
    $script:fixtureChildCommand = ($Arguments.CommandLine -split ' --headless ', 2)[1]
    $script:fixtureCreationFlags = $Arguments.ProcessStartupInformation.CreateFlags
    return @{ReturnValue=0; ProcessId=$script:fixtureHost.process.Id}
}

function Get-CimInstance {
    param($ClassName, [string]$Filter, $OperationTimeoutSec)
    if ($Filter -ceq ('ParentProcessId=' + $script:fixtureHost.process.Id)) {
        return [pscustomobject]@{
            ProcessId=$script:fixtureChild.process.Id
            ParentProcessId=$script:fixtureHost.process.Id
            CommandLine=$script:fixtureChildCommand
        }
    }
    if ($Filter -ceq ('ProcessId=' + $script:fixtureHost.process.Id)) {
        if ($Stage -ceq 'console-exited-pin') {
            $script:fixtureHost.process.StandardInput.WriteLine('exit')
            $script:fixtureHost.process.StandardInput.Close()
            if (-not $script:fixtureHost.process.WaitForExit(3000)) { throw 'Fixture console did not exit.' }
        }
        return [pscustomobject]@{
            ProcessId=$script:fixtureHost.process.Id
            CommandLine=$(if ($Stage -ceq 'console-command-mismatch') { 'different console' }
                else { $script:fixtureLaunchCommand })
        }
    }
    if ($Filter -ceq ('ProcessId=' + $script:fixtureChild.process.Id)) {
        if ($Stage -ceq 'child-exited-pin') {
            $script:fixtureChild.process.StandardInput.WriteLine('exit')
            $script:fixtureChild.process.StandardInput.Close()
            if (-not $script:fixtureChild.process.WaitForExit(3000)) { throw 'Fixture child did not exit.' }
        }
        return [pscustomobject]@{
            ProcessId=$script:fixtureChild.process.Id
            ParentProcessId=$(if ($Stage -ceq 'child-parent-mismatch') { $script:fixtureControl.process.Id }
                else { $script:fixtureHost.process.Id })
            CommandLine=$(if ($Stage -ceq 'child-command-mismatch') { 'different child' }
                else { $script:fixtureChildCommand })
        }
    }
    throw ('Unexpected fixture process query: ' + $Filter)
}

function Set-CENativeBootstrapProcess {
    param($Receipt, $Process)
    throw 'injected binding failure after identity verification'
}

$script:fixtureHost = $null
$script:fixtureChild = $null
$script:fixtureControl = $null
try {
    $script:fixtureHost = Start-IdentityFixture
    $script:fixtureChild = Start-IdentityFixture
    $script:fixtureControl = Start-IdentityFixture
    $failure = $null
    try {
        $process = Start-CENativeBootstrapProcess -Script $Receiver -Arguments @() `
            -WorkingDirectory $Directory -LogPath (Join-Path $Directory 'private\launch.log') -BudgetSeconds 20
        $process.Dispose()
        throw 'fixture launch unexpectedly succeeded'
    } catch { $failure = $_.Exception }
    $receipt = $failure.Data['InstanceReceipt']
    if (-not $receipt) { throw $failure }
    $record = if ([IO.File]::Exists($receipt.record_path)) {
        Read-CENativeBootstrapRecord $receipt.record_path $receipt.instance_id
    } else { $null }
    $document = @{
        failure=$failure.Message; settled=$failure.Data['ReservationSettled']
        admission=$failure.Data['AdmissionPossible']; record=$record
        kills=@($script:fixtureKills.ToArray())
        creation_flags=$script:fixtureCreationFlags
        host_pid=$script:fixtureHost.process.Id; child_pid=$script:fixtureChild.process.Id
        host_alive=(-not $script:fixtureHost.process.HasExited)
        child_alive=(-not $script:fixtureChild.process.HasExited)
        control_alive=(-not $script:fixtureControl.process.HasExited)
    }
    # No native entrypoint was created: these synthetic WMI snapshots only name the fixture dummies.
    if ($record -and -not (Complete-CENativeBootstrapFailedLaunch $receipt -CreationRefused)) {
        throw 'Synthetic fixture reservation did not settle.'
    }
    $document | ConvertTo-Json -Depth 6 -Compress
} finally {
    foreach ($fixture in @($script:fixtureControl, $script:fixtureChild, $script:fixtureHost)) {
        if ($fixture) { Stop-IdentityFixture $fixture }
    }
}
