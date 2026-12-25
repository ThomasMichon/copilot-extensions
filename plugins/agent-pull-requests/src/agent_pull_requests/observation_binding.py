"""Trusted native PR observation binding configuration."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .repository_contract import RepositoryIdentity
from .read_allowance import ReadAllowanceConfig
from .watch_provider import command_path
from .watch_replay import ConsumerScope


@dataclass(frozen=True)
class NativeObservationBinding:
    """Trusted deployment configuration; labels do not establish authorization."""

    account: str
    repo: str
    command: str
    prefix: tuple[str, ...] | None = None
    credential_command: tuple[str, ...] | None = None
    repository_identity: RepositoryIdentity | None = None
    inventory_config: str | None = None
    snapshot_batch: str | None = None
    inventory_query: str | None = None
    population_filter: object | None = None
    pulls_views: tuple[str, ...] = ()
    read_allowance: ReadAllowanceConfig | None = None

    def __post_init__(self) -> None:
        ConsumerScope("observer", self.account, self.repo)
        command_path(self.command)
        if self.repository_identity is not None:
            if (
                type(self.repository_identity) is not RepositoryIdentity
                or self.repository_identity.key != self.account
                or self.repository_identity.repo != self.repo
                or self.credential_command is None
                or not isinstance(self.inventory_config, str)
                or not Path(self.inventory_config).is_absolute()
            ):
                raise ValueError("repository observation requires a full selected native read binding")
        elif self.inventory_config is not None:
            raise ValueError("inventory configuration requires repository observation selection")
        if self.read_allowance is not None and (
            type(self.read_allowance) is not ReadAllowanceConfig
            or self.repository_identity is None or self.repository_identity.provider not in ("github", "gitea")
        ):
            raise ValueError("read allowance requires an explicit GitHub/Gitea binding")
        if self.snapshot_batch is not None:
            from .snapshot_batch_state import PROTOCOL
            if (
                self.snapshot_batch != PROTOCOL or self.repository_identity is None
                or self.repository_identity.provider != "github"
                or self.repository_identity.endpoint not in ("https://github.com", "https://api.github.com")
            ):
                raise ValueError("snapshot batch selection requires the explicit GitHub.com binding")
        if self.inventory_query is not None:
            from .inventory_query_native import PROTOCOL as INVENTORY_PROTOCOL
            if (
                self.inventory_query != INVENTORY_PROTOCOL or self.repository_identity is None
                or self.repository_identity.provider != "github"
                or self.repository_identity.endpoint not in ("https://github.com", "https://api.github.com")
            ):
                raise ValueError("compact inventory requires the explicit GitHub.com binding")
        if self.pulls_views or self.population_filter is not None:
            from pr_filters import Expression
            from .population_inventory_observer import validate_population_filter, validate_pulls_views
            if (
                self.repository_identity is None or self.repository_identity.provider != "azure-devops"
                or self.snapshot_batch is not None or self.inventory_query is not None
                or not isinstance(self.population_filter, Expression)
            ):
                raise ValueError("population_filter requires an explicit Azure DevOps Expression binding")
            if self.pulls_views:
                validate_pulls_views(self.pulls_views)
            validate_population_filter(
                self.population_filter, self.repository_identity.repo,
                allow_unbounded_cover=bool(self.pulls_views),
            )
        for argv in (self.prefix, self.credential_command):
            if argv is not None:
                if (
                    not isinstance(argv, tuple) or not argv
                    or any(not isinstance(item, str) or not item or "\0" in item for item in argv)
                ):
                    raise ValueError("native observation argv must be immutable")
                command_path(argv[0])
        if self.read_allowance is not None and self.credential_command is not None:
            attributed = self.credential_command
            if attributed[-2:-1] != ("--read-class",):
                attributed = (*attributed, "--read-class", "reconcile")
            if len(attributed) > 64 or len(json.dumps(attributed).encode("utf-8")) > 16_384:
                raise ValueError("credential command has no room for read allowance attribution")

    @property
    def filter_revision(self) -> str | None:
        if self.population_filter is None:
            return None
        from pr_filters import Expression
        from .population_inventory_observer import effective_filter_revision
        return effective_filter_revision(cast(Expression, self.population_filter), self.pulls_views)
