"""Configuration for agent-containers.

Runtime state lives under ``~/.agent-containers/`` (lease file, log).
Fleet/agent settings are read from a ``containers.yaml`` file, looked up
(in order) from:

1. ``$AGENT_CONTAINERS_CONFIG`` if set,
2. ``<repo>/.copilot-extensions/agent-containers/containers.yaml`` (the
   canonical in-repo location, matching every other plugin's own
   ``.copilot-extensions/<plugin-id>/...`` convention -- see
   ``docs/configuration.md``),
3. ``./containers.yaml`` in the current working directory (legacy; remains
   readable for existing repos that haven't migrated),
4. ``~/.agent-containers/containers.yaml``.

A missing config is fine -- built-in defaults target a generic VS Code dev
container (user ``vscode``, workspace ``/workspace``). Point them at a real
repo by writing a ``containers.yaml`` (see the README / containers-fleet skill).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import _peer_launch
from ._invoke import fleet_repository
from .inference import NativeInferenceConfig
from .private_state import ensure_private_dir

log = logging.getLogger("agent-containers")


def _runtime_home() -> Path:
    override = os.environ.get("AGENT_CONTAINERS_HOME", "").strip()
    if override:
        return Path(os.path.abspath(Path(override).expanduser()))
    _legacy = ".agent-containers"  # marketplace-isolation: allow legacy compatibility root
    return Path(os.path.abspath(Path.home() / _legacy))


# Canonical runtime paths.
RUNTIME_DIR = _runtime_home()
# Windows/WSL installations that share one Docker provider can point only their
# mutable coordination state at one filesystem-visible directory. Runtime venvs
# and platform-specific installation artifacts remain under ``RUNTIME_DIR``.
STATE_DIR = Path(
    os.environ.get(
        "AGENT_CONTAINERS_STATE_DIR",
        str(RUNTIME_DIR),
    )
).expanduser()
LEASE_FILE = STATE_DIR / "leases.json"
LOG_FILE = RUNTIME_DIR / "agent-containers.log"
CONFIG_FILENAME = "containers.yaml"
# Canonical in-repo config directory, matching every other plugin's own
# ``.copilot-extensions/<plugin-id>/...`` convention (docs/configuration.md).
# The bare repo-root ``containers.yaml`` (no constant needed -- just
# ``CONFIG_FILENAME`` alone) is the legacy location and remains readable.
CANONICAL_INREPO_CONFIG_DIR = Path(".copilot-extensions") / "agent-containers"

# Label written on fleet containers at `up` time so discovery can find
# containers that were not created by the VS Code devcontainer flow (which
# would otherwise carry `devcontainer.local_folder`).
FLEET_LABEL = "agent-containers.fleet"
LIFECYCLE_OWNER_LABEL = "agent-containers.lifecycle-owner"
INTERNAL_LIFECYCLE_OWNER = "agent-containers"
EXTERNAL_LIFECYCLE_OWNER = "external"
SECURITY_PROFILE_LABEL = "agent-containers.security-profile"
SECURITY_POLICY_LABEL = "agent-containers.security-policy"
SECURITY_HOME_LABEL = "agent-containers.security-home"
SECURITY_UID_LABEL = "agent-containers.security-uid"
SECURITY_GID_LABEL = "agent-containers.security-gid"
SECURITY_IMAGE_ID_LABEL = "agent-containers.security-image-id"
DISPATCH_ONLY_LABEL = "agent-containers.dispatch-only"
DISPATCH_BINDING_LABEL = "agent-containers.dispatch-binding"

# Default ACP launch command run inside the container. Mirrors the codespaces
# resolver. ``--allow-all`` prevents interactive permission prompts during
# headless dispatch, and ``--experimental`` is required for any installed SDK
# extension to load.
DEFAULT_ACP_COMMAND = "copilot --acp --stdio --allow-all --experimental"
TRUSTED_PROFILE = "trusted"
RESTRICTED_PROFILE = "restricted"
SECURITY_PROFILES = {TRUSTED_PROFILE, RESTRICTED_PROFILE}
RESTRICTED_POLICY_VERSION = 2
DEFAULT_RESCUE_MEMBER_BYTES = 64 * 1024**2
DEFAULT_RESCUE_CAPTURE_BYTES = 256 * 1024**2
DEFAULT_RESCUE_TOTAL_BYTES = 1024**3
DEFAULT_RESCUE_RETAIN_PER_CONTAINER = 3
DEFAULT_RESCUE_OPERATION_SECONDS = 600.0
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SENSITIVE_ENV_RE = re.compile(
    r"(^|_)(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|CREDENTIALS?)($|_)"
)


def is_sensitive_environment_name(name: str) -> bool:
    return bool(_SENSITIVE_ENV_RE.search(name.upper()))


def _strict_bool(value: Any, label: str) -> bool:
    """Parse a YAML value as a real boolean; never coerce a truthy string.

    ``bool("false")`` is ``True`` in Python -- a quoted ``"false"`` or a typo
    in a fleet's config must be rejected, not silently flip an opt-in
    privilege/launch-posture switch on.
    """
    if isinstance(value, bool):
        return value
    raise RuntimeError(f"{label} must be a boolean (true/false), got {value!r}")


@dataclass
class DotfilesConfig:
    """A designated host *dotfiles* repo to reproduce in a fleet container.

    Mirrors the GitHub Codespaces dotfiles flow (clone the repo, run its
    ``install.sh``, symlink ``.*`` files into ``$HOME``) for a local Docker
    container. After the container is created the host repo is copied in with
    ``docker cp`` to ``target`` (owned by the remote user), then
    ``install_command`` is run in ``target``.

    Copying (rather than bind-mounting) keeps the host repo pristine -- it is
    only read, never mounted, so ``install.sh`` writes git config / symlinks
    against the container-local copy. Optional + per-user: a missing ``repo``
    disables the whole step.
    """

    # Host path to the dotfiles repo to reproduce (absolute or ~-expanded).
    repo: str | None = None
    # Container path the repo is materialised at (matches the Codespaces layout
    # so dotfiles that hard-code it keep working).
    target: str = "/workspaces/.codespaces/.persistedshare/dotfiles"
    # Command run in ``target`` after the copy (login shell, as the remote
    # user). Empty / null skips the install step (mount + copy still happen).
    install_command: str | None = "bash install.sh"

    def host_repo(self) -> Path | None:
        return Path(self.repo).expanduser() if self.repo else None


@dataclass
class HarnessConfig:
    """A designated host *harness* repo (the control-plane checkout that carries
    effort / vision state) reproduced inside a fleet container.

    Kept DISTINCT from :class:`DotfilesConfig` (the GitHub-dotfiles shim): the
    harness carries effort / vision state referenced *in place*. Same
    copy-not-mount mechanics, but materialized at ``/workspaces/<basename(repo)>``
    -- the **standard repo-layout convention**, same as a CodeSpace, not a
    bespoke path -- and with **no install step** -- the harness is referenced,
    not installed. Optional + opt-in: a missing ``repo`` disables the step, so by
    default no harness is placed on the container and the local control-plane
    agent owns effort updates.
    """

    # Host path to the harness repo to reproduce (absolute or ~-expanded).
    repo: str | None = None
    # Command run in ``target`` after the copy. None (default) skips it -- the
    # harness is a checkout referenced in place, not an installer.
    install_command: str | None = None

    @property
    def target(self) -> str:
        """Container path the harness lands at: ``/workspaces/<basename(repo)>``
        by the standard repo-layout convention (mirrors the CodeSpace layout)."""
        name = Path(self.repo).name if self.repo else "harness"
        return f"/workspaces/{name}"

    def host_repo(self) -> Path | None:
        return Path(self.repo).expanduser() if self.repo else None


@dataclass
class RescueConfig:
    """Host-side limits for restricted session-evidence captures."""

    max_member_bytes: int = DEFAULT_RESCUE_MEMBER_BYTES
    max_capture_bytes: int = DEFAULT_RESCUE_CAPTURE_BYTES
    max_total_bytes: int = DEFAULT_RESCUE_TOTAL_BYTES
    retain_per_container: int = DEFAULT_RESCUE_RETAIN_PER_CONTAINER
    operation_timeout_seconds: float = DEFAULT_RESCUE_OPERATION_SECONDS

    def validate(self) -> None:
        for name in ("max_member_bytes", "max_capture_bytes", "max_total_bytes"):
            if getattr(self, name) <= 0:
                raise RuntimeError(f"rescue.{name} must be positive")
        if self.max_capture_bytes < self.max_member_bytes:
            raise RuntimeError(
                "rescue.max_capture_bytes must be at least max_member_bytes"
            )
        if self.max_total_bytes < self.max_capture_bytes:
            raise RuntimeError(
                "rescue.max_total_bytes must be at least max_capture_bytes"
            )
        if self.retain_per_container <= 0:
            raise RuntimeError("rescue.retain_per_container must be positive")
        if (
            self.operation_timeout_seconds <= 0
            or not math.isfinite(self.operation_timeout_seconds)
        ):
            raise RuntimeError("rescue.operation_timeout_seconds must be positive")


@dataclass
class FleetConfig:
    """A named pool of dev containers built from one devcontainer spec.

    Keyed by fleet name (e.g. ``myrepo``). Containers are named
    ``<name_prefix>-<n>`` (e.g. ``myrepo-1``).
    """

    repo: str = ""
    # Path to the devcontainer project (dir containing .devcontainer/) used
    # to build/create containers for this fleet. Resolved on the host.
    devcontainer_path: str | None = None
    # Path to a specific devcontainer.json, passed to the devcontainer CLI as
    # ``--config``. Needed when the spec is NOT at the default
    # ``<devcontainer_path>/.devcontainer/devcontainer.json`` -- e.g. a nested
    # ``.devcontainer/docker/devcontainer.json``. Resolved relative to
    # ``devcontainer_path`` when not absolute.
    devcontainer_config: str | None = None
    # Container image to `docker run` when not using the devcontainer CLI.
    image: str | None = None
    size: int = 1
    # Optional on-demand growth bound: ``borrow`` provisions one more member
    # when none is free and the fleet has fewer than ``max_size`` members.
    max_size: int | None = None
    name_prefix: str | None = None
    workspace_folder: str | None = None
    exec_user: str | None = None
    acp_command: str | None = None
    # Trusted development venues preserve the historical host-integrated
    # behavior. Restricted venues are a fail-closed transport boundary.
    security_profile: str = TRUSTED_PROFILE
    lifecycle_owner: str = INTERNAL_LIFECYCLE_OWNER
    dispatch_only: bool = False
    # Docker network name/mode. Restricted fleets default to "none"; trusted
    # fleets retain Docker's default network when this is unset.
    network: str | None = None
    # Restricted resource ceilings. Safe defaults apply when omitted.
    memory: str | None = None
    cpus: float | None = None
    pids_limit: int | None = None
    workspace_size: str | None = None
    home_size: str | None = None
    # Explicit non-secret values baked into the container environment.
    environment: dict[str, str] = field(default_factory=dict)
    native_inference: NativeInferenceConfig | None = None
    # Per-fleet credential overrides. Restricted fleets always resolve both
    # capabilities false, regardless of these values.
    forward_gh_token: bool | None = None
    relay_enabled: bool | None = None
    # Per-fleet override of the GitHub account whose own Copilot CLI login on
    # THIS host backs the container's Copilot inference auth specifically
    # (COPILOT_GITHUB_TOKEN) -- independent of forward_gh_token's GH_TOKEN,
    # which remains the container's git/gh identity. Host-Copilot mode requires
    # an explicitly selected account; legacy behavior must be opted into. See
    # ContainersConfig.copilot_cli_account_for.
    copilot_cli_account: str | None = None
    copilot_auth_mode: str | None = None
    # "clone" (Model A, default) or "mount" (Model B, future).
    code_model: str = "clone"
    # Trusted, image-backed fleets only (validate_restricted rejects these on
    # a restricted fleet, or alongside devcontainer_path). Real, host-backed
    # persistence in place of the image's own ephemeral storage -- see
    # visions/plugins/agent-containers's full-harness-projection-trusted.
    # Each is the PARENT directory for the fleet -- `_image_run` mounts a
    # per-member subdirectory keyed by the member's own container name, so a
    # size > 1 fleet's members never collide on the same host path.
    # `host_workspace_path` bind-mounts onto `workspace_folder`;
    # `host_home_path` bind-mounts onto `home_folder` (both must be set
    # together for the home mount -- `home_folder` exists because, unlike
    # restricted fleets, a trusted image-backed fleet's HOME is never
    # resolved by probing the image, so it must be declared).
    host_workspace_path: str | None = None
    host_home_path: str | None = None
    home_folder: str | None = None
    # Trusted, image-backed fleets only. Grants exactly the capability/mount
    # set a containerized `systemd --user` instance needs (CAP_SYS_ADMIN + a
    # writable /run + an in-container /sys/fs/cgroup remount at launch) so
    # the venue's own maintenance timers (e.g. a plugin runtime's self-update
    # sweep) can register and run natively instead of relying on an external
    # host-side trigger. The IMAGE must itself provide `systemd`/
    # `systemd-sysv`/`dbus-user-session` -- this only wires the launch.
    systemd_capable: bool = False
    # External runtime driver (see docs/runtime-drivers.md). Unset keeps the
    # built-in Docker runtime. ``driver_options`` is passed through verbatim
    # to the driver on every protocol call and is never interpreted here.
    driver: str | None = None
    driver_options: dict[str, Any] = field(default_factory=dict)

    def prefix(self, fleet_name: str) -> str:
        return self.name_prefix or fleet_name

    def resolved_config(self) -> str | None:
        """Absolute path to the devcontainer.json for ``--config``, or None.

        Relative ``devcontainer_config`` is resolved against
        ``devcontainer_path``; an absolute value is returned as-is.
        """
        if not self.devcontainer_config:
            return None
        p = Path(self.devcontainer_config).expanduser()
        if not p.is_absolute() and self.devcontainer_path:
            p = Path(self.devcontainer_path).expanduser() / p
        return str(p)

    @property
    def restricted(self) -> bool:
        return self.security_profile == RESTRICTED_PROFILE

    def effective_network(self) -> str | None:
        if self.network:
            return self.network
        return "none" if self.restricted else None

    def effective_memory(self) -> str | None:
        if self.memory:
            return self.memory
        return "4g" if self.restricted else None

    def effective_cpus(self) -> float | None:
        if self.cpus is not None:
            return self.cpus
        return 2.0 if self.restricted else None

    def effective_pids_limit(self) -> int | None:
        if self.pids_limit is not None:
            return self.pids_limit
        return 256 if self.restricted else None

    def effective_workspace_size(self) -> str | None:
        if self.workspace_size:
            return self.workspace_size
        return "2g" if self.restricted else None

    def effective_home_size(self) -> str | None:
        if self.home_size:
            return self.home_size
        return "512m" if self.restricted else None

    def validate_driver(self) -> None:
        """Validate the external runtime driver keys (see runtime_drivers)."""
        from .runtime_drivers import validate_driver_fleet

        validate_driver_fleet(self)

    def validate_sizing(self) -> None:
        """``max_size`` is an optional positive integer bound at or above ``size``."""
        if self.max_size is None:
            return
        if isinstance(self.max_size, bool) or not isinstance(self.max_size, int):
            raise RuntimeError(f"max_size must be an integer, not {self.max_size!r}")
        if self.max_size < 1 or self.max_size < self.size:
            raise RuntimeError(
                f"max_size ({self.max_size}) must be a positive integer >= size ({self.size})"
            )
        if self.lifecycle_owner == EXTERNAL_LIFECYCLE_OWNER:
            raise RuntimeError("max_size requires a fleet whose lifecycle agent-containers owns")

    def validate_restricted(self) -> None:
        """Validate cross-field invariants; restricted fleets get extra bounds.

        The devcontainer-exclusivity and home-pair checks below apply to
        EVERY fleet regardless of security_profile -- they catch
        configuration that would silently no-op or leave a mount half-wired,
        not just a restricted-containment violation.
        """
        self.validate_driver()
        self.validate_sizing()
        if self.lifecycle_owner not in (
            INTERNAL_LIFECYCLE_OWNER, EXTERNAL_LIFECYCLE_OWNER,
        ):
            raise RuntimeError("lifecycle_owner must be agent-containers or external")
        if self.lifecycle_owner == EXTERNAL_LIFECYCLE_OWNER and self.restricted:
            raise RuntimeError("external lifecycle ownership requires a trusted fleet")
        if self.devcontainer_path and (
            self.host_workspace_path or self.host_home_path or self.systemd_capable
        ):
            raise RuntimeError(
                "host_workspace_path/host_home_path/systemd_capable apply only "
                "to image:-backed fleets -- a devcontainer_path fleet never "
                "consumes them (reconcile_up() prioritizes devcontainer_path, "
                "and the devcontainer launch path ignores these fields "
                "entirely, so the configuration would silently no-op)"
            )
        if bool(self.host_home_path) != bool(self.home_folder):
            raise RuntimeError(
                "host_home_path and home_folder must be set together "
                "(an incomplete pair silently falls back to ephemeral home "
                "storage instead of failing loudly)"
            )
        if self.native_inference is not None:
            if not self.restricted:
                raise RuntimeError("native_inference is restricted-only")
            self.native_inference.validate()
            if self.effective_network() == "none":
                raise RuntimeError("native_inference requires an internal broker network")
            if self.environment.keys() & self.native_inference.environment().keys():
                raise RuntimeError(
                    "native_inference environment must not be overridden by environment"
                )
        if type(self.dispatch_only) is not bool:
            raise RuntimeError("dispatch_only must be a boolean")
        if self.dispatch_only and (not self.restricted or self.devcontainer_path):
            raise RuntimeError("dispatch_only requires a restricted image-backed fleet")
        if not self.restricted:
            return
        if self.host_workspace_path or self.host_home_path or self.systemd_capable:
            raise RuntimeError(
                "Restricted fleet cannot set host_workspace_path/host_home_path/"
                "systemd_capable -- these are trusted-only capabilities "
                "(host bind-mounts and CAP_SYS_ADMIN both defeat the restricted "
                "containment contract)"
            )
        cpus, pids_limit = self.effective_cpus(), self.effective_pids_limit()
        if cpus is None or cpus <= 0 or not math.isfinite(cpus):
            raise RuntimeError("Restricted fleet 'cpus' must be a positive finite value")
        if pids_limit is None or pids_limit <= 0:
            raise RuntimeError("Restricted fleet 'pids_limit' must be positive")
        for field_name, value in (
            ("memory", self.effective_memory()),
            ("workspace_size", self.effective_workspace_size()),
            ("home_size", self.effective_home_size()),
        ):
            match = re.fullmatch(
                r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?b?)?\s*",
                str(value).lower(),
            )
            if not match or float(match.group(1)) <= 0:
                raise RuntimeError(
                    f"Restricted fleet '{field_name}' must be a positive byte size"
                )
        for name in self.environment:
            if not _ENV_NAME_RE.fullmatch(name):
                raise RuntimeError(f"Restricted environment name '{name}' is invalid")
            if is_sensitive_environment_name(name):
                raise RuntimeError(
                    f"Restricted environment '{name}' looks credential-bearing; "
                    "use a dedicated least-privilege identity channel instead"
                )

    def security_policy_fingerprint(
        self,
        workspace_folder: str,
        exec_user: str,
    ) -> str | None:
        """Fingerprint the enforced restricted creation policy.

        Persisted as a Docker label so a config change cannot make an old,
        differently-provisioned container merely *look* restricted. Bump
        ``RESTRICTED_POLICY_VERSION`` whenever the fixed hardening set changes.
        """
        if not self.restricted:
            return None
        policy = {
            "version": RESTRICTED_POLICY_VERSION,
            "network": self.effective_network(),
            "memory": self.effective_memory(),
            "memory_swap": self.effective_memory(),
            "cpus": self.effective_cpus(),
            "pids_limit": self.effective_pids_limit(),
            "workspace_size": self.effective_workspace_size(),
            "home_size": self.effective_home_size(),
            "workspace_folder": workspace_folder,
            "image": self.image,
            "exec_user": exec_user,
            "environment": dict(sorted(self.environment.items())),
            "rootfs": "read-only",
            "capabilities": "drop-all",
            "no_new_privileges": True,
            "host_mounts": False,
            "writable_surfaces": "bounded-tmpfs",
        }
        if self.native_inference is not None:
            policy["native_inference"] = self.native_inference.environment()
        if self.dispatch_only:
            policy["dispatch_only"] = True
        encoded = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()[:16]


@dataclass
class ContainersConfig:
    """Top-level agent-containers configuration."""

    # Global defaults (overridable per-fleet)
    exec_user: str = "vscode"
    workspace_folder: str = "/workspace"
    acp_command: str | None = None
    # Forward the independent repository `gh` identity to normal gh/Git tools.
    forward_gh_token: bool = True
    # Global default: GitHub account whose own Copilot CLI login on this host
    # backs every trusted fleet's Copilot inference auth (COPILOT_GITHUB_TOKEN)
    # as a SEPARATE identity from GH_TOKEN/git-PR authorship. Unset is refused
    # by host-Copilot launch admission. See copilot_cli_account_for and
    # resolver.host_copilot_cli_token.
    copilot_cli_account: str | None = None
    copilot_auth_mode: str = "host-copilot"
    # On-demand credential relay: deploy in-container shims at connect that fetch
    # tokens from the host relay through the trusted SSH reverse forward. Fixes
    # rush dev-deploy (Azure storage) by serving the host az-login identity.
    relay_enabled: bool = True
    # Legacy Transport-A host retained for config compatibility. Trusted SSH
    # dispatch always binds the relay on container loopback.
    relay_host: str = "host.docker.internal"
    # Container-loopback listen port for SSH -R. The host destination is
    # agent-bridge's independently published live relay port.
    relay_port: int = 9857
    # Azure scopes the relay may mint tokens for. "*" = any scope (gated behind
    # the per-container relay token; mirrors agent-codespaces). Faithfully serves
    # whatever scope the official `azure-auth-helper get-access-token "<scope>"`
    # broker requests -- storage.azure.com/.default, account-specific blob
    # scopes, etc. -- so the in-container consumer (rush build cache, dev-deploy
    # user-delegation SAS) gets a scope-matching AAD token.
    relay_azure_resources: list[str] = field(
        default_factory=lambda: ["*"]
    )
    # Image-name prefixes used as a discovery fallback when a container lacks
    # the devcontainer.local_folder / FLEET_LABEL labels. The default ``vsc-``
    # matches any VS Code devcontainer image; narrow it per machine if needed.
    image_prefixes: list[str] = field(
        default_factory=lambda: ["vsc-"]
    )
    # Optional designated dotfiles repo reproduced inside fleet containers
    # (Codespaces-style clone + install.sh). None disables the step.
    dotfiles: DotfilesConfig | None = None
    # Optional control-plane *harness* repo reproduced inside fleet containers,
    # kept SEPARATE from ``dotfiles`` (copied in at ``/workspaces/<basename>`` by
    # the standard repo-layout convention, no install). None (default) disables
    # it -> no on-venue harness; the local control-plane agent owns effort updates.
    harness: HarnessConfig | None = None
    # Host-owned restricted session-evidence retention and size limits.
    rescue: RescueConfig = field(default_factory=RescueConfig)
    fleets: dict[str, FleetConfig] = field(default_factory=dict)
    configuration_provenance: dict[str, Any] = field(default_factory=dict)
    configuration_layers: list[str] = field(default_factory=list)
    # Plugin-shipped fleet fragments (lowest layer); see plugin_config.
    plugin_fragments: list[dict[str, Any]] = field(default_factory=list)

    def fleet_source(self, fleet_name: str | None) -> str | None:
        """Return the ID of the lowest layer contributing to ``fleet_name``."""
        from .plugin_config import fleet_source

        return fleet_source(self.configuration_provenance, fleet_name)

    def effective_acp_command(
        self, workspace_folder: str | None = None, acp_command: str | None = None
    ) -> str:
        """Resolve the ACP launch command for a container.

        Priority: explicit ``acp_command`` arg > fleet/global ``acp_command``
        > ``cd <workspace_folder> && <DEFAULT_ACP_COMMAND>``.
        """
        cmd = acp_command or self.acp_command
        if cmd:
            return cmd
        ws = workspace_folder or self.workspace_folder
        if ws:
            return f"cd {ws} && {DEFAULT_ACP_COMMAND}"
        return DEFAULT_ACP_COMMAND

    def credentials_for(self, fleet: FleetConfig | None) -> tuple[bool, bool]:
        """Return effective (GitHub token, credential relay) forwarding.

        Restricted fleets are a hard boundary: config cannot opt either host
        credential path back in. Trusted fleets may override the global defaults.
        """
        if fleet and fleet.restricted:
            return False, False
        forward = (
            fleet.forward_gh_token
            if fleet and fleet.forward_gh_token is not None
            else self.forward_gh_token
        )
        relay = (
            fleet.relay_enabled
            if fleet and fleet.relay_enabled is not None
            else self.relay_enabled
        )
        return forward, relay

    def copilot_cli_account_for(self, fleet: FleetConfig | None) -> str | None:
        """Return the GitHub account whose Copilot CLI login should back this
        fleet's Copilot inference auth (COPILOT_GITHUB_TOKEN), or None.

        Restricted fleets never receive host credentials of any kind, same
        hard boundary as credentials_for. A per-fleet value wins over the
        global default. None is not permission for repository-token inference;
        host-Copilot launch admission refuses it.
        """
        if fleet and fleet.restricted:
            return None
        if fleet and fleet.copilot_cli_account is not None:
            return fleet.copilot_cli_account or None
        return self.copilot_cli_account or None

    def acp_command_for(self, fleet: FleetConfig | None) -> str:
        """Resolve a fleet launch command, failing closed for restricted fleets."""
        workspace = (
            fleet.workspace_folder if fleet and fleet.workspace_folder else None
        ) or self.workspace_folder
        if fleet and fleet.restricted:
            if not fleet.acp_command:
                raise RuntimeError(
                    "Restricted fleet requires an explicit per-fleet "
                    "'acp_command'; the trusted --allow-all --experimental "
                    "default is disabled"
                )
            return self.effective_acp_command(
                workspace_folder=workspace,
                acp_command=fleet.acp_command,
            )
        return self.effective_acp_command(
            workspace_folder=workspace,
            acp_command=(fleet.acp_command if fleet else None),
        )


def _installation_owner() -> dict[str, Any] | None:
    """Admit an explicit cell before config precedence can bypass peer lookup."""
    raw = os.environ.get(_peer_launch.CONTEXT_ENV, "")
    if not raw:
        if RUNTIME_DIR.parent.name == "plugins" and RUNTIME_DIR.parent.parent.parent.name == "marketplaces":
            raise _peer_launch.ContextRefused("Containers namespaced installation context is missing")
        return None
    try:
        return _peer_launch.validate_owner("agent-containers", RUNTIME_DIR, raw)
    except (OSError, ValueError, ImportError) as error:
        raise _peer_launch.ContextRefused(
            f"Containers installation context refused: {error}"
        ) from error


def _knowledge_overlay_config() -> Path | None:
    """Read the native canonical/legacy knowledge source from qualified data."""
    from .configuration_layers_adapter import selected_document

    report = _configuration_report()
    if report is None or report["context"]["binding"] != "bound":
        return None
    return selected_document(Path(report["context"]["knowledge_root"]))


def _config_path() -> Path | None:
    """Locate the containers.yaml config file, or None if not found."""
    _installation_owner()
    env = os.environ.get("AGENT_CONTAINERS_CONFIG")
    if env:
        p = Path(env).expanduser()
        return p if p.exists() else None
    root = fleet_repository.get() or Path.cwd()
    canonical = root / CANONICAL_INREPO_CONFIG_DIR / CONFIG_FILENAME
    if canonical.exists():
        return canonical
    cwd = root / CONFIG_FILENAME
    if cwd.exists():
        return cwd
    runtime = RUNTIME_DIR / CONFIG_FILENAME
    if runtime.exists():
        return runtime
    # Compatibility path callers use only a qualified optional projection;
    # load_config's selected-context path composes the knowledge graft.
    overlay = _knowledge_overlay_config()
    if overlay is not None:
        return overlay
    return None


def _configuration_report() -> dict[str, Any] | None:
    """Read canonical identity/binding through the admitted same-cell owner."""
    from configuration_context import (
        context_from_owner,
        context_matches_repository,
        delivered_context,
        read_owner_context,
    )
    from configuration_layers import ConfigurationError

    own = _installation_owner()
    root = fleet_repository.get() or Path.cwd()
    delivered = delivered_context()
    if delivered is not None:
        context = context_from_owner(delivered)
        if own is not None and context["installation_cell"] != str(own["cellRoot"]):
            raise ConfigurationError("container configuration belongs to another installation cell")
        if context_matches_repository(context, root):
            return delivered
    if own is None:
        return None
    peer_root = Path(own["cellRoot"]) / "plugins" / "agent-worktrees"
    try:
        peer_root.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigurationError("optional Worktrees installation could not be inspected") from error
    prefix = _peer_launch.launch_prefix(
        "agent-containers", Path(own["pluginRoot"]),
        os.environ[_peer_launch.CONTEXT_ENV], "agent-worktrees",
    )
    report = read_owner_context(prefix, str(root))
    if (
        report is not None
        and context_from_owner(report)["installation_cell"] != str(own["cellRoot"])
    ):
        raise ConfigurationError("container configuration belongs to another installation cell")
    return report


def _checkout_paths(data: dict[str, Any], root: Path) -> None:
    def rebase(block: Any, keys: tuple[str, ...]) -> None:
        if isinstance(block, dict):
            for key in keys:
                value = block.get(key)
                if isinstance(value, str) and value and not value.startswith("~") and not Path(value).is_absolute():
                    block[key] = str(root / value)

    for name in ("dotfiles", "harness"):
        rebase(data.get(name), ("repo",))
    fleets = data.get("fleets")
    if isinstance(fleets, dict):
        for fleet in fleets.values():
            rebase(fleet, ("devcontainer_path", "host_home_path", "host_workspace_path"))


def load_config(*, strict: bool = False) -> ContainersConfig:
    """Load configuration from containers.yaml, merged over defaults.

    Fleet fragments shipped by active plugins (``containersConfig`` in their
    ``plugin.json``) form the lowest layer beneath every composed tier or the
    selected compatibility file; see :mod:`agent_containers.plugin_config`.
    """
    from . import plugin_config

    config = ContainersConfig()
    report = None if os.environ.get("AGENT_CONTAINERS_CONFIG") else _configuration_report()
    if report is not None:
        from configuration_context import context_from_owner
        from configuration_layers import ConfigurationError

        context = context_from_owner(report)
        if context["binding"] == "bound" and not Path(context["knowledge_root"]).is_dir():
            # A malformed explicit binding is a refusal, never optional absence.
            raise ConfigurationError("bound knowledge root is not a directory")
    path = _config_path() if report is None else Path(report["context"]["base_root"])
    fragments = plugin_config.discover_plugin_fragments(
        repository=(
            Path(report["context"]["base_root"]) if report is not None
            else fleet_repository.get() or plugin_config.invoking_repository()
        ),
    )
    if not path and not fragments:
        log.debug("No containers.yaml found; using built-in defaults")
        return config

    try:
        if report is not None:
            from .configuration_layers_adapter import compose_documents

            result = compose_documents(
                report, RUNTIME_DIR,
                plugin_fleets=frozenset(n for f in fragments for n in f.fleets),
            )
            parsed = result["values"]
            config.configuration_provenance = result["provenance"]
            config.configuration_layers = result["layers"]
            operator_layers = result["operator_layers"]
        elif path:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        else:
            parsed = {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        if strict:
            raise RuntimeError(f"Failed to read {path}: {exc}") from exc
        log.warning("Failed to read %s: %s", path, exc)
        return config
    data = {} if parsed is None else parsed
    if not isinstance(data, dict):
        message = f"{path}: top-level configuration must be a mapping"
        if strict:
            raise RuntimeError(message)
        log.warning("%s; using built-in defaults", message)
        return config

    # Lazy schema migration (in memory, never persists / never raises) so a
    # still-old config reads at the current shape before install/update rewrites
    # the machine-local copy. A repo/cwd copy is only migrated in memory here.
    from . import config_migrations

    if path:
        before_mode = data.get("copilot_auth_mode")
        data = config_migrations.migrate_loaded(data)
        if before_mode is None and data.get("copilot_auth_mode") == "legacy":
            log.warning("Existing configuration migrated to explicit legacy Copilot auth; "
                        "select host-copilot and its intended account for inference isolation")
    if report is None:
        root = fleet_repository.get()
        if (root and not os.environ.get("AGENT_CONTAINERS_CONFIG")
                and path in (root / CANONICAL_INREPO_CONFIG_DIR / CONFIG_FILENAME, root / CONFIG_FILENAME)):
            # Only checkout-file values were originally interpreted from this
            # directory. Fragment and operator/runtime paths keep their own bases.
            _checkout_paths(data, root)
        operator_layers = [(
            {"id": str(path), "tier": "selected_file", "origin": "selected_file"}, data,
        )] if path else []
    (
        data, config.configuration_provenance, config.configuration_layers,
        config.plugin_fragments,
    ) = plugin_config.merge_fragments(
        data, fragments,
        provenance=config.configuration_provenance,
        layers=config.configuration_layers,
        operator_layers=operator_layers,
    )

    config.exec_user = data.get("exec_user", config.exec_user)
    config.workspace_folder = data.get("workspace_folder", config.workspace_folder)
    config.acp_command = data.get("acp_command", config.acp_command)
    config.forward_gh_token = bool(
        data.get("forward_gh_token", config.forward_gh_token)
    )
    if "copilot_cli_account" in data:
        raw_account = data["copilot_cli_account"]
        config.copilot_cli_account = str(raw_account) if raw_account else None
    from .copilot_auth_policy import validate_auth_mode
    if "copilot_auth_mode" in data:
        config.copilot_auth_mode = validate_auth_mode(data["copilot_auth_mode"])
    relay = data.get("relay", {}) or {}
    if isinstance(relay, dict):
        config.relay_enabled = bool(relay.get("enabled", config.relay_enabled))
        config.relay_host = relay.get("host", config.relay_host)
        config.relay_port = int(relay.get("port", config.relay_port))
        if "deploy_ado" in relay:
            log.warning(
                "relay.deploy_ado is deprecated and ignored; trusted launches "
                "always deploy the launch-scoped Git/ADO helper"
            )
        if isinstance(relay.get("azure_resources"), list):
            config.relay_azure_resources = [str(r) for r in relay["azure_resources"]]
    if "image_prefixes" in data and isinstance(data["image_prefixes"], list):
        config.image_prefixes = [str(p) for p in data["image_prefixes"]]

    dotfiles = data.get("dotfiles", None)
    if isinstance(dotfiles, dict) and dotfiles.get("repo"):
        df = DotfilesConfig(repo=str(dotfiles["repo"]))
        if dotfiles.get("target"):
            df.target = str(dotfiles["target"])
        if "install_command" in dotfiles:
            ic = dotfiles["install_command"]
            df.install_command = str(ic) if ic else None
        config.dotfiles = df

    harness = data.get("harness", None)
    if isinstance(harness, dict) and harness.get("repo"):
        hc = HarnessConfig(repo=str(harness["repo"]))
        if "install_command" in harness:
            ic = harness["install_command"]
            hc.install_command = str(ic) if ic else None
        config.harness = hc

    rescue = data.get("rescue", {}) or {}
    if not isinstance(rescue, dict):
        raise RuntimeError("rescue config must be a key/value mapping")
    config.rescue = RescueConfig(
        max_member_bytes=int(
            rescue.get("max_member_bytes", config.rescue.max_member_bytes)
        ),
        max_capture_bytes=int(
            rescue.get("max_capture_bytes", config.rescue.max_capture_bytes)
        ),
        max_total_bytes=int(
            rescue.get("max_total_bytes", config.rescue.max_total_bytes)
        ),
        retain_per_container=int(
            rescue.get(
                "retain_per_container",
                config.rescue.retain_per_container,
            )
        ),
        operation_timeout_seconds=float(
            rescue.get(
                "operation_timeout_seconds",
                config.rescue.operation_timeout_seconds,
            )
        ),
    )
    config.rescue.validate()

    raw_fleets = data.get("fleets")
    fleets = {} if raw_fleets is None else raw_fleets
    if not isinstance(fleets, dict):
        if strict:
            raise RuntimeError("fleets config must be a key/value mapping")
        log.warning("fleets config must be a key/value mapping; ignoring it")
        return config
    for name, raw_value in fleets.items():
        if strict and not isinstance(raw_value, dict):
            raise RuntimeError(
                f"Fleet '{name}' config must be a key/value mapping"
            )
        raw = raw_value or {}
        if not isinstance(raw, dict):
            message = f"Fleet '{name}' config must be a key/value mapping"
            log.warning("%s; ignoring it", message)
            continue
        security_profile = str(raw.get("security_profile", TRUSTED_PROFILE)).lower()
        if security_profile not in SECURITY_PROFILES:
            expected = ", ".join(sorted(SECURITY_PROFILES))
            raise RuntimeError(
                f"Fleet '{name}' has invalid security_profile "
                f"'{security_profile}' (expected one of: {expected})"
            )
        raw_environment = raw.get("environment") or {}
        if not isinstance(raw_environment, dict):
            raise RuntimeError(
                f"Fleet '{name}' environment must be a key/value mapping"
            )
        fleet = FleetConfig(
            repo=raw.get("repo", ""),
            devcontainer_path=raw.get("devcontainer_path"),
            devcontainer_config=raw.get("devcontainer_config"),
            image=raw.get("image"),
            size=int(raw.get("size", 1)),
            max_size=raw.get("max_size"),
            name_prefix=raw.get("name_prefix"),
            workspace_folder=raw.get("workspace_folder"),
            exec_user=raw.get("exec_user"),
            acp_command=raw.get("acp_command"),
            security_profile=security_profile,
            lifecycle_owner=raw.get("lifecycle_owner", INTERNAL_LIFECYCLE_OWNER),
            dispatch_only=_strict_bool(
                raw.get("dispatch_only", False), f"Fleet '{name}' dispatch_only"
            ),
            network=raw.get("network"),
            memory=raw.get("memory"),
            cpus=(float(raw["cpus"]) if raw.get("cpus") is not None else None),
            pids_limit=(
                int(raw["pids_limit"])
                if raw.get("pids_limit") is not None
                else None
            ),
            workspace_size=raw.get("workspace_size"),
            home_size=raw.get("home_size"),
            environment={
                str(k): str(v)
                for k, v in raw_environment.items()
            },
            native_inference=(
                NativeInferenceConfig.from_mapping(raw["native_inference"])
                if "native_inference" in raw
                else None
            ),
            forward_gh_token=(
                bool(raw["forward_gh_token"])
                if "forward_gh_token" in raw
                else None
            ),
            relay_enabled=(
                bool(raw["relay_enabled"])
                if "relay_enabled" in raw
                else None
            ),
            copilot_cli_account=raw.get("copilot_cli_account") or None,
            copilot_auth_mode=(
                validate_auth_mode(raw["copilot_auth_mode"])
                if "copilot_auth_mode" in raw else None
            ),
            code_model=raw.get("code_model", "clone"),
            host_workspace_path=raw.get("host_workspace_path"),
            host_home_path=raw.get("host_home_path"),
            home_folder=raw.get("home_folder"),
            systemd_capable=_strict_bool(
                raw.get("systemd_capable", False), f"Fleet '{name}' systemd_capable"
            ),
            driver=raw.get("driver"),
            driver_options=(
                {} if raw.get("driver_options") is None else raw["driver_options"]
            ),
        )
        fleet.validate_restricted()
        config.fleets[name] = fleet

    log.debug("Loaded containers.yaml from %s (%d fleets)", path, len(config.fleets))
    return config


def ensure_runtime_dir() -> None:
    """Create the runtime directory if it does not exist."""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)


def ensure_state_dir() -> None:
    """Create mutable coordination state with owner-only permissions."""
    ensure_private_dir(STATE_DIR)
