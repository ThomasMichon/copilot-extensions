---
name: spawning-headless-processes
description: >
  Selects the correct headless/windowless mechanism before spawning a child
  process from CMD, PowerShell, Python, Node.js, or another language, so a
  short-lived helper, background job, or self-authored service never surfaces
  a visible console window or steals focus. Use when writing or running a
  script that starts another process (a build, a dev/watch server, a
  scheduled task, a detached daemon, a probe) especially on Windows, or when
  diagnosing a process that keeps flashing/stealing focus on spawn. Not for
  interactive terminals the user explicitly wants to see, and not a
  replacement for a plugin's own vendored process-spawn library when one is
  already in scope (e.g. copilot-extensions' `agent-procutil` /
  `docs/patterns/windows-background-process-launch.md`) -- prefer that when
  present, and use this skill's routes otherwise.
---

# Spawning Headless Processes

A process spawned to serve one turn, one probe, or one background job should
never surface a window or steal focus -- on any OS, but especially on Windows,
where the default behavior of a console-subsystem child is to allocate its own
terminal window even when its parent has none. `-WindowStyle Hidden` alone does
**not** fix this: it asks Windows to allocate a console first and hide one
implementation of it second, and the user's configured Default Terminal is
free to still surface the delegated window. Suppress window creation at launch
time instead.

## Decide the launch shape first

| Shape | Default |
|-------|---------|
| One-shot command whose output you need (`git status`, a build, a lint run) | Short-lived captured child -- see the table below |
| Long-lived background process (dev server, watcher, daemon) the current turn does not wait on | Owning attributed launch/startup boundary, still headless with redirected stdio; test instances need a finite lease |
| A process that must be genuinely interactive (the user is meant to see and type into it) | Do not headless it; that is the reviewable exception -- state why |
| Same-machine work reachable via an existing local API, module import, or running service | Skip the process spawn entirely; call the API/module/service instead |

Avoiding the window is the last line of defense -- avoid the unnecessary
process first when a local API or already-running service can do the same
work in-process.

## Decide ownership lifetime separately

Headless is not the same as durable. Windows Job membership is inherited
independently of console/window flags: a healthy background child can survive
parent exit and still die when the caller closes its kill-on-close Job.
`Start-Process`, `conhost --headless`, `CREATE_NO_WINDOW`, and a detached/new
session flag alone are not proof of escape from that cleanup boundary.

Prefer ordinary native process creation for a daemon, with the appropriate
headless/detached flags, explicit stdio and the owner's launch/startup custody.
On Windows, use Job breakaway only for the process whose lifetime deliberately
outlives the caller. Configure Jobs owned by that launch path accordingly;
do not make bounded tools or test descendants escape their cleanup scope.

Check the actual launcher-owned cleanup Jobs using retained native identities
and handles. Membership in **some** Job is not proof of dependence on the
launcher; absence from its immediate Job is not proof of independence from a
shared outer cleanup Job. A `QueryInformationJobObject(NULL)` result describes
only one Job, not the complete ownership chain. Close every fixture-owned caller
Job when proving survival, and retain the restrictive shared-outer negative
control. Do not remove Job limits or accept an inherited cleanup lifetime merely
to report a successful durable launch.

Do not introduce COM/shell activation, Scheduled Tasks (S4U included), a Windows
service or UAC merely because a normal spawn encountered a Job. First repair
the owning direct-spawn/Job boundary and prove it. If an external restriction
cannot be satisfied, report that exact unsupported boundary; an alternative
activation or privilege model requires a separate explicit decision.

One such reviewed decision exists: the Windows **WMI durable launch**
(`Win32_Process.Create`, used by `agent_procutil.spawn_daemon` for resident
durable daemons). The created process is parented by the WMI provider host, is
in none of the caller's Jobs and survives a tree kill or the closing of any
caller kill-on-close Job. Use it only when a process must outlive its launcher:

1. an installer starting/restarting the services it installed;
2. a daemon restarting itself (for example a version-cutover restart);
3. a watchdog/supervisor restarting the processes it supervises;
4. a CLI ensuring or starting its own backing daemon;
5. a queued/background update when the caller's Job forbids breakaway.

Everything else -- a CLI calling another CLI, bounded helpers, request/tool/test
children, timeouts and tree cleanup -- keeps normal creation and Jobs. WMI is not
a fallback for a failed spawn. It inherits nothing (pass environment, cwd and log
paths explicitly; pin the result by PID plus creation time), runs as the same
user, still ends on explicit kill, sign-out or reboot, and can be blocked by the
Defender ASR rule "Block process creations originating from PSExec and WMI
commands" -- report that block explicitly instead of trying another mechanism.
See `docs/patterns/windows-background-process-launch.md` in copilot-extensions.

Keep one-turn helpers and their descendants caller-owned. Only a daemon that
must outlive the installer/request should opt out, through the repository's
canonical attributed primitive (`agent_procutil.spawn_daemon` with its
`DaemonInstanceSpec`, or the corresponding native startup admission).
`windowless_daemon_kwargs` supplies flags, not instance custody. Preserve bounded-task
containment and contained-test suppression; do not remove the caller Job or
silently fall back to inherited lifetime when escape is rejected. Prefer the
service's shared user-mode ensure path to another ad hoc launcher.

