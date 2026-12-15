"""Fail-closed validation of promoted footprints and refusal of raw source footprints."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import subprocess
import tempfile
import time
from typing import Any

from . import _promoted_footprint_lease as _lease

PIPELINE_STATE_PATH = ".github/release-pipeline-state.json"
PIPELINE_STATE_SCHEMA = "copilot-extensions.release-pipeline-state"
COVERAGE_BASELINES_DIR = ".github/coverage-baselines"
LOCAL_MANIFEST_NAME = "promoted-footprint.json"
LOCAL_MANIFEST_SCHEMA = "copilot-extensions.promoted-footprint"
LOCAL_MANIFEST_VERSION = 1
MAX_METADATA_BYTES = 1 << 20
OVERRIDE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"
OVERRIDE_FILE_NAME = "promoted-footprint-override.json"
OVERRIDE_SCHEMA = "copilot-extensions.promoted-footprint-override"
OVERRIDE_VERSION = 1
MAX_OVERRIDE_BYTES = 65536

_SHA40 = re.compile(r"[0-9a-f]{40}")
APP_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
REGISTERED_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MARKETPLACE_JSON_CANDIDATES = (
    ".github/plugin/marketplace.json",
    ".claude-plugin/marketplace.json",
)
_PLUGIN_JSON_CANDIDATES = (
    "plugin.json",
    ".github/plugin/plugin.json",
    ".claude-plugin/plugin.json",
)

_RAW_SOURCE_REFS = frozenset({
    "dev",
    "refs/heads/dev",
    "origin/dev",
    "refs/remotes/origin/dev",
})
_RAW_SOURCE_PREFIXES = (
    "refs/pull/",
    "pr/",
    "refs/heads/pr/",
    "origin/pr/",
    "refs/remotes/origin/pr/",
)


class PromotedFootprintError(ValueError):
    """Raised when an install-source is a raw source footprint or lacks promotion provenance."""


class _DeadlineExceeded(PromotedFootprintError):
    """Internal marker so deadline expiry is never swallowed by fallback checks."""


def _ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise PromotedFootprintError("Promoted footprint paths must not contain parent components")
    for candidate in reversed((path, *path.parents)):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintError(f"Promoted footprint must not use linked paths: {candidate}")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PromotedFootprintError(f"Duplicate promoted-footprint metadata field: {key}")
        result[key] = value
    return result


def _read_ordinary_json(path: Path, *, label: str) -> dict[str, Any]:
    _ordinary(path)
    try:
        metadata = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode):
            raise PromotedFootprintError(f"{label} must be an ordinary regular file: {path}")
        if metadata.st_size > MAX_METADATA_BYTES:
            raise PromotedFootprintError(f"{label} exceeds its 1 MiB metadata budget: {path}")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise PromotedFootprintError(f"{label} changed during validation: {path}")
            content = stream.read(MAX_METADATA_BYTES + 1)
    except FileNotFoundError as error:
        raise PromotedFootprintError(f"Missing {label}: {path}") from error
    if len(content) > MAX_METADATA_BYTES:
        raise PromotedFootprintError(f"{label} exceeds its 1 MiB metadata budget: {path}")
    try:
        parsed = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object_pairs)
    except (UnicodeError, ValueError) as error:
        raise PromotedFootprintError(f"Invalid {label}: {error}") from error
    if not isinstance(parsed, dict):
        raise PromotedFootprintError(f"{label} must be a JSON object")
    return parsed


def is_registered_repo_name(value: str) -> bool:
    """True when ``value`` is a bare registered repository name (not a URL or path)."""
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and ":" not in value
        and ".." not in value
        and REGISTERED_NAME_RE.fullmatch(value) is not None
    )


def validate_declared_reference(reference: str) -> str:
    """Refuse raw source footprint refspecs (dev or pull-request branches) fail-closed."""
    if (
        not isinstance(reference, str)
        or not reference
        or reference != reference.strip()
        or any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in reference)
        or reference.startswith(("-", "+"))
        or ":" in reference
    ):
        raise PromotedFootprintError("Invalid promoted-footprint reference")
    base = re.split(r"[~^@]", reference, maxsplit=1)[0]
    lowered = base.lower()
    if lowered in _RAW_SOURCE_REFS or lowered.startswith(_RAW_SOURCE_PREFIXES):
        raise PromotedFootprintError(
            f"Raw source footprint refspec {reference!r} is not a valid install-source; "
            "pin a promoted-footprint refspec or a registered local promoted-footprint folder"
        )
    return reference


def _validate_pipeline_state(state: dict[str, Any]) -> dict[str, Any]:
    if (
        state.get("schema") != PIPELINE_STATE_SCHEMA
        or type(state.get("version")) is not int
        or state["version"] != 1
    ):
        raise PromotedFootprintError("Unsupported release-pipeline promotion state")
    last = state.get("last_promotion")
    if (
        not isinstance(last, dict)
        or not isinstance(last.get("dev_head"), str)
        or _SHA40.fullmatch(last["dev_head"]) is None
        or not isinstance(last.get("main_before"), str)
        or _SHA40.fullmatch(last["main_before"]) is None
        or last.get("release_id") != last["dev_head"]
        or last.get("tag") != "promote-dev-" + last["dev_head"]
    ):
        raise PromotedFootprintError("Promotion state lacks valid last_promotion provenance")
    return state


def _validate_relative_path(value: Any, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or value.startswith(("/", "\\"))
        or "\\" in value
        or ":" in value
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or bool(PureWindowsPath(value).drive)
        or not PurePosixPath(value).parts
        or any(part in {".", ".."} for part in PurePosixPath(value).parts)
    ):
        raise PromotedFootprintError(f"Promoted-footprint manifest has an invalid {field}")
    return value


def _validate_relative_wheels_dir(wheels_dir: Any) -> str:
    return _validate_relative_path(wheels_dir, field="wheels_dir")


def validate_local_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate the schema of a ``promoted-footprint.json`` manifest."""
    if (
        manifest.get("schema") != LOCAL_MANIFEST_SCHEMA
        or type(manifest.get("version")) is not int
        or manifest["version"] != LOCAL_MANIFEST_VERSION
    ):
        raise PromotedFootprintError("Unsupported promoted-footprint manifest schema or version")
    kind = manifest.get("kind")
    if kind not in {"local-promotion", "promotion-snapshot"}:
        raise PromotedFootprintError("Unsupported promoted-footprint manifest kind")
    for field in ("source_commit", "source_tree"):
        value = manifest.get(field)
        if not isinstance(value, str) or _SHA40.fullmatch(value) is None:
            raise PromotedFootprintError(f"Promoted-footprint manifest requires a 40-char {field}")
    apps = manifest.get("apps")
    if (
        not isinstance(apps, list)
        or not 0 < len(apps) <= 64
        or any(not isinstance(app, str) or APP_NAME_RE.fullmatch(app) is None for app in apps)
        or len(set(apps)) != len(apps)
    ):
        raise PromotedFootprintError("Promoted-footprint manifest requires a bounded unique apps list")
    generation_dir = manifest.get("generation_dir")
    if generation_dir is not None:
        if kind != "local-promotion":
            raise PromotedFootprintError("Only local-promotion manifests may specify generation_dir")
        _validate_relative_path(generation_dir, field="generation_dir")
    wheels_dir = manifest.get("wheels_dir")
    if kind == "local-promotion":
        if wheels_dir is None:
            raise PromotedFootprintError("Local-promotion manifest requires a nonempty wheels_dir")
        _validate_relative_wheels_dir(wheels_dir)
    elif wheels_dir is not None:
        _validate_relative_wheels_dir(wheels_dir)
    for mp_field in ("marketplace_dir", "persistent_marketplace_dir"):
        if manifest.get(mp_field) is not None:
            _validate_relative_path(manifest[mp_field], field=mp_field)
    return manifest


