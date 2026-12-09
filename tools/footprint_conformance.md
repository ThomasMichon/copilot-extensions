# Footprint conformance

`tools/footprint_conformance.py` proves, per application, that the
Manager-owned application footprint ("new footprint") installs, runs and
retires cleanly without touching anything outside its isolated profile. It
reuses the existing owners rather than a parallel engine:

- composition: `tools/bootstrap_manager_release.py --frozen-seeds` (the
  promotion producer), run from a private shared clone;
- install/activation: `worktree_manager.application_footprints.plan`/`install`;
- profile isolation: `tools/plugin_test_environment.isolated_environment`;
- daemon custody: `agent_procutil.daemon_instances.daemon_test_lifecycle`.

## Lanes and policy

The harness is a specialized multi-process integration suite. It is **never** a
required check and never a promotion or publication prerequisite: required
pull-request and promotion testing stay unit-only (CONTRIBUTING.md, "Test
Portfolio Discipline"). `.github/workflows/footprint-conformance.yml` runs it
in two non-blocking lanes:

| Lane | Trigger | Applications | Bytes under test |
|------|---------|--------------|------------------|
| T1a | `pull_request` to `dev`, path-filtered | those whose sources changed (at most 4; the rest are listed as truncated in the run summary) | the PR head, composed as a frozen candidate |
| T1b | daily `schedule` and `workflow_dispatch` | the full roster (or the dispatched `apps`) | Main's exact promoted `apps/` bytes, or a dispatched `ref` |

`select` maps changed paths to applications through each
`application-source.json` and the `apps/` projections. Changes only under shared
tooling (`libs/`, `tools/`, `install/`, ...) fall back to `worktree-manager`.
Each OS has its own job with a static hosted runner label (dynamic `runs-on`
is not allowed by `tools/check-trusted-ci.py`). Applications are dealt
round-robin into a few warm shards per runner family (at most 4 Windows and 2
Linux jobs, per docs/patterns/github-actions-workflows.md), so the full roster
does not start one VM per application. Inside a shard every application still
runs independently: its own `run` process, work root, fixture profile and
`--timeout 1800` deadline, its own receipt and console log. One failing
application does not stop the rest of the shard; the job exits with the worst
verdict (failed over incomplete over passed), except that a hosted runner's
missing governed feed for a Main source that predates the public-runner
toolchain option is neutral (see "Hosted-runner prerequisites"). When a shard
fails, the job also prints the tail of every log its applications wrote inside
the disposable fixture, where a daemon's own startup failure is recorded.

In Main mode the harness driver comes from the checked-out workflow commit,
while the composed bytes come from the single source commit recorded by every
`apps/<app>/runtime-source.json` on `origin/main`, produced with
`--published-applications`. A disagreement between applications fails the run.

## Steps and verdict

`baseline -> survey -> produce -> plan -> stage -> gate -> activate ->
private-endpoint -> health -> repeat -> commands -> stop -> cleanup ->
native-cleanup -> residual -> service-survival -> isolation-guard`.

- `produce` composes the selected applications plus their first-party
  application dependencies (required dependencies, requested extras and
  `application-sources` associations), so a subset run never lets registry
  resolution substitute an unrelated distribution with the same name. The
  roster and closure are read from the private clone of the resolved commit,
  not the caller's working tree. Every Git call and the producer run with
  inherited repository selectors (`GIT_DIR`, `GIT_WORK_TREE`,
  `GIT_INDEX_FILE`, ...) removed through worktree-manager's
  `checkout_environment`, so a caller's hook or worktree environment cannot
  redirect them; credential configuration is kept. The producer's state roots
  (`LOCALAPPDATA`, `XDG_STATE_HOME`) and temporary directories move into the
  work root; uv's auth directory, the netrc location and the uv cache are
  captured from the original environment first (through
  `plugin_test_environment`'s capture helpers and `uv cache dir`) and pinned,
  so feed authentication and a warm cache survive the move.
- `plan` projects the prepared footprint onto the selected applications and
  their declared IPC dependencies. Dependencies composed only for resolution
  are not installed: some applications share one install root by design, and
  the Manager refuses to plan them together.
- `stage` must leave a prepared slot without selecting it; `activate` must
  select exactly the planned version.
- `health` reads the fixture's own endpoint (and holds a real consumer
  subscription on the Manager so its idle linger cannot end it mid-run).
  A configuration-gated application (`CONFIGURATION_GATED`, today
  `agent-vault`) runs its service only after configuration opts in. The
  fixture never opts in, so for it `health` requires that activation started
  nothing.
- `repeat` runs activation again and requires the same service process to be
  reused, with no new fixture processes left behind.
- `commands` runs every declared command with `--help` (exit 0, non-empty
  output) and then `--version`, whose result (exit code and output, whether
  the command supports or rejects it) must differ from `--help`'s. A launcher
  that drops arguments makes both probes run the same default, so this proves
  arguments survive the launcher using only conventional read-only arguments.
  Declared commands must therefore treat `--help` and `--version` as harmless;
  never as a fall-through to their default action.
- `stop` releases the `daemon_test_lifecycle` lease; `cleanup` requires every
  cleanup receipt to be `settled`; `residual` requires no tracked process,
  listener or fixture-rooted process to remain. Leftovers are reported, never
  signalled: a command-line match is not proof of ownership. Ordinary work
  ends up to 180 s (at most a quarter of `--timeout`) before the lease
  deadline, so `stop` can still expire the daemon records after installation
  or probes exhaust their own deadline.
- A step failure that still holds native process custody (an
  `agent_procutil` `OwnedCleanupError`, directly or anywhere in its cause
  chain) is retained as the original error object, not just its text.
  `native-cleanup` retries each retained cleanup under its own 60-second
  deadline, independent of the run deadline and the daemon lease, and fails
  while any remains unsettled; the receipt's `unsettled_native_cleanup` counts
  them. It is not applicable when nothing was retained.

After the first failure, later steps are skipped except the always-run
`stop`, `cleanup`, `native-cleanup`, `residual`, `service-survival` and
`isolation-guard`. The
receipt (`<work-root>/receipt.json`, schema
`copilot-extensions.footprint-conformance`) records every step's status,
detail and duration. Exit codes: `0` passed, `1` failed, `2` incomplete (a
step was refused; never reported as passed).

## Isolation design

Redirecting profile roots does not isolate lifecycle IPC: a start or stop can
reach an existing service through a global endpoint. The harness therefore
layers four protections.

1. **Real-profile guard.** Before anything runs it snapshots the real profile:
   the home directory's top-level entries, `~/.copilot-extensions`,
   `~/.local/bin` launchers, the user's global Git configuration files
   (installers set options such as `core.longpaths` there) and the OS user's
   daemon-instance registry, resolved like its owner from the operating-system
   account rather than from `HOME`, `LOCALAPPDATA` or XDG variables a caller
   may have redirected; on Windows also every Scheduled Task's full
   definition (actions, triggers, principal, settings including `Enabled`,
   working directory; from `schtasks /query /xml`, without run-time state) and
   the HKCU `Run`, `RunOnce` and `Environment` keys; elsewhere the user
   crontab and the systemd user units and autostart entries under the active
   XDG configuration directory (`XDG_CONFIG_HOME`, else `~/.config`); and the
   producer's per-user state directory
   (`copilot-extensions/build-python-artifacts` under
   `LOCALAPPDATA` or `XDG_STATE_HOME`).
   Afterwards any difference fails the run, and a tolerated difference still
   fails when it names the run's work root. Only definitions of the
   operating system's own Scheduled Tasks (under `\Microsoft\Windows\`), which
   Windows servicing rewrites at any time, are always tolerated on those
   terms. A new top-level home directory is reported with a bounded listing
   of what it holds, so the receipt names the writer. Attribution scans each
   changed file's complete content in bounded chunks, overlapping by the longest
   work-root form, so a mention anywhere in a large log is found;
   daemon-instance records are judged by their decoded field values, not
   their base64 encoding. An unreadable surface, an interrupted registry
   enumeration, or a changed file that cannot be read to its end (including a
   daemon-instance record too large to decode) is an error, never treated as
   clean; only a file removed since the snapshot is skipped. A
   `GIT_CONFIG_GLOBAL` set in the caller's environment is watched as well.
2. **Fixture-private routing.** Inherited routing overrides
   (`WORKTREE_MANAGER_ROOT`, `AGENT_DISPATCH_*`, ...) and repository selectors
   (`GIT_DIR`, `GIT_WORK_TREE`, ...) are removed, and `GIT_CONFIG_GLOBAL` is
   rebound to the fixture home, so global Git options an installer writes
   during activation land in the fixture. For
   applications with proved root-relative routing (`worktree-manager`,
   `agent-worktrees`, `agent-dispatch-service`), `private-endpoint` requires the
   published endpoint to be owned by a fixture process, not a pre-existing
   service and not a known global port.
3. **Service survival.** `survey` records the identity (pid, port and
   published version) of every pre-existing install's endpoint and global
   port; `service-survival` requires each to be unchanged afterwards, so an
   in-place upgrade that keeps the process and port still fails.
4. **Refusal.** An application that declares a service but has no proved
   private routing is refused at `gate` (`lifecycle skipped: no private
   routing`, verdict incomplete) unless the host is disposable: a GitHub-hosted
   runner (`GITHUB_ACTIONS=true` and `RUNNER_ENVIRONMENT=github-hosted`) or an
   explicit `--disposable-host` for a container or throwaway VM. Command-only
   applications need no routing.

## Local use

```powershell
python tools/footprint_conformance.py run --app worktree-manager --work-root <new-empty-dir> --tolerate-active-profile
python tools/footprint_conformance.py run --app agent-worktrees --footprint <prepared-footprint> --work-root <new-empty-dir>
python tools/footprint_conformance.py run --app budget-guidance --main --work-root <new-empty-dir>
python tools/footprint_conformance.py select --changed-paths-file changed.txt
```

- `--commit` (default `HEAD`) composes a candidate; `--main` composes Main's
  promoted bytes; `--footprint` reuses an already prepared footprint and skips
  composition.
- `--work-root` must be new or empty; everything the run writes stays there.
  It is removed after a passing run unless `--keep` is given. On Windows keep
  it short: version slots become process working directories, and `plan`
  fails when a slot path exceeds the 258-character `CreateProcess` limit.
- `--tolerate-active-profile` ignores ordinary activity from other sessions on
  a developer profile (worktree state, logs, update state, daemon registries).
  Windows' own `\Microsoft\Windows\` scheduled tasks are always tolerated.
  Such changes still fail the run if they name its work root. Add narrower
  exceptions with `--guard-allow <glob>`.
- `--cold-cache` uses a private uv cache, `--timeout` bounds the whole run
  (default 2400 s).

Run it on a developer machine only for applications with private routing or
command-only applications; anything else is refused by design.

## Hosted-runner prerequisites

`produce` runs the promotion producer, which has two environment requirements.
The harness checks both before composing and refuses the step (`produce
skipped: environment prerequisites missing`, verdict incomplete, exit `2`)
when either is missing, instead of failing deep inside the producer:

- **A build-toolchain source.** By default the producer resolves its build
  toolchain only from a non-public HTTPS governed default index and refuses
  public PyPI by design; the harness checks for that feed first. GitHub-hosted
  runners have no such feed and the workflow admits no feed secret, so there
  the workflow passes `--toolchain-source seasoned-public`: the producer then
  resolves its build toolchain from public PyPI releases at least 7 days old
  (`tools/public_toolchain_source.py`), the same sanctioned policy the
  promotion pipeline's frozen candidate uses on public runners, and never
  falls back to a feed. Third-party runtime dependencies of the composed
  applications resolve the same seasoned way, from public PyPI, because the
  runner configures no other default index. With that toolchain the producer
  needs no feed credentials, so its uv auth directory is private to the work
  root instead of the captured real one (uv locks its credentials store even
  to read it). That option is honoured only on
  a disposable GitHub-hosted runner (`GITHUB_ACTIONS=true` and
  `RUNNER_ENVIRONMENT=github-hosted`): both the harness and
  `bootstrap_manager_release.py` refuse it anywhere else, so a managed machine
  stays governed and fails closed without its feed. Promoted Main sources that
  predate the option keep the governed policy, and the produce step's detail
  (passed or refused) records that fallback. When the missing governed feed
  is then the only thing that stopped an application (`feed-gap --receipt
  <receipt>` exits `0`) and the runner is GitHub-hosted, the workflow records
  it as neutral with the notice `incomplete: no governed feed on hosted
  runner` instead of failing the job; every other incomplete or failed verdict
  still fails it. The CLI itself still exits `2`. `--footprint` with an
  already prepared footprint needs no feed. `local_install_source.py
  --prepare-applications` keeps its governed-only refusal; the harness does
  not use it.
- **A privately owned work root.** Every ancestor of `--work-root` must be
  owned by the current user or the system and grant no write, delete or
  ownership rights to other principals. On Windows runners the workflow
  therefore places the work root under the runner user's `LOCALAPPDATA`
  rather than the shared `RUNNER_TEMP` drive.

Staging also downloads the harness interpreter's exact version as a
uv-managed Python. Linux runners provide a recent source-built 3.11 release
that older uv download catalogs lack, so the workflow pins a uv release that
can download it.

On Linux a workflow step runs inside a system unit, so a resident such as the
Manager's daemon is launched in its own `systemd-run --user` scope, which
needs the user's service manager. The fixture's private `XDG_RUNTIME_DIR`
has none, so on a disposable host only the harness binds the existing
manager's bus into the fixture the way the native-application test lane does
(`plugin_test_lifecycle.py`); the transient scope is collected when the
resident ends. The Linux job starts the runner user's manager
(`user@<uid>.service`) when it is not already active and stops only a manager
it started. Without that manager `plan` fails with an explicit message rather
than the resident timing out at `activate`.

`--summary <file>` appends the verdict and every failed or refused step to a
Markdown file; the workflow points it at `$GITHUB_STEP_SUMMARY`.

## Update and transition matrix (T2)

`transition` reuses the same isolated profile, producer, isolation guard,
private routing, cleanup and service-survival checks to move one application
between two promoted versions. Workflow:
`.github/workflows/footprint-transition.yml`, daily schedule and manual
dispatch only, non-required and never a promotion prerequisite. It accepts
the same `--toolchain-source` and passes `seasoned-public` only on a
GitHub-hosted runner, for both A and B, with the same refusal everywhere
else. Hosted runners treat a feed-only stop as neutral, as above: while a
side's source is a Main promotion that predates the option, that side keeps
the governed policy and its produce refusal ends the case neutral. The A side
of a dispatched candidate is current Main, so a candidate's A -> B -> A runs
on a hosted runner only once Main carries the option; in `--main` mode both A
(the previous release of the application) and B must carry it. `produce`
logs B's result (`produce: B ...`) before composing A, so a neutral case still
records whether B was built.

- **Versions.** B is Main's promoted `apps/` bytes (`--main`), a dispatched
  candidate (`--commit`, default `HEAD`) or a prepared `--b-footprint`. A is
  the last first-parent Main commit before B's Main that changed the
  application's `apps/<app>/runtime-source.json` (`--a-main <sha>` overrides),
  or current Main when B is a candidate; `--a-footprint` reuses a prepared A.
  Nothing unreleased is fetched. A and B must differ in full version.
- **`update`** (any routed or command-only application): stage and activate A, hold a consumer,
  stage B while A keeps serving and stays selected, activate B (the outgoing
  service must retire within 120 s and must not still serve B), repeat B
  idempotently, run B's declared commands, then reverse to A with the same retirement proof. The
  workflow covers `worktree-manager` (resident daemon),
  `agent-dispatch-service` (private routing) and `budget-guidance`
  (command-only). A and B are classified separately, so a service B adds is
  checked as a service; an application that declares a service without proved
  private routing on either side is refused.
- **`overlap`** (`worktree-manager`): a second transition back to A starts
  while the first (A -> B) is still running or its outgoing daemon has not
  exited. The case is refused (`overlap not achieved`) rather than passed if
  no overlap occurred. Both transitions must succeed and the profile must
  converge on A with exactly one fixture Manager daemon, no orphan and settled
  cleanup receipts.
- **`legacy`** (`worktree-manager`): with the profile's
  `~/.copilot-extensions/install-footprint` selector at `legacy`, the legacy
  Manager is installed from `worktree-manager/` of a Main checkout
  (`--legacy-commit`, default Main) into the isolated `~/.worktree-manager`
  and held. The selector moves to `new` and B is staged while legacy keeps
  serving, then activated; then back to `legacy`. After each move exactly one
  fixture Manager daemon may run (a second is a duplicate-daemon failure; the
  successor absent is an expected-daemon-missing failure).

**Known product defects.** `KNOWN_DEFECTS` in `tools/footprint_transition.py`
names open product issues a case is known to reproduce, as the exact case,
application, failing step, failure marker and recorded daemon census.
`known-defect --receipt <receipt>` prints the issue number and exits `0` only
for a failed receipt whose single failed or refused step is that one, with no
unsettled native cleanup, and whose census shows exactly the expected shape;
any other shape exits `1`. The workflow reports such a case as a
warning naming the issue (`failed: known product defect #<n> reproduced`)
rather than a harness failure, and every other failure still fails the job.
The CLI verdict is unchanged. Only a census with the outgoing daemon running
beside its routed successor matches: a missing successor (`expected daemon
missing`), or any daemon other than the outgoing one, stays a failure. Remove
an entry when its issue is fixed; the case must then pass. There are no
current entries: the `legacy` case for `worktree-manager` (#15681, the legacy
Manager daemon left running beside its routed successor) is fixed by the
incoming activation retiring the outgoing footprint's daemon (one bounded
drain, then an identity-scoped force-stop) and must pass.

Every case holds an authenticated subscriber on each serving daemon across
staging and activation, so the Manager's idle linger cannot end a daemon and
cause a false failure. A held consumer tolerates its daemon going away only
once that daemon has exited; an error while it still runs fails the step.
Every retirement and convergence wait is bounded by the run's ordinary-work
deadline, leaving the cleanup reserve intact.

```powershell
python tools/footprint_conformance.py transition --case update --app worktree-manager --main --work-root <new-empty-dir> --tolerate-active-profile
python tools/footprint_conformance.py transition --case overlap --app worktree-manager --a-footprint <A> --b-footprint <B> --work-root <new-empty-dir>
python tools/footprint_conformance.py transition --case legacy --app worktree-manager --b-footprint <B> --work-root <new-empty-dir>
```

The receipt adds `case` and per-move `transition` evidence (activation time,
incoming and outgoing pids, overlap state and the converged daemon).
