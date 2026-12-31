# Shared vault-backed PR identity

The optional encrypted `enc=` PR attribution layer uses **one owner key across
machines**, held in a shared agent-vault KeePass database. Each machine keeps its
own protected cache. Neither publication nor decoding unlocks the vault or
creates a key. Codenames, generic attribution opt-outs, and file-key compatibility
are unchanged.

## Local agent-driven setup

The [setting-up-pr-identity skill](../runbooks/setting-up-pr-identity/RUNBOOK.md)
drives these commands using the exact worktrees/vault session-catalog argv:

```text
<worktrees argv> identity-vault setup [--require-encrypted|--no-require-encrypted] --json
<worktrees argv> identity-vault status --json
<worktrees argv> identity-vault verify --json
<worktrees argv> identity-vault decode <token-or-marker> [--json]
```

When `--vault-argv` is omitted, `identity-vault setup` automatically discovers
the installed `agent-vault` peer from the current installation cell (via its
validated `COPILOT_EXTENSIONS_CONTEXT` receipt in managed mode, or the
canonical installed plugin payload in legacy or application-footprint mode —
never via `PATH` lookup or implicit activation) and selects the OS-appropriate
launcher (`agent-vault` on POSIX, `agent-vault.cmd` on Windows). Pass
`--vault-argv '<vault argv JSON>'` (and optional `--vault-context <receipt>`)
only when explicitly overriding the vault runtime.

The vault entry may store either a single base64-encoded 32-byte key (the
original format) or a multi-key version-1 keyring JSON document
(`{"version": 1, "active_kid": "...", "keys": {...}}`, encrypting with the
active key and decrypting across active and prior keys). Passing
`--require-encrypted` persists strict encrypted PR attribution enforcement in
the dedicated sidecar `identity-vault-policy.json` (keeping
`identity-vault.json` at its original 4-key schema so rollbacks to previous
runtimes continue loading the vault key and publishing `enc=` without
rejecting `identity-vault.json`). Omitting the flag on re-setup preserves the
existing setting (including fail-closed recovery); pass
`--no-require-encrypted` to remove the strict policy sidecar. Rollbacks to
runtimes that predate `identity-vault-policy.json` retain `enc=` publication
on healthy caches, while fail-closed cache-miss enforcement on those older
runtimes requires setting `AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY=1`.
`identity-vault decode` decrypts an `enc=` token or full source-attribution
comment locally using the cached key(s) without unlocking the vault.

The vault database must already be configured and its service must run
independently of the contained worktrees adapter. If it is stopped, use the
selected vault's owning setup/start lifecycle first, then retry. Worktrees
passes `--require-running`; it never creates a resident daemon inside its
kill-on-close adapter Job. Routine reader containment remains unchanged.

Setup reuses
`Identity/PR-attribution` by default. `--entry` selects an explicit complete
group/entry path. Windows setup refuses shell-sensitive entry characters
(`&|<>^%!"`) rather than passing them through a batch launcher as command syntax.
`--prompt` separately permits an interactive local unlock; without it, an
unavailable/locked vault fails with an actionable error rather
than displaying an unexpected prompt. Unattended adapter calls are bounded;
setup allows up to 125 seconds around the vault's bounded operation;
prompt-enabled setup allows up to 180 seconds. Persisted-source cache reads resolve the validated direct Python interpreter
inside the pinned `AGENT_VAULT_HOME` runtime slot (running `-I -X utf8 -B -m
agent_vault get <entry> password --cache-only` with a 10-second bound) instead
of spawning nested command-shell and PowerShell payload launchers; when no
validated direct interpreter is present, reads fall back to the configured
owning payload argv with its 45-second bound, and legacy explicit-argv reads
retain their 15-second bound. Both preserve bounded output, non-breakaway
containment, child cleanup, and allowlist-only sanitized diagnostics when the
cache is empty, locked, or unavailable (never prompting, logging key material,
or falling back to another identity).

Worktrees delegates context selection and key/cache operations to agent-vault's
`identity-key context` and `identity-key setup` commands. It does not import vault
code or manipulate KeePass itself. Only the selected entry is populated.
Initial discovery removes a foreign worktrees receipt and lets the selected
vault payload resolve and validate its own installation. Discovery explicitly
disables first-use provisioning: an unprepared runtime refuses without invoking
an installer or activating a service, for both status and setup. For an explicitly
selected/non-default installation, `--vault-context <absolute receipt>` supplies
the owning receipt from its source-qualified catalog; the vault gate validates
it. Subsequent vault calls carry that validated vault context, not worktrees'
receipt. Worktrees keeps its own context for its readiness subprocess.
Discovery and cache-only calls direct the launcher's optional boot trace to the
OS null device so read-only probes do not create incidental runtime log files.

