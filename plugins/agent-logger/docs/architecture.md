# Architecture — agent-logger

`agent-logger` packages the **reusable ends** of a Copilot session-logging
pipeline as a Copilot CLI plugin. It gives you standalone runtime tools,
manifest-driven agents, and optional sync/chronicling cores; any host-specific
scheduling, voice, or landing policy is configuration or an injected runner.

```
   capture            transform                 present
┌────────────┐   ┌──────────────────┐   ┌────────────────────────┐
│ session-   │──▶│ segmenter        │──▶│ session-log-writer     │
│ sync       │   │ (collate /       │   │ agent (manifest-driven)│
│ raw → tgt  │   │  read-digest)    │   │ + log-session /        │
└────────────┘   └──────────────────┘   │   process-backlog      │
   targets:                              └────────────────────────┘
   local · onedrive · ssh · ssh-tunnel · ingest
```

The diagram is the per-session logging path. The optional chronicle path starts
from a synced corpus and produces daily `mode: digest` manifests for the same
writer agent.

## Components

### Archive source discovery (`agent_logger.source_roots`)

One source-root enumerator covers flat roots, legacy `.codespaces` groups,
host-qualified containers, and short-repository-qualified CodeSpaces.
Producer-recorded identity remains independent of physical aliases. Session
and process-log leaf reads compose with the existing readers rather than
introducing per-consumer recursive scanners. The chronicler retains full source
keys and its existing admission/replacement gates. See
[archive source discovery](archive-sources.md) for the identity, failure,
compatibility, and platform contracts.

### Session archives (`agent_logger.sessions`, `agent_logger.session_codecs`)

