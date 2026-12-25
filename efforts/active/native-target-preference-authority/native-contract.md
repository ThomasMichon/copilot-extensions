# Proposed native preference authority contract

[Effort](README.md) | [Current preference behavior](../../../plugins/agent-bridge/docs/session-preferences.md)

**Status: design, not an implemented capability.** This closes the source-trace
and concrete-contract portion of Phase 1 under #5708. It does not enable native
inheritance, change the public `caller-settings` default, or qualify a receiving
runtime. Implementation and contained Windows/Linux qualification remain open.

## Current source ownership and insertion points

The canonical process/preference implementation now lives in
`libs/copilot-driver-core/src/agent_remote_driver`; similarly named Bridge
modules are compatibility imports, not another implementation to modify.

| Boundary | Current source and behavior | Native change belongs here |
|----------|-----------------------------|----------------------------|
| Ordinary Host child creation | `session_host/launcher.py::run_host` calls `_spawn_child`, then `execution_receipt`; only the reserved container marker selects `spawn_attested`. | A mutually selected native declaration must reach the same creation owner; add no independent launcher, child owner or daemon. |
| Registered far-side creation | `session_host/launch_v2_host.py::_serve` has the same marker/direct split, with registration, startup admission and failure teardown. | Carry the selected native request through this existing retained launch; preserve its fences and teardown. Registered v2 remains POSIX-specific, not a new Windows route. |
| Container proof | `preference_attestation.py::prepare_launch/verify_frame/valid_receipt` and `session_host/preference_spawn.py::spawn_attested` bind the final Linux exec child using a private socket/nonce, selected instance/user and component digest. | Leave `wrapper-v1` and its closed schema unchanged. Do not reinterpret a native space as a container instance. |
| Settings candidate | `session_preferences.py::execution_settings` reads only model/effort/context, reports missing/error, preserves explicit profiles, and refuses changed HOME/USERPROFILE overlays. `execution_receipt` intentionally returns unsupported. | Reuse candidate resolution only after the native creation owner establishes execution identity; a settings read alone never becomes authority. |
| Frontend receipt admission | Core `session_host/client.py::attach` and Bridge `session_host/far_side_client.py` validate the optional HELLO tail; `session_host_connection.py` checks selected launch binding before ACP initialization. | Accept the new receipt only for a matching, retained native request; absent/wrong-kind proof cannot satisfy native inheritance. |
| ACP application | Bridge `acp_preferences.py::AcpPreferencesMixin._apply_model_config` preserves explicit/profile/resume precedence and verifies advertised choices/readback. | Consume validated native values through this path; do not claim ignored CLI flags prove effective ACP selection. |
| Generation discovery | The selected Core's existing `--support-json`, immutable portable export and Host startup/attachment own discovery. | Add optional support to that descriptor, not a new preflight service or an unrelated payload-version check. |

This is vision-closing on [Agent Fabric](../../../visions/agent-fabric/README.md)
derive-don't-duplicate and the existing Host's execution ownership.
It follows [contract evolution](../../../docs/patterns/service-contract-evolution.md):
expand the executing provider first, preserve old forms, then opt consumers in.

## Supported first shape and declaration

The first native adapter is an operator-declared, same-user, **direct** executable
launched by the existing Host inside the selected native execution space.
Linux/WSL uses a guest-local Host. Windows uses a Windows Host and its real
child process handle/token; a Windows `wsl.exe` carrier is not a guest Host.

The declaration is receiver-owned launch configuration, not a request flag,
basename heuristic, caller-supplied environment variable, or public default.
It binds one native kind, the existing selected execution-space identity and
user, and the trusted direct command/image. It must travel through the existing
retained acquisition inputs and startup admission. A new arbitrary request
cannot manufacture or replace that declaration.

No new top-level machine registry or generic command parser is needed.
Before implementation publication, assign the optional declaration field to
the current receiving configuration/retained-launch schema with that owner's
review. The adapter may not ship a free-form selector that old receivers
silently ignore. Until this capable path exists, native opt-in stays unsupported.

