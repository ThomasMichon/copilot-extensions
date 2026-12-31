"""Serializable launch descriptions shared by transport and session lifecycle."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing_extensions import TypedDict
else:
    try:
        from typing_extensions import TypedDict
    except ImportError:
        from typing import TypedDict

from .local_launch_arguments import NATIVE_VALUE_OPTIONS

REQUEST_OVERRIDES_KEY = "_agent_bridge_request_overrides"
BRIDGE_PREAPPROVAL_ARG = "--allow-all"
# Change KillSwitch (docs/INVARIANTS.md): tripping it restores the full raw target
# as keyed creation identity, so automatic plugin argument drift conflicts again.
CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID = "31194418-ad45-47bb-b100-89a200302915"


def copilot_option_layout(args: list[str]) -> tuple[list[int], int]:
    """Return option-token indexes and the insertion point before any ``--`` terminator.

    Values of value-taking options (``--name --allow-all``) and literal input
    after ``--`` are not options.
    """
    indexes: list[int] = []
    index = 0
    while index < len(args) and args[index] != "--":
        indexes.append(index)
        index += 2 if args[index] in NATIVE_VALUE_OPTIONS else 1
    return indexes, min(index, len(args))


def has_copilot_option(args: list[str], names: Collection[str]) -> bool:
    indexes, _ = copilot_option_layout(args)
    return any(args[index] in names for index in indexes)


def without_bridge_preapproval(args: list[str]) -> list[str]:
    """Drop the last Bridge-inserted pre-approval option, keeping literal values."""
    result = list(args)
    indexes, _ = copilot_option_layout(result)
    for index in reversed(indexes):
        if result[index] == BRIDGE_PREAPPROVAL_ARG:
            del result[index]
            break
    return result


def creation_plugin_drift_killed() -> bool:
    try:
        from agent_killswitch import tripped
    except ImportError:  # stdlib-only runners do not ship the KillSwitch library
        return False
    return tripped(CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)


def normalized_creation_target_facts(target: dict[str, Any]) -> dict[str, Any]:
    """Automatic plugin arguments are re-derived for every request and may drift
    between replays of one creation key, so only that recorded span is removed;
    the caller's base and trailing arguments take part in the identity.
    """
    data: dict[str, Any] = json.loads(json.dumps(target))
    preparation: Any = ((data.get("venue") or {}).get(REQUEST_OVERRIDES_KEY) or {}).get("plugin_preparation")
    plugin_args = (preparation or {}).get("static_plugin_args")
    if plugin_args is not None:
        base, automatic = list(plugin_args["base"]), list(plugin_args["automatic"])
        original = [*base, *automatic]
        copilot_args = list(data.get("copilot_args") or [])
        # Match transport._prepared_plugin_args(): drop only the automatic span.
        if copilot_args[:len(original)] == original:
            data["copilot_args"] = [*base, *copilot_args[len(original):]]
        preparation["static_plugin_args"] = {"base": base}
    return data


def raw_creation_facts_digest(facts: dict[str, Any]) -> str:
    """Digest the full retained facts document; persisted ``facts_digest`` always uses it."""
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


def normalized_creation_facts_digest(facts: dict[str, Any]) -> str:
    """Digest creation facts with only the recorded automatic plugin span excluded."""
    return raw_creation_facts_digest({**facts, "target": normalized_creation_target_facts(facts["target"])})


def creation_facts_match(original: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """Exact raw equality passes without reading the KillSwitch; read it once only for drift,
    so a concurrent flip never compares a normalized digest with a raw one."""
    if raw_creation_facts_digest(original) == raw_creation_facts_digest(incoming):
        return True
    if creation_plugin_drift_killed():
        return False
    return normalized_creation_facts_digest(original) == normalized_creation_facts_digest(incoming)


class StaticPluginArgs(TypedDict):
    base: list[str]
    automatic: list[str]


@dataclass
class PluginRef:
    """A transport-neutral CLI plugin reference staged by a venue provider."""

    source: str
    enable: bool = True
    allow_missing: bool = False

    def selection(self) -> dict[str, Any]:
        from plugin_resolve.reflection import selection_spec

        return selection_spec({
            "source": self.source, "enable": self.enable, "allow_missing": self.allow_missing,
        })


@dataclass
class SpawnTarget:
    """Where and how to spawn an agent process."""

    type: str = "local"
    cwd: str | None = None
    host: str | None = None
    execution_space_key: str | None = None
    user: str | None = None
    copilot_path: str | None = None
    copilot_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    project: str | None = None
    explicit_cwd: bool = False
    ssh_shell: str | None = None
    worktree_id: str | None = None
    caller_worktree: str | None = None
    caller_owner_ref: str | None = None
    elevated: bool = False
    spawn_command: list[str] | None = None
    codespace: dict[str, Any] | None = None
    container: dict[str, Any] | None = None
    venue: dict[str, Any] | None = None
    auth_hooks: list[dict[str, Any]] = field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    remote_acp: dict[str, Any] | None = None
    remote_acp_capabilities: dict[str, Any] | None = None
    native_resume_id: str | None = None
    static_plugin_args: StaticPluginArgs | None = None
    local_plugin_preparation: bool = False
    prepared_plugins: dict[str, Any] | None = None
    plugin_preparation_request: dict[str, Any] | None = None
    subdir: str | None = None
    plugin_policy: str | None = None
    # Launch-only: Bridge appended BRIDGE_PREAPPROVAL_ARG for this spawn.  It
    # is never persisted, so each start/resume re-derives the posture.
    bridge_preapproved: bool = field(default=False, compare=False)

    @property
    def uses_worktree_owner(self) -> bool:
        """Whether launch goes through the ``agent-worktrees`` resolver.

        A project target without an explicit cwd always does. An explicit-cwd
        target launches directly in that directory, except a native resume of
        an already-bound worktree, which the owner must fence. A native resume
        of an explicit-cwd session that never had a worktree reuses the
        recorded cwd: sending it to the resolver would run ``resolve --new``
        and create an unrelated worktree.
        """
        if not self.project:
            return False
        if not self.explicit_cwd:
            return True
        return bool(self.native_resume_id and (self.worktree_id or not self.cwd))

    def to_json(self) -> str:
        """Persist preparation provenance; guard subtree rows against older rollback execution."""
        data = {
            key: value for key, value in asdict(self).items()
            if key not in {
                "native_resume_id", "static_plugin_args", "local_plugin_preparation",
                "prepared_plugins", "plugin_preparation_request", "bridge_preapproved",
                "subdir", "plugin_policy",
            }
            and (
                key not in {"execution_space_key", "remote_acp", "remote_acp_capabilities"}
                or value is not None
            )
        }
        plugin_args = self.static_plugin_args
        if self.bridge_preapproved:
            data["copilot_args"] = without_bridge_preapproval(self.copilot_args)
            if plugin_args is not None:
                plugin_args = {**plugin_args, "base": without_bridge_preapproval(plugin_args["base"])}
        venue = dict(data["venue"] or {})
        overrides = dict(venue.get(REQUEST_OVERRIDES_KEY, {}))
        overrides.pop("plugin_preparation", None)
        overrides.pop("subtree", None)
        if plugin_args is not None or self.local_plugin_preparation:
            overrides["plugin_preparation"] = {
                "static_plugin_args": plugin_args,
                "local_plugin_preparation": self.local_plugin_preparation,
            }
        if self.subdir is not None or self.plugin_policy is not None:
            overrides["subtree"] = {
                "base_type": self.type,
                **({"subdir": self.subdir} if self.subdir is not None else {}),
                **({"plugin_policy": self.plugin_policy} if self.plugin_policy is not None else {}),
            }
            # Older readers deserialize known SpawnTarget fields without aborting
            # _restore_rows() or triggering V2 orphan deletion, while refusing
            # spawn/require_local/resync/resume before any child or plugin effect.
            data["type"] = "remote-acp"
            data["remote_acp"] = {"unsupported_contract": "subtree_targeting"}
        if overrides or REQUEST_OVERRIDES_KEY in venue:
            venue[REQUEST_OVERRIDES_KEY] = overrides
            data["venue"] = venue
        return json.dumps(data)

    @classmethod
    def from_json(cls, raw: str) -> SpawnTarget:
        data: dict[str, Any] = json.loads(raw)
        venue = data.get("venue")
        overrides = (venue or {}).get(REQUEST_OVERRIDES_KEY, {})
        preparation = overrides.get("plugin_preparation")
        if preparation is not None:
            if not isinstance(preparation, dict):
                raise ValueError("Invalid persisted plugin preparation metadata")
            for key in ("static_plugin_args", "local_plugin_preparation"):
                if key in preparation:
                    data.setdefault(key, preparation[key])
        subtree = overrides.get("subtree")
        if isinstance(subtree, dict):
            for key in ("subdir", "plugin_policy"):
                if key in subtree:
                    data.setdefault(key, subtree[key])
            base_type = subtree.get("base_type")
            if isinstance(base_type, str) and base_type:
                data["type"] = base_type
            if data.get("remote_acp") == {"unsupported_contract": "subtree_targeting"}:
                data["remote_acp"] = None
        return cls(**data)