def _remaining(deadline: float | None, cap: float = 30.0) -> float:
    if deadline is None:
        return cap
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise PromotedFootprintError("Promoted-footprint verification requires a finite deadline")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExceeded("Promoted-footprint verification deadline exceeded")
    return min(cap, remaining)


def _default_git(
    checkout: Path, *arguments: str, deadline: float | None = None, index: Path | None = None,
) -> str:
    timeout = _remaining(deadline)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            [
                "git", "--no-replace-objects",
                "-c", "core.fsmonitor=false",
                "-c", "core.longpaths=true",
                "-c", f"core.hooksPath={os.devnull}",
                "-c", "gc.auto=0",
                "-C", str(checkout), *arguments,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=timeout, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise PromotedFootprintError(f"Could not inspect Git commit provenance: {error}") from error
    _remaining(deadline)
    if result.returncode:
        detail = result.stderr.strip() or str(result.returncode)
        raise PromotedFootprintError(f"Could not inspect Git commit provenance: {detail}")
    return result.stdout


def _snapshot_content_tree(
    checkout: Path, commit: str, *, deadline: float | None = None,
) -> str:
    """Compute ``commit``'s Git tree excluding ``promoted-footprint.json`` using a disposable index."""
    _remaining(deadline)
    with tempfile.TemporaryDirectory(prefix="ce-pf-tree-") as temporary:
        index = Path(temporary) / "index"
        _default_git(checkout, "read-tree", commit, deadline=deadline, index=index)
        _default_git(
            checkout, "rm", "--cached", "-f", "-q", "--ignore-unmatch", LOCAL_MANIFEST_NAME,
            deadline=deadline, index=index,
        )
        return _default_git(checkout, "write-tree", deadline=deadline, index=index).strip()


def _pipeline_content_tree(
    checkout: Path, commit: str, *, deadline: float | None = None,
) -> str:
    """Compute ``commit``'s Git tree excluding publisher bookkeeping via a disposable index."""
    _remaining(deadline)
    with tempfile.TemporaryDirectory(prefix="ce-pf-content-") as temporary:
        index = Path(temporary) / "index"
        _default_git(checkout, "read-tree", commit, deadline=deadline, index=index)
        _default_git(
            checkout, "rm", "--cached", "-f", "-q", "--ignore-unmatch", PIPELINE_STATE_PATH,
            deadline=deadline, index=index,
        )
        _default_git(
            checkout, "rm", "--cached", "-f", "-q", "-r", "--ignore-unmatch", COVERAGE_BASELINES_DIR,
            deadline=deadline, index=index,
        )
        return _default_git(checkout, "write-tree", deadline=deadline, index=index).strip()


def _parse_ls_tree(raw: str) -> dict[str, tuple[str, str, str]]:
    entries: dict[str, tuple[str, str, str]] = {}
    for chunk in raw.split("\0"):
        if not chunk:
            continue
        metadata, _, path = chunk.partition("\t")
        parts = metadata.split()
        if len(parts) == 3 and path:
            entries[path] = (parts[0], parts[1], parts[2])
    return entries


def _read_commit_json(
    checkout: Path, run_git: Callable[..., str], entry: tuple[str, str, str], marker: str,
) -> dict[str, Any]:
    mode, obj_kind, blob = entry
    if mode != "100644" or obj_kind != "blob":
        raise PromotedFootprintError(f"Promoted-footprint marker {marker} must be a regular blob")
    size_text = run_git(checkout, "cat-file", "-s", blob).strip()
    try:
        size = int(size_text)
    except ValueError as error:
        raise PromotedFootprintError(f"Unreadable blob size for {marker}") from error
    if size > MAX_METADATA_BYTES:
        raise PromotedFootprintError(f"Promoted-footprint marker {marker} exceeds 1 MiB")
    blob_text = run_git(checkout, "cat-file", "blob", blob)
    try:
        parsed = json.loads(blob_text, object_pairs_hook=_unique_object_pairs)
    except ValueError as error:
        raise PromotedFootprintError(f"Invalid JSON in {marker}: {error}") from error
    if not isinstance(parsed, dict):
        raise PromotedFootprintError(f"Promoted-footprint marker {marker} must be a JSON object")
    return parsed


def _commit_pipeline_state(
    checkout: Path, commit: str, run_git: Callable[..., str],
) -> tuple[str, dict[str, Any]]:
    parents = run_git(checkout, "show", "-s", "--format=%P", commit).split()
    if len(parents) != 1 or _SHA40.fullmatch(parents[0]) is None:
        raise PromotedFootprintError(
            f"Commit {commit[:12]} has no single-parent promotion provenance"
        )
    entries = _parse_ls_tree(run_git(checkout, "ls-tree", "-z", commit, "--", PIPELINE_STATE_PATH))
    entry = entries.get(PIPELINE_STATE_PATH)
    if entry is None:
        raise PromotedFootprintError(f"Commit {commit[:12]} is missing {PIPELINE_STATE_PATH}")
    return parents[0], _validate_pipeline_state(
        _read_commit_json(checkout, run_git, entry, PIPELINE_STATE_PATH)
    )


def _main_tip(checkout: Path, run_git: Callable[..., str]) -> str:
    output = run_git(
        checkout, "for-each-ref", "--format=%(refname) %(objectname)",
        "refs/remotes/origin/main", "refs/heads/main",
    )
    refs: dict[str, str] = {}
    for line in output.splitlines():
        name, _, sha = line.partition(" ")
        if name and _SHA40.fullmatch(sha):
            refs[name] = sha
    for preferred in ("refs/remotes/origin/main", "refs/heads/main"):
        if preferred in refs:
            return refs[preferred]
    raise PromotedFootprintError(
        "Cannot establish promoted main lineage (missing refs/remotes/origin/main and refs/heads/main)"
    )


def _main_commits_for_dev_head(
    checkout: Path, main_tip: str, stop_at: str, dev_head: str, run_git: Callable[..., str],
) -> list[str]:
    """Locate first-parent ``main`` commits from ``stop_at``..``main_tip`` recording ``dev_head``."""
    listed = run_git(
        checkout, "log", "--first-parent", "-S", stop_at, "--format=%H",
        f"{stop_at}..{main_tip}", "--", PIPELINE_STATE_PATH,
    ).splitlines()
    candidates = list(dict.fromkeys([*listed, stop_at]))
    matched: list[str] = []
    for candidate in candidates:
        if _SHA40.fullmatch(candidate) is None:
            continue
        entries = _parse_ls_tree(run_git(checkout, "ls-tree", "-z", candidate, "--", PIPELINE_STATE_PATH))
        entry = entries.get(PIPELINE_STATE_PATH)
        if entry is None:
            continue
        try:
            parsed = _validate_pipeline_state(
                _read_commit_json(checkout, run_git, entry, PIPELINE_STATE_PATH)
            )
        except _DeadlineExceeded:
            raise
        except PromotedFootprintError:
            continue
        if (
            parsed["last_promotion"]["dev_head"] == dev_head
            and parsed["last_promotion"]["main_before"] == stop_at
        ):
            matched.append(candidate)
    return matched


def _verify_candidate_apps_binding(
    checkout: Path, commit: str, dev_head: str, run_git: Callable[..., str],
) -> None:
    """When a candidate snapshot publishes ``apps/*``, every app must bind to ``dev_head``."""
    listed = run_git(checkout, "ls-tree", "-r", "-z", commit, "--", "apps")
    entries = _parse_ls_tree(listed)
    for path, entry in entries.items():
        if not path.endswith("/runtime-source.json"):
            continue
        record = _read_commit_json(checkout, run_git, entry, path)
        if record.get("source_commit") != dev_head:
            raise PromotedFootprintError(
                f"Candidate snapshot {commit[:12]} application {path} does not match dev_head {dev_head[:12]}"
            )


def _validate_rollback_commit(
    checkout: Path, commit: str, state: dict[str, Any], run_git: Callable[..., str],
    *, deadline: float | None = None,
) -> bool:
    """Admit an official rollback on ``main`` whose content matches the reverted promotion's parent."""
    rollback = state.get("last_rollback")
    if not isinstance(rollback, dict):
        return False
    reverted = rollback.get("reverted_commit")
    reverted_dev = rollback.get("reverted_dev_head")
    promotion = state["last_promotion"]
    # A subsequent promotion updates last_promotion.dev_head while keeping historical last_rollback.
    if isinstance(reverted_dev, str) and reverted_dev != promotion["dev_head"]:
        return False
    if (
        not isinstance(reverted, str) or _SHA40.fullmatch(reverted) is None
        or reverted == commit
        or reverted_dev != promotion["dev_head"]
    ):
        raise PromotedFootprintError(
            f"Commit {commit[:12]} carries an invalid last_rollback provenance record"
        )
    if run_git(checkout, "merge-base", reverted, commit).strip() != reverted:
        raise PromotedFootprintError(
            f"Rollback commit {commit[:12]} is not a descendant of reverted promotion {reverted[:12]}"
        )
    # A force re-promotion of the same dev_head creates a new promotion whose main_before
    # descends from the reverted promotion while retaining historical last_rollback.
    if run_git(checkout, "merge-base", reverted, promotion["main_before"]).strip() == reverted:
        return False
    reverted_parent, reverted_state = _commit_pipeline_state(checkout, reverted, run_git)
    if (
        reverted_state["last_promotion"]["dev_head"] != promotion["dev_head"]
        or reverted_parent != promotion["main_before"]
    ):
        raise PromotedFootprintError(
            f"Rollback commit {commit[:12]} does not match reverted promotion {reverted[:12]}"
        )
    actual_tree = _pipeline_content_tree(checkout, commit, deadline=deadline)
    restored_tree = _pipeline_content_tree(checkout, reverted_parent, deadline=deadline)
    if actual_tree != restored_tree:
        raise PromotedFootprintError(
            f"Rollback commit {commit[:12]} content differs from pre-promotion parent {reverted_parent[:12]}; "
            "unpromoted changes after rollback are refused"
        )
    return True


def _validate_pipeline_history(
    checkout: Path, commit: str, state: dict[str, Any], run_git: Callable[..., str],
    *, deadline: float | None = None,
) -> dict[str, Any]:
    """Verify ``commit`` is on promoted ``main`` or matches verified promotion content."""
    main_tip = _main_tip(checkout, run_git)
    parents = run_git(checkout, "show", "-s", "--format=%P", commit).split()
    if len(parents) != 1 or _SHA40.fullmatch(parents[0]) is None:
        raise PromotedFootprintError(
            f"Commit {commit[:12]} has no single-parent promotion provenance"
        )
    parent = parents[0]
    promotion = state["last_promotion"]
    on_main = run_git(checkout, "merge-base", commit, main_tip).strip() == commit
    if on_main and _validate_rollback_commit(checkout, commit, state, run_git, deadline=deadline):
        return state
    recorded_content_tree = promotion.get("content_tree")
    actual_content_tree: str | None = None
    if recorded_content_tree is not None:
        if not isinstance(recorded_content_tree, str) or _SHA40.fullmatch(recorded_content_tree) is None:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} pipeline state has an invalid content_tree"
            )
        actual_content_tree = _pipeline_content_tree(checkout, commit, deadline=deadline)
        if actual_content_tree != recorded_content_tree:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} content tree differs from its recorded promotion content_tree; "
                "amended promoted commits are refused"
            )
    if not on_main:
        # Candidate promotion snapshots (promote_release.promote --candidate-branch) are direct
        # single-parent children of an established Main commit.
        if promotion["main_before"] != parent:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} is not an ancestor of promoted main ({main_tip[:12]}) "
                "and is not a direct promotion snapshot of its recorded main_before"
            )
        if run_git(checkout, "merge-base", parent, main_tip).strip() != parent:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} main_before {parent[:12]} is not on promoted main ({main_tip[:12]})"
            )
        dev_head = promotion["dev_head"]
        if dev_head == commit:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} cannot self-reference as its own promoted dev_head"
            )
        main_matches = _main_commits_for_dev_head(checkout, main_tip, parent, dev_head, run_git)
        if actual_content_tree is None:
            actual_content_tree = _pipeline_content_tree(checkout, commit, deadline=deadline)
        if main_matches:
            # Recognize unchanged squash-landed promotion snapshots by exact content-tree parity
            # against the landed Main commit, while refusing any source-edited amendment.
            if any(
                _pipeline_content_tree(checkout, main_commit, deadline=deadline) == actual_content_tree
                for main_commit in main_matches
            ):
                _verify_candidate_apps_binding(checkout, commit, dev_head, run_git)
                return state
            raise PromotedFootprintError(
                f"Commit {commit[:12]} is not on promoted main ({main_tip[:12]}) and differs from the "
                "already-promoted Main content for dev_head; amended promoted commits are refused"
            )
        # An unlanded candidate snapshot must bind its exact content_tree so amendments fail closed.
        if recorded_content_tree is None:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} is an unlanded candidate without verifiable content_tree provenance"
            )
        _verify_candidate_apps_binding(checkout, commit, dev_head, run_git)
        return state
    current = commit
    current_state = state
    controls = {"paused", "pause_reason"}
    for _ in range(64):
        if promotion["main_before"] == parent:
            return state
        if type(current_state.get("paused")) is not bool or not (
            current_state.get("pause_reason") is None
            or isinstance(current_state.get("pause_reason"), str)
        ):
            raise PromotedFootprintError(
                f"Commit {commit[:12]} differs from its recorded promotion provenance"
            )
        previous_parent, previous_state = _commit_pipeline_state(checkout, parent, run_git)
        changed = run_git(
            checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", parent, current,
        ).splitlines()
        if (
            {key: value for key, value in current_state.items() if key not in controls}
            != {key: value for key, value in previous_state.items() if key not in controls}
            or changed != [PIPELINE_STATE_PATH]
        ):
            raise PromotedFootprintError(
                f"Commit {commit[:12]} contains unpromoted changes after its recorded promotion; "
                "only promoted footprints are valid install-sources"
            )
        current, parent, current_state = parent, previous_parent, previous_state
    raise PromotedFootprintError(
        f"Commit {commit[:12]} control history exceeds its validation bound"
    )