The declaration promises the trusted program preserves the selected execution
identity, home/settings context and workspace. It does not defend against an
equally privileged hostile executable or allow the caller to choose arbitrary
code. The Host still verifies actual child identity and selected inputs.
Shell/batch launchers, interpreter command strings, scripts that re-exec another
image, local cross-user/token-impersonation, elevation and opaque wrappers
remain unsupported. Explicit choices may still use their existing supported
legacy path; they do not upgrade that path into native authority.

## Negotiation and receipt shape

Proposed contract identity: `native-preference-v1`. Advertise it as an optional
entry in the selected executing Core's existing support descriptor, with the
supported native platform(s), receipt generation and same-user-direct shape.
The advertised list must match implemented adapters, not the caller's OS.
An installed package name, Bridge HTTP protocol level or SDK connector
capability does not imply this capability.

Retain the selected contract/platform and declaration binding with the launch.
Require support before emitting the new retained-launch property. Recheck that
the executing Host accepts it before creating the child. No optional JSON
field ignored by an older owner can claim enforcement.

Use **receipt version 3** for native authority. Preserve the existing
16-byte HELLO cursor/PID prefix and v1 unsupported/v2 container interpretation.
Do not change the transport envelope merely to add an optional tail. Old
clients may ignore the tail, but may not opt into native target inheritance.
New readers continue to accept the old forms for their old meanings.

The v3 top-level schema is closed: `version`, `child_pid`, `status`, optional
bounded `reason`, `values`, `sources`, optional boolean `provider_selected`,
and `authority`. Candidate statuses and model/effort/context value semantics
reuse the existing resolver; source keys must exactly match value keys.
Enforce the existing 4,096-byte HELLO receipt limit before publication and
again before decoding/acceptance; do not truncate a success-shaped receipt.

The closed `authority` object contains:

- `kind`: `native-preference-v1`.
- `platform`: exactly `windows` or `linux`, with a platform-specific validator.
- `mode`: existing `defaults` or `selection` meaning.
- `digest`: attributable complete selected Host/authority source closure,
  normalized only for release metadata as the current component digest does.
- `target`: digest of the receiver-owned selected native declaration and
  execution-space/user binding, not a fabricated `instance` descriptor.
- `start`: native child creation identity, not a bare PID or wall-clock guess.
- `space`: a strict platform-specific object described below.

Windows `space` has hashed `user`, `home`, `settings`, and `cwd` fields.
`user` binds the actual process-token principal; `settings` binds the effective
settings root, including supported `COPILOT_HOME`, not settings file contents.
Linux `space` has `uid`, `namespace`, `home`, `settings`, and `cwd`, retaining
the existing boot/mount/PID/user-namespace and effective path bindings.
Hashes are bounded identity comparisons, not authority independently of the
owned launch. No raw SID, username, home, workspace, settings file, token,
secret, nonce or private declaration travels to the frontend.

The authenticated Host attachment and retained launch select the receipt.
Do not accept an unrelated valid receipt merely because its PID is live.
Bind it to that launch's existing private channel/generation and child creation
identity; reject stale-generation attach, changed selection and replay.
Prefer extending the existing acquisition/Host binding rather than creating
another nonce store, claim ledger or universal attestation protocol.

## Platform creation and readiness ordering

1. Retain and validate the selected declaration, support contract, effective
   environment, explicit workspace and launch purpose through existing
   acquisition/startup admission. Reject missing or changed authority before
   starting the child. Never search another user's home or registry.
2. Resolve and retain the trusted direct image through the existing process
   creation owner. Reject scripts/opaque launch shapes instead of following
   their eventual descendant and treating it as the original child.
3. Create the direct child with the existing windowless/stdio/containment
   owner. On Windows bind its held process handle, creation identity and token
   principal, and verify the image corresponds to the declared direct image.
   On Linux bind UID, process-start, namespace and executable identity.
   Inconclusive identity, early exit or child substitution refuses readiness.
