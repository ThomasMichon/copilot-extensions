"""Explicit fresh local profile; no Gateway identity or credential enrollment."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict
import inspect
import math
import os
import re
import stat

from .config import HostConfig, _fields, _path, _seconds, load_config

if TYPE_CHECKING:
    from .http_master import HttpMasterConfig
    from .repository_config import RepositoryConfig
    from agent_pull_requests.watch_gateway import WatchScopeBinding
    from agent_pull_requests.watch_observer import NativeObservationBinding
    from agent_pull_requests.watch_replay_store import ReplayStore

_HTTP_MASTER_HEADER_RE = re.compile(r"^[A-Za-z0-9-]+$")
_HTTP_MASTER_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _master_argv(value: object, label: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 64
        or any(not isinstance(item, str) or not item or "\0" in item for item in value)
        or not Path(value[0]).is_absolute()
        or ".." in Path(value[0]).parts
        or sum(len(s) for s in value) > 16384
    ):
        raise ValueError(f"http_master.{label} requires a bounded absolute argv")
    return tuple(value)


def _master_abs_path(value: object, label: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"http_master.{label} must be an absolute path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"http_master.{label} must be a canonical absolute path")
    return path


@dataclass(frozen=True)
class HttpMasterHostConfig:
    """Declarative in-container read-only HTTP master listener for ``repository-local/v1``."""

    host: str
    port: int
    targets: tuple[str, ...]
    capability_file: Path | None = None
    capability_command: tuple[str, ...] = ()
    allow_loopback_unauthenticated: bool = False
    auth_header: str = "Authorization"
    max_concurrency: int = 4
    read_deadline_seconds: float = 25.0
    webhook_secret_file: Path | None = None
    webhook_secret_command: tuple[str, ...] = ()
    webhook_relay_config: Path | None = None
    subscriptions_state_root: Path | None = None

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        available_targets: tuple[str, ...],
        bound_targets: frozenset[str],
    ) -> HttpMasterHostConfig:
        value = _fields(
            raw,
            set(),
            {
                "host",
                "port",
                "targets",
                "capability_file",
                "capability_command",
                "allow_loopback_unauthenticated",
                "auth_header",
                "max_concurrency",
                "read_deadline_seconds",
                "webhook_secret_file",
                "webhook_secret_command",
                "webhook_relay_config",
                "subscriptions_state_root",
            },
        )
        host = value.get("host", "127.0.0.1")
        if not isinstance(host, str) or not host.strip() or any(ord(c) < 32 for c in host):
            raise ValueError("http_master.host must be a non-empty string")
        host = host.strip()
        port = value.get("port", 8789)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("http_master.port must be an integer in 0..65535")
        raw_targets = value.get("targets")
        if raw_targets is None:
            targets = available_targets
        else:
            if (
                not isinstance(raw_targets, list)
                or not 1 <= len(raw_targets) <= 64
                or any(
                    not isinstance(t, str) or not _HTTP_MASTER_TARGET_RE.fullmatch(t)
                    for t in raw_targets
                )
                or len(set(raw_targets)) != len(raw_targets)
            ):
                raise ValueError("http_master.targets must be a non-empty list of unique target slugs")
            targets = tuple(raw_targets)
        available_set = set(available_targets)
        if not targets or any(t not in available_set for t in targets):
            raise ValueError("http_master.targets must reference configured repository_cache targets")
        if any(t not in bound_targets for t in targets):
            raise ValueError("http_master.targets must reference bound repository_cache targets")

        cap_file_raw = value.get("capability_file")
        cap_cmd_raw = value.get("capability_command")
        allow_unauth = value.get("allow_loopback_unauthenticated", False)
        if type(allow_unauth) is not bool:
            raise ValueError("http_master.allow_loopback_unauthenticated must be a boolean")
        auth_modes = sum(
            (cap_file_raw is not None, cap_cmd_raw is not None, allow_unauth),
        )
        if auth_modes != 1:
            raise ValueError(
                "http_master requires exactly one of capability_file, capability_command, "
                "or allow_loopback_unauthenticated: true"
            )
        if allow_unauth and host != "127.0.0.1":
            raise ValueError("unauthenticated http_master is permitted only on 127.0.0.1")
        cap_file = _master_abs_path(cap_file_raw, "capability_file") if cap_file_raw is not None else None
        cap_cmd = _master_argv(cap_cmd_raw, "capability_command") if cap_cmd_raw is not None else ()

        auth_header = value.get("auth_header", "Authorization")
        if not isinstance(auth_header, str) or not _HTTP_MASTER_HEADER_RE.fullmatch(auth_header):
            raise ValueError("http_master.auth_header must be a valid HTTP header name")
        max_concurrency = value.get("max_concurrency", 4)
        if type(max_concurrency) is not int or not 1 <= max_concurrency <= 32:
            raise ValueError("http_master.max_concurrency must be an integer in 1..32")
        read_deadline = value.get("read_deadline_seconds", 25.0)
        if (
            isinstance(read_deadline, bool)
            or not isinstance(read_deadline, (int, float))
            or not math.isfinite(float(read_deadline))
            or not 0.5 <= float(read_deadline) <= 120.0
        ):
            raise ValueError("http_master.read_deadline_seconds must be in 0.5..120")

        wh_file_raw = value.get("webhook_secret_file")
        wh_cmd_raw = value.get("webhook_secret_command")
        if wh_file_raw is not None and wh_cmd_raw is not None:
            raise ValueError("http_master webhook_secret_file and webhook_secret_command are mutually exclusive")
        wh_file = _master_abs_path(wh_file_raw, "webhook_secret_file") if wh_file_raw is not None else None
        wh_cmd = _master_argv(wh_cmd_raw, "webhook_secret_command") if wh_cmd_raw is not None else ()
        wh_relay_raw = value.get("webhook_relay_config")
        wh_relay = _master_abs_path(wh_relay_raw, "webhook_relay_config") if wh_relay_raw is not None else None
        sub_root_raw = value.get("subscriptions_state_root")
        sub_root = _master_abs_path(sub_root_raw, "subscriptions_state_root") if sub_root_raw is not None else None

        return cls(
            host=host,
            port=port,
            targets=targets,
            capability_file=cap_file,
            capability_command=cap_cmd,
            allow_loopback_unauthenticated=allow_unauth,
            auth_header=auth_header,
            max_concurrency=max_concurrency,
            read_deadline_seconds=float(read_deadline),
            webhook_secret_file=wh_file,
            webhook_secret_command=wh_cmd,
            webhook_relay_config=wh_relay,
            subscriptions_state_root=sub_root,
        )

    def build(self, *, namespace: str) -> HttpMasterConfig:
        from .http_master import (
            HttpMasterConfig,
            read_capability_command,
            read_capability_file,
        )
        from .http_master_webhook import load_webhook_relay_module

        capability: str | None = None
        if self.capability_file is not None:
            capability = read_capability_file(self.capability_file)
        elif self.capability_command:
            capability = read_capability_command(self.capability_command)
        webhook_secret: str | None = None
        if self.webhook_secret_file is not None:
            webhook_secret = read_capability_file(self.webhook_secret_file)
        elif self.webhook_secret_command:
            webhook_secret = read_capability_command(self.webhook_secret_command)
        relay_cfg = (
            load_webhook_relay_module().load_webhook_relay_config(self.webhook_relay_config)
            if self.webhook_relay_config is not None
            else None
        )
        return HttpMasterConfig(
            namespace=namespace,
            targets=self.targets,
            host=self.host,
            port=self.port,
            capability=capability,
            require_capability=not self.allow_loopback_unauthenticated,
            auth_header=self.auth_header,
            max_concurrency=self.max_concurrency,
            read_deadline_seconds=self.read_deadline_seconds,
            webhook_secret=webhook_secret,
            webhook_relay_config=relay_cfg,
            subscriptions_state_root=self.subscriptions_state_root,
        )


class _ActivitySelection(TypedDict, total=False):
    repository_activity: bool
    repository_stale_reminders: bool
    github_snapshot_batches: bool
    stale_pending_cooldown_seconds: int


class _CoreSelection(TypedDict, total=False):
    native_read_concurrency: int
    native_read_burst_limit: int
    native_read_pacing_seconds: float
    github_snapshot_batches: bool
    stale_pending_cooldown_seconds: int
    stale_reminders_storage: bool
    passive_status: bool


def core(
    *, filtered: bool = False, filtered_groups: bool = False, reviewer_actions: bool = False,
    native_read_concurrency: int | None = None,
    native_read_burst_limit: int | None = None,
    native_read_pacing_seconds: float | None = None,
    github_snapshot_batches: bool = False,
    stale_pending_cooldown_seconds: int | None = None,
    stale_reminders_storage: bool = False,
    passive_status: bool = False,
) -> None:
    """Qualify executing source APIs, without native/provider/credential calls."""
    if native_read_concurrency is not None and (
        type(native_read_concurrency) is not int or not 1 <= native_read_concurrency <= 4
    ):
        raise ValueError("native_read_concurrency must be an integer from 1 to 4")
    if native_read_burst_limit is not None and (
        type(native_read_burst_limit) is not int or not 1 <= native_read_burst_limit <= 32
    ):
        raise ValueError("native_read_burst_limit must be an integer from 1 to 32")
    if native_read_pacing_seconds is not None and (
        isinstance(native_read_pacing_seconds, bool)
        or not isinstance(native_read_pacing_seconds, (int, float))
        or not math.isfinite(float(native_read_pacing_seconds))
        or not 0.0 <= float(native_read_pacing_seconds) <= 10.0
    ):
        raise ValueError("native_read_pacing_seconds must be a finite number from 0 to 10")
    if stale_pending_cooldown_seconds is not None and (
        type(stale_pending_cooldown_seconds) is not int
        or not 60 <= stale_pending_cooldown_seconds <= 86_400
        or not github_snapshot_batches
    ):
        raise ValueError("stale_pending_cooldown_seconds requires github_snapshot_batches and 60..86400")
    try:
        if type(filtered_groups) is not bool or (filtered_groups and not filtered):
            raise ValueError
        if type(github_snapshot_batches) is not bool or type(stale_reminders_storage) is not bool or (
            filtered and (
                reviewer_actions or github_snapshot_batches or stale_reminders_storage
                or native_read_burst_limit is not None or native_read_pacing_seconds is not None
            )
        ):
            raise ValueError
        if stale_reminders_storage and not reviewer_actions:
            raise ValueError
        if filtered:
            from agent_pull_requests.filtered_subscriptions import contract as filtered_contract
            declared_storage = (
                filtered_contract(native_groups=True).get("storage")
                if filtered_groups else filtered_contract().get("storage")
            )
            expected_storage = "repository_cache_version:4" if filtered_groups else "repository_cache_version:3"
        else:
            from agent_pull_requests.repository_subscriptions import contract as repo_contract
            declared_storage = repo_contract().get("storage")
            expected_storage = "repository_cache_version:2"
        from agent_pull_requests.watch_service import WatchService
        from fleet_manager.local_service_handler import LocalServiceRequest
        signature = inspect.signature(WatchService)
        if declared_storage != expected_storage or (
            "local_socket" not in signature.parameters
            or "response_limit" not in inspect.signature(LocalServiceRequest).parameters
        ):
            raise ValueError
        if passive_status:
            parameter = signature.parameters.get("passive_status")
            if parameter is None or parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
                raise ValueError
        if filtered_groups:
            from agent_pull_requests.watch_replay_store import ReplayStore
            if "repository_filtered_groups" not in inspect.signature(ReplayStore).parameters:
                raise ValueError
        if (
            native_read_concurrency is not None
            or native_read_burst_limit is not None
            or native_read_pacing_seconds is not None
        ):
            from agent_pull_requests.watch_observer import ReplayObserver
            for name, supplied in (
                ("native_read_concurrency", native_read_concurrency is not None),
                ("native_read_burst_limit", native_read_burst_limit is not None),
                ("native_read_pacing_seconds", native_read_pacing_seconds is not None),
            ):
                if not supplied:
                    continue
                for factory in (WatchService, ReplayObserver):
                    parameter = inspect.signature(factory).parameters.get(name)
                    if parameter is None or parameter.kind not in {
                        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
                    }:
                        raise ValueError
        if reviewer_actions:
            from agent_pull_requests.repository_subscriptions import contract as reviewer_contract
            capability = reviewer_contract(reviewer_actions=True).get("reviewer_actions")
            if not isinstance(capability, dict) or (
                capability.get("protocol") != "agent-pull-requests.reviewer-actions/v1"
                or capability.get("page_cursor") != "projection-sha256"
            ):
                raise ValueError
        if stale_reminders_storage:
            from agent_pull_requests.watch_replay_store import ReplayStore
            from agent_pull_requests.repository_stale_reminders import adopt as adopt_stale, retire as retire_stale
            if (
                not callable(adopt_stale) or not callable(retire_stale)
                or "repository_stale_reminders" not in inspect.signature(ReplayStore).parameters
                or "stale_reminders" not in inspect.signature(WatchService).parameters
            ):
                raise ValueError
        if github_snapshot_batches:
            from agent_pull_requests.watch_observer import NativeObservationBinding
            from agent_pull_requests.watch_replay_store import ReplayStore
            from agent_pull_requests.snapshot_batch_state import PROTOCOL, BatchAdmission, adopt
            if PROTOCOL != "agent-worktrees.pr-snapshot-batch/v1" or not callable(adopt) or (
                not callable(BatchAdmission.begin) or not callable(BatchAdmission.finish)
                or "snapshot_batch" not in inspect.signature(NativeObservationBinding).parameters
                or "github_snapshot_batches" not in inspect.signature(ReplayStore).parameters
            ):
                raise ValueError
            if stale_pending_cooldown_seconds is not None:
                from agent_pull_requests.snapshot_batch_recovery import recover_stale_pending
                if (
                    not callable(recover_stale_pending)
                    or "stale_pending_cooldown_seconds" not in inspect.signature(ReplayStore).parameters
                ):
                    raise ValueError
    except (ImportError, AttributeError, TypeError, ValueError):
        raise ValueError("selected local repository core/SDK unsupported") from None


@dataclass(frozen=True)
class LocalHostConfig:
    root: Path
    namespace: str
    repositories: RepositoryConfig
    interval: int = 30
    operation_seconds: int = 60
    drain_timeout: int = 60
    workspaces: None = None
    reports: None = None
    filtered: bool = False
    filtered_groups: bool = False
    reviewer_actions: bool = False
    stale_reminders_storage: bool = False
    native_read_concurrency: int | None = None
    native_read_burst_limit: int | None = None
    native_read_pacing_seconds: float | None = None
    github_snapshot_batches: bool = False
    stale_pending_cooldown_seconds: int | None = None
    http_master: HttpMasterHostConfig | None = None
    passive_status: bool = False

    @property
    def bindings(self) -> tuple[WatchScopeBinding, ...]:
        return self.repositories.bindings

    @property
    def observations(self) -> tuple[NativeObservationBinding, ...]:
        return self.repositories.observations

    @property
    def status_path(self) -> Path:
        return self.root / "service-status.json"

    def store(self) -> ReplayStore:
        from agent_pull_requests.watch_replay_store import ReplayStore
        options: _CoreSelection = {}
        if self.passive_status:
            options["passive_status"] = True
        if self.native_read_concurrency is not None:
            options["native_read_concurrency"] = self.native_read_concurrency
        if self.native_read_burst_limit is not None:
            options["native_read_burst_limit"] = self.native_read_burst_limit
        if self.native_read_pacing_seconds is not None:
            options["native_read_pacing_seconds"] = self.native_read_pacing_seconds
        if self.stale_reminders_storage:
            options["stale_reminders_storage"] = True
        if self.github_snapshot_batches:
            options["github_snapshot_batches"] = True
        if self.stale_pending_cooldown_seconds is not None:
            options["stale_pending_cooldown_seconds"] = self.stale_pending_cooldown_seconds
        core(
            filtered=self.filtered, filtered_groups=self.filtered_groups,
            reviewer_actions=self.reviewer_actions,
            **options,
        )
        self._private_root()
        if self.filtered:
            filtered_options: dict[str, Any] = (
                {"repository_filtered_groups": True} if self.filtered_groups else {}
            )
            return ReplayStore(
                self.root, self.namespace, repository_cache=True, repository_continuing=True,
                repository_filtered=True,
                **filtered_options,
            )
        selected: _ActivitySelection = {"repository_activity": True} if self.reviewer_actions else {}
        if self.stale_reminders_storage:
            selected["repository_stale_reminders"] = True
        if self.github_snapshot_batches:
            selected["github_snapshot_batches"] = True
        if self.stale_pending_cooldown_seconds is not None:
            selected["stale_pending_cooldown_seconds"] = self.stale_pending_cooldown_seconds
        return ReplayStore(
            self.root, self.namespace, repository_cache=True, repository_continuing=True,
            **selected,
        )

    def _private_root(self) -> None:
        try:
            info = self.root.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or (
            info.st_uid != int(getattr(os, "getuid", lambda: -1)())
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("local repository root must be private and owned by the serving user")

    def provision(self) -> None:
        """Create only fresh selected state; no adoption/migration or provider probing."""
        store = self.store()
        if self.root.is_symlink() or self.root.exists() and any(self.root.iterdir()):
            raise ValueError("local repository profile requires a fresh dedicated state root")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._private_root()
        store.provision()

    @classmethod
    def parse(cls, raw: object) -> LocalHostConfig:
        value = _fields(raw, {
            "schema", "version", "profile", "root", "namespace", "repository_cache",
        }, {"interval", "operation_seconds", "drain_timeout", "reviewer_actions",
            "stale_reminders_storage",
            "native_read_concurrency", "native_read_burst_limit", "native_read_pacing_seconds",
            "github_snapshot_batches",
            "stale_pending_cooldown_seconds", "http_master", "passive_status"})
        filtered_v1 = (value["version"], value["profile"]) == (3, "repository-filtered/v1")
        filtered_v2 = (value["version"], value["profile"]) == (4, "repository-filtered/v2")
        filtered = filtered_v1 or filtered_v2
        if value["schema"] != "agent-pull-requests.service" or type(value["version"]) is not int or (
            not filtered and (value["version"], value["profile"]) != (2, "repository-local/v1")
        ):
            raise ValueError("unsupported local host profile")
        passive_status = value.get("passive_status", False)
        if type(passive_status) is not bool or passive_status and filtered:
            raise ValueError("passive_status requires an explicit unfiltered repository-local/v1 selection")
        reviewer_actions = value.get("reviewer_actions", False)
        stale_storage = value.get("stale_reminders_storage", False)
        batches = value.get("github_snapshot_batches", False)
        if type(batches) is not bool:
            raise ValueError("explicit snapshot batch owner selection required")
        if type(reviewer_actions) is not bool:
            raise ValueError("explicit reviewer-action selection required")
        if type(stale_storage) is not bool:
            raise ValueError("explicit stale_reminders_storage owner selection required")
        if stale_storage and not reviewer_actions:
            raise ValueError("stale_reminders_storage requires reviewer_actions (repository activity storage)")
        concurrency = value.get("native_read_concurrency")
        if "native_read_concurrency" in value and (
            type(concurrency) is not int or not 1 <= concurrency <= 4
        ):
            raise ValueError("native_read_concurrency must be an integer from 1 to 4")
        burst_limit = value.get("native_read_burst_limit")
        if "native_read_burst_limit" in value and (
            type(burst_limit) is not int or not 1 <= burst_limit <= 32
        ):
            raise ValueError("native_read_burst_limit must be an integer from 1 to 32")
        pacing_raw = value.get("native_read_pacing_seconds")
        pacing: float | None = None
        if "native_read_pacing_seconds" in value:
            if (
                isinstance(pacing_raw, bool)
                or not isinstance(pacing_raw, (int, float))
                or not math.isfinite(float(pacing_raw))
                or not 0.0 <= float(pacing_raw) <= 10.0
            ):
                raise ValueError("native_read_pacing_seconds must be a finite number from 0 to 10")
            pacing = float(pacing_raw)
        if filtered and (burst_limit is not None or pacing is not None):
            raise ValueError("native_read_burst_limit and native_read_pacing_seconds require repository-local/v1")
        stale_cooldown = value.get("stale_pending_cooldown_seconds")
        if "stale_pending_cooldown_seconds" in value and (
            type(stale_cooldown) is not int or not 60 <= stale_cooldown <= 86_400 or not batches
        ):
            raise ValueError(
                "stale_pending_cooldown_seconds must be an integer from 60 to 86400 "
                "with github_snapshot_batches enabled"
            )
        options: _CoreSelection = {}
        if passive_status:
            options["passive_status"] = True
        if concurrency is not None:
            options["native_read_concurrency"] = concurrency
        if burst_limit is not None:
            options["native_read_burst_limit"] = burst_limit
        if pacing is not None:
            options["native_read_pacing_seconds"] = pacing
        if stale_storage:
            options["stale_reminders_storage"] = True
        if batches:
            options["github_snapshot_batches"] = True
        if stale_cooldown is not None:
            options["stale_pending_cooldown_seconds"] = stale_cooldown
        core(
            filtered=filtered, filtered_groups=filtered_v2,
            reviewer_actions=reviewer_actions,
            **options,
        )
        from .repository_config import RepositoryConfig
        root = _path(value["root"])
        repositories = RepositoryConfig.parse(
            value["repository_cache"], value["namespace"], root, filtered=filtered,
        )
        raw_http_master = value.get("http_master")
        http_master: HttpMasterHostConfig | None = None
        if raw_http_master is not None:
            if filtered:
                raise ValueError("http_master requires repository-local/v1")
            http_master = HttpMasterHostConfig.parse(
                raw_http_master,
                available_targets=tuple(target for target, _ in repositories.identities),
                bound_targets=frozenset(b.target for b in repositories.bindings),
            )
        config = cls(
            root, value["namespace"], repositories,
            _seconds(value.get("interval", 30)), _seconds(value.get("operation_seconds", 60)),
            _seconds(value.get("drain_timeout", 60)),
            filtered=filtered, filtered_groups=filtered_v2,
            reviewer_actions=reviewer_actions,
            stale_reminders_storage=stale_storage,
            native_read_concurrency=concurrency,
            native_read_burst_limit=burst_limit,
            native_read_pacing_seconds=pacing,
            github_snapshot_batches=batches,
            stale_pending_cooldown_seconds=stale_cooldown,
            http_master=http_master,
            passive_status=passive_status,
        )
        if config.repositories.stale_reminders and not stale_storage:
            raise ValueError("per-repository stale_reminders requires top-level stale_reminders_storage: true")
        if not batches and any(
            getattr(binding, name, None) is not None
            for binding in config.observations for name in ("snapshot_batch", "inventory_query")
        ):
            raise ValueError("query profile selection requires its durable owner")
        store = config.store()
        from single_instance_lease import SingleInstance
        from .readiness import PASSIVE_STATUS_NAME
        writer = SingleInstance(config.root, service="agent-pull-requests-watch")
        sock_name = config.repositories.socket_path.name
        is_reserved_archive = (
            sock_name == "snapshot-query-recoveries.json"
            or (sock_name.startswith("snapshot-query-recoveries.") and sock_name.endswith(".json"))
        )
        if config.repositories.socket_path in {
            config.status_path, store.path, store._lock().path,
            config.root / PASSIVE_STATUS_NAME,
            config.root / "watch-subscriptions.json",
            config.root / "stale-reminders.json",
            writer.lock_path,
        } or (
            config.repositories.socket_path.parent == config.root
            and is_reserved_archive
        ):
            raise ValueError("local repository socket collides with readiness or storage ownership")
        return config


def load_service_config(path: Path) -> HostConfig | LocalHostConfig:
    """Preserve the legacy loader while selecting the explicit optional local profile."""
    from agent_pull_requests.watch_replay_store import json_object
    with _path(str(path)).open("rb") as stream:
        raw = stream.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("host configuration exceeds its byte budget")
    value: dict[str, Any] = json_object(raw)
    if "profile" in value:
        return LocalHostConfig.parse(value)
    return load_config(path)