For durable work, validate both successful parent exit and closure of the
caller's containment boundary, then independently probe the same daemon.
Use isolated, identity-pinned fixtures for that production-lifetime check.

For host-side tests of this suite, use
`agent_procutil.daemon_instances.daemon_test_lifecycle`
and pass its context to the daemon launch and body. The test runner renews the
lease independently of agent turns. Unattended tests default to a 10-minute
renewable lease and 4-hour maximum; interactive tests that may wait for
`ask_user` must declare an explicit pause-tolerant policy. Keep receipts and
settle exact owned processes/artifacts; do not turn missing ownership into an
age-based sweep. Prefer clean-room containers for ordinary tests.

The source API and native equivalents are documented in
`libs/agent-procutil/README.md` in the resolved owning repository. Other projects
use their existing equivalent, not a hidden dependency on this suite. When no
admitted test lifecycle exists, keep the test caller-contained or
container-managed instead of substituting an untracked detached process.
The language-specific mechanisms below select visibility; they do not replace
the daemon's launch, admission or cleanup owner.

## Standing requirement: automatic bounded state pruning

Every daemon or process manager that writes per-instance tracking records,
lock sidecars, or rotated structured diagnostic archives must treat **automatic
bounded pruning** as a mandatory standing practice, not an optional manual
maintenance step:

1. **Auto-prune finished instance records and orphan sidecars.** Settle exited
   child records on completion and run bounded prune passes on daemon startup
   and on a periodic cadence, enforcing both a retention TTL and a hard
   max-retained count cap in bounded batches (never blocking the event loop).
   Strictly preserve live PID records and active locks, and skip
   unreadable/corrupt individual records rather than aborting the pass.
2. **Isolate corrupt rotated diagnostic archives.** Quarantine or clean corrupt
   or NUL-filled rotated structured log archives so one damaged file never
   latches log pruning into permanent failure.

In `copilot-extensions`, use
`agent_procutil.daemon_instances.prune_finished_instances` and
`process_telemetry.diagnostic_logs.DiagnosticLog` rather than ad hoc scripts.

## Per-language, per-OS routes

### PowerShell / `pwsh`

- Calling **out** to a console program from a PowerShell script that must stay
  windowless: wrap it so the child inherits headlessness rather than trusting
  `-WindowStyle Hidden` on `Start-Process` -- e.g. run the target under
  `conhost.exe --headless <interpreter> ...` (proven pattern for pwsh/cmd
  launchers whose output is not captured -- the headless console buffer this
  creates is not piped back to the caller, so this route is wrong the moment
  you need stdout/stderr), or shell out through a console-subsystem root using
  `CREATE_NO_WINDOW` when the caller needs to capture output:

  ```powershell
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = "wsl.exe"              # or git.exe, ssh.exe, any console-subsystem target
  $psi.Arguments = "-d Ubuntu -- bash -lc 'echo hi'"
  $psi.UseShellExecute = $false
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.CreateNoWindow = $true
  $p = [System.Diagnostics.Process]::Start($psi)
  # Sequential ReadToEnd() on both streams can deadlock: the child blocks on a
  # full stderr pipe while stdout's ReadToEnd() is still waiting for EOF, and
  # neither side ever reaches the other read. ReadToEndAsync() on BOTH streams
  # before WaitForExit() keeps both pipes draining concurrently via the .NET
  # thread pool regardless of how much either stream writes -- this does not
  # depend on PowerShell's own event/idle loop the way Register-ObjectEvent +
  # BeginOutputReadLine does (that combination silently captures almost
  # nothing here, because the queued events never get a turn to run during a
  # single blocking script with no idle periods).
  $stdoutTask = $p.StandardOutput.ReadToEndAsync()
  $stderrTask = $p.StandardError.ReadToEndAsync()
  $p.WaitForExit()
  [System.Threading.Tasks.Task]::WaitAll($stdoutTask, $stderrTask)
  $stdout = $stdoutTask.Result
  $stderr = $stderrTask.Result
  ```

  This is the PowerShell/.NET equivalent of the Python `CREATE_NO_WINDOW` route
  below -- `[System.Diagnostics.ProcessStartInfo].CreateNoWindow` plus
  `UseShellExecute = $false` suppresses the window while the two
  `ReadToEndAsync()` calls still capture output, which `conhost.exe
  --headless` cannot do.
- `Start-Process -WindowStyle Hidden` is acceptable **only** for a true
  GUI-subsystem executable that never allocates a console of its own; it is
  not sufficient for `cmd.exe`, `powershell.exe`, `pwsh.exe`, `python.exe`,
  `node.exe`, `wsl.exe`, or any other console-subsystem target. `wsl.exe` in
  particular is easy to miss -- it reads as a "bridge" rather than a console
  program, but Windows launches it exactly like `cmd.exe`: a bare
  `wsl.exe -d <distro> -- <command>` from a windowless parent still allocates
  its own terminal window per invocation.
