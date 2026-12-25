# Optional SSH service and native relay

The separate `plugins/agent-ssh/tests/test_gateway_sshd_native.py` source
packet has an opt-in `AGENT_SSH_VAULT_NATIVE=1` / `-k vault-pair` case.
Select the current first-party agent-ssh and agent-vault sources with prepared
test dependencies, actual KeePassXC CLI and native OpenSSH server/client/keygen
under the canonical contained runner. It reuses the PID-owned disposable Vault
fixture, public-only preparation and pinned protected installation, then uses
that exact pair for the existing listener's command/context, authorization,
preservation and teardown assertions. Locked new setup refuses while the
materialized pair remains usable; no system agent or production Vault is used.
`-k 'not vault-pair and not encrypted-pair'` preserves the independent
synthetic-key/outer-shell packet.
On Linux, retain the disposable-account/host-state prerequisites below.
This is current-source first-touch consumer proof, not installed setup,
encrypted-key signing or user-logon lifetime. Default runs skip the Vault case.

The same packet's Windows-only `AGENT_SSH_ENCRYPTED_NATIVE=1` /
`-k encrypted-pair` case generates an encrypted disposable peer key. An
already-available .NET Framework compiler builds a GUI-subsystem askpass
fixture; no compiler or signer is installed. Its captured stdout is checked
before the native consumer runs. BatchMode must refuse without invoking the
helper, refused fixture unlock must not authenticate, and explicit fixture
unlock must complete the existing pinned listener's command/context,
refresh/withdrawal, forwarding-refusal and teardown controls. Private-key
bytes/timestamp remain unchanged. Select this opt-in under the same contained
runner and60s item/180s aggregate limits. The helper substitutes a synthetic
human response; it is not an attended operator unlock, selected production
signer, installed user-logon setup or lifetime proof. Default runs skip it.

The independent `ssh_service=true` selector runs the contained standalone
`services/ssh` suite on Linux and Windows. It covers installed foreground
Gateway registration, later-machine enrollment/notifications, original-request
recovery and writer drain. Its disposable environment installs the complete
dependency graph non-editably through the existing guarded preparer. The
source-free consumer witness uses isolated Python without startup `.pth` files,
checks installed distribution custody, refuses checkout reads and external
source imports, and reuses the real connected/restart convergence scenario. An
intentional checkout import must fail under the same guard. This qualifies an
installed runtime, not release-artifact provenance, a selected image or managed
installation/adoption. The Linux lane additionally selects native
acceptance in its disposable runner account: real OpenSSH listener custody,
two distinct relay keys, a loopback reverse forward, a peer's permitted local
forward and an unauthorized reverse-bind refusal. It never invokes a remote
shell, exec, PTY or subsystem. Native target-login credentials remain distinct.
The fixture owns one finite temporary directory in that disposable account's
actual home so production `StrictModes` remains enabled; it does not read or
modify existing SSH configuration. Do not select
`SSH_SERVICE_NATIVE_ACCEPTANCE=1` in a production account.
The Linux job also runs both target-login native fixtures in that disposable
account. Their finite home-directory fixtures require
`AGENT_SSH_NATIVE_DISPOSABLE=1` and the plugin runner's explicit
`--allow-host-state --allow-explicit-tiers`; default local runs skip them rather
than writing to an ordinary account's home or relaxing `StrictModes`.
The Windows lane remains control-plane-only and explicitly skips Linux-native
cases. These tests do not qualify a built native container image, normal Fleet
placement, provider/Vault admission or a preserving production migration.

The same suite covers optional explicit peer approval: fresh/restarted pending
state, exact public fingerprints, authenticated active approvers, self/stale/
unauthorized refusal, distinct confirmed recovery and original-decision retries.
Its real TLS/JWT/DPoP test starts the installed CLI with three synthetic caller
identities, proves that pending enrollment cannot notify/admit, and restarts
that owner against retained state. The Gateway fixture follows real time for
that native restart instead of weakening proof freshness around a frozen unit
clock. SDK tests additionally prove old/missing support and policy rollback
refuse before a required-policy request can admit anything. These remain
contained standalone/explicit-lane tests, not additions to required unit CI.
The maximum-binding regressions assert the actual 32 KiB response boundary:
compact original decisions remain retrievable as the directory grows,
oversized response construction refuses, capacity failure rolls back the whole
decision transaction, and every long-identifier candidate remains reachable
through byte-bounded pending pages.
The exact-limit short-principal control exercises a 32,769-byte terminal
response through the actual client/service route, then proves both cursor
representations are budgeted and every candidate remains reachable.
Native restart consumers share the Gateway fixture's realtime clock. Invalid
local writer scopes also refuse before credential-runtime imports, with the
installed CLI's existing fifteen-second refusal deadline unchanged.
Policy-round-trip controls also prove that a retained observation is durable,
stable across later directory growth, and remains readable as superseded after
a generation change. New identical request aliases preserve the original
candidate decision; a withdrawn status caller cannot commit receipt repair.