4. Bind the actual inherited environment/workspace to the candidate resolver.
   Refuse caller overlays that change the selected home, principal or settings
   authority; preserve intentional provider/profile inputs. A trusted direct
   command must preserve that context. Do not claim to observe arbitrary
   environment changes made inside untrusted application code.
5. Produce bounded native proof, validate it through the Host and frontend's
   kind-specific readers, then initialize ACP. Required model/effort intent
   must be resolvable or explicit; a missing file is not caller fallback.
6. Require the existing ACP offered-value/set/readback checks before session
   readiness. Missing context support remains explicit unsupported context,
   not a claim that the requested context is effective.

Windows does not need a witness relay, POSIX inherited FD or PID-preserving
exec trick. Keep the actual direct child and stdio owned by the Host.
The current process creation owner may need a small platform adapter to retain
queryable native evidence; that is an implementation requirement, not proof
that `asyncio` currently supplies it. Do not broaden to elevated/cross-user
creation merely to obtain a token.

On any post-create failure, the existing startup custody reaps only its held
child/tree, drains its pipes and reports unconfirmed cleanup truthfully.
Retain ownership on inconclusive teardown. Preserve test-supervisor containment,
Host survival and receiver repository policy; preference admission never
bypasses those independent gates.

## Precedence, resume and compatibility

Preserve current explicit request, declared profile/provider, compatibility
override, target-default ordering. An intentional local/provider selection is
not replaced by a cloud default. Required unoffered/ignored choices refuse;
unsupported context is reported accurately.

For confirmed resume/load selections, use `selection` authority and the
existing retained preference snapshot. Changed machine defaults do not replace
the confirmed conversation selection. A selection proof does not claim that
current default settings were read or applied.

| Consumer / executing Host | Selected operation | Required result |
|---------------------------|--------------------|-----------------|
| Legacy / new | Existing caller or container path | Existing behavior and exact v1/v2 meanings; no forced migration. |
| New / legacy or unadvertised | Native target defaults | Refuse unsupported capability before native opt-in syntax/effects; no caller fallback. |
| New / capable but wrong platform/kind | Native target defaults | Refuse before child creation. |
| New / capable | Declared same-user direct native launch | Bind actual child, v3 proof and ACP readback before readiness. |
| New / capable | Opaque, cross-user, elevated or cross-space carrier | Refuse native authority; do not silently select another transport or user. |
| New / capable, confirmed session | Resume/load | Preserve confirmed selection and existing lifecycle; no default-driven reconfiguration. |
| New / rollback without native support | Retained native request | Explicit unsupported contract and retained obligation, not request stripping/relaunch. |

## Implementation packets and acceptance

- Provider packet: strict v3 schemas and optional support metadata in Core;
  preserve byte-compatible v1/v2 fixtures, bounds and closed container checks.
- Creation packet: same-user direct Windows and guest-local Linux adapters
  in the existing Host owner, exercised through ordinary and supported
  registered startup. Unsupported platform/launch branches fail before effects.
- Consumer packet: receiver-owned declaration retention/negotiation and
  frontend launch-bound validation; use existing ACP precedence/readback.
- Contained qualification: real inert direct children and deliberately unequal
  caller/target settings, native handle/token/start identity on Windows,
  UID/namespaces on Linux, and actual owned-tree failure/cancellation cleanup.
- Negative packet: no declaration/support, changed image/user/home/settings/
  workspace/space/start, malformed/oversized/wrong-kind/replayed receipt,
  substituted or exited child, and unsupported shell/cross-user shapes.
- Compatibility packet: old consumer/new provider, new consumer/old provider,
  retained request rollback, explicit/local profiles and confirmed resume;
  fake ACP advertisement/RPC/readback, including missing context.

Run focused fixtures through the existing bounded supervisor and appropriate
native lanes. No credentials, real inference, shared-service changes or live
rollout are needed to prove the source contract. Required independent review,
covering promotion, authorized installation and live receiving acceptance
remain distinct gates owned by the effort.