- A background job whose output must still be captured: prefer `Start-Job`
  (runs in a separate hidden PowerShell process by design) over
  `Start-Process` + polling a redirected file.

### Python

- Short-lived child, output captured or piped -- use `CREATE_NO_WINDOW` on
  Windows:

  ```python
  import subprocess, sys

  kwargs = {}
  if sys.platform == "win32":
      kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
  subprocess.run(["git", "status"], capture_output=True, **kwargs)
  ```

- Long-lived, fully detached daemon with no recurring console descendants --
  launch under `pythonw.exe` (the GUI-subsystem interpreter that ships beside
  `python.exe`) plus `DETACHED_PROCESS`, with stdio redirected to files (a
  vanished console cannot be waited on for output). Resolve the real
  `pythonw.exe`, not a relocatable venv trampoline that might re-exec a
  console base interpreter -- check `pyvenv.cfg`'s base install when running
  inside a virtualenv.
- Long-lived daemon that itself repeatedly spawns console children (e.g. it
  shells out to `git`/`ssh` on every cycle) -- give it a console-subsystem
  root (`python.exe`, not `pythonw.exe`) under `CREATE_NO_WINDOW` so every
  cycle inherits one hidden console, instead of `pythonw.exe` + per-child
  flags (each child would still allocate its own console; a GUI-subsystem
  parent does not suppress a console-subsystem child's own allocation).
- Non-Windows: redirect stdio and use `start_new_session=True` (or
  `os.setsid`) for a detached background process; there is no console-window
  concern to suppress, only the controlling-terminal/SIGHUP concern.

### Node.js

- `child_process.spawn`/`execFile` accept **`windowsHide: true`** directly --
  the built-in, no-extra-flags route on Windows:

  ```js
  const { spawn } = require("node:child_process");
  spawn("git", ["status"], { windowsHide: true });
  ```

- Detached background process: combine `detached: true`, `stdio: "ignore"` (or
  redirected file descriptors), and `windowsHide: true`, then `.unref()` the
  child so the parent can exit without waiting on it.
- `exec`/`execSync` (which spawn through a shell) also honor `windowsHide` in
  their options object -- pass it explicitly rather than relying on the
  default.

### CMD / batch

- A `.cmd`/`.bat` launcher invoked from a windowless parent inherits that
  parent's console state; the risk is a *later* stage of the same script
  calling `start` without `/B` (which explicitly requests a **new** window).
  Use `start /B` for a background step that must not open its own window, and
  avoid bare `start` in any non-interactive automation path.

### Cross-platform / general

- Prefer an existing local API, module, or already-running service over
  shelling out at all.
- Redirect stdout/stderr explicitly rather than leaving them attached to a
  console that may not exist by the time the child produces output.
- A genuinely interactive terminal the user is meant to see and type into is
  the one reviewable exception -- state the reason inline (e.g. a
  `# headless-guard: allow <reason>` marker, matching the convention used by
  copilot-extensions' own enforcement guard) rather than silently omitting the
  headless flag.

## Verifying the fix

After changing a launch site, verify the real launch mechanism and owned
lifetime rather than trusting a mocked flag alone:

1. Launch from the real parent shape you built for (a windowless script, a
   scheduled task, a detached daemon) -- not an interactive terminal, which
   can mask a launch site that would otherwise surface a window.
2. Run at least two cycles if the process is periodic/recurring; a single
   clean run can hide a per-cycle leak (e.g. a daemon that reuses one hidden
   console versus one that allocates a fresh console per child).
3. Force the timeout/cancellation path and confirm the whole process tree
   exits -- a headless child is easy to leak silently since there is no
   visible window to notice still running.
4. For a durable daemon, close every fixture-owned launching-caller cleanup Job
   after a successful invocation and confirm the same native process survives.
   Include a bounded child that dies with its owner and a different-inner/
   shared-outer negative that cannot claim independence. Do not mistake parent
   exit, arbitrary Job membership or test containment for production durability.

Prefer unattended native evidence such as the actual GUI-subsystem executable
and controlled descendants' console state. Window/focus observation is an
opportunistic diagnostic when an observable console or RDP session is already
active. Otherwise record why it was skipped; do not require the operator to
unlock, focus or attend a desktop. Absent/inconclusive visual observation is not
a publication, CI or enrollment gate, and must never be reported as a visual
pass. Keep real execution, result, deadline and cleanup assertions intact; this
does not authorize an admin/CI bypass or ignoring a confirmed regression.

## Boundaries

- This skill is about the agent's own ad hoc spawns (commands it runs,
  scripts/services it authors) in any repository. It does not replace a
  repository's own vendored process-spawn library or enforcement guard when
  one already exists in scope -- use that repository's canonical primitive
  first, and fall back to the routes above only when none is available.
- It does not cover process supervision, restart policy, or reaping orphaned
  trees -- only the window-suppression concern at launch time.
