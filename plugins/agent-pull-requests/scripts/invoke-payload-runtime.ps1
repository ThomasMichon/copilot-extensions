# Installation driver contract: pull-requests-first-use-v1
$ErrorActionPreference = 'Stop'
function Write-PullRequestsEntryError {
    param([Nullable[long]]$Code, [string]$Cause)
    try {
        . (Join-Path $PSScriptRoot 'command-errors\command-errors.ps1')
        Write-CommandErrorEvidence -Command agent-pull-requests -Source agent-pull-requests-runtime-gate -Cause $Cause -ExitCode $Code
    } catch {
        try { [Console]::Error.WriteLine('command evidence unavailable (PR entry); inspect command-error discovery') }
        catch {}
    }
}
function Exit-PullRequestsEntry {
    param([int]$Code, [string]$Cause)
    if ($Code -ne 0) { Write-PullRequestsEntryError $Code $Cause }
    exit $Code
}
trap {
    Write-PullRequestsEntryError $null explicit-error
    break
}
$forward = [string[]]@($args)
$mode = & (Join-Path $PSScriptRoot 'payload-mode.ps1')
$OutputEncoding = New-Object Text.UTF8Encoding($false)

function Get-AdmittedRuntimePython([string]$Interpreter) {
    try {
        $supportRoot = Join-Path $PSScriptRoot '_bootstrap_python'
        . (Join-Path $supportRoot 'bootstrap-uv.ps1')
        $windowsCapture = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
        if ($windowsCapture) {
            . (Join-Path $supportRoot 'bootstrap-capture.ps1')
        } else {
            . (Join-Path $supportRoot 'versioned_runtime_native.ps1')
        }
        $admissionBudget = Get-UvRuntimeAdmissionBudget
        $capture = {
            param([string]$FilePath, [string[]]$ArgList, [hashtable]$Environment)
            if ($windowsCapture) {
                return Invoke-BootstrapOwnedCapture -FilePath $FilePath -ArgList $ArgList `
                    -Environment $Environment -TimeoutMilliseconds $admissionBudget.TimeoutMilliseconds `
                    -CleanupMilliseconds $admissionBudget.CleanupMilliseconds
            }
            $diagnostic = ''
            $output = Invoke-Hidden -FilePath $FilePath -ArgList $ArgList -Environment $Environment `
                -InputText '' -ErrorOutput ([ref]$diagnostic) `
                -TimeoutMilliseconds $admissionBudget.TimeoutMilliseconds `
                -CleanupMilliseconds $admissionBudget.CleanupMilliseconds
            [pscustomobject]@{
                ExitCode = $LASTEXITCODE; Stdout = [string]$output; Stderr = $diagnostic
            }
        }
        $selected = Resolve-UvRuntimePython -ExpectedPython $Interpreter -InvokeCaptured $capture
        if ($selected.Status -cne 'selected') {
            throw 'Prepared UV prerequisites are unavailable; use explicit installation management.'
        }
        return $selected.Python
    } catch {
        [Console]::Error.WriteLine("[agent-pull-requests] application runtime admission failed: $($_.Exception.Message)")
        Exit-PullRequestsEntry 126 python-unavailable
    }
}

function Invoke-PythonEntry {
    param([string]$Python, [string]$Target, [switch]$ScriptEntry, [string[]]$Arguments)
    $argumentFile = $null
    try {
        $ErrorActionPreference = 'Stop'
        . (Join-Path $PSScriptRoot 'argument-transport.ps1')
        $json = ConvertTo-Json -InputObject @($Arguments) -Compress
        $argumentFile = New-PullRequestsArgumentFile $json
        $encodedPath = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($argumentFile))
        $encodedTarget = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Target))
        $entryArchive = Join-Path $PSScriptRoot 'command-errors.pyz'
        $encodedArchive = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($entryArchive))
        $entry = @'
import base64,json,os,runpy,subprocess,sys
os.environ.pop('PYTHONHOME',None)
os.environ.pop('PYTHONPATH',None)
os.environ['PYTHONUTF8']='1'
target,path=(base64.b64decode(value).decode('utf-8') for value in sys.argv[1:3])
try:
    with open(path,encoding='utf-8') as stream:
        arguments=json.load(stream)
    if not isinstance(arguments,list) or not all(isinstance(value,str) for value in arguments):
        raise ValueError('Argument transport requires an array of strings')
    os.unlink(path)
    os.rmdir(os.path.dirname(path))
except (OSError,ValueError) as error:
    print('Argument transport refused: '+str(error),file=sys.stderr)
    raise SystemExit(126)
if sys.argv[3]=='script':
    archive=base64.b64decode(sys.argv[4]).decode('utf-8')
    if os.path.isfile(archive):
        sys.argv=[archive,'run-script','agent-pull-requests','agent-pull-requests-cell',target,'--','--',*arguments]
        runpy.run_path(archive,run_name='__main__')
    else:
        print('[agent-pull-requests] command evidence support unavailable; original command continues.',file=sys.stderr)
        sys.argv=[target,'--']+arguments
        runpy.run_path(target,run_name='__main__')
else:
    archive=base64.b64decode(sys.argv[4]).decode('utf-8')
    command=[sys.executable,'-m',target,*arguments]
    if os.path.isfile(archive):
        command=[sys.executable,archive,'run','agent-pull-requests','agent-pull-requests-runtime',target,'--',*arguments]
    else:
        print('[agent-pull-requests] command evidence support unavailable; original command continues.',file=sys.stderr)
    try:
        result=subprocess.run(
            command,env=os.environ.copy(),
            stdin=sys.stdin,stdout=sys.stdout,stderr=sys.stderr,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
        )
    except OSError as error:
        print('Application dispatch refused: '+str(error),file=sys.stderr)
        raise SystemExit(126)
    raise SystemExit(result.returncode)
'@
        $ErrorActionPreference = 'Continue'
        if ($ScriptEntry) {
            & $Python -I -c $entry $encodedTarget $encodedPath script $encodedArchive
        } else {
            & $Python -I -B -X utf8 -c $entry $encodedTarget $encodedPath module $encodedArchive
        }
        $invocationExit = $LASTEXITCODE
    } catch {
        [Console]::Error.WriteLine("[agent-pull-requests] argument transport refused: $($_.Exception.Message)")
        $invocationExit = 126
    } finally {
        if ($argumentFile) { Remove-PullRequestsArgumentFile $argumentFile }
    }
    Exit-PullRequestsEntry $invocationExit native-command-failed
}

if ($mode -ceq 'legacy') {
    $env:AGENT_RT_ROOT = Join-Path $env:USERPROFILE '.agent-pull-requests'
    $resolver = Join-Path $PSScriptRoot 'resolve-runtime.ps1'
    if (-not (Test-Path -LiteralPath $resolver -PathType Leaf) -or
        -not (Select-String -LiteralPath $resolver -SimpleMatch '# Trace contract: normal/read-only/ready-v1' -Quiet)) {
        throw 'Read-only runtime resolver is unavailable; update or repair the owning payload.'
    }
    . $resolver -TraceMode ready
    if (-not $AgentRtPy) {
        if (Test-Path 'env:AGENT_PULL_REQUESTS_NO_SELFPROVISION') {
            throw 'Runtime not provisioned (AGENT_PULL_REQUESTS_NO_SELFPROVISION set)'
        }
        if (Test-Path 'env:AGENT_PULL_REQUESTS_PINNED_CONTEXT') {
            throw 'Pinned invocation requires a prepared owning runtime; provision independently.'
        }
        $payload = Split-Path -Parent $PSScriptRoot
        $firstUse = Join-Path $payload 'libs\update-driver\scripts\first-use.ps1'
        if (-not (Test-Path -LiteralPath $firstUse -PathType Leaf)) {
            throw 'Packaged installation driver is unavailable; update or repair the owning payload.'
        }
        $location = Get-Location
        if ($location.Provider.Name -ne 'FileSystem') {
            throw 'Invocation requires a filesystem project location.'
        }
        $nativeShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $executionRoot = Join-Path $env:USERPROFILE '.copilot-extensions\update-driver'
        $ErrorActionPreference = 'Continue'
        & $nativeShell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $firstUse `
            -Root $executionRoot -Payload $payload -RuntimeRoot $env:AGENT_RT_ROOT `
            -Project $location.ProviderPath -Wait
        if ($LASTEXITCODE -ne 0) { Exit-PullRequestsEntry $LASTEXITCODE bootstrap-failed }
        $ErrorActionPreference = 'Stop'
        . $resolver -TraceMode ready
    }
    if (-not $AgentRtPy) { throw 'Owning installer returned without a resolvable runtime' }
    $AgentRtPy = Get-AdmittedRuntimePython $AgentRtPy
    Invoke-PythonEntry -Python $AgentRtPy -Target 'agent_pull_requests' -Arguments $forward
}
if ($mode -cne 'cell') { throw 'Native installation admission returned an unknown mode' }
try {
    $python = & (Join-Path $PSScriptRoot '_bootstrap_python\select.ps1') `
        -Operation Inspect -TimeoutMilliseconds 10000
    if (-not $python) { throw 'Prepared command bootstrap Python is unavailable.' }
} catch {
    [Console]::Error.WriteLine("[agent-pull-requests] command bootstrap Python admission failed: $($_.Exception.Message)")
    Exit-PullRequestsEntry 126 python-unavailable
}
Invoke-PythonEntry -Python $python -Target (Join-Path $PSScriptRoot 'cell_invoke.py') `
    -ScriptEntry -Arguments $forward
