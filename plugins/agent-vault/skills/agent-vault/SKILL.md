---
name: agent-vault
description: 'Day-to-day agent-vault CLI secret access (URL-bound curl, get/add/set, SSH keys, git-credential, cache, seal/unseal) from local KeePassXC. Not setup.'
---

# agent-vault -- Local Secret Store

`agent-vault` is a **standalone, machine-scoped credential tap**. It uses a
local KeePassXC `.kdbx` database, a machine-local service that caches the
KeePass master password for a bounded time, and a CLI that fetches one entry at
the moment a tool needs it. It does **not** require an `agent-worktrees` repo
registration, a broker, a tunnel, a container, or a remote core.

## Readiness

Invoke `agent-vault` directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder available as a compatibility forwarder when `PATH` was not inherited). First use may self-provision the runtime (~30-120s; watch for `::agent-provisioning::`); let it finish.

For full install/update/status/uninstall, switch to the `agent-vault-setup`
skill.

## First-run configuration

Point the vault at a KeePassXC database with either `KPDB`, named vaults, or a
repo-local `.agent-vault.json`.

Single database:

```bash
export KPDB="$HOME/Secrets/vault.kdbx"
export VAULT_GROUP="Personal"      # optional prefix for bare entry names
```

```powershell
$env:KPDB = "C:\Users\you\Secrets\vault.kdbx"
$env:VAULT_GROUP = "Personal"      # optional
```

Multiple named vaults:

```bash
agent-vault vault add Personal --kpdb ~/Personal.kdbx --group Personal
agent-vault vault add Work --kpdb ~/Work.kdbx --group Work
agent-vault vault set-default Personal
agent-vault vault list
```

Repo-local selector (`.agent-vault.json` at or above the repo root):

```json
{ "vault": "Work" }
```

Precedence per call: env vars (`AGENT_VAULT`, `KPDB`, `VAULT_GROUP`,
`AGENT_VAULT_PORT`) > repo config > extension config > global named vault >
defaults. Check the resolved values with:

```bash
agent-vault which
agent-vault which --json
```

Prerequisite: KeePassXC with `keepassxc-cli` on PATH, or the standard Windows
install path (`C:\Program Files\KeePassXC\keepassxc-cli.exe`).

## Fetch-on-demand discipline

Use an authenticated domain CLI or MCP tool for API operations when one already
owns the operation. For generic HTTP gaps, use the executing runtime's
`authenticated-curl-v1` capability and an owner-approved URL binding:

```bash
agent-vault curl -- -sS https://api.example.test/v1/items
```

Never fetch a token yourself to assemble an API header or pass it in argv or the
environment. `get` and `batch-get` remain low-level human/tool integration
surfaces, not agent API fallbacks. A missing binding is an owner configuration
decision, not permission to search entries and guess a replacement credential.
Older runtimes reject `curl`; use an existing authenticated tool or the normal
owning update flow rather than reverting to manual token handling. See the
[HTTP reference](../../docs/authenticated-http.md) for schema, supported arguments,
redirect/echo refusals, exit codes and version-skew behavior.

## Common CLI verbs

```bash
agent-vault ping
agent-vault unlock
agent-vault unlock --terminal
agent-vault get "API/OpenAI"
agent-vault get "API/OpenAI" username
agent-vault has "API/OpenAI"
agent-vault search OpenAI
agent-vault list Personal -R -f
agent-vault show "API/OpenAI" -s
agent-vault add "API/OpenAI" --username alice
agent-vault set-password "API/OpenAI"
agent-vault set-username "API/OpenAI" alice
agent-vault remove "API/OpenAI" -f
agent-vault move "API/OpenAI" Archive -f
agent-vault copy "API/OpenAI" "Team/Shared/OpenAI"
agent-vault lock
```

`copy` accepts a destination group (existing, or ending in `/`) or a full entry
path; an existing destination is refused. It does not carry custom
attributes, TOTP, tags, expiry or history, refuses a source with notes or a URL
unless `--skip-notes` / `--skip-url` is passed, and refuses a username or
password containing a line break or carriage return.