def validate_promoted_commit(
    checkout: Path, commit: str, *, git: Callable[..., str] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Fail closed unless ``commit`` in ``checkout`` is a promoted footprint."""
    _remaining(deadline)
    if not isinstance(commit, str) or _SHA40.fullmatch(commit) is None:
        raise PromotedFootprintError("Promoted-footprint verification requires a 40-char commit SHA")
    def run_git(path: Path, *arguments: str) -> str:
        _remaining(deadline)
        if git is not None:
            output = git(path, *arguments)
            _remaining(deadline)
            return output
        return _default_git(path, *arguments, deadline=deadline)

    listed = run_git(
        checkout, "ls-tree", "-z", commit, "--",
        ".changefiles", PIPELINE_STATE_PATH, LOCAL_MANIFEST_NAME,
    )
    entries = _parse_ls_tree(listed)
    if ".changefiles" in entries:
        raise PromotedFootprintError(
            f"Commit {commit[:12]} is a raw source footprint (.changefiles present); "
            "only promoted footprints are valid install-sources"
        )
    pipeline_entry = entries.get(PIPELINE_STATE_PATH)
    if pipeline_entry is not None:
        state = _validate_pipeline_state(
            _read_commit_json(checkout, run_git, pipeline_entry, PIPELINE_STATE_PATH)
        )
        _validate_pipeline_history(checkout, commit, state, run_git, deadline=deadline)
        return {
            "kind": "promoted-commit", "commit": commit,
            "marker": PIPELINE_STATE_PATH, "pipeline_state": state,
        }
    manifest_entry = entries.get(LOCAL_MANIFEST_NAME)
    if manifest_entry is not None:
        manifest = validate_local_manifest(
            _read_commit_json(checkout, run_git, manifest_entry, LOCAL_MANIFEST_NAME)
        )
        expected_tree = manifest.get("composition_tree")
        if not isinstance(expected_tree, str) or _SHA40.fullmatch(expected_tree) is None:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} snapshot manifest lacks verifiable composition_tree provenance"
            )
        actual_tree = _snapshot_content_tree(checkout, commit, deadline=deadline)
        if actual_tree != expected_tree:
            raise PromotedFootprintError(
                f"Commit {commit[:12]} tree differs from its promoted-footprint composition_tree; "
                "unpromoted child edits are refused"
            )
        return {
            "kind": "promoted-snapshot-commit", "commit": commit,
            "marker": LOCAL_MANIFEST_NAME, "manifest": manifest,
        }
    raise PromotedFootprintError(
        f"Commit {commit[:12]} is not a promoted footprint "
        f"(missing {PIPELINE_STATE_PATH} or {LOCAL_MANIFEST_NAME}); "
        "raw source footprints are not valid install-sources"
    )


def _validate_marketplace_directory(marketplace_path: Path, *, content_root: Path) -> Path:
    _ordinary(marketplace_path)
    if not marketplace_path.is_dir() or not marketplace_path.resolve().is_relative_to(content_root.resolve()):
        raise PromotedFootprintError(
            f"Promoted-footprint marketplace directory is missing or outside footprint: {marketplace_path}"
        )
    market_changefiles = marketplace_path / ".changefiles"
    if market_changefiles.exists() or market_changefiles.is_symlink():
        raise PromotedFootprintError(
            f"Promoted-footprint marketplace directory unexpectedly contains .changefiles: {marketplace_path}"
        )
    manifest_file = next(
        (marketplace_path / rel for rel in _MARKETPLACE_JSON_CANDIDATES
         if (marketplace_path / rel).exists() or (marketplace_path / rel).is_symlink()),
        None,
    )
    if manifest_file is None:
        raise PromotedFootprintError(
            f"Promoted-footprint marketplace directory is missing marketplace.json: {marketplace_path}"
        )
    parsed = _read_ordinary_json(manifest_file, label="marketplace.json")
    plugins = parsed.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise PromotedFootprintError(
            f"Promoted-footprint marketplace.json must declare a non-empty plugins list: {manifest_file}"
        )
    resolved_market = marketplace_path.resolve()
    for index, entry in enumerate(plugins):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugins[{index}] is malformed: {manifest_file}"
            )
        raw_source = entry.get("source")
        if (
            not isinstance(raw_source, str) or not raw_source or raw_source != raw_source.strip()
            or raw_source.startswith(("/", "\\")) or "\\" in raw_source or ":" in raw_source
        ):
            raise PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} lacks a valid relative source"
            )
        source_rel = PurePosixPath(raw_source)
        parts = tuple(part for part in source_rel.parts if part != ".")
        if source_rel.is_absolute() or any(part == ".." for part in source_rel.parts) or not parts:
            raise PromotedFootprintError(
                f"Promoted-footprint marketplace.json plugin {entry['name']!r} escapes marketplace root"
            )
        plugin_dir = marketplace_path.joinpath(*parts)
        _ordinary(plugin_dir)
        if not plugin_dir.is_dir() or not plugin_dir.resolve().is_relative_to(resolved_market):
            raise PromotedFootprintError(
                f"Promoted-footprint marketplace is missing plugin directory for {entry['name']!r}: {plugin_dir}"
            )
        has_plugin_json = False
        for rel in _PLUGIN_JSON_CANDIDATES:
            pj = plugin_dir / rel
            if pj.exists() or pj.is_symlink():
                _ordinary(pj)
                if pj.is_file():
                    has_plugin_json = True
                    break
        if not has_plugin_json:
            raise PromotedFootprintError(
                f"Promoted-footprint marketplace plugin {entry['name']!r} is missing plugin.json: {plugin_dir}"
            )
    return marketplace_path


def validate_promoted_directory(
    directory: Path, *, deadline: float | None = None,
) -> dict[str, Any]:
    """Fail closed unless local ``directory`` holds a valid promoted footprint."""
    _remaining(deadline)
    target = Path(directory)
    if not target.is_absolute():
        raise PromotedFootprintError("Local promoted-footprint folder must be an absolute path")
    _ordinary(target)
    try:
        info = target.lstat()
    except FileNotFoundError as error:
        raise PromotedFootprintError(f"Promoted-footprint folder does not exist: {target}") from error
    if not stat.S_ISDIR(info.st_mode):
        raise PromotedFootprintError(f"Promoted-footprint path is not a directory: {target}")
    changefiles = target / ".changefiles"
    if changefiles.exists() or changefiles.is_symlink():
        raise PromotedFootprintError(
            f"Directory {target} is a raw source footprint (.changefiles present); "
            "only promoted footprints are valid install-sources"
        )
    if os.path.lexists(target / ".local-promotion-in-progress.json"):
        raise PromotedFootprintError(
            f"Local promoted-footprint publication in {target} was interrupted mid-mirror; re-run promotion"
        )
    local_manifest_path = target / LOCAL_MANIFEST_NAME
    if local_manifest_path.exists() or local_manifest_path.is_symlink():
        manifest = validate_local_manifest(
            _read_ordinary_json(local_manifest_path, label=LOCAL_MANIFEST_NAME)
        )
        if manifest["kind"] != "local-promotion":
            raise PromotedFootprintError(
                f"Directory {target} uses unsupported manifest kind {manifest['kind']!r}; "
                "local promoted-footprint folders require kind='local-promotion'"
            )
        content_root = target
        generation_rel = manifest.get("generation_dir")
        if generation_rel is not None:
            gen_path = target / generation_rel
            _ordinary(gen_path)
            if (
                not gen_path.is_dir()
                or not gen_path.resolve().is_relative_to(target.resolve())
                or gen_path.resolve() == target.resolve()
            ):
                raise PromotedFootprintError(
                    f"Promoted-footprint generation directory is missing or outside footprint: {gen_path}"
                )
            gen_changefiles = gen_path / ".changefiles"
            if gen_changefiles.exists() or gen_changefiles.is_symlink():
                raise PromotedFootprintError(
                    f"Generation directory {gen_path} is a raw source footprint (.changefiles present); "
                    "only promoted footprints are valid install-sources"
                )
            content_root = gen_path
        wheels_rel = manifest.get("wheels_dir")
        if wheels_rel is not None:
            wheels_path = target / wheels_rel
            _ordinary(wheels_path)
            if not wheels_path.is_dir() or not wheels_path.resolve().is_relative_to(content_root.resolve()):
                raise PromotedFootprintError(
                    f"Promoted-footprint wheels directory is missing or outside footprint: {wheels_path}"
                )
        marketplace_path: Path | None = None
        for mp_field in ("marketplace_dir", "persistent_marketplace_dir"):
            mp_rel = manifest.get(mp_field)
            if mp_rel is None:
                continue
            validated_mp = _validate_marketplace_directory(target / mp_rel, content_root=target)
            if generation_rel is not None and validated_mp.resolve() == target.resolve():
                raise PromotedFootprintError(
                    f"Promoted-footprint {mp_field} must name a subdirectory inside footprint: {validated_mp}"
                )
            marketplace_path = validated_mp
        for app in manifest["apps"]:
            candidates = (content_root / "apps" / app, content_root / "footprint" / "apps" / app)
            found = None
            for candidate in candidates:
                if candidate.exists() or candidate.is_symlink():
                    _ordinary(candidate)
                    if candidate.is_dir():
                        found = candidate
                        break
            if found is None:
                raise PromotedFootprintError(
                    f"Promoted-footprint folder is missing declared application directory for {app}"
                )
        return {
            "kind": manifest["kind"],
            "root": str(target),
            **({"generation_root": str(content_root)} if generation_rel is not None else {}),
            **({"marketplace_root": str(marketplace_path)} if marketplace_path is not None else {}),
            "marker": LOCAL_MANIFEST_NAME,
            "manifest": manifest,
        }
    pipeline_path = target / PIPELINE_STATE_PATH
    if pipeline_path.exists() or pipeline_path.is_symlink():
        state = _validate_pipeline_state(
            _read_ordinary_json(pipeline_path, label=PIPELINE_STATE_PATH)
        )
        toplevel = Path(_default_git(target, "rev-parse", "--show-toplevel", deadline=deadline).strip())
        if not toplevel.is_dir() or not toplevel.samefile(target):
            raise PromotedFootprintError(
                f"Promoted checkout {target} must be the root of a Git checkout"
            )
        status = _default_git(
            target, "status", "--porcelain=v1", "--untracked-files=all", "--ignored",
            deadline=deadline,
        )
        if status:
            raise PromotedFootprintError(
                f"Promoted checkout {target} has uncommitted, untracked, or ignored working-tree changes; "
                "dirty checkouts are not valid promoted footprints"
            )
        head = _default_git(target, "rev-parse", "--verify", "HEAD^{commit}", deadline=deadline).strip()
        validate_promoted_commit(target, head, deadline=deadline)
        return {
            "kind": "promoted-checkout",
            "root": str(target),
            "commit": head,
            "marker": PIPELINE_STATE_PATH,
            "pipeline_state": state,
        }
    raise PromotedFootprintError(
        f"Directory {target} is not a valid promoted footprint "
        f"(missing {LOCAL_MANIFEST_NAME} or {PIPELINE_STATE_PATH}); "
        "raw source footprints are not valid install-sources"
    )


def resolve_registered_promoted_folder(
    name: str, registry_root: Path, *, deadline: float | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Resolve a registered repository name to a validated local promoted-footprint folder."""
    if not is_registered_repo_name(name):
        raise PromotedFootprintError(f"Invalid registered promoted-footprint repository name: {name!r}")
    from . import harness_state

    inputs = harness_state.ProfileInputRoots(registry_root, {})
    repos = harness_state.repos_registry(strict=True, input_roots=inputs)["repos"]
    entry = repos.get(name)
    if not isinstance(entry, dict):
        raise PromotedFootprintError(
            f"Registered promoted-footprint repository {name!r} is not present in repos.yaml"
        )
    platform_key = harness_state._exact_platform_key()
    raw_path = entry.get(platform_key)
    if not isinstance(raw_path, str) or not raw_path:
        raise PromotedFootprintError(
            f"Registered promoted-footprint repository {name!r} has no {platform_key} path"
        )
    folder = Path(raw_path).expanduser()
    metadata = validate_promoted_directory(folder, deadline=deadline)
    return folder, metadata


def promoted_generation_root(directory: Path, metadata: dict[str, Any]) -> Path:
    """Return the active generation directory for a validated promoted footprint."""
    generation_root = metadata.get("generation_root")
    if isinstance(generation_root, str) and generation_root:
        return Path(generation_root)
    return Path(directory)


def promoted_marketplace_dir(directory: Path, metadata: dict[str, Any]) -> Path | None:
    """Return the validated materialized marketplace root for a promoted footprint, or ``None``.

    Local-promotion generations must explicitly declare ``marketplace_dir`` in
    ``promoted-footprint.json`` (validated into ``metadata["marketplace_root"]``);
    older generations that only staged manifest JSON stubs under ``marketplace/``
    without declaring ``marketplace_dir`` return ``None``.
    """
    marketplace_root = metadata.get("marketplace_root")
    if isinstance(marketplace_root, str) and marketplace_root:
        return Path(marketplace_root)
    if metadata.get("kind") == "promoted-checkout":
        candidate = Path(directory)
        if any(
            (candidate / rel).exists() or (candidate / rel).is_symlink()
            for rel in _MARKETPLACE_JSON_CANDIDATES
        ):
            return _validate_marketplace_directory(candidate, content_root=candidate)
        return None
    return None


def default_override_root() -> Path:
    """Return the default per-machine suite root storing promoted-footprint overrides."""
    return Path.home() / ".copilot-extensions"


def parse_promoted_footprint_path(raw: str | Path, *, source: str = "promoted-footprint") -> Path:
    if isinstance(raw, Path):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw
    else:
        raise PromotedFootprintError(f"{source} promoted-footprint override must be a path")
    if (
        not text
        or text != text.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in text)
    ):
        raise PromotedFootprintError(
            f"{source} promoted-footprint override must be a nonempty path without control characters"
        )
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise PromotedFootprintError(
            f"{source} promoted-footprint override must resolve to an absolute path: {text!r}"
        )
    _ordinary(candidate)
    return candidate


