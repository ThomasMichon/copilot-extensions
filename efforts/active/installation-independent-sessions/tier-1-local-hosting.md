# Tier 1 Local Hosting Slices

Back to the [canonical effort](README.md).

On operator direction (2026-12-04) that every agent-bridge ACP flow use a
Session Host, Tier 1 runs SSH and command sessions (including the
sudo-elevated launch and the elevated sub-daemon relay) under a **local**
Session Host and removes the process-owned ACP branch. The work is cut into
four reviewable slices. A, B and C are independent of each other and have
merged; D depends on all three and lands as six pull requests.

## Slices

- **A - ssh-manager self-contained stdio command:** a public helper that
  builds a direct `ssh` argv (with its own `-R` forwards and the hardened
  base options) for an external owner, independent of the bridge-owned
  ControlMaster socket. It accepts only loopback TCP `-R` forwards (the form
  hosted sessions use), owns only the forwards it is given, refuses far-side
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
- **D - hosted SSH and command sessions:** the elevated relay token moves
  from the relay argv to the child environment; prepared SSH/command
  launches run as the child of a local Session Host recorded in the durable
  host index (drain preserve, restart reattach, failed-start reap, verified
  stop); a hosted SSH client owns its auth-hook forwards on per-session
  remote ports advertised through the hook environment (the connection keeps
  the declared ports); the process-owned branch is deleted and unknown target
  shapes fail loud; resync routes CodeSpace/container records through their
  far-side Host. D (originally #15539) merges as six pull requests, each
  green on its own. D-S1 to D-S4 are independent of each other, are based
  directly on `dev` and are reviewed in parallel; D-S5 builds on all four,
  and D-S6 builds on D-S5. Existing launches keep the process-owned path
  until D-S6 removes it. Completion state is tracked in the effort Plan:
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
  - **D-S5 - hosted launch wiring:** a prepared SSH or command launch can
    run under a local Session Host with spawn-time identity, verified reap
    and reattach; start and resume do not route to it yet.
  - **D-S6 - cutover:** start, resume and resync route SSH and command
    targets through the hosted path, and the process-owned branch is
    deleted.

## Scoring against the retained Plan rows

- These slices remove the bridge-restart, drain and cutover loss of SSH and
  command sessions. They do **not** satisfy
  P.566.all-original-boundaries or P.566.far-side-identity-and-forwarding:
  the Host runs on the bridge machine, so a network drop or SSH client loss
  still ends the remote agent.
- Slice D retires the classic front-owned path ahead of native qualification
  of the hosted replacement on every target class, which
  P.566.classic-until-qualified and P.566.inherited-13 otherwise required.
  That is the operator's explicit direction. The hosted replacement preserves
  the existing launch preparation, so native qualification on remote Windows
  SSH and elevated targets (P.566.inherited-01/-05/-07/-09/-19) remains
  open and is now owed against the hosted path.
- A Windows bridge cannot yet host an SSH session whose route goes through a
  `ProxyCommand` or `ProxyJump`: on Windows that route must run behind a
  proxy broker owned by the launching process, which the Session Host does not
  host. Such launches fail loud and non-retryable instead of starting the
  proxy as an unowned OpenSSH child. Hosting the broker in the Session Host is
  follow-up work.
- Tier 2 (follow-up) moves the Host to the far side: a far-side SSH spawner
  for POSIX hosts first, then Windows hosts, then elevated far-side hosting.
  It consumes the prepared-launch seam that slice C introduces.
