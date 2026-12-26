"""Exact checkout, claim and opening-event evidence for source recovery."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .create_attribution import source_comments
from .repo_config import (
    ResolvedRepoConfig,
    _find_git_root,
    _read_git_origin_url,
    parse_remote_slug_and_protocol,
)
from .standalone_worktree import (
    _normalized_pr_entries,
    find_local_worktree_record,
)

SHA = re.compile(r"(?!0{40}$)[0-9a-f]{40}")
FIELD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
_EVENT_LIMIT = 2 * 1024 * 1024


class RecoveryRefusal(ValueError):
    """A bounded diagnostic safe to show without raw provider or peer output."""


def mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _event_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate event field")
        result[key] = value
    return result


def sha(value: object) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise RecoveryRefusal("Missing or invalid complete commit ID")
    return value


def require_missing_source(body: str) -> None:
    try:
        markers = source_comments(body)
    except ValueError:
        raise RecoveryRefusal("Description has malformed or non-standalone source attribution") from None
    if markers:
        raise RecoveryRefusal("Description already contains source attribution")


def url_key(value: object) -> tuple[str, str, str]:
    if not isinstance(value, str):
        return "", "", ""
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return "", "", ""
    parts = parsed.path.rstrip("/").rsplit("/", 4)
    if len(parts) != 5 or parts[3] != "pulls":
        return "", "", ""
    mount, owner, name, kind, number = parts
    return parsed.scheme, parsed.netloc.casefold(), "/".join((mount, owner.casefold(), name.casefold(), kind, number))


def _gitea_endpoint(value: str) -> tuple[str, str, str]:
    url = urlsplit(value)
    return url.scheme.casefold(), url.netloc.casefold(), url.path.rstrip("/")


def target_url(config: ResolvedRepoConfig, repo: str, number: int) -> str:
    return f"{config.api_base.rstrip('/')}/{repo}/pulls/{number}"


def source_record(
    cwd: Path, worktree: str, config: ResolvedRepoConfig,
) -> tuple[Path, Path, dict[str, Any]]:
    root = _find_git_root(cwd)
    found = find_local_worktree_record(cwd, project=config.project, require_unique=True)
    if root is None or found is None:
        raise RecoveryRefusal("Run recovery in the exact managed source worktree")
    record_path, record = found
    raw_path, raw_id = record.get("worktree_path"), record.get("worktree_id") or record.get("id")
    if (
        not FIELD.fullmatch(worktree) or raw_id != worktree
        or not isinstance(raw_path, str) or not Path(raw_path).is_absolute()
        or Path(raw_path).resolve() != root or record.get("repo") != config.project
    ):
        raise RecoveryRefusal("Selected worktree does not match the managed checkout and project")
    host = urlsplit(config.api_base).hostname
    slug, protocol, api = parse_remote_slug_and_protocol(
        _read_git_origin_url(root), gitea_hosts=frozenset({host}) if host else frozenset(),
    )
    if (
        protocol != "gitea" or not slug or slug.casefold() != config.repo.casefold()
        or _gitea_endpoint(api) != _gitea_endpoint(config.api_base)
    ):
        raise RecoveryRefusal("Source checkout is not bound to the selected forge repository")
    return root, record_path, record


def _read_receipt(path: Path) -> tuple[dict[str, Any], str]:
    if not path.is_absolute() or not path.is_file():
        raise RecoveryRefusal("Opening evidence must be an absolute regular file")
    try:
        with path.open("rb") as stream:
            raw = stream.read(_EVENT_LIMIT + 1)
        if len(raw) > _EVENT_LIMIT:
            raise ValueError
        receipt = mapping(json.loads(raw, object_pairs_hook=_event_object))
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise RecoveryRefusal("Cannot read the retained opening evidence") from None
    return receipt, hashlib.sha256(raw).hexdigest()


def opening_event_proof(
    event_path: Path, live: dict[str, Any], repo_id: int,
) -> tuple[str, str]:
    event, digest = _read_receipt(event_path)
    opened = mapping(event.get("pull_request"))
    opened_head = mapping(opened.get("head"))
    live_head = mapping(live.get("head"))
    if (
        event.get("action") != "opened" or event.get("number") != live.get("number")
        or mapping(event.get("repository")).get("id") != repo_id
        or opened.get("id") != live.get("id") or opened.get("number") != live.get("number")
        or url_key(opened.get("html_url")) != url_key(live.get("html_url"))
        or opened.get("created_at") != live.get("created_at")
        or mapping(opened.get("user")).get("id") != mapping(live.get("user")).get("id")
        or mapping(mapping(opened.get("base")).get("repo")).get("id") != repo_id
        or mapping(opened_head.get("repo")).get("id") != repo_id
        or opened_head.get("ref") != live_head.get("ref")
    ):
        raise RecoveryRefusal("Retained opening event does not match this PR's identity")
    original_body = opened.get("body")
    if not isinstance(original_body, str):
        raise RecoveryRefusal("Opening event does not show a description without source attribution")
    require_missing_source(original_body)
    return sha(opened_head.get("sha")), digest


def _original_create_proof(
    path: Path, record: dict[str, Any], *, repo: str, number: int, branch: object, url: str,
) -> tuple[str, str]:
    receipt, digest = _read_receipt(path)
    if (
        receipt.get("success") is not True or receipt.get("pr_opened") is not True
        or receipt.get("pr_existing") not in (False, None)
        or receipt.get("dry_run") not in (False, None)
        or receipt.get("pr_head_observation_error") or receipt.get("pr_open_error")
        or receipt.get("provider") != "gitea" or str(receipt.get("repo")).casefold() != repo.casefold()
        or receipt.get("worktree_id") != (record.get("worktree_id") or record.get("id"))
        or receipt.get("number") != number or receipt.get("branch") != branch
        or url_key(receipt.get("url")) != url_key(url)
    ):
        raise RecoveryRefusal("Retained Worktrees creation result does not prove the original open")
    return sha(receipt.get("head_sha")), digest


def prove(
    record: dict[str, Any], live: dict[str, Any], *, repo: str, number: int, repo_id: int,
    url: str, event_path: Path | None, creation_path: Path | None,
    ledger_proof: tuple[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return original head, evidence kind, and fingerprint; never use the live tip."""
    expected_url = url_key(url)
    branch = mapping(live.get("head")).get("ref")
    entries = [
        item for item in _normalized_pr_entries(record, default_repo=repo)
        if item.get("number") == number and str(item.get("repo")).casefold() == repo.casefold()
    ]
    if len(entries) != 1:
        raise RecoveryRefusal("Worktree lacks a unique tracked association with this PR")
    entry = entries[0]
    if (
        entry.get("state") != "open" or entry.get("provider") not in (None, "", "gitea")
        or entry.get("branch") != branch or url_key(entry.get("url")) != expected_url
    ):
        raise RecoveryRefusal("Tracked PR association does not match the open source branch")
    claim = record.get("resources")
    exact_claims = [
        item for item in claim if isinstance(item, dict) and url_key(item.get("ref")) == expected_url
    ] if isinstance(claim, list) else []
    creation = mapping(entry.get("creation"))
    if any(not isinstance(key, str) or not isinstance(value, str) for key, value in creation.items()):
        raise RecoveryRefusal("Worktree creation evidence has an invalid format")
    if any(key.startswith("opening_") for key in creation):
        if creation.get("opening_policy") != "plaintext" or creation.get("opening_marker_state") not in ("absent", "unknown"):
            raise RecoveryRefusal("Original creation acknowledged a source marker or has inconsistent marker evidence")
        if (
            creation.get("opening_number") != str(number)
            or url_key(creation.get("opening_url")) != expected_url
        ):
            raise RecoveryRefusal("Worktree creation receipt is bound to another PR")
    observed_head = sha(creation["opening_observed_head"]) if "opening_observed_head" in creation else None
    stored_head = creation.get("unattributed_opening_head")
    candidates: list[tuple[str, str, str]] = []
    if stored_head is not None:
        if (
            creation.get("opening_number") != str(number) or creation.get("opening_policy") != "plaintext"
            or creation.get("opening_marker_state") != "absent"
            or url_key(creation.get("opening_url")) != expected_url
        ):
            raise RecoveryRefusal("Worktree creation receipt is bound to another PR")
        head = sha(stored_head)
        if observed_head is not None and head != observed_head:
            raise RecoveryRefusal("Original opening head is ambiguous; current head is not evidence")
        fingerprint = hashlib.sha256(f"{url}\n{head}".encode()).hexdigest()
        candidates.append((head, "worktrees-creation", fingerprint))
    if (
        len(exact_claims) != 1 or exact_claims[0].get("kind") != "pr"
        or exact_claims[0].get("state", "active") != "active"
        or exact_claims[0].get("metadata_opaque", False) is not False
        or not isinstance(exact_claims[0].get("claim_nonce", ""), str)
    ):
        raise RecoveryRefusal("Worktree lacks a unique active PR claim")
    mode = entry.get("attribution_mode")
    if mode != "true" or entry.get("attribution_explicit") is not True:
        raise RecoveryRefusal("The PR's frozen attribution policy does not allow plaintext recovery")
    if event_path is not None:
        head, fingerprint = opening_event_proof(event_path, live, repo_id)
        if observed_head is not None and head != observed_head:
            raise RecoveryRefusal("Original opening head is ambiguous; current head is not evidence")
        candidates.append((head, "retained-opened-event", fingerprint))
    if not candidates:
        raise RecoveryRefusal("Original opening evidence does not establish that the marker was absent")
    if ledger_proof is not None:
        head, fingerprint = ledger_proof
        if observed_head is not None and head != observed_head:
            raise RecoveryRefusal("Original opening head is ambiguous; current head is not evidence")
        candidates.insert(0, (head, "completed-create-ledger", fingerprint))
    if creation_path is not None:
        head, fingerprint = _original_create_proof(
            creation_path, record, repo=repo, number=number, branch=branch, url=url,
        )
        candidates.append((head, "retained-worktrees-create", fingerprint))
    if len({item[0] for item in candidates}) != 1:
        raise RecoveryRefusal("Original opening head is ambiguous; current head is not evidence")
    provenance = hashlib.sha256(
        json.dumps({
            "opening_evidence": candidates,
            "creation": creation,
            "attribution": [mode, entry["attribution_explicit"], str(entry.get("pr_id", ""))],
            "owner": [str(record.get(key, "")) for key in (
                "repo", "worktree_id", "id", "worktree_path", "branch", "creation_nonce",
                "machine", "platform", "execution_machine",
            )],
            "claim": [exact_claims[0].get("claim_nonce", ""), str(exact_claims[0].get("created_at", ""))],
        }, sort_keys=True, separators=(",", ":")).encode(),
    ).hexdigest()
    return candidates[0][0], candidates[0][1], provenance