def _read_override_config(path: Path) -> Path | None:
    _ordinary(path)
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} must be an ordinary regular file: {path}")
    if metadata.st_size > MAX_OVERRIDE_BYTES:
        raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} exceeds its 64 KiB budget: {path}")
    try:
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} changed during validation: {path}")
            content = stream.read(MAX_OVERRIDE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_OVERRIDE_BYTES:
        raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} exceeds its 64 KiB budget: {path}")
    try:
        parsed = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object_pairs)
    except (UnicodeError, ValueError) as error:
        raise PromotedFootprintError(f"Invalid {OVERRIDE_FILE_NAME}: {error}") from error
    if not isinstance(parsed, dict):
        raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} must be a JSON object")
    if (
        parsed.get("schema") != OVERRIDE_SCHEMA
        or type(parsed.get("version")) is not int
        or parsed["version"] != OVERRIDE_VERSION
    ):
        raise PromotedFootprintError(f"Unsupported {OVERRIDE_FILE_NAME} schema or version")
    raw_path = parsed.get("path")
    if not isinstance(raw_path, str):
        raise PromotedFootprintError(f"{OVERRIDE_FILE_NAME} requires a string path field")
    return parse_promoted_footprint_path(raw_path, source=OVERRIDE_FILE_NAME)