The common live/archive reference API registers tar.gz and ZIP session
containers while retaining tar.gz as the default. Selector sidecars stay
uncompressed. Same-store format overlaps are de-duplicated only after
content equality is proven; divergent or unsafe evidence is explicit, not an
arbitrary path winner. Codec implementation is separated from session
references, annotations, and lifecycle operations; existing `sessions.Codec`
and `sessions.TarGzCodec` imports remain valid. See
[session archive formats](archive-sources.md#session-archive-formats) for ZIP
bounds, integrity, safe extraction, dynamic longest-suffix codec lookup,
read-only extensions, and unchanged live/store precedence.

### Process-log evidence (`agent_logger.process_logs`)

A library reader enumerates live, gzip, and flat ZIP process-log observations
and streams bounded UTF-8 lines without extracting archives. It preserves
logical log identity across representations and reports corrupt or ambiguous
evidence explicitly. See [process-log evidence](process-log-evidence.md).
`session-sync` can publish this evidence alongside session-state for the
ordinary local-machine sync path (opt-in, filesystem targets only; see the
doc's "Sync publication" section), with independently recoverable transfer-leg
health and sustained-partial reporting. Source enumeration, direct reads and
sync transfers pin canonical ancestors through the same directory boundary
used by additive ZIP snapshots. Process-log payload destinations separately pin
lexical ancestors before directory creation and retain that boundary through
incremental inspection, atomic publication and cleanup. Session-state and
health-metadata containment, POSIX source reclamation, SSH/ingest target support,
repo-scoped admission fencing, and accounting ingestion remain outstanding.
Native Windows source reclamation is a separate machine-only, explicit-age,
all-target opt-in under the existing sync lock; ordinary/manual snapshots remain
additive. See the process-log evidence doc's "Machine-only scheduled reclamation"
section for supported invocation, provenance and unsupported contexts.

### Segmenter (`agent_logger.segmenter`)

Collates a single Copilot session into context-ingestible Markdown digest
chunks. The events → Markdown conversion is one reusable engine,
`agent_logger.segmenter.digest`: readers for the session artifacts, streaming
turn rendering, segmentation (`build_session_digest`, which also lets a caller
observe each turn in the same pass) and single-string rendering
(`render_session_digest`). Each consumer is a **charter on top of that
engine**: `collate-session` persists the digest for the `session-log-writer`
charter, and `ramp-up-session` renders a takeover brief for the
`session-rampup` charter from the same building blocks. A new summarizing
charter should reuse the engine rather than re-plumb `events.jsonl` parsing.
Four console scripts:

- `collate-session` — split a session (`~/.copilot/session-state/<id>`) into
  a context file + numbered transcript segments, written to a local store
  (`~/.agent-logger/session-digests/`) and/or an output dir.
- `read-session-digest` — read collated context / segments / manifests back.
- `prepare-session-log` — detect machine, generate a cutoff, and render a
  log path from a configurable template, including any repo-local
  organization config discovered from the current git root.
- `ramp-up-session` — **take over a dormant session.** Discovers the most
  recent session for a worktree — named by its short **suffix** (e.g. `fbc5`),
  a path, or `.` — collates it ephemerally (reusing the same engine), and prints
  a takeover **brief** (metadata + the CLI's pre-compaction checkpoints + stats
  + a "where it left off" tail of the last few turns) so a fresh session can
  pick up the torch of a session that can no longer be resumed. A worktree on
  another host is hunted over `ssh <machine>` via `--machine`. Drives the
  `ramp-up-session` skill, which by default delegates the context-expensive
  ramp-in to the neutral **`session-rampup`** agent (a context firewall — it
  absorbs the large transcript and returns a compact takeover briefing, so the
  dormant session never floods the main session's context). When a valid open
  agent-worktrees effort binding is available, the consumer reads that effort
  first as the durable objective/plan/journal/completion gate and limits
  transcript recovery to the predecessor's immediate activity. Without a valid
  binding, the standalone checkpoint-and-digest path remains unchanged.

All machine/path/voice coupling is configuration — there is no
deployment-specific hostname, shared-folder path, or persona baked in.

### Session sync (`agent_logger.sync`)

The provider-first [typed worktree-state collection library](worktree-state.md)
adds owner-verified exports and revision-bound local readback under aggregate,
privacy and destination admission. Its existing-tick leg requires a separate
explicit machine opt-in; the ordinary session-shaped default below is unchanged.

The scheduled producer preserves content-free, source-qualified accounting
before signatures and cold compaction; see [session-local usage evidence](usage-evidence.md)
for coverage, replay, limits and failure semantics.
The read-only `agent-logger usage` library/CLI separately extracts count-only
features, calibrates session-held-out relationships and reports historical token
estimates with empirical uncertainty; see [transcript estimation](usage-estimation.md).

A transport-blind engine that pushes raw Copilot session data to a configurable
**target**, under a `{machine}/` subpath. It archives only `session-state/` and,
when present, sibling `provenance/` sidecars and, when unfiltered, the
session-store index files; it never copies installed plugins, credentials,
settings, or other `~/.copilot` state. Sync scoping can use a repo allowlist,
denylist, fail-closed behavior for unclassified sessions, and harness-repo
origin sidecars for downstream routing. **Session `files/` can also
accumulate generated tool artifacts (venvs, git clones, `node_modules`,
Chromium profiles) that should never be archived — `sync.detritus` detects
and excludes these by on-disk signature; see
[`archival-content-policy.md`](archival-content-policy.md) for the full
policy, including the categories detritus detection does *not* yet cover.**
Targets implement a small `Target` interface
(`push` / `prune` / `doctor` / `describe`):

| Target | Destination |
|--------|-------------|
| `local` | a dotfolder under `$HOME` (default) |
| `onedrive` | a subfolder under the OS-resolved OneDrive root |
| `ssh` / `ssh-tunnel` | rsync over SSH, optionally via a jump host |
| `ingest` | an rsync-daemon sink with an optional HTTP notify |

**Destination identity-admission (`push`'s optional `source_identity`).** A
caller publishing into a namespaced destination it doesn't already own (e.g.
rescue/Codespace publication, not ordinary machine-rooted session sync) may
pass the canonical `source_roots.SourceIdentity` (venue kind, provider,
optional host/repository, and venue name) to `push`. `local`
enforces it under a dedicated destination lock held through session, sidecar,
index and health-metadata writes: a first
push to an empty leaf claims it (writes a `.archive-source.json` marker), a
re-push matching that marker is idempotent, and a mismatched marker or an
existing nonempty leaf with no marker at all is refused rather than silently
overwritten or adopted. `onedrive`/`ssh`/`ingest` fail closed (`ok=False`)
whenever `source_identity` is passed — a OneDrive replica is reconciled by
cloud sync, not by this process, so the destination-lock gate above cannot
actually serialize two writers claiming separate replicas, and no
receiver-side atomic admission exists yet for the `ssh`/`ingest` transports
either. The default `None` is unchanged legacy behavior for every ordinary
sync caller.

The explicit CLI exposes that same contract as `session-sync push --source
<directory> --machine <canonical-key> --source-identity-file <metadata-file>`.
The file is required schema-v1 source metadata, loaded by the shared bounded
reader. Invalid metadata or a noncanonical key fails before target construction;
unsupported identified transports fail without copying. Omitting the flag keeps
legacy explicit pushes unchanged. The flag does not enable scheduled namespace
publication or confer authorization to publish an existing archive.

Ownership markers use the same schema-v1 `.archive-source.json` contract
and bounded metadata reader as source discovery, not a separate four-field
format. Matching claims compare the complete canonical identity and preserve
existing `legacy_aliases` metadata without rewriting the marker. The resulting
publication can be read by `load_source_identity_file` and `iter_archive_sources`.
New claims require the canonical publication key; an existing claim accepts
only its canonical key or a declared legacy alias, never an inferred one.

Marker publication is atomic and refuses to replace an existing file or link,
including one created between the initial inspection and publication. Claim
files stay kernel-owned until publication and verification finish: Linux uses
an unnamed `O_TMPFILE` inode, descriptor-based linking and directory fsync;
Windows uses a protected original handle, no-replace handle rename and
cancellable deletion disposition. No pathname check-then-unlink cleanup occurs.
Linux identity admission requires `O_TMPFILE`, `/proc/self/fd` and filesystem
support for anonymous-file publication; unsupported systems fail explicitly
without falling back to a racy named temporary file.
Identified publications require POSIX directory durability barriers; an
unsupported barrier fails explicitly rather than silently claiming durability.
Ordinary directory creation does not opt into that additional requirement.
Closing an unpublished claim cleans up the kernel-owned file object, not
whatever a pathname happens to reference. Unowned content is never deleted or
ignored merely because its filename resembles a stale claim artifact; such a
leaf requires explicit recovery. Abrupt Windows process termination in the
disposition-cancellation/rename interval can still leave a named artifact;
normal context cleanup does not guess its ownership after restart.
The advisory admission lock coordinates cooperating publishers, not arbitrary
ancestor-directory swaps or writers bypassing the admission API.

**Post-push notify (target-independent).** A `sync.notify.url` fires a
best-effort HTTP `POST` (JSON `{"machine": <machine>}`; `{machine}` in the URL
is also substituted, optional bearer token) after **any** successful push,
regardless of target — so a downstream consumer can crunch immediately. It is
deployment-neutral: point it at a processing service directly, or at a public
webhook callback (e.g. a Home Assistant webhook that relays to a private
service). The `ingest` target's own `notify_url` option remains for back-compat
and now shares the same best-effort helper (`agent_logger.sync.notify`).

Deployed as a 4-hourly **Scheduled Task** (Windows) or **systemd user timer**
(Linux) via `scripts/install.ps1` / `install.sh`. The scheduled command is
`session-sync run --prune`; failed pushes return non-zero and `doctor` prints
per-check `[ok]` / `[FAIL]` readiness lines. Configure and troubleshoot with
the `session-sync-setup` skill.
The [scheduled-sync entry contract](../README.md#windows-scheduling) describes native
Windows admission, prepared runtime selection and independent scheduling holds.

Opt-in `sync.process_logs.zip_snapshots` adds verified, content-addressed ZIP
snapshots of settled local producer logs to that same scheduled pass. It retains
all originals and does not change retention or enable source retirement.
The manual inspection/publication boundary and platform guarantees are defined
in [Process-log evidence](process-log-evidence.md#additive-settled-log-zip-snapshots).

#### Provider rescue source

`session-sync rescue-push --rescue-root <root>` validates host-owned provider
rescues and publishes them through a single-writer, compare-and-set `local`
filesystem target. OneDrive replicas and remote push-only targets remain
unavailable until they can enforce the same destination high-water contract
across writers. The adapter never exposes the provider tree to a target.
Schema-v1 captures must be `verified`; a partial capture contributes only
sessions whose event stream and declared allowlisted members are independently
complete. Missing/invalid event streams are rejected with explicit per-session
reasons; accepted `events.jsonl` must be valid UTF-8 JSONL with one JSON object
per nonblank line. Every copied member is checked against its byte count and
SHA-256 before the newest valid capture per venue/session is projected as:

```
session-state/<session-uuid>/...
provenance/<session-uuid>.json
```

The short-lived projection is created under the agent-logger home and removed
after `Target.push`. For qualified publication, use the configured archive host
of each trusted provider-owned capture root:

```text
session-sync rescue-push --qualified-rescue-root 'host-a-wsl=/path/to/rescues' --dry-run
```

The option is repeatable, and `--dry-run` only validates and plans the captures.
Keep the root bindings under the publisher's control: an archive host comes from
the explicit binding, not a path component, ambient hostname, or rescued session
content. The provider-verified container name supplies the other component.
Missing or ambiguous bindings and noncanonical names refuse qualified
publication; they never fall back to a flat key. The resulting
`host-a-wsl.containers/worker-1` leaf is admitted by the same destination identity
and ownership lock as `session-sync push --source-identity-file`, before the
existing rescue compare-and-set. A mismatched or unowned nonempty leaf is not
silently adopted.

Existing explicit `--rescue-root` invocations retain their legacy flat keys
(such as `container-worker-1`); the modes cannot be combined. Existing flat
archives remain readable and are not moved, claimed or deduplicated by this
option. Both keys are independent of the replaceable container instance.
Generic additive provenance records provider, venue/target identity,
container lineage, fleet, capture, repository/source repository, optional
recorded model/interface/origin/source, member hashes, and
`billing_scope: unknown`; it does not infer usage, cost, or account identity.
The host-recorded capture `source_repo` is the routing authority. Rescued
`origin.json` is retained only as `rescued-origin.json` evidence and can never
replace canonical origin or override routing.

An atomic host-local checkpoint under `$AGENT_LOGGER_HOME/rescue-sync/` makes
the adapter incremental. It fingerprints the full capture metadata/session/
member manifest by provider + venue + capture ID, so any reuse of an accepted
capture ID with changed declarations rejects that whole capture. The same
fingerprint is persisted in every per-session high-water record and as a compact
provider+venue+capture-ID tombstone, so source retention cannot erase the
identity proof even when a replacement declares entirely different sessions.
The checkpoint is compacted to fixed-field records, bounded by record count and
encoded bytes, and refuses an oversized rewrite before replacing the last
readable checkpoint. A newer capture replaces the selected destination session tree (dropping stale
optional members), while the same retained capture performs an idempotent
target revalidation so destination loss can be repaired. An older, unverified,
malformed, symlinked, or hash-mismatched capture cannot rewind accepted
evidence, and a session's provider-recorded repository assignment cannot change
between accepted captures without an explicit checkpoint reset. Repo policy
reuses the normal session-sync exact classification and `fail_closed`
semantics; rescued workspace/origin claims cannot opt themselves into the
corpus. The reciprocal `agent-worktrees.json` sidecar is preserved only when it
is bounded schema-v1 JSON for the enclosing session ID. It remains restored
evidence rather than an authoritative local binding; every rescued session gets
a `rescued-origin.json` marker even when the provider had no origin sidecar.
Rescue bytes are copied as data only and are never restored or executed.

Verbose output reports ordering and rejection reasons. Removing
`$AGENT_LOGGER_HOME/rescue-sync/checkpoint.json` resets ingest ordering without
deleting already-published evidence. Container renames currently create a new
venue identity because the stable key includes the provider-visible name.
Configured `sync.retention_days` pruning is not yet applied per rescue venue;
that effort item remains open.

Filesystem replacement stages all changed selected sessions and provenance
before publication, then rolls the whole venue batch back on failure. Its
machine-level `.session-sync-replacement/` area is never beneath discoverable
`session-state/`; the chronicler skips a venue while an `.active` transaction
exists. Incomplete rollback state is retained there for recovery, while residue
from a completed publish or rollback is marked for bounded cleanup on the next
pass. A retained `.active` recovery blocks later pushes until it is resolved,
and destination directory chains reject symlink leaves before publication.
An atomic machine-generation sidecar lets a scanner discard any read that
crossed a completed replacement. Symlinks and lock files are never projected.
Generated provenance is bounded to the same maximum size accepted by its
reader, so an oversized sidecar fails the venue rather than silently disabling
trusted routing.

On Windows, path validation distinguishes redirecting name-surrogate reparse
tags (symlinks and mount points, rejected) from non-redirecting cloud
placeholders (allowed to hydrate), so OneDrive Files On-Demand remains usable
without weakening the escape boundary.

A hidden per-session destination high-water receipt participates in the same
rollback-capable filesystem transaction. It compares capture timestamp/ID and a
canonical provenance fingerprint before replacement, so a stale or independent
source checkpoint cannot rewind newer evidence already present at the target.
A destination-scoped advisory lock serializes receipt validation through
transaction completion across writers sharing that filesystem; a target whose
filesystem does not honor cross-writer locks is not suitable for rescue
publication.

Rescued sessions keep their canonical session UUID for display and corpus
layout, but chronicler reservation identity additionally includes venue and
capture ID. Revalidating one capture remains idempotent; a newer accepted
capture becomes a distinct analysis unit instead of being hidden by the first
capture's journaled marker. The same transaction also publishes a hidden,
immutable per-capture session snapshot, and chronicler manifests reference that
snapshot rather than the mutable canonical-latest path.
Venue pushes continue independently, but any target failure makes the final CLI
exit nonzero even when another venue succeeds.

### Log writer (`agents/` + `skills/`)

One **voice-neutral** `session-log-writer` agent turns a manifest of 1..N
sessions into structured Markdown logs. Two skills drive it:

- `log-session` — interactive, the current session (manifest-of-one).
- `process-backlog` — local batch, a backlog of unlogged sessions.

The agent has **no personality of its own**. It produces a closing remark only
when the manifest includes instructions through its **closing-remark seam**.
The generic skills populate location, naming/template, and optional voice
fields from repository organization config, so no wrapper is required merely
to inject those choices. See [manifest-contract.md](manifest-contract.md).

### Cold-store provider (`agent_logger.cold_store`)

agent-logger is the **reference cold-store provider** for agent-bridge's
`session-fetch` capability (see `docs/architecture.md`'s cold-store-provider
subsection in the repo root and this effort's Phase 2c): agent-bridge's
daemon drives `agent-logger session-fetch <session-id> --json` over a process
boundary whenever its own live session ledger has nothing for the requested
ID, and this module answers with whatever archival content this host holds.

Resolution walks three tiers, reusing the same `agent_logger.sessions`
archive-aware seam every other consumer (`collate-session`,
`ramp-up-session`, the chronicler) already goes through:

1. **Local live directory** — `~/.copilot/session-state/<id>/`.
2. **On-device compact archive** — `<home>/archived-sessions/<id>.tar.gz` or `.zip`
   (a session compacted before ever being pushed off this machine).
3. **The locally synced corpus** — `session-sync`'s local target root,
   scanned per `<machine>/session-state/<id>/` (synced but not yet
   compacted) and `<machine>/archived/<id>.tar.gz` or `.zip` (packed at the sync
   destination), across every machine subtree, exactly as
   `SyncedSessionSource` does for the chronicler's settle-gated scan.

The provider applies the same canonical session-ID validation as the live/archive
reference seam before discovering any source roots. Noncanonical IDs, including
qualified agent handles, trailing dots/spaces, and reserved Windows device names,
return the documented not-found exit code `3` with no payload rather than raising
an archive-path validation error.

Transcripts can be very large, so the provider keeps bounded memory: it reads
`events.jsonl` line by line through `sessions.open_events_stream` (a live file,
or a streamed tar.gz/zip archive member via the codec's `open_member`) and
writes the `{"session": ..., "events": [...]}` payload to stdout one event at a
time. A tar.gz member is found in one forward pass over the headers and
streamed from there, so the archive is decompressed once; if a name repeats,
the first entry wins (the archive writer never repeats one, and the strict
member scan used for archive comparison and bounded reads rejects repeats).
The bytes are identical to serializing the whole payload at once. The
not-found decision is made before anything is written; a read error discovered
mid-stream (for example a corrupt archive) exits nonzero after partial output,
which callers already discard. `collate-session` and `ramp-up-session` stream
the same way: turns are written to segment files as they are parsed, the stdout
digest stops retaining turn text once it passes its size cap, and `read_member`
is reserved for small sidecar members. If collation fails or is interrupted
part-way, segment files already closed are kept as partial progress, the
unfinished segment is removed, and neither `00-context.md` nor the
`manifest.yaml`/`index.yaml` entry is written, so the run is never presented as
a complete digest.

The registration side (`scripts/register-cold-store-provider.sh` /
`.ps1`, run from `sessionStart`) drops
`~/.agent-bridge/cold-store-providers.d/agent-logger.json` following the same
`references/<template>.json` + payload-local-shim pattern
`agent-codespaces`/`agent-containers` use for their own `providers.d/`
namespace-provider registration — a distinct, capability-keyed manifest
directory, never the namespace one.

### Session metrics (`agent_logger.metrics`)

`agent-logger metrics --json` measures one task carried by an ordered chain of
sessions from their event logs alone: kickoff, wall-clock duration, agent
working time without time spent waiting on the user (`ask_user` answers and
permission prompts), and user and agent turn counts, per session and in
aggregate, with an optional `--until` cutoff. Sessions resolve
through the cold-store provider's tiers and are read through the shared
live/archive seam. Only event metadata is read, never message or tool contents.
A chain with an unavailable session, or without a prompt, is reported as
`unknown` with `null` metrics rather than as a partial or estimated
measurement. Log-writer and digest manifests carry a caller-supplied
per-session `metrics` block, `null` when absent. See
[session metrics](session-metrics.md) for the measurement rules and the report
schema.

### Review annotations (`agent_logger.sessions`)

A durable, per-session sidecar recording which external work item (e.g. a
code-review pull request) a session worked, so a future consumer can query
"every session that worked item X" without a raw full-text sweep of every
session's `events.jsonl` — a sweep that scales poorly and produces false
positives (a session that only *quotes* another session's transcript, e.g.
while rendering a digest, matches the same text).

- `SIDECAR_MEMBERS` gains a third entry, `review-annotations.json`, alongside
  the existing `workspace.yaml`/`origin.json`: it survives
  `archive_session`/`restore_session`/`remove_archive` exactly like those two,
  and is served from the uncompressed sidecar (never decompressing the
  archive) via the same `read_member`/`member_exists` seam.
- `write_review_annotation(session_dir, *, repo, pr_number, role="reviewer",
  recorded_at=None)` appends one entry, idempotently — a duplicate
  `(repo, pr_number, role)` is not re-appended — to a **live** session's
  sidecar only (an archived session's sidecar is a read-only artifact, not a
  mutation target). The read-modify-write is serialized with an advisory
  lock (`review-annotations.json.lock`, via `agent_logger.sync.lock.sync_lock`)
  and writes through a unique per-call temp file, so two concurrent writers
  targeting the same session can't race or collide.
- `read_review_annotations(ref) -> list[dict]` is the read-side counterpart —
  parity with `read_origin`/`read_workspace`, `[]` when absent, works for both
  live and archived refs.
- `session-sync`'s filesystem target excludes any file ending in
  `.lock`/`.tmp` (not just the legacy exact `.lock`/`lock` names) so a scan
  can never copy the annotation lock or its atomic-replace temp file
  mid-write.

This is a write/read primitive only — a queryable index (e.g. "every session
that reviewed PR N" without iterating every session directory) is a natural
follow-up once a consumer needs one; none exists yet.

### review-annotation catalog index (`agent_logger.catalog`)

A small SQLite index over the sidecar above, keyed on `(repo, pr_number)`,
analogous to the chronicle reservation store
(`agent_logger.chronicle.source.SqliteReservationStore`): derived,
rebuildable-from-sidecars, never a second source of truth.

- `ReviewCatalogIndex(db_path)` — `record(session_id, repo, pr_number, role,
  recorded_at)` (idempotent) and `query(repo, pr_number, since=None,
  until=None) -> list[CatalogEntry]`.
- `default_index(cfg=None) -> ReviewCatalogIndex` — resolves
  `Config.catalog_db_path` (`<home>/review-catalog.db` by default,
  configurable via `catalog.db_path`); the entry point production callers
  use.
- `write_review_annotation(..., index=None)` gains an optional `index`
  parameter: when a caller passes `index=default_index()`, the same call
  that appends the sidecar entry also records it into the index — no
  separate wiring needed for a writer that opts in. Passing no `index` (the
  default) writes the sidecar only, exactly as before this index existed.
- `rebuild_from_sidecars(index, state_root, *archive_stores) -> int` —
  additive, idempotent rebuild from every discoverable session's own
  sidecar; the only path that backfills annotations written before the
  index existed, or by a writer that never passed `index=`. Exposed as
  `agent-logger catalog rebuild` (and `catalog status` to print the
  resolved db path) — run it periodically (a cron tick, mirroring
  `chronicle tick`) for any deployment where the production annotation
  writer doesn't pass `index=` directly.
- `agent_logger.cold_store.query_reviewer_sessions(repo, pr_number,
  since=None, until=None) -> list[SessionRef]` — the caller-facing query:
  resolves every catalog hit through the existing three-tier
  `resolve_session()`, silently skipping anything this host can't resolve
  (unreachable session treated as "not found", never an error).
- `agent-logger annotate <session-id> --repo R --pr-number N
  [--role reviewer] [--recorded-at ISO]` — the cross-repo process-boundary
  write path, the same integration shape `session-fetch` already
  establishes for reads (a caller in a different repository shells out
  rather than importing agent-logger as a library). Resolves `session-id`
  against the local live session-state tier only (never an archive --
  `write_review_annotation` requires a live session to mutate), calls
  `write_review_annotation(..., index=default_index())` so the catalog
  stays in sync as a side effect, and exits non-zero with a clear stderr
  message on a missing session or a write failure.
- `agent-logger catalog query --repo R --pr-number N [--since ISO]
  [--until ISO]` — the cross-repo process-boundary **read** path, the same
  integration shape `annotate` establishes for writes (a caller such as
  a downstream review-link fallback chain shells out rather
  than importing agent-logger as a library). Thin wrapper over
  `cold_store.query_reviewer_sessions()`; always exits `0` and prints
  `{"repo": ..., "pr_number": ..., "sessions": [{"session_id": ..., "kind":
  "live"|"archive"}, ...]}` — an empty/unresolvable result is not an error.

## Configuration

Layered: built-in defaults → `$AGENT_LOGGER_HOME/config.yaml`
(default `~/.agent-logger/config.yaml`) → repo-local organization config →
`AGENT_LOGGER_*` env overrides. Inspect with `agent-logger config`. The home
dir is **local-only** — never place it inside a cloud-synced folder.

Repo-local config is discovered at the current git root from
`.agent-logger.yaml`, `.agent-logger.yml`, `.config/agent-logger.yaml`, or
`.config/agent-logger.yml`. The version-1 schema accepts only `root`,
`path_template`, `timezone`, `note_marker`, optional Markdown `template`, and
the optional voice-seam fields `narration_style`, `exemplars`, and
`closing_remark` under `log:`. Invalid configuration and paths outside the
repository fail explicitly. Non-logging components ignore repo-local
configuration, so a layout error cannot disrupt session sync or digest storage.

## Deployment topologies

See [deployment-topologies.md](deployment-topologies.md). In short: a local
skill (on demand), a local sync timer (self-serve one machine), or a fleet
hub (many machines sync to one shared folder).

## Background chronicling (`agent_logger.chronicle`)

The **chronicling core** is the optional "synced sessions → daily digest
manifest" path. It is not installed as a service by `agent-logger` itself and
does not contain an agent-dispatch dependency or lease. A host that wants
fleet-wide automation runs `agent-logger chronicle tick` on its elected machine
(or wraps `Chronicler.run_once`) and owns schedule/lease semantics externally.
Out of the box, the CLI's default writer persists manifest JSON files; a runner
then invokes the read-only `session-log-writer` renderer, validates and persists
its render bundle beneath the sink's output root, and only then lets the sink
landing policy commit or push those files.

One `Chronicler.run_once` pass is `scan → digest (daily) → reserve → manifest →
renderer → validate-and-persist → land`, running between two pluggable seams so
a consumer can adopt the core without re-implementing scan/digest:

**Session-source seam** (`chronicle.source`) — discovers loggable units and
enforces the idempotency locks:

- **Settle gate** — never claim a session whose synced state changed within
  `settle_seconds` (default 600s); it may be mid-sync.
- **Already-journaled skip** — a journaled segment is never rescanned, so
  multi-day gaps and catch-up replays never re-file a day.
- **Continuation-segment reservation** (`ReservationStore`) — a chronicle unit
  reserves the exact `(parent_session_id, segment_index)` segments it will log
  via a compare-and-set, with a downgrade guard. The work-locked mesh fences a
  task *record* (atomic claim + unique dedup_key) but **not** a task's *inputs*;
  the session segments live outside the mesh, so the reservation is carried in
  this seam. The mesh task's `dedup_key` (`chronicle:<parent>:<index>`) and the
  reservation key derive from the **same** identity, so the two fences can never
  disagree about "same segment".

**Log-sink seam** (`chronicle.sink`) — `{router, profile, landing-policy}`:

- **Router** (`OriginRepoRouter`) — routes a session to a sink by its recorded
  origin repo (`workspace.yaml` `repository`), machine-default fallback.
- **Profile** — the output voice/shape; `narration_style` defaults to
  `objective` (neutral, factual; consumers may layer a character voice on their
  own sink) plus a compact daily-digest template distinct from the per-session
  Summary/Key-Changes shape.
- **Landing-policy** — how produced log paths commit, pluggable per sink so the
  core never hardcodes landing: `DirectCommitLanding`, `SquashPRLanding`, or a
  consumer-supplied strategy. The default `ManifestWriter` produces no log paths,
  so `tick` reports `written` and leaves segments reserved for the runner that
  actually renders the log.

CLI: `agent-logger chronicle status | scan | tick` (`tick --force` runs even
when `chronicle.enabled` is false). See the
[manifest contract](manifest-contract.md) for the `mode: digest` manifest the
core produces for the writer agent.
