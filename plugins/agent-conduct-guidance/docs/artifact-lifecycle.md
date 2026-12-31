# Agent-created artifacts: placement and closeout

Entry point: [managing artifacts](../skills/managing-artifacts/SKILL.md).
This is the generic agent procedure, not a new storage service or claims API.

## Classify before writing

| Class | Default home | Responsibility |
|-------|--------------|----------------|
| Disposable scratch | Private, worktree/task-stamped allocation under the resolved scratch root outside any checkout | Consume and clean as work progresses; otherwise record an explicit disposition; never drop loose `notes/` in a worktree |
| Session-local working state | Native session state (`session_artifacts` / session `files/`) when its retention and sharing policy permits the content (session sync may archive session `files/`), or the owning handoff framework's store for handoff briefs | Keep lightweight transient notes and prompt copies out of checkouts; leave framework-owned handoff briefs under their session or handoff owner's retention and cleanup lifecycle rather than deleting them as disposable scratch |
| Execution history | Owner-resolved worktree-data home, or actual session state for session-specific records | Preserve agendas, execution plans and journals independently of a checkout |
| Durable knowledge | Timestamped folder (for example `<YYYY-MM-DD>-<topic>/` or a dated directory) or structured canonical effort folder (`docs/` or `journal/`) in the user's knowledge repository | Commit and publish text and bounded graphics through that repository's normal flow |
| User deliverable | Segmented user-managed OneDrive or Downloads destination | Verify delivery, close the producing obligation and retain a history receipt |
| Reusable cache | The producing tool's declared cache home | Follow its consumer, retention and eviction contract rather than treating it as task scratch |

Never create disorganized ad hoc `notes/` directories or loose untracked
working files (such as `notes/*.md`, prompt copies, or one-off assignment or
handoff briefs) inside a git repository or knowledge worktree. Untracked ad hoc
notes pollute the checkout and block `finalize` on dirty untracked files.
Transient working notes and prompt copies belong in native session state
(`session_artifacts` / session `files/`) only when its retention and sharing
policy permits the content, or otherwise in the task's timestamped scratch
subfolder (`using-scratch-space`) outside any checkout; framework-owned handoff
briefs stay under their owning framework's retention lifecycle; durable notes
belong in a timestamped folder or structured effort folder (`docs/`/`journal/`)
in the knowledge repository and land via its normal commit/PR flow.

Reference prototype source can accompany an effort; a usable report, mockup or
presentation belongs in user-managed storage. An ongoing source project belongs
in a registered repository/worktree, never an embedded checkout under another
worktree, session state or scratch. Large archives, datasets, executables,
dependency trees and build products do not belong in knowledge Git. Bounded-size
PNGs and small charts are a deliberate exception; honor configured size limits
and ask before adding unusually large content when no limit is established.

Repository-defined build outputs and test fixtures keep their declared locations
and producer lifecycle. That exception does not make the source checkout an ad hoc
staging area or a durable agenda store. Untrusted inputs, credentials and sensitive
material retain their independent handling rules regardless of storage class.

## Resolve preferences, then paths

When creating, renaming, or organizing files into or within a space, follow
the organization preferences pertaining to or provided by that space. Honor
explicit destinations and the existing owners of space-level profiles,
knowledge preferences, machine configuration and user storage. Separate
portable organization/retention choices from physical roots on a particular
machine. Resolve through the owning configuration contract; do not invent
configuration keys or add storage fields to another capability's allowlist.

Discover effective user-deliverable preferences in this concrete order before
using generic defaults:

