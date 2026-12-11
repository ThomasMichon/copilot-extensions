# New-footprint machine onboarding (in development)

This entry is separate from the legacy Worktree Manager bootstrap and targets
**fresh** machines. To migrate an **existing** legacy machine or fleet without
stopping active Copilot sessions or SSH, follow
[Migrating an existing machine to the new application footprint](footprint-migration.md).
Use a bootstrap revision that supports the footprint opt-in described below.

```bash
url=https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.sh
curl -fsSL "$url" | bash -s -- --force-new-footprint --srcroot "$HOME/src" --repo example/harness
```

`bash -s` reads the script from standard input. To pass the harness by
environment instead, use `curl -fsSL "$url" | HARNESS_REPO=example/harness bash`.
An assignment on the `curl` side is not visible to Bash.

```powershell
$url = 'https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.ps1'
& ([scriptblock]::Create((Invoke-RestMethod $url))) -ForceNewFootprint -SrcRoot "$HOME\src" -Repo 'example/harness'
```

**User footprint selection.** The shared selector is
`~/.copilot-extensions/install-footprint`, relative to the user profile
(`USERPROFILE` on Windows, `HOME` on POSIX), **not** to the working repository,
`--root` or source root. Its complete content is the case-sensitive ASCII
word `legacy` or `new`, with an optional final LF or CRLF. Missing means
`legacy`. It is independent of the existing `installation-mode.json` policy
for marketplace cells and of the suite's `registry/footprint.json` receipt.
Neither of those is permission to use this new bootstrap.

On ordinary invocation, including `--stage`, a missing selector or `legacy`
stops the bootstrap before repository access, tool acquisition, registration
or installation. It writes nothing. To opt in explicitly, pass
`--force-new-footprint` (Bash) or `-ForceNewFootprint` (PowerShell).
The bootstrap creates or atomically updates the selector to `new` **before**
continuing normally. Omit the flag on later runs. An already-enabled selector
is not rewritten; an invalid, unreadable or linked selector is an error, not
implicit opt-in. A later install failure does not undo the operator's choice.
`-ForceNewFootprint` on `invoke-ssh.ps1` selects this behavior **on the target**.
The flag does not force any install check, start a service, migrate data, or
set a marketplace shim.

This change gates the **new bootstrap**. Individual legacy tools and active
services are not automatically switched by creating the file. The intended
app contract is to resolve this same selector at a new invocation/start;
selecting a different footprint is not a request to kill or migrate an
already-running process.

On a fresh machine, omitting the harness selects Manager alone from current
remote `main`. With a harness, bootstrap first discovers existing new-footprint
registrations and pairings. It reuses matching checkouts or clones under the
selected source root (default `~/src`); an existing local checkout is also
a valid input. It must not replace a checkout with a different origin.

**Repository authentication:** Supply either `owner/repo` (GitHub) or the
HTTPS clone URL for each repository independently. For example, a GitHub
harness can pair with a knowledge repository at
`https://dev.azure.com/example/project/_git/knowledge`. Use Git with Git
Credential Manager configured. In a local terminal Git can prompt via GCM;
the bootstrap checks read access to each remote with `git ls-remote`. Installing
GCM does not itself grant repository access. A private knowledge repository
is recommended for personal state, but is not required. Bootstrap uses the
selected repository without querying its visibility. Git access and the
checkout's matching origin are still required.
Gitea authentication is not configured by default; advanced users can
provide an independently configured checkout. Downloading and verifying
the suite's GitHub release artifacts is separate from repository authentication.

For SSH automation, preauthorize each provider for the target process; Git
must not prompt. For GitHub a caller can supply a short-lived credential as
`GH_TOKEN` through the authenticated transport before invocation. Setting
`GH_TOKEN` in the local shell does not by itself forward it over SSH. Do not
put it in the SSH command line, repository URL, logs or a remote login store.
The bootstrap uses `gh auth git-credential` for GitHub HTTPS operations for
that invocation; it does not switch accounts or change global Git settings.
An unattended invocation with no usable supplied credential fails before
registration if Git cannot read a requested remote. GitHub credentials do not
authorize Azure Repos; use a separately authorized provider credential there.
Cleanup does not require repository sign-in.

The Windows SSH caller `install/new-footprint/invoke-ssh.ps1` accepts
`-Target`, an exact `-BootstrapRevision`, the bootstrap repository and path
arguments, and `-TokenProvider { ... }`. The provider runs **locally** and
returns one token on standard output. Use a provider scoped to the intended
repositories and the target. The caller sends it on SSH stdin, not in the
remote command, and the receiving process sets `GH_TOKEN` before invoking
the pinned bootstrap. No persistent `gh auth login --with-token` is needed.

The bootstrap script's download branch is not the install version. After
refreshing registered harnesses, bootstrap resolves the configured suite
reference to a commit and installs Manager from that commit. That Manager
handles knowledge pairing, plugin hoisting and staging the union of required
services. Staging is not service activation. Re-running without arguments
must preserve existing registrations, not reset the machine to Manager alone.