def resolve_promoted_footprint_override(
    *,
    explicit: str | Path | None = None,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Resolve and validate a machine-local promoted-footprint folder override.

    Precedence: explicit CLI path > ``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`` env var
    > active unexpired ``<root>/promoted-footprint-lease.json``
    > ``<root>/promoted-footprint-override.json`` (default ``~/.copilot-extensions``).
    Returns ``None`` when no override is configured; fails closed on any malformed,
    missing, linked, or unvalidated override target.
    """
    _remaining(deadline)
    candidate: Path | None = None
    if explicit is not None:
        candidate = parse_promoted_footprint_path(explicit, source="--promoted-footprint")
    else:
        environ = os.environ if env is None else env
        raw_env = environ.get(OVERRIDE_ENV)
        if raw_env is not None and raw_env != "":
            candidate = parse_promoted_footprint_path(raw_env, source=OVERRIDE_ENV)
        else:
            config_root = default_override_root() if root is None else Path(root)
            candidate = _lease.read_active_lease_path(config_root, error_type=PromotedFootprintError)
            if candidate is None:
                candidate = _read_override_config(config_root / OVERRIDE_FILE_NAME)
    if candidate is None:
        return None
    metadata = validate_promoted_directory(candidate, deadline=deadline)
    return candidate, metadata