1. **Explicit request destination** supplied by the user.
2. **Space-provided or knowledge-declared organization profile (authoritative for placement)** —
   check preferences provided directly by the target space (for example, a
   user-maintained OneDrive organization profile at
   `<OneDrive>/Apps/Copilot/OneDrive.md` with optional frontmatter, or a
   library's `ORGANIZATION.MD`), or declared in the bound knowledge
   repository's `AGENTS.md`, inspecting metadata safely before reading. Do not
   invent a parallel folder template that conflicts with this profile.
3. **Portable user-output policy** in the bound knowledge worktree
   (`<knowledge-worktree>/.copilot-extensions/artifact-storage.json`,
   `portable.user_output`), for preferred target or layout when no organization
   profile governs that destination. When a supported `agent-worktrees` runtime
   and local owning worktree ledger are available, resolve it inertly via
   `agent-worktrees resource-producer output-resolve --json` with verified
   `owner_roots`; in standalone sessions without native Worktrees integration
   or an owning worktree ledger, read the applicable
   `.copilot-extensions/artifact-storage.json` document directly without
   requiring native producer setup.
4. **Generic capability defaults** below (or ask when placement is ambiguous).

Where supported by that owner, prefer the operation's explicit destination over
applicable per-machine preferences, portable knowledge preferences and capability
defaults. An explicit process-level scratch-root override is a destination choice,
not proof that its permissions are safe. Unsupported or unresolved explicit
configuration is a visible boundary, not permission to guess another account,
drive, source directory or session-state scratch fallback.

### Preferred format for rich-content shareable artifacts

For rich-content shareable user deliverables — reports, evaluations,
dashboards, comparisons, visual briefings, or interactive mockups — prefer a
**single self-contained HTML file compatible with `<iframe sandbox="allow-scripts">`**:

- Inline all CSS, JavaScript, SVG, and bounded data/media directly in the file;
  make zero external network, font, or CDN requests, and do not load live data
  from sidecar JSON files unless the destination space's preferences explicitly
  allow it.
- Avoid APIs blocked or error-prone in a null-origin `sandbox="allow-scripts"`
  iframe (`localStorage`, `sessionStorage`, `document.cookie`,
  `history.pushState`/`replaceState`, popups, and top-level navigation).
- Provide a static-readable fallback so every section remains legible even when
  scripts do not execute.
- Use Markdown for basic note-taking and JSON for raw structured data.

Sandboxed HTML previewers (such as `<iframe sandbox="allow-scripts">`
embedding surfaces and local browsers) benefit directly from this contract,
while actual web-preview behavior on cloud drives (including OneDrive and
SharePoint) depends on tenant and viewer file-handling policy — some
environments download HTML files or display raw source rather than executing
scripts. Do not assume sandbox compatibility alone guarantees a rendered cloud
web preview; verify rendering in the target browser or viewer when live browser
preview is required.

The scratch procedure owns privacy, exclusive task allocation, breadcrumbs and
short-path requirements. Use per-child temporary environment settings where
supported; do not change global temp settings or tool-managed cache policy.

Default user-deliverable organization, when the destination owner has no override:

```text
<resolved OneDrive>/Apps/Copilot/Artifacts/<YYYY-MM-DD> <Topic>/
<resolved Downloads>/Copilot/Artifacts/<YYYY-MM-DD> <Topic>/
```

Resolve the actual account/root rather than assuming an environment variable
selects the intended OneDrive. Keep agent-created output segmented by default;
sanitize topic components and allocate collision-safe folders. A user-specified
location wins and the user may move delivered content afterward. Do not silently
substitute Downloads for an explicitly required OneDrive destination.
Changing defaults neither migrates old files nor grants permission to do so.

## Stage, deliver, verify

Use direct delivery when the selected provider can produce and verify the
result safely. Otherwise separate preparation from transfer:

1. **Resolve first.** Identify the intended account, destination, audience,
   content and required result. Apply the storage owner's effective settings,
   including supported user replacements, before generic defaults. Do not
   run a second default export. Recheck the binding after a move or resume.
2. **Stage only if needed.** Copilot may emit the selected deliverable into
   its own session storage if the host supports that content and its size,
   privacy, retention and sync rules permit it. Use an owned, distinct name.
   A virtual session artifact is not a filesystem path; read it through
   its owner and reject truncated or incomplete content. Do not stage
   sensitive personal data or secrets in session state. Do not export the
   session directory, checkpoint, transcript, prompts, credentials, private
   working notes or framework-managed records. Keep build trees out.
3. **Copy the finished selection.** Freeze the exact members, lengths and
   content digests. For a [local OneDrive sync folder](#local-onedrive-copy),
   use ordinary file copy. For other destinations use their authorized
   transfer method. Do not follow redirects, overwrite items or widen access.
4. **Verify at the destination.** Use provider evidence for the exact item
   and version: match the content by readback or a comparable trusted digest,
   not just name, size or a successful request. Record a bounded receipt
   with destination, time, content summary and verified scope. A local
   sync-folder readback is local delivery only. Cloud acknowledgment and
   visibility on a second machine need their own evidence when required.
5. **Handle interruption.** Before transfer, retain the responsible owner,
   operation identity and expected result in the existing work record.
   On timeout or ambiguous success reconcile with that provider before
   retrying. Preserve the obligation on partial, unverified or unavailable
   delivery. Report what remains staged and its retention limits. A session
   reference alone is not a cross-machine recovery plan. Do not delete the
   staged copy as part of handover; its owner controls cleanup.

**Capability boundary:** this is a procedure, not a cloud connector or a
background sync service. Worktrees' native `output-*` producer is direct,
local and byte-based. It does not accept session paths or follow cloud
reparse points. If no admitted provider can satisfy a required destination,
report the gap. Never route around a refusal, change accounts or silently
use Downloads. A separate provider's receipt cannot settle a pending
native allocation; reconcile that through the original owner.

### Local OneDrive copy

When the selected account has a confirmed local sync folder and ordinary
copy is permitted, the filesystem is the transfer mechanism. Choose it
**before** reserving a native output. No cloud API, extension or separate
upload is required. OneDrive's client handles synchronization.

Resolve the configured destination under that sync root. A known OneDrive
Files On-Demand placeholder can carry the Windows reparse attribute; that
attribute alone does not disqualify ordinary copy. This is **not** blanket
permission to traverse reparse points. Reject symlinks, junctions, unknown
redirections or an uncertain account or target. Do not change permissions,
disable checks or use this route when policy requires the native producer.

For a finished regular file in the current session's permitted `files/`
area and a confirmed destination directory, use absolute paths to the two
**files**. For example, in PowerShell after validating both paths:

```powershell
$ErrorActionPreference = 'Stop'
$expected = (Get-FileHash -LiteralPath $sourceFile -Algorithm SHA256 -ErrorAction Stop).Hash
[System.IO.File]::Copy($sourceFile, $destinationFile, $false)
if ((Get-FileHash -LiteralPath $destinationFile -Algorithm SHA256 -ErrorAction Stop).Hash -ne $expected) {
    throw 'Destination content differs from the staged file'
}
```

Run with terminating errors: a collision or failed copy is not delivery,
even if a pre-existing file has the same digest. Copy, don't move. For
virtual artifacts use the host's supported export to a real staged file
first. Report the verified local path; do not claim remote availability
without separate evidence.

## Register custody without growing a destination ledger

Use the existing allocation/resource owner when available. Register a coherent
task directory or artifact set, not every intermediate file. Preserve exact owner,
worktree incarnation, purpose, location and retention evidence. The target
contract is registration before an allocator returns a writable path.

**Current capability limit:** existing Worktrees `derived` reclaim admits only
checkout-contained paths. A scratch breadcrumb is not an authoritative claim,
and this guide does not make external or arbitrary absolute paths reclaimable.
Use a supported owner-qualified resource claim to record the obligation where
available; if allocation and claim cannot be composed, report that missing seam,
retain the exact ownership/disposition in the existing work record, and do not
claim runtime enforcement or deletion support. Never move scratch into a checkout
merely to satisfy an older claim API.

Before logical closeout, give unfinished artifacts one truthful disposition:
deleted with verified outcome; published/promoted to an accepted knowledge/source
destination; verified user delivery; explicitly accepted transfer of unfinished
work; or retained under a named history/cache owner and applicable retention policy.
A generic release with no disposition must not conceal unfinished responsibility.
Retained bytes alone do not mean work remains unsettled.

For completed user delivery, keep a bounded historical receipt identifying the
destination, time and result. Close the producing obligation. Do not create a
permanent "artifacts now in OneDrive" ledger, monitor user moves, or require a new
recipient custody handshake for an ordinary completed deliverable.
Unknown/failed delivery retains responsibility; a copy attempt is not delivery.

## Finalize work; reclaim separately

Finalization validates completion and disposition, not deletion. Finalized storage
may remain for reuse or retention. A separate explicit cleanup pass can be initiated
by an agent or the user and may remove finalized allocations no longer needed
when applicable scope, ownership and retention policy permit it. Do not invent a
fresh consent ceremony for every owned disposable item already covered by policy;
equally, neither a finalized label nor a merged PR grants blanket legacy deletion.

Use the existing resource owner's cleanup flow, preview exact scope and revalidate
identity, current use, retained history, source/provider state and authorization
at the effect boundary. Report retained, removed, partial and unknown outcomes
distinctly. No blind recursive sweep, process killing or forced claim release.

Checkout retirement, history collection and persistent-history reclamation are
independent. Keep worktree history outside source checkouts and use domain-owned
consistent export/readback for collection. Logger is an archivist, not another
agenda writer; export availability is not installed adoption or deletion authority.
Do not delete legacy checkout-local history merely because the new default is safer.

**Compatibility limit:** some installed finalization flows also attempt physical
checkout removal. Read the selected owner's actual contract and preview before
acting; if a no-deletion finalization is required but unsupported, preserve the
checkout and report the unsupported separation. Do not invent a retain flag,
hand-edit terminal state or invoke a removing operation without applicable scope.

## Ignored files and nested worktrees

Git ignore rules classify version-control visibility, not value or disposability.
Known scratch follows its allocation; declared build output follows its producer;
misplaced history needs owner-led preservation; unknown legacy files need review.
Do not automatically archive every ignored file or discard it because it is old.

For multi-repository work, keep child resources with their actual repository
owners. Resolve open work before parent closeout. During an explicit disk-cleanup
pass, also inspect finalized-retained children: an active-obligation query may
intentionally omit settled edges and is not a complete disk inventory.
Never infer absent children from an empty active ledger, bypass another repo's
publication gates, or report physical removal from logical finalization alone.

## Implementation boundary

This payload provides guidance only. It adds no allocator, runtime claim schema,
retained-resource scanner, logger collection switch, migration or deletion command.
Existing plugin capabilities remain optional; missing integration must not become
a mandatory installation or a second claims database.
