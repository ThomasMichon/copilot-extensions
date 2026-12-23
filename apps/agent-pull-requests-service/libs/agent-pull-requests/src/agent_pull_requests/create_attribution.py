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
from .protocol_github import github_endpoints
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


def source_comments(body: str) -> list[str]:
    """Only standalone HTML comments count, not quoted or literal examples."""
    from marko.block import HTMLBlock, Quote
    from marko.element import Element
    from marko.inline import InlineHTML
    from marko.parser import Parser

    markers: list[str] = []
    pending: list[tuple[Element, bool]] = [(node, True) for node in reversed(Parser().parse(body).children)]
    while pending:
        node, standalone = pending.pop()
        if isinstance(node, Quote):
            continue
        if isinstance(node, HTMLBlock):
            text = node.body.strip()
        elif isinstance(node, InlineHTML):
            text = str(node.children)
            standalone = False
        else:
            children: object = getattr(node, "children", ())
            if isinstance(children, (list, tuple)):
                pending.extend((child, False) for child in reversed(children) if isinstance(child, Element))
            continue
        if re.search(r"<!--\s*agent-worktrees:source\b", text):
            if not standalone or not re.fullmatch(r"<!--\s*agent-worktrees:source\s+[^<>\r\n]+-->", text):
                raise ValueError("expected a standalone source attribution comment")
            markers.append(text)
    return markers


def append_source_comment(body: str, marker: str) -> str:
    composed = f"{body.rstrip()}\n\n{marker}\n" if body.strip() else f"{marker}\n"
    if source_comments(composed) != [marker]:
        raise ValueError("description must expose one standalone source comment; close any open literal")
    return composed


def attributed_body(
    args: argparse.Namespace, config: ResolvedRepoConfig, *, cwd: Path,
    worktree_id: str | None, head: str, body: str, existing: dict[str, Any] | None,
    peer_prefix: Callable[[], list[str]] | None, driver: PRProtocolDriver,
) -> str:
    mode = config.source_attribution
    if mode is False or (mode == "codename" and (
        not worktree_id or not head or getattr(args, "no_attribution", False)
    )):
        if any(not _PUBLIC.fullmatch(marker) for marker in source_comments(body)):
            raise ValueError("cannot publish supplied private source attribution")
        return body
    if mode is not True and mode != "codename":
        raise ValueError("unsupported pr.source_attribution policy")
    if not worktree_id or not head or getattr(args, "no_attribution", False):
        raise ValueError("source attribution requires a managed checkout; use --worktrees-command for delegated creation")

    root = _find_git_root(cwd)
    found = find_local_worktree_record(cwd, project=config.project or None, require_unique=True)
    if found is None:
        raise ValueError("cannot uniquely confirm the managed source root for PR attribution")
    record_path, record = found
    recorded = record.get("worktree_path")
    recorded_id = record.get("worktree_id") or record.get("id") or record_path.stem
    if (root is None or not isinstance(recorded, str) or not Path(recorded).is_absolute()
            or Path(recorded).resolve() != root
            or not isinstance(recorded_id, str) or recorded_id.strip() != worktree_id):
        raise ValueError("cannot confirm the managed source root for PR attribution")
    if mode is True:
        # A provider override or a same-slug checkout on another host is not
        # permission to send a private marker there.
        host = urlsplit(config.api_base).hostname
        hosts = frozenset({host}) if host and config.protocol == "gitea" else frozenset()
        slug, protocol, api = parse_remote_slug_and_protocol(_read_git_origin_url(root), gitea_hosts=hosts)
        if config.protocol == "github" and protocol in (None, "github"):
            matches = github_endpoints(api)[0] == github_endpoints(config.api_base)[0]
        else:
            matches = protocol == config.protocol and canonical_provider_authority(
                config.protocol, api,
            ) == canonical_provider_authority(config.protocol, config.api_base)
        # A settings layer describes where policy came from, not which repository matched.
        if (config.source == "inferred"
                or not config.project or not slug or slug.casefold() != config.repo.casefold()
                or not matches):
            raise ValueError("private attribution needs a matching registered destination; use --worktrees-command")
        private = getattr(driver, "is_private_repository", None)
        if private is None or private(config.repo, config=config) is not True:
            raise ValueError("private attribution needs affirmative destination visibility; use --worktrees-command")

    if existing is not None:
        # The opening head is immutable; do not restamp an existing PR as a new creation.
        if mode is True:
            markers = source_comments(str(existing.get("body") or ""))
            original = _RAW.fullmatch(markers[0]) if len(markers) == 1 else None
            if not original or original[1] != worktree_id:
                raise ValueError("existing PR needs its original source attribution reconciled before reuse")
        return body

    if source_comments(body):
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
    return append_source_comment(body, marker)
