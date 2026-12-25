"""Passive parsing of explicit local repository-cache hosting selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import inspect
import sys

from agent_pull_requests.repository_contract import MAX_TARGETS, RepositoryIdentity
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_gateway import WatchScopeBinding
from agent_pull_requests.watch_replay import ConsumerScope


def _fields(value: object, names: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != names:
        raise ValueError("invalid local repository configuration")
    return value


def _argv(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 64 or any(
        not isinstance(item, str) or not item or "\0" in item for item in value
    ) or not Path(value[0]).is_absolute() or sum(len(s) for s in value) > 16384:
        raise ValueError("explicit bounded native argv required")
    return tuple(value)


@dataclass(frozen=True)
class RepositoryConfig:
    identities: tuple[tuple[str, RepositoryIdentity], ...]
    observations: tuple[NativeObservationBinding, ...]
    bindings: tuple[WatchScopeBinding, ...]
    peers: tuple[tuple[int, str], ...]
    socket_path: Path
    definitions: Any = None
    sponsors: tuple[dict[str, Any], ...] = ()
    stale_reminders: tuple[tuple[str, Any], ...] = ()

    @property
    def stale_reminders_map(self) -> dict[str, Any]:
        return dict(self.stale_reminders)

    @classmethod
    def parse(cls, value: object, namespace: str, root: Path, *, filtered: bool = False) -> RepositoryConfig:
        selected = _fields(value, {"protocol", "socket", "peers", "repositories", "bindings"} | (
            {"definitions", "sponsors"} if filtered else set()
        ))
        expected = "agent-pull-requests.filtered-population/v1" if filtered else "agent-pull-requests.repository-cache/v1"
        if selected["protocol"] != expected:
            raise ValueError("unsupported repository cache protocol")
        if sys.platform != "linux":
            raise ValueError("local repository ingress requires Linux SO_PEERCRED")
        socket_path = Path(selected["socket"])
        if not socket_path.is_absolute() or socket_path.parent != root or len(str(socket_path).encode()) > 100:
            raise ValueError("local socket must be a short absolute child of the dedicated state root")
        collections = ("peers", "repositories", "bindings")
        if any(not isinstance(selected[name], list) or not 1 <= len(selected[name]) <= (
            MAX_TARGETS if name == "repositories" else 128
        ) for name in collections):
            raise ValueError("invalid local configuration cardinality")
        peers: list[tuple[int, str]] = []
        from fleet_manager.gateway_service_context import identifier
        for raw in selected["peers"]:
            peer = _fields(raw, {"uid", "principal"})
            if type(peer["uid"]) is not int or peer["uid"] < 0:
                raise ValueError("local peer requires an exact OS uid")
            peers.append((peer["uid"], identifier(peer["principal"])))
        if len({uid for uid, _ in peers}) != len(peers):
            raise ValueError("ambiguous local peer mapping")
        identities: list[tuple[str, RepositoryIdentity]] = []
        observations: list[NativeObservationBinding] = []
        stale_reminders: list[tuple[str, Any]] = []
        for raw in selected["repositories"]:
            names = {"target", "identity", "prefix", "credential_command", "source_config"}
            query_options = {name for name in ("snapshot_batch", "inventory_query") if (
                isinstance(raw, dict) and name in raw
            )}
            reminder_options = {"stale_reminders"} if (
                isinstance(raw, dict) and "stale_reminders" in raw
            ) else set()
            population_options = {
                name for name in ("population_filter", "pulls_views")
                if isinstance(raw, dict) and name in raw
            }
            allowance_options = {"read_allowance"} if isinstance(raw, dict) and "read_allowance" in raw else set()
            entry = _fields(raw, names | query_options | reminder_options | population_options | allowance_options)
            if allowance_options and filtered:
                raise ValueError("read allowance requires unfiltered repository observation")
            if (query_options or reminder_options or population_options) and (
                filtered or any(
                    entry[name] is None
                    for name in query_options | reminder_options | population_options
                )
            ):
                raise ValueError(
                    "query profiles, stale reminders and population filters require explicit unfiltered protocol selection"
                )
            if "snapshot_batch" in entry:
                try:
                    from agent_pull_requests.snapshot_batch_native import CHECK_IDENTITY
                    from agent_pull_requests.snapshot_batch_state import PROTOCOL as BATCH_PROTOCOL
                    if (
                        entry["snapshot_batch"] != BATCH_PROTOCOL
                        or CHECK_IDENTITY != "commit-check-suites-latest/v1"
                        or "snapshot_batch" not in inspect.signature(NativeObservationBinding).parameters
                    ):
                        raise ValueError
                except (ImportError, AttributeError, TypeError, ValueError):
                    raise ValueError("selected snapshot batch core unsupported") from None
            if "inventory_query" in entry:
                try:
                    from agent_pull_requests.inventory_query_native import PROTOCOL as INVENTORY_PROTOCOL
                    if entry["inventory_query"] != INVENTORY_PROTOCOL or (
                        "inventory_query" not in inspect.signature(NativeObservationBinding).parameters
                    ):
                        raise ValueError
                except (ImportError, TypeError, ValueError):
                    raise ValueError("selected compact inventory core unsupported") from None
            target = identifier(entry["target"])
            identity = RepositoryIdentity.parse(entry["identity"])
            if not filtered:
                if identity.provider == "azure-devops":
                    if "population_filter" not in entry and "pulls_views" not in entry:
                        raise ValueError("unselected population driver unsupported")
                elif identity.provider in ("github", "gitea"):
                    if "population_filter" in entry:
                        raise ValueError("population_filter is supported only for azure-devops")
                    if "pulls_views" in entry:
                        raise ValueError("pulls_views is supported only for azure-devops")
                else:
                    raise ValueError("unselected population driver unsupported")
            pulls_views: tuple[str, ...] = ()
            if "pulls_views" in entry:
                if "pulls_views" not in inspect.signature(NativeObservationBinding).parameters:
                    raise ValueError("selected pulls_views core unsupported")
                from agent_pull_requests.population_inventory_observer import validate_pulls_views
                pulls_views = validate_pulls_views(entry["pulls_views"])
            population_filter = None
            if "population_filter" in entry:
                if "population_filter" not in inspect.signature(NativeObservationBinding).parameters:
                    raise ValueError("selected population filter core unsupported")
                from agent_pull_requests.population_inventory_observer import load_population_filter
                population_filter = load_population_filter(
                    entry["population_filter"],
                    identity.repo,
                    allow_unbounded_cover=bool(pulls_views),
                )
            elif pulls_views:
                from agent_pull_requests.population_inventory_observer import default_repo_filter
                population_filter = default_repo_filter(identity.repo)
            if identity.namespace != namespace:
                raise ValueError("repository selection namespace differs from host")
            prefix, credential = _argv(entry["prefix"]), _argv(entry["credential_command"])
            if "stale_reminders" in entry:
                from agent_pull_requests.repository_stale_comments import StaleReminderTargetConfig
                stale_cfg = StaleReminderTargetConfig.parse(
                    entry["stale_reminders"], provider=identity.provider,
                )
                stale_reminders.append((identity.key, stale_cfg))
            identities.append((target, identity))
            extra_options: dict[str, Any] = {name: entry[name] for name in query_options}
            if allowance_options:
                from agent_pull_requests.read_allowance import ReadAllowanceConfig
                if any(arg.partition("=")[0] in {"--read-class", "--preview"} for arg in credential):
                    raise ValueError("the read allowance scheduler supplies --read-class and --preview")
                extra_options["read_allowance"] = ReadAllowanceConfig.parse(entry["read_allowance"])
            if population_filter is not None:
                extra_options["population_filter"] = population_filter
            if pulls_views:
                extra_options["pulls_views"] = pulls_views
            observations.append(NativeObservationBinding(
                identity.key, identity.repo, prefix[0], prefix, credential,
                identity, entry["source_config"],
                **extra_options,
            ))
        if any("read_allowance" in raw for raw in selected["repositories"]):
            from agent_pull_requests.read_allowance import REBUILD_CURSOR, matching_config
            allowance = matching_config(observations)
            if allowance is not None and allowance.rebuild_batch_size is not None:
                cursor = (root / REBUILD_CURSOR).resolve()
                inputs = (Path(arg).resolve() for binding in observations for arg in (
                    binding.inventory_config, *(binding.prefix or ()), *(binding.credential_command or ()),
                ) if arg is not None and Path(arg).is_absolute())
                if socket_path.resolve() == cursor or any(path == cursor for path in inputs):
                    raise ValueError("local repository configuration collides with the rebuild cursor")
        if len({target for target, _ in identities}) != len(identities) or (
            len({identity.key for _, identity in identities}) != len(identities)
        ):
            raise ValueError("ambiguous repository selection")
        by_target = dict(identities)
        bindings: list[WatchScopeBinding] = []
        for raw in selected["bindings"]:
            binding = _fields(raw, {"principal", "target", "consumer"})
            if binding["target"] not in by_target or binding["principal"] not in {
                principal for _, principal in peers
            }:
                raise ValueError("local binding has no admitted principal/target")
            identity = by_target[binding["target"]]
            bindings.append(WatchScopeBinding(
                binding["principal"], binding["target"],
                ConsumerScope(binding["consumer"], identity.key, identity.repo),
            ))
        if len({(b.principal, b.target) for b in bindings}) != len(bindings):
            raise ValueError("ambiguous local consumer binding")
        definitions, sponsors = None, []
        if filtered:
            from pr_filters import Definitions
            from agent_pull_requests.filtered_state import text
            definitions = Definitions.parse(selected["definitions"])
            if not isinstance(selected["sponsors"], list) or len(selected["sponsors"]) > 128:
                raise ValueError("invalid bounded startup sponsors")
            requests = set()
            admitted = {(b.principal, b.target): b.scope.consumer for b in bindings}
            for raw in selected["sponsors"]:
                sponsor = _fields(raw, {"principal", "target", "request_id", "definition", "ttl"})
                key = sponsor["principal"], sponsor["target"]
                if key not in admitted or type(sponsor["ttl"]) is not int or not 1 <= sponsor["ttl"] <= 86400:
                    raise ValueError("startup sponsor requires admitted consumer and finite lifetime")
                request = admitted[key], text(sponsor["request_id"])
                if request in requests:
                    raise ValueError("ambiguous startup sponsorship")
                requests.add(request)
                definitions.resolve(text(sponsor["definition"]))
                sponsors.append(dict(sponsor))
        return cls(tuple(identities), tuple(observations), tuple(bindings), tuple(peers), socket_path,
                   definitions, tuple(sponsors), tuple(stale_reminders))