### SSH keys

```bash
agent-vault import-key "SSH/deploy" ~/.ssh/id_ed25519
agent-vault export-key "SSH/deploy" ~/.ssh id_ed25519
```

`import-key` requires the public key beside the private key (`.pub`).
`export-key` writes the private/public pair and sets POSIX file modes when not on
Windows.

### Git HTTPS credentials

The `git-credential get|store|erase` subcommands form a Git credential-helper
surface.
Only `get` resolves a credential; `store` and `erase` intentionally no-op. The
daemon delegates allowlisted hosts to local Git Credential Manager (`VAULT_GCM_HOSTS`,
default GitHub + Azure DevOps hosts). This path is independent of KeePassXC and
does not unlock the vault.

```bash
git config --global credential.helper '!agent-vault git-credential' # marketplace-isolation: allow git-credential-management
```

Invoke the plugin CLI directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder available as a compatibility forwarder when `PATH` was not inherited).

### Persistent cache

The encrypted persistent cache is off by default. Enable it only when an
unattended job needs previously fetched values while the vault is locked.

```bash
export AGENT_VAULT_CACHE=1
agent-vault cache-populate --entry API/OpenAI --prompt
agent-vault cache-status
agent-vault cache-verify --entry API/OpenAI
agent-vault get API/OpenAI --cache-only
agent-vault cache-clear
```

`cache-verify` exits `2` if any requested entry is missing. Fernet caches require
`pycryptodomex` (also supplied by the native `ssh` profile). Without it, POSIX
caches are inert; new Windows caches can use native DPAPI. An unreadable existing
cache is preserved, never replaced with an empty store.

### Shared owner keys

