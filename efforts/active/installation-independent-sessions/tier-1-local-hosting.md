# Tier 1 Local Hosting Slices

Back to the [canonical effort](README.md).

On operator direction (2026-12-04) that every agent-bridge ACP flow use a
Session Host, Tier 1 runs command sessions whose agent runs unelevated on the
bridge's machine (local `spawn_command` providers) under a **local** Session
Host and removes the process-owned ACP branch. The work is cut into four
reviewable slices. A, B and C are independent of each other and have merged;
D depends on all three and lands as six slices.

Tier 1 first planned to host SSH clients and both elevated launches under a
local Host as well. On operator direction (2026-12-07), a Session Host runs
on the machine of the agent it hosts, with that agent's privilege: the
bridge starts it there and connects to it directly, and the Host only
accepts connections and reaches nothing but the Copilot ACP server. It never
runs `ssh`. Therefore:

- Mesh SSH and CodeSpace targets reach their agent only through a Host on
  the target machine, which the bridge pushes and starts over the SSH
  transport. The SSH halves of D-S5 and D-S6 and the Windows proxy-broker
  follow-up are dropped, and slice A's self-contained client helpers are
  left without a caller.
- An elevated agent runs under an **elevated** Session Host. On Windows the
  one-time UAC scheduled task's elevated relay only launches, inspects and
  stops elevated Hosts; on Linux and WSL `sudo -A` launches the Host itself.
  The bridge records the Host and connects to its port directly, and the
  elevated ACP relay path is retired. These elevated slices (E) are designed
  separately.

## Slices

- **A - ssh-manager self-contained stdio command:** a public helper that
  builds a direct `ssh` argv (with its own `-R` forwards and the hardened
  base options) for an external owner, independent of the bridge-owned
  ControlMaster socket. It accepts only loopback TCP `-R` forwards (the form
  auth-hook forwards use), owns only the forwards it is given, refuses far-side
  ports the connection reserves or a profile `RemoteForward` declares, and
  exits when a forward cannot be established unless the profile declares
  best-effort forwards of its own. Its options end with `--` before the
  destination. Proxy routes are kept as configured on POSIX and Windows; a
  `ProxyJump` hop whose effective `ControlPath` lies in ssh-manager's private
  socket directory is refused, and the final command line and each hop are
  checked with `ssh -G`. No behaviour change for existing callers.
- **B - Session Host child environment and stderr:** Host launch options
  to unset inherited variables and to write the child's stderr to a private,
  bounded log. Additive; existing launches are unchanged.
- **C - launch preparation split:** separate SSH/command launch
  preparation (argv/env/cwd) from execution and the privileged-plugin
  binding from the spawn. Behaviour-preserving; sessions are still
  bridge-owned processes.
- **D - hosted command sessions:** the elevated relay token moves from the
  relay argv to the child environment; prepared local provider command
  launches run as the child of a local Session Host recorded in the durable
  host index (drain preserve, restart reattach, failed-start reap, verified
  stop); resync routes CodeSpace/container records through their far-side
  Host; once mesh SSH starts and resumes through a Host on the target machine
  and elevated sessions through an elevated Host, the process-owned branch is
  deleted, and any target that cannot use a Host and any unknown target shape
  fail loud. D (originally #15539, which also planned locally hosted SSH
  clients and elevated launches) lands as six slices, each green on its own;
  D-S5 and D-S6 each take more than one pull request. D-S1 to D-S4 are
  independent of each other, are based directly on `dev` and are reviewed in
  parallel; D-S5 builds on all four, and D-S6 builds on D-S5. Existing
  launches keep the process-owned path until D-S6 removes it. Completion
  state is tracked in the effort Plan:
  - **D-S1 - elevated relay token:** the relay token moves from the
    relay argv to the child environment.
  - **D-S2 - session-owned auth-hook forwards:** auth-hook planning can
    allocate per-session remote ports for a client that does not use the
    shared connection; no launch uses it yet.
  - **D-S3 - verified far-side reap:** reaping a CodeSpace or container
    Session Host verifies its far-side identity before each signal and keeps
    the record when that is inconclusive.
  - **D-S4 - local custody primitives:** process census, cleanup-pending
    ledger, exit evidence, child environment overlay and stderr-log helpers,
    not yet called by a launch.
  - **D-S5 - hosted launch wiring:** a prepared command launch can run
    under a local Session Host with spawn-time identity, verified reap and
    reattach; start and resume do not route to it yet. Its SSH half is
    dropped.
  - **D-S6 - cutover:** start, resume and resync route unelevated local
    provider command targets through the local hosted path and
    CodeSpace/container resync through the far-side Host. The process-owned
    branch is deleted once mesh SSH starts and resumes through a Host on the
    target machine and elevated sessions through an elevated Host.
    D-S6 lands as S6a-1 (#15750, cutover groundwork), then S6a-2 (hosted
    relaunch) and S6b (removal of the process-owned path). S6a-2's
    behavioural part and S6b wait for the per-session owner refactor in
    [session-owner.md](session-owner.md) (R0 to R3b). The far-side Host
    work they rely on follows
    [far-side-session-host-v2.md](far-side-session-host-v2.md).

## Scoring against the retained Plan rows

- These slices remove the bridge-restart, drain and cutover loss of
  unelevated local command sessions; elevated sessions gain it through the
  elevated Host (E). Mesh SSH sessions gain it only through the
  Host on the target machine (Tier 2), which is also what
  P.566.all-original-boundaries and P.566.far-side-identity-and-forwarding
  require; a locally hosted SSH client would not have satisfied them.
- Slice D retires the classic front-owned path ahead of native qualification
  of the hosted replacement on every target class, which
  P.566.classic-until-qualified and P.566.inherited-13 otherwise required.
  That is the operator's explicit direction. The hosted replacement preserves
  the existing launch preparation, so native qualification on remote Windows
  SSH and elevated targets (P.566.inherited-01/-05/-07/-09/-19) remains
  open and is now owed against the hosted replacements: the elevated Host
  for elevated targets and the Host on the target machine for remote SSH
  targets.
- No Session Host runs an SSH client, so the earlier plan to host a Windows
  `ProxyCommand`/`ProxyJump` broker in a local Session Host is dropped.
- Tier 2 runs SSH sessions under a Host on the target machine: the bridge
  reaches the machine through its SSH profile alias, pushes the Session Host
  over that transport and starts it there, POSIX hosts first, then Windows
  hosts.
