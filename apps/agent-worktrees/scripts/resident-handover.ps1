# Reader for the resident hook handover proof written by
# extensions/agent-worktrees/resident-handover.mjs. A command entry yields to the
# resident hook only while this returns $true; any doubt returns $false, and the
# caller then evaluates the event itself.
function Test-ResidentHandover {
    param(
        [Parameter(Mandatory = $true)][ValidateSet('pre', 'post')][string]$Kind,
        [AllowNull()][AllowEmptyString()][string]$Raw
    )
    try {
        if (-not $Raw) { return $false }
        # The CLI serializes sessionId first; anything else is evaluated normally.
        $eventMatch = [regex]::Match($Raw, '\A\{"sessionId":"([A-Za-z0-9][A-Za-z0-9._-]{0,127})"')
        if (-not $eventMatch.Success) { return $false }
        $sessionId = $eventMatch.Groups[1].Value

        $copilotHome = $env:COPILOT_HOME
        if ($copilotHome) { $copilotHome = $copilotHome.Trim() }
        if (-not $copilotHome -or $copilotHome -notmatch '^(?:[A-Za-z]:[\\/]|[\\/])') {
            $profileRoot = if ($IsWindows -eq $false) { $env:HOME } else { $env:USERPROFILE }
            if (-not $profileRoot) { return $false }
            $copilotHome = [IO.Path]::Combine($profileRoot, '.copilot')
        }
        $path = [IO.Path]::Combine($copilotHome, 'session-state', $sessionId, 'agent-worktrees-resident.json')
        $info = [IO.FileInfo]::new($path)
        if (-not $info.Exists -or $info.Length -gt 1024 -or
            ($info.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
        $text = [IO.File]::ReadAllText($path, [Text.UTF8Encoding]::new($false, $true))
        $proof = [regex]::Match($text,
            '\A\{"schema":"agent-worktrees\.resident-handover","version":1,"sessionId":"([^"]*)","pid":([1-9][0-9]{0,9}),"start":"([0-9]{1,20})","pre":(true|false),"post":(true|false)\}\z')
        if (-not $proof.Success -or $proof.Groups[1].Value -cne $sessionId) { return $false }
        $flag = if ($Kind -ceq 'pre') { $proof.Groups[4].Value } else { $proof.Groups[5].Value }
        if ($flag -cne 'true') { return $false }
        $processId = [long]$proof.Groups[2].Value
        if ($processId -gt [int]::MaxValue) { return $false }
        $start = $proof.Groups[3].Value

        if ($IsLinux) {
            $stat = [IO.File]::ReadAllText("/proc/$processId/stat")
            $fields = $stat.Substring($stat.LastIndexOf(') ') + 2).Split(' ')
            return $fields.Length -gt 19 -and $fields[0] -cnotin @('Z', 'X', 'x') -and $fields[19] -ceq $start
        }
        if ($IsMacOS) { return $false }
        $process = [Diagnostics.Process]::GetProcessById([int]$processId)
        try {
            if ($process.HasExited) { return $false }
            $started = $process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString([Globalization.CultureInfo]::InvariantCulture)
        } finally {
            $process.Dispose()
        }
        return $started -ceq $start
    } catch {
        return $false
    }
}