For configured-vault PR identity setup, run
`agent-vault identity-key context --json` to obtain the
non-secret pinned environment, then explicitly enable its selected protected
cache and run `identity-key setup --entry Identity/PR-attribution`.
Retain the exact emitted cache directory: it is scoped to the selected
database and installation, not the ordinary global cache. Population reuses
the existing shared vault value and leaves all older protected caches intact.
Only `--prompt` authorizes an unlock prompt. Normal setup reuses the live key,
never treating a cache miss or read failure as permission to create one.
When setup is delegated through a contained adapter, pass `--require-running`.
Provision and explicitly start the selected owning vault outside that adapter
first; the delegated call must refuse a stopped service, not spawn a resident
that the adapter's kill-on-close lifetime would retire. Use the same installed
`agent-vault` command for both independent start and delegated setup.
For a genuinely new owner, obtain separate user confirmation before passing
both `--initialize-owner --confirm-first-owner`. Initialize once on the
designated authoritative copy and confirm synchronization before ordinary
setup on other machines. Never initialize an already-established owner.
The [plugin README](../../README.md#shared-owner-key-setup) defines JSON and
source-context pinning; failures are secret-free and require explicit action.

### Envelope KEK (`seal` / `unseal`)

Use this when a consumer owns its own on-disk cache and needs a local encryption
key without hardcoding one. KEKs are stored beside the agent-vault config (DPAPI
per user on Windows; `0600` file on POSIX) and are independent of the KeePass
master password, so `seal`/`unseal` work while locked.

```bash
printf '%s' "$TOKEN" | agent-vault seal spark > token.sealed
agent-vault unseal spark --in token.sealed
agent-vault kek-list
```

On Windows PowerShell, invoke `agent-vault.cmd seal ...` from `PATH` when piping
stdin, because PowerShell's `.ps1` wrapper does not forward pipeline input to
Python. Quote ordinary arguments and avoid metacharacter-bearing inline values;
use files or stdin for structured content.

Requires `pycryptodomex` (the `kek` extra or native `ssh` profile); otherwise the
command returns a clear error. Existing KEKs and sealed tokens remain compatible.

## Locking and prompting

- Master passwords are cached **per database** by the daemon.
- `VAULT_PASSWORD_TTL` controls password lifetime (default `3600` seconds).
- The payload-local command's `lock` operation clears cached master passwords
  and in-memory credential values.
- Locked `get`/`has`/`search`/`list`/`show` reads fail fast by default after
  unlock-source providers miss. Use the payload-local `unlock`,
  `unlock --terminal`, or `get --prompt` operation when a prompt is appropriate.
- Non-interactive SSH sessions fail fast instead of popping a GUI the operator
  cannot see.

## When Vault reports locked (Vault-Engagement Protocol)

The operator receives **no automatic dialog, toast, or mobile notification**
when `agent-vault` is locked. Never spin or repeatedly report "vault is still
locked" across turns or scheduled checks. Run this five-step protocol before
asking for an unlock:

1. **Question why Vault is in the path and inspect context + persistent cache.**
   Confirm whether the operation actually needs KeePassXC at all (vendor OAuth /
   `gh`, SSH identity keys, and allowlisted GCM hosts do not). Run
   `agent-vault which --json`, `agent-vault cache-status --json`, and
   `agent-vault cache-verify --entry "<path>"`. Never treat `agent-vault ping`'s
   `status=locked, 0 cached` (in-memory unlocked RAM cache only) as proof that
   the encrypted persistent cache is empty; a mismatched `.agent-vault.json`
   ancestor selecting the wrong named vault also masquerades as a locked-vault
   cache miss.
2. **Use any already-cached or non-Vault authorized route.**
   If `cache-verify` shows the entry is readable, match the read route to the
   cache owner reported by `cache-status --json`: when `owner` is
   `selected-service`, use the configured service/consumer route (do not pass
   `--cache-only`, which reads only the caller-local cache and never contacts
   the service); reserve `--cache-only` for caller-local caches. If
   `which --json` resolved the wrong vault, fix the repo/caller context instead
   of asking for an unlock.
3. **Exhaust unblocked work and architectural/caching decisions first.**
   Finish all code, tests, docs, and local commits that do not need an unlock.
   Evaluate whether an architectural fix removes the recurring lock dependency:
   adding a repo-local `.agent-vault.json`, declaring the entry in
   `cache_entries` or `cache_manifests` (so future unlock-triggered and
   no-argument warming keeps it warm) and separately warming it with
   `cache-populate`, using an approved `agent-vault curl` binding, or moving
   the consumer to vendor OAuth / GCM / a central relay.
4. **Prepare ONE consolidated Vault Docket.**
   Never ask the operator to unlock for one entry only to hit another missing
   or uncached entry immediately after. Batch every pending Vault need into one
   concise docket naming, per item: (a) **consumer and purpose** (plus why
   persistent cache or non-Vault auth cannot serve it), (b) **action class**
   (`one-time read`, `provision new entry`, `declare in cache_entries /
   cache_manifests + cache-populate` for future locked runs, or `architectural
   migration`), and (c) **exact copy-paste operator commands** for a single
   unlock window.
5. **Send ONE operator-reachable notification packet, then park or switch work.**
   Deliver the complete Vault Docket once through a channel the operator will
   actually see (an active front-door session or configured broker/push
   notifier, never silent background polling), pause only the genuinely
   Vault-dependent step, and continue independent work.

## SUDO_ASKPASS (Linux / WSL)

The POSIX installer writes `~/.local/bin/vault-askpass`:

```bash
export SUDO_ASKPASS="$HOME/.local/bin/vault-askpass"
export VAULT_SUDO_ENTRY="Personal/sudo"
sudo -A true
```

There is no default sudo entry. Set `VAULT_SUDO_ENTRY` to the KeePass entry that
holds your sudo password.

## Troubleshooting quick checks

There is no `doctor` command today. Use:

```bash
agent-vault which --json
agent-vault ping
agent-vault cache-status --json
bash plugins/agent-vault/scripts/install.sh status
```

```powershell
pwsh -File plugins\agent-vault\scripts\install.ps1 -Action status
```

For architecture details, see `plugins/agent-vault/docs/architecture.md`.

## Plugin runbooks

On-demand setup, maintenance, recovery, and specialist runbooks in this plugin: [`agent-vault-setup`](../../runbooks/agent-vault-setup/RUNBOOK.md).