After a successful fresh cache-loader/encryption probe, setup atomically stores non-secret
`version`, exact `argv`, `entry` and pinned `env` in `identity-vault.json` beneath
the **selected worktrees installation's runtime/state root**. This is not a
repository file, shell startup change, machine-global environment setting,
private downstream package, or new service.

The selected database, group, named vault, cache directory and vault installation
context stay pinned for later subprocess reads, independent of the caller's
repository and ambient vault selection. The vault launcher remains the owning
payload's command; rerun explicit setup with its new catalog argv if that
installation is moved or replaced. Separate worktrees installation cells have
separate configuration.
Candidate metadata reaches the probe over bounded stdin, not by replacing the
probe's installation environment. `verify` separately exercises selection from
the persisted configuration through the normal key reader.

## First owner versus another machine

Normal setup **never generates a key**. For a genuinely new owner, separately
confirm the absence of an existing key and designate the authoritative database
copy before running:

```text
<worktrees argv> identity-vault setup --vault-argv '<vault argv JSON>' --initialize-owner --confirm-first-owner --json
```

Add `--prompt` only with permission. The vault serializes initialization,
checks authoritative database contents and creates an absent entry without
overwriting one. Existing valid keys are reused; malformed values and failed
reads are refused. An ambiguous write is reread before any retry.
Cooperating initializers in different services coordinate through the vault's
stable, non-secret database-sidecar OS lease. Keep that sidecar file; deleting
it while held can split the lock namespace. Unrelated GUI/raw CLI writers are
not fenced by this cooperative lease. See the
[vault-owned contract](../../agent-vault/README.md#shared-owner-key-setup).
The key never appears in command arguments, readiness output, or plaintext key
files. This is not key rotation.

Independent, unsynchronized database copies cannot prove global absence or
provide cross-machine atomicity. Initialize **once**, confirm synchronization,
then run ordinary setup on every additional machine. Never copy a protected cache
between machines: its wrapping is local even though the cached owner key is common.

## Readiness and failures

`status --json` reports `configured`, selected `invocation`, `database`, `cache`,
`overrides`, and overall `ready` independently. It reads cache-only and does not
start/unlock a service, populate a cache, generate keys, or persist configuration.
`verify --json` starts a fresh local process and exercises the normal key reader
and portable encryption/decryption using a synthetic identity; it returns
`ready`, `cache_only` and `roundtrip`, never the key or decrypted production
identities. Neither command proves another machine or cloud synchronization.

Setup and verification refuse a conflicting explicit `AGENT_WORKTREES_IDENTITY_KEY`
file override. Resolve that override deliberately, preserving the old configuration
until the user chooses the source. Existing explicit nonempty
`AGENT_WORKTREES_IDENTITY_KEY` still wins for normal reads.

`identity-vault.json` is the sole authoritative vault configuration; the legacy
`AGENT_WORKTREES_IDENTITY_VAULT_ARGV` and `AGENT_WORKTREES_IDENTITY_VAULT_ENTRY`
environment overrides are retired. Stale, empty, or malformed inherited
`AGENT_WORKTREES_IDENTITY_VAULT_*` values are ignored when valid file-based
configuration is present (and do not activate vault lookups when absent), and
launchers, hooks, and subprocess wrappers strip them rather than propagating
them to child processes. When `identity-vault.json` is present but invalid or
unreadable, lookup still fails closed without falling back to another identity.
With no configured file source and no explicit `AGENT_WORKTREES_IDENTITY_KEY`,
legacy OneDrive file discovery remains available.

## Migrating from retired `AGENT_WORKTREES_IDENTITY_VAULT_*` overrides

Callers that previously exported `AGENT_WORKTREES_IDENTITY_VAULT_ARGV` or
`AGENT_WORKTREES_IDENTITY_VAULT_ENTRY` should switch to file-based configuration:

1. Run setup once per machine/installation cell (pass `--entry <group/entry>` if
   using a non-default entry path, and `--require-encrypted` if strict
   enforcement is desired):
   ```text
   agent-worktrees identity-vault setup [--entry <group/entry>] [--require-encrypted] --json
   ```
2. Confirm the persisted `identity-vault.json` and protected cache:
   ```text
   agent-worktrees identity-vault status --json
   agent-worktrees identity-vault verify --json
   ```
3. Remove `AGENT_WORKTREES_IDENTITY_VAULT_ARGV` and
   `AGENT_WORKTREES_IDENTITY_VAULT_ENTRY` from shell profiles, repository
   `session_env` settings, profile configs, and wrapper scripts.

A failed setup leaves previous source configuration intact. Cache and
authoritative vault failures do not authorize key replacement. Use the selected
vault's own `identity-key context --json` / `identity-key setup --json` diagnostics
for unlock, missing entry, unusable cache, malformed key or backend errors;
worktrees suppresses arbitrary adapter output because it may contain credentials.
