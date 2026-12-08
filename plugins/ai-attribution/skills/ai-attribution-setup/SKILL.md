---
name: ai-attribution-setup
description: >
  Adopt or repair ai-attribution policy in a repository. Validate the
  plugin-owned static fallback rule, configure host-qualified operator
  ownership policy, and validate hook-less launch paths. Use for first-time
  ai-attribution setup, fallback installation, ownership-account configuration,
  or hook-less validation; not for publishing an artifact (use ai-attribution).
  Trigger phrases include:
  - 'set up ai attribution'
  - 'configure ai attribution'
  - 'install the attribution fallback'
  - 'adopt ai-attribution'
  - 'configure owned accounts'
  - 'validate hook-less attribution'
---

# AI Attribution Setup

Adopt the plugin's durable safety boundary in a target repository. Enabling the
plugin supplies the richer `sessionStart` kernel, but some launch paths do not
run plugin hooks. The canonical minimal fallback is the always-applied plugin
rule `rules/publication-safety.mdc`; do not duplicate its prose in setup
guidance.

## 1. Confirm the plugin rule is loaded

Copilot CLI loads plugin rules with the enabled plugin at session start, without
a hook, a sync step or a checked-in repository copy. Confirm that
the publication-safety rule appears as enabled in `/instructions`. If it
is missing, repair the plugin installation or upgrade to a rules-capable Copilot
CLI; do not hand-copy the rule into the repository.

## 2. Configure operator policy

Reconcile operator-owned policy outside the target repository, preferring
`~/.copilot/ai-attribution.conf`. Preserve existing comments and valid settings;
add or update only the requested policy lines:

```text
disclosure=third-party
owned_account=github.com/example-owner
internal_host=gitea.example.internal
```

Use one `owned_account=<public-host>/<public-account>` line per forge account.
Host and account are both required; a bare account is invalid because the same
owner name can belong to different people on different forges. Use
`internal_host=<host>` for an operator-only forge (e.g. a self-hosted Gitea
instance) where every participant is already a known operator/facility
identity -- under the default `disclosure=third-party` policy, disclosure is
never required there, regardless of audience; use one line per such host.
Use `disclosure=always` only when the operator wants disclosure for every
contribution, including a self-authored one, a bot-comment reply, or one on
an `internal_host`. Do not place ownership hints,
internal-host entries, or private identifier lists in target-repository
config.

The target repository may optionally add only additive guide paths:

```text
contribution_guide=CONTRIBUTING.md
```

at `.copilot-extensions/ai-attribution/config.conf`. If the repository still
has the legacy `.github/ai-attribution.conf`, move it to that path; the legacy
file is read only when the new one is absent and produces a deprecation
notice in the session guidance file.

## 3. Validate both delivery paths

1. Launch a normal session with the plugin enabled and confirm the emitted
   context starts with `[owner: ai-attribution@0.1.0-dev16]`.
2. Exercise every known hook-less launch path and confirm the
   `ai-attribution:publication-safety` rule remains active.
3. Confirm operator config is outside the target repository and every ownership
   hint is host-qualified.

Old `ai-attribution:static-fallback` managed regions are legacy. Do not remove
or shrink a fuller pre-existing static publication policy until the plugin rule
is confirmed loaded and the adopting
repository's hook-less launch paths have been validated. Then remove only the
legacy duplicate manually and preserve stricter repository-owned invariants.
