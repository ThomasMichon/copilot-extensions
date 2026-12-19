---
name: assembling-declarative-fleet
description: >
  End-to-end turnkey workflow to requisition Linux fleet nodes, assemble a
  rootless Podman + Komodo + unified Fleet Gateway control plane with
  autonomous signed-OCI reconciliation, onboard worker nodes, and guide the
  operator to opt in their workstations and DevBoxes so every machine consumes
  federated suite services.
  Trigger phrases include:
  - 'assemble a declarative fleet'
  - 'set up federated fleet services'
  - 'provision a Podman fleet'
  - 'requisition fleet machines and opt in my devboxes'
  - 'connect my devboxes to the fleet gateway'
  - 'bootstrap a multi-node Komodo Podman fleet'
---

# Assembling a Declarative Fleet

Use this skill when an operator asks to requisition a fleet of Linux hosts
(such as CDEs or VMs), assemble the rootless Podman + Komodo + unified
`fleet-gateway` control plane, and guide them to opt in their interactive
workstations or DevBoxes so all machines share federated services
(`vault`, `dispatch`, `pull-requests`, `chat`, and `index`).

Every step uses native `fleet-manager` commands and existing machine/SSH
owners. Do not write host-local Python glue scripts when a native
`fleet-manager` subcommand exists.

## Safety and Consent Gates

- **Explicit opt-in for interactive workstations/DevBoxes:** Never silently
  enroll a workstation as a `vault` credential custodian, copy private keys,
  or register Windows Scheduled Tasks / systemd login units without explicit
  operator confirmation. Preview changes with `--dry-run` first.
- **Keep secrets out of Git and container environment variables:** Never place
  plaintext credentials in manifests, Komodo configs, or `Environment=` lines.
  Use rootless Podman secrets (`podman secret create`) and short-lived tokens
  from `fleet-manager vault-token-fetch`.
- **Keep shadow/canary holds explicit:** For write-capable federated services
  (such as PR review voting), start in shadow/read-only mode until the
  operator signs off on live cutover.

## Phase 1 — Requisition and Verify Linux Fleet Nodes

1. **Choose the node count and roles.**
   - **Controller node (1):** Runs the rootless Podman bootstrap ring
     (`fleet-bootstrap.network`, `komodo-mongo`, `komodo-core`, local
     `komodo-periphery`, and unified `fleet-gateway`) plus the bounded
     `fleet-reconcile.timer`.
   - **Worker nodes (0 or more):** Run a least-privilege loopback SSH tunnel to
     the controller's Komodo Core plus rootless `komodo-periphery` to host
     additional federated services (for example `fleet-index`).
2. **Requisition nodes via the target environment's lifecycle skill.**
   - For Cloud Development Environments, delegate provisioning to the CDE
     lifecycle skill (`managing-cdes` when installed).
   - Register SSH profiles via `agent-ssh` (`setting-up-ssh-client` /
     `setting-up-ssh-host`) and verify non-interactive SSH reachability.
3. **Verify rootless Podman preconditions on every Linux node.**
   - Non-root service user with UID/GID >= 1000.
   - `loginctl enable-linger <user>` enabled (`Linger=yes`).
   - User `podman.socket` active at `/run/user/<uid>/podman/podman.sock`.
   - `fleet-manager` installed with the `service-gateway` / `komodo-host`
     extras.

## Phase 2 — Assemble the Controller Control Plane

Run these steps on the controller node:

1. **Bootstrap the unified Fleet Gateway PKI, principal keys, and policy v4.**
   Preview first with `--dry-run`, then run:

   ```text
   fleet-manager init-gateway \
     --output-dir <state-root>/gateway \
     --fleet <fleet-id> \
     --gateway <controller-gateway-id> \
     --origin https://fleet-gateway:8443 \
     --extra-caller <workstation-principal>=vault,dispatch,pull-requests,chat,index
   ```

   This generates the EC P-256 Fleet CA (`tls/gateway-ca.pem`), server cert
   with `fleet-gateway` / `localhost` / `127.0.0.1` SANs, owner-private
   principal keys (`keys/<principal>.pem`), `config/listener.json`, and
   self-validated `config/policy.json` (version 4, `machine-key-v1`). When
   rotating an existing bundle with `--force`, `init-gateway` automatically
   advances `manifest.revision` and validates in a staging directory before
   replacing incumbent files.

2. **Create rootless Podman secrets and bootstrap-ring Quadlets.**
   Create the six required Komodo secrets (`fleet-komodo-admin-username`,
   `fleet-komodo-admin-password`, `fleet-komodo-database-username`,
   `fleet-komodo-database-password`, `fleet-komodo-jwt-secret`,
   `fleet-komodo-webhook-secret`) via `podman secret create`, render the five
   bootstrap-ring Quadlets (`fleet-bootstrap.network`, `komodo-mongo`,
   `komodo-core`, `komodo-periphery`, `fleet-gateway`) into
   `~/.config/containers/systemd/`, run `systemctl --user daemon-reload`, and
   start all units.

