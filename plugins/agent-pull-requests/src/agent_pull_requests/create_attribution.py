"""Bind a native create to metadata prepared by the managed source owner."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .native_command import run_observation_command
from .protocol_base import PRProtocolDriver
from .repo_config import ResolvedRepoConfig, _find_git_root, _read_git_origin_url, parse_remote_slug_and_protocol
from .standalone_worktree import canonical_provider_authority, find_local_worktree_record
from .worktree_author import resolve_worktrees_prefix

_RAW = re.compile(
    r"<!-- agent-worktrees:source worktree=([A-Za-z0-9._-]+)"
    r"(?: agent_worktree=[A-Za-z0-9._-]+)? machine=[A-Za-z0-9._-]+"
    r"(?: session=[A-Za-z0-9._-]+)? head=([0-9a-f]{40}) -->"
)
_PUBLIC = re.compile(
    r"<!-- agent-worktrees:source codename=[a-z0-9-]+"
    r"(?: root=[a-z0-9-]+)?(?: enc=[A-Za-z0-9+/=_-]+)? -->"
)


def attributed_body(
    args: argparse.Namespace, config: ResolvedRepoConfig, *, cwd: Path,
    worktree_id: str | None, head: str, body: str, existing: dict[str, Any] | None,
    peer_prefix: Callable[[], list[str]] | None, driver: PRProtocolDriver,
) -> str:
    mode = config.source_attribution
    if mode is False:
        return body
    if mode == "codename" and (not worktree_id or not head or getattr(args, "no_attribution", False)):
        return body
    if mode is not True and mode != "codename":
        raise ValueError("unsupported pr.source_attribution policy")
    if not worktree_id or not head or getattr(args, "no_attribution", False):
        raise ValueError("source attribution requires a managed checkout; use --worktrees-command for delegated creation")

    root = _find_git_root(cwd)
    found = find_local_worktree_record(cwd, project=config.project or None)
    recorded = found[1].get("worktree_path") if found else None
    if (root is None or not isinstance(recorded, str) or not Path(recorded).is_absolute()
            or Path(recorded).resolve() != root):
        raise ValueError("cannot confirm the managed source root for PR attribution")
    if mode is True:
        # A provider override or a same-slug checkout on another host is not
        # permission to send a private marker there.
        host = urlsplit(config.api_base).hostname
        hosts = frozenset({host}) if host and config.protocol == "gitea" else frozenset()
        slug, protocol, api = parse_remote_slug_and_protocol(_read_git_origin_url(root), gitea_hosts=hosts)
        if (config.source not in {"project", "inrepo-committed", "global"}
                or not config.project or not slug or slug.casefold() != config.repo.casefold()
                or protocol != config.protocol
                or canonical_provider_authority(protocol, api)
                != canonical_provider_authority(config.protocol, config.api_base)):
            raise ValueError("private attribution needs a matching registered destination; use --worktrees-command")
        private = getattr(driver, "is_private_repository", None)
        if private is None or private(config.repo, config=config) is not True:
            raise ValueError("private attribution needs affirmative destination visibility; use --worktrees-command")

    if existing is not None:
        # The opening head is immutable; do not restamp an existing PR as a new creation.
        if mode is True:
            published = str(existing.get("body") or "")
            markers = [match for line in published.splitlines() if (match := _RAW.fullmatch(line))]
            if (len(markers) != 1 or markers[0][1] != worktree_id
                    or len(re.findall(r"<!--\s*agent-worktrees:source\b", published)) != 1):
                raise ValueError("existing PR needs its original source attribution reconciled before reuse")
        return body

    if re.search(r"<!--\s*agent-worktrees:source\b", body):
        raise ValueError("omit the source marker; the managed source owner supplies it")
    prefix = resolve_worktrees_prefix(args, prefix_factory=peer_prefix, include_project=False)
    if config.project:
        prefix.extend(["--project", config.project])
    try:
        result = run_observation_command([*prefix, "attribution-prepare", "--json"], cwd=root, timeout=30)
        prepared = json.loads(result.stdout) if result.returncode == 0 else None
    except (subprocess.SubprocessError, ValueError, OSError) as exc:
        raise ValueError("unable to prepare source attribution; no PR was published") from exc
    if (not isinstance(prepared, dict) or type(prepared.get("version")) is not int
            or prepared["version"] != 1 or prepared.get("attributed") is not True):
        raise ValueError("source owner did not confirm attribution; use --worktrees-command")
    marker = prepared.get("marker")
    if not isinstance(marker, str):
        raise ValueError("missing source attribution marker")
    if mode is True:
        match = _RAW.fullmatch(marker)
        if not match or match.groups() != (worktree_id, head):
            raise ValueError("source marker does not match the publishing worktree and head")
    elif not _PUBLIC.fullmatch(marker):
        raise ValueError("source owner did not supply a public codename marker")
    return f"{body.rstrip()}\n\n{marker}\n" if body.strip() else f"{marker}\n"
