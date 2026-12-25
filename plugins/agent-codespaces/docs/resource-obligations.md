# Resource obligations — CodeSpace at-rest cleanliness

Part of the `resource-obligation-settlement` effort (fabric-wide overview:
[`../../../docs/architecture.md`](../../../docs/architecture.md#resource-obligations--accountability);
umbrella dotfiles#1081). This documents agent-codespaces' role: deciding when a
**borrowed CodeSpace** is safe to settle so a borrowing worktree may finalize.

## at-rest ≠ deleted

A CodeSpace reaches **at-rest** when its *work is safe* — merged or off-box —
**not** when it is deleted. An at-rest CodeSpace may keep running; its claim can
be *released* (freeing it for the next borrower) without the box being destroyed.
`at-rest` is a property of the resource; `released` is a property of the claim.

## The cleanliness predicate (`cleanliness.py`)

Pure decision logic + a shell probe builder + a defensive parser (mirrors
`fence.py`):

- **`GitCleanliness`** — the workspace's git safety signals: `known` (could the
  probe evaluate the repos at all — `False` is the conservative "cannot prove
  safe"), `dirty`, `ahead`, `unpushed_branches`.
- **`is_git_clean(gc)`** — a *known* verdict with no uncommitted changes, no
  local-only HEAD commits, and no branch carrying local-only commits.
- **`at_rest(gc, in_flight)`** — `is_git_clean` **and** no host-side dispatch
  still driving the box. A conservative AND: either signal unmet keeps the
  obligation `active`.

The caller settles the obligation (`agent-worktrees claims settle <cs-ref>` +
the lease `--disposition` mirror, see *Wiring* below) only on a *definitive*
at-rest verdict. The same probe also publishes the no-SSH
`codespace-clean` beacon used by pool/recycle UX. Anything the probe cannot
determine reads as **not** at-rest, so an un-probeable CodeSpace stays an active
(blocking) obligation rather than being settled blind.

## The read-only probe (`probe_command` / `parse_probe`)

`probe_command()` builds a **read-only** bash command run inside the CodeSpace
over the existing SSH channel; it prints `OBLIGATION_PROBE=1` plus aggregated
`DIRTY` / `AHEAD` / `UNPUSHED_BRANCHES` `KEY=VALUE` markers. `parse_probe`
requires the `OBLIGATION_PROBE=1` marker to trust the result (missing marker →
`known=False`). `probe_cleanliness(manager, name)` runs it degrade-safe (any exec
failure → `known=False`).

### Behaviors hardened by the real-CodeSpace spike (2026-08-08)

Spike-testing against a live dev6 CodeSpace surfaced three defects in the shell
probe (the pure predicate logic was already correct). The current probe:

1. **Interpolates the workspace glob unquoted** (with `shopt -s nullglob`). The
   glob must **not** be `shlex.quote`d — a single-quoted `'/workspaces/*'` makes
   the shell treat `*` literally, so it matches nothing and the probe reports
   `known=False` on *every* real CodeSpace (a silent, total failure). The glob is
   a trusted, code-supplied value, never user input.
2. **Scans every repo under the glob** (aggregating: any dirty/unpushed ⇒ not
   at-rest), not just the first. A borrowed CodeSpace holds both the scaffold
   repo (e.g. `example-web-codespaces`) and the actual work repo (e.g. `example-web`);
   stopping at the first would hide unpushed work in the other.
3. **Detects unpushed work with `git rev-list --count HEAD --not --remotes`**
   (commits reachable from HEAD that exist on **no remote**), plus per-branch
   `<branch> --not --remotes`. This is well-defined even when the branch has **no
   upstream** — a common CodeSpace state where `@{u}..HEAD` errors to `0` and
   would falsely read clean.

The marker contract and `parse_probe` are unchanged; only the shell construction
was corrected.

## Wiring (shipped)

- **Kernel:** `cleanliness.py` predicate + probe.
- **Probe hardening (spike-driven):** the three fixes above.
- **Journal on borrow:** on CodeSpace borrow, `coordination.journal_obligation`
  shells `agent-worktrees claims add codespace <name> --owner-ref <holder_ref>`
  onto the borrowing worktree (resolved by the qualified holder-ref, **not** the
  daemon's cwd project).
  Ordinary `claim` also journals responsibility, matching the connection path.
  The sequential reservation flow requires a confirmed native acknowledgement;
  legacy claim/connect bookkeeping retains its best-effort baseline.
- **Settle + mirror on disconnect:** on ssh disconnect
  (`_settle_codespace_on_disconnect`), `probe_cleanliness` runs and, on a
  definitive `at_rest`, `coordination.settle_obligation` flips the borrowing
  worktree's **local** ledger claim to `at-rest`, and
  `coordination.mirror_disposition` writes the same disposition onto the
  **CodeSpace's exclusion lease** — `lease renew codespace <name> --token <token>
  --disposition at-rest` (the L2 fencing `token` is read from the local L1 store
  via `lease.lease_token_for`). Best-effort: a no-token / degraded mirror is a
  no-op and never perturbs the disconnect.
- **Cleanliness beacon:** every disconnect probe publishes a `codespace-clean`
  verdict (`coordination.publish_cleanliness`) whether clean or dirty, so pool
  and picker surfaces can reason about off-box safety without re-SSHing.
  `agent-codespaces verify <name>` is the on-demand version of the same SSH
  probe; it exits `0` only for a known-clean verdict and `3` for dirty/unknown.
- **Destructive close-out gate:** `agent-codespaces finalize <name> --delete`
  refuses deletion unless the `codespace-clean` beacon says the box is
  definitively off-box safe (or the operator passes `--force`). Plain
  `finalize <name>` is the preserve path: recover sessions, stop the CodeSpace,
  and mark it `recovered` for later reuse/prune promotion.

### Why the lease mirror matters (cross-machine + missed-settle)

The local `claims settle` only clears the obligation on the **borrowing
worktree's own machine**. The lease `--disposition` mirror makes the settled
verdict **cross-machine visible on the shared exclusion lease**, which is what
lets agent-worktrees' never-wedge reclaim sweep (`sweep.lease_disposition_of` →
`obligations.from_context`) settle a **stale** `codespace` obligation that the
normal disconnect hook never cleared:

- an owner on a **different machine** (the local settle can't reach its ledger),
- a **missed settle** — a crash after a clean disconnect, or a **bridge-driven**
  CodeSpace dispatched without an `agent-codespaces ssh` session (so the
  journal/settle hooks never fired locally).

In all these the shared lease is the single source of truth: whoever settles
writes the disposition once, and any machine's sweep reads it to reclaim its own
stale claim. A settled disposition (`at-rest`/`released`) proves the obligation
dischargeable; an absent/`active` mirror is spare (never reclaimed on a guess).
Tokened `release_claim` confirms shared return and settles the original qualified
owner's ledger before removing the unchanged local record. Generic and bulk
release use the same flow. A complete qualified native ledger read can confirm
an unjournaled legacy entry is absent or already released; a failed read cannot.
Unknown owner resolution, shared release or settlement retains local custody and
reports failure, rather than silently dropping the record or settling a newer
borrower's obligation. Tokenless standalone claims preserve local-only release.

### Fencing-token mismatch (same holder, diverged token)

Every `lease renew` rotates the shared L2 fencing token. Both
`lease.mirror_disposition()` and `lease.heartbeat()` write the rotated token
back to `leases.json` from unpruned records (only when the local token still
matches the token that was renewed). If a local claim and shared lease still
disagree on their fencing token — for example after an older runtime's
unpersisted renewal or a crash between renewal and local writeback —
`claim_return._release_claim()` keeps the fencing check intact, retains the
local claim, and classifies the mismatch without exposing raw token values:

1. **Do not force-delete, force-release, or hand-edit fencing tokens.** Matching
   holder and `lease_id` names do not override fencing-token authority.
2. **Inspect read-only:** run `agent-worktrees lease inspect codespace <name>`
   and `agent-codespaces list --json`, and read `leases.json` directly without
   modifying it (avoid `agent-codespaces leases`, which prunes expired local
   claims that lack pending return progress), to confirm whether the shared
   lease is held by the same holder (and whether it is live or expired) or has
   moved to another owner.
3. **Verify remote liveness and preserve work:** check bridge/session status and
   uncommitted or unpushed repository work inside `<name>` before shutting down
   or tearing down any connection.
4. **Escalate to the explicit owner:** if authority cannot be re-established
   through normal lease renewal or owner-confirmed handoff, keep the CodeSpace
   and local claim retained and ask the operator/owner for explicit direction.