3. **Install trusted suite-release Ed25519 public keys and the autonomous
   reconciler timer.**
   Place the trusted Ed25519 keyset JSON at
   `<state-root>/trusted/suite-release-pubkeys.json`, preview reconciliation
   with `--dry-run`, then render and enable the bounded systemd user timer:

   ```text
   fleet-manager komodo-reconcile \
     --pubkeys <state-root>/trusted/suite-release-pubkeys.json \
     --state-file <state-root>/reconcile-state.json \
     --history-file <state-root>/reconcile-history.jsonl \
     --komodo-url http://127.0.0.1:<core-port> \
     --dry-run

   fleet-manager render-reconcile-timer \
     --fleet-manager-bin <abs-path-to-fleet-manager> \
     --pubkeys-path <state-root>/trusted/suite-release-pubkeys.json \
     --state-path <state-root>/reconcile-state.json \
     --history-path <state-root>/reconcile-history.jsonl \
     --komodo-url http://127.0.0.1:<core-port> \
     --on-unit-active-sec 5m \
     --output-dir ~/.config/systemd/user
   ```

   Enable and start `fleet-reconcile.timer` via `systemctl --user enable --now`.

4. **Wire container forge credentials with `fleet-manager vault-token-fetch`.**
   For services that need short-lived GitHub or Azure DevOps tokens (such as
   `fleet-pull-requests`), configure their `credential_command` to invoke the
   bundled `/opt/venv/bin/fleet-manager vault-token-fetch` directly—no custom
   wrapper script is required.

## Phase 3 — Onboard Worker Nodes

For each worker node:

1. **Generate a dedicated Ed25519 tunnel keypair on the worker** and pin the
   controller host key in `<state-root>/ssh/known_hosts`.
2. **Render the worker units and least-privilege controller `authorized_keys`
   line** (`--dry-run` first, then write):

   ```text
   fleet-manager render-worker-periphery \
     --server-name <worker-server-name> \
     --controller-host <controller-host> \
     --controller-ssh-user <controller-user> \
     --service-user <worker-user> \
     --service-uid <uid> \
     --service-gid <gid> \
     --linger-enabled \
     --state-root <worker-state-root> \
     --periphery-image <immutable-periphery-image@sha256:...> \
     --periphery-env-file <worker-state-root>/env/periphery.env \
     --ssh-identity-file <worker-state-root>/ssh/komodo_tunnel_ed25519 \
     --ssh-known-hosts-file <worker-state-root>/ssh/known_hosts \
     --ssh-public-key-file <worker-state-root>/ssh/komodo_tunnel_ed25519.pub \
     --local-core-port <core-port> \
     --remote-core-port <core-port> \
     --systemd-user-dir ~/.config/systemd/user \
     --quadlet-dir ~/.config/containers/systemd
   ```

3. **Authorize the tunnel key on the controller** by appending the emitted
   `restrict,port-forwarding,permitopen="127.0.0.1:<core-port>",command="/bin/false"`
   entry to the controller's `~/.ssh/authorized_keys`, installing the rendered
   `controller-sshd-local-forward.conf` (`AllowTcpForwarding local`) under
   `/etc/ssh/sshd_config.d/`, copying `core.pub` to the worker, and starting
   `komodo-core-tunnel.service` + `komodo-periphery.service`.
4. **Enroll the worker in Komodo Core on the controller** (`--dry-run` first,
   then apply):

   ```text
   fleet-manager enroll-komodo-server \
     --komodo-url http://127.0.0.1:<core-port> \
     --server-name <worker-server-name> \
     --periphery-public-key-file <worker-periphery-pub-file>
   ```

   Confirm the JSON result reports `"state": "Ok"`.

## Phase 4 — Guide Workstation and DevBox Opt-In

Walk the operator through opting in each interactive workstation or DevBox:

1. **Ask the operator which role this workstation plays:**
   - **Federated consumer only:** Consumes `dispatch`, `pull-requests`, `chat`,
     `index`, and `vault` over the loopback Gateway tunnel.
   - **Federated consumer + `vault` credential custodian:** Also attaches
     `agent-vault`'s `federated-relay` channel so headless fleet containers
     can request short-lived tokens through the unified Gateway.
2. **Copy only the required non-secret CA (`gateway-ca.pem`) and this
   workstation's own principal private key (`<principal>.pem`, mode `0600`)**
   from the controller bundle onto the workstation.
3. **Preview and apply workstation opt-in:**

   ```text
   fleet-manager workstation-opt-in \
     --fleet <fleet-id> \
     --gateway <controller-gateway-id> \
     --ssh-target <controller-ssh-target> \
     --conduit-file <local-state-dir>/gateway-conduit.json \
     --ca-file <local-state-dir>/gateway-ca.pem \
     --client-proof-key-file <local-state-dir>/fleet-client.pem \
     --launcher-dir <local-launcher-dir> \
     --dry-run
   ```

   Add `--vault-custodian` (with `--vault-home-dir`, `--vault-principal`,
   `--vault-installation`, `--vault-proof-key-file`,
   `--vault-account-policy-file`, and `--vault-grants-file`) only if the
   operator chose the custodian role. Re-run without `--dry-run` after
   confirmation.
4. **Start the self-healing loopback Gateway conduit** (directly via
   `fleet-manager gateway-tunnel-conduit`, or via the rendered systemd user
   unit / Windows startup script after operator confirmation).

## Phase 5 — End-to-End Verification

Verify all five federated surfaces from an opted-in workstation before
reporting completion:

- `gateway-conduit.json` reports `"state": "ready"` with a fresh `expires_at`.
- `fleet-gateway` responds to `GET /_fleet/machine-challenge` over verified
  TLS using `gateway-ca.pem`.
- All Komodo servers report `state == "Ok"` and all deployed services report
  healthy (`dispatch`, `chat`, `index`, `pull-requests`, and `vault` relay).
- `fleet-reconcile.timer` is active and its last run verified the signed
  `suite-oci-*` release cleanly.
