"""Export and verify a complete materialized Copilot marketplace inside a local-promotion generation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
import tarfile
from typing import Any
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_fs as _fs
from _local_promoted_footprint_fs import LocalPromotionError as LocalPromotionError
import prepare_runtime_source as preparation
from source_preparation_process import procutil_module

MARKETPLACE_DIR = "marketplace"
MARKETPLACE_MANIFEST_NAME = "marketplace-manifest.json"
MARKETPLACE_MANIFEST_SCHEMA = "copilot-extensions.local-promoted-marketplace"
MARKETPLACE_MANIFEST_VERSION = 1
MAX_MARKETPLACE_MANIFEST_BYTES = 16 << 20

_MARKETPLACE_JSON_CANDIDATES = (
    ".github/plugin/marketplace.json",
    ".claude-plugin/marketplace.json",
)
_PLUGIN_JSON_CANDIDATES = (
    "plugin.json",
    ".github/plugin/plugin.json",
    ".claude-plugin/plugin.json",
)
_IGNORED_DIR_NAMES = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".venv",
})


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LocalPromotionError(f"Duplicate JSON field in marketplace metadata: {key}")
        result[key] = value
    return result


def _normalize_relative_posix(raw: Any, *, label: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or raw.startswith(("/", "\\"))
        or "\\" in raw
        or ":" in raw
    ):
        raise LocalPromotionError(f"{label} must be a relative POSIX path: {raw!r}")
    normalized = PurePosixPath(raw)
    if normalized.is_absolute() or not normalized.parts or any(part == ".." for part in normalized.parts):
        raise LocalPromotionError(f"{label} must not escape the marketplace root: {raw!r}")
    parts = tuple(part for part in normalized.parts if part != ".")
    if not parts:
        raise LocalPromotionError(f"{label} must name a subdirectory inside the marketplace: {raw!r}")
    return PurePosixPath(*parts).as_posix()


def _parse_marketplace_plugins(raw_text: str, *, label: str) -> tuple[tuple[str, str], ...]:
    try:
        parsed = json.loads(raw_text, object_pairs_hook=_unique_object_pairs)
    except ValueError as error:
        raise LocalPromotionError(f"Invalid {label}: {error}") from error
    if not isinstance(parsed, dict):
        raise LocalPromotionError(f"{label} must be a JSON object")
    plugins = parsed.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise LocalPromotionError(f"{label} must declare a non-empty plugins list")
    seen_names: set[str] = set()
    result: list[tuple[str, str]] = []
    for index, entry in enumerate(plugins):
        if not isinstance(entry, dict):
            raise LocalPromotionError(f"{label} plugins[{index}] must be a JSON object")
        name = entry.get("name")
        if not isinstance(name, str) or not name or name != name.strip():
            raise LocalPromotionError(f"{label} plugins[{index}] requires a non-empty name")
        if name in seen_names:
            raise LocalPromotionError(f"{label} declares duplicate plugin name {name!r}")
        seen_names.add(name)
        source_rel = _normalize_relative_posix(
            entry.get("source"), label=f"{label} plugin {name!r} source",
        )
        result.append((name, source_rel))
    ordered = tuple(sorted(result))
    sources = sorted({source for _, source in ordered}, key=lambda item: PurePosixPath(item).parts)
    if len(sources) != len(ordered):
        raise LocalPromotionError(f"{label} declares duplicate plugin source directories")
    for idx, left in enumerate(sources):
        left_parts = PurePosixPath(left).parts
        for right in sources[idx + 1:]:
            right_parts = PurePosixPath(right).parts
            if len(right_parts) >= len(left_parts) and right_parts[:len(left_parts)] == left_parts:
                raise LocalPromotionError(
                    f"{label} declares overlapping plugin source directories: {left!r} and {right!r}"
                )
    return ordered


def _marketplace_json_paths(repository: Path, ref: str, *, deadline: float) -> list[str]:
    listed = preparation._git(
        repository, "ls-tree", "-r", "--name-only", ref, "--",
        *_MARKETPLACE_JSON_CANDIDATES,
        deadline=deadline,
    )
    return sorted(
        path for path in listed.splitlines()
        if path in _MARKETPLACE_JSON_CANDIDATES
    )


def discover_expected_plugins(
    repository: Path, ref: str, *, deadline: float,
) -> tuple[tuple[str, str], ...] | None:
    """Return sorted ``(plugin_name, source_rel)`` pairs from ``ref``'s marketplace, or ``None``."""
    manifest_paths = _marketplace_json_paths(repository, ref, deadline=deadline)
    if not manifest_paths:
        return None
    primary = manifest_paths[0]
    raw_text = preparation._git(repository, "show", f"{ref}:{primary}", deadline=deadline)
    expected = _parse_marketplace_plugins(raw_text, label=primary)
    for secondary in manifest_paths[1:]:
        secondary_text = preparation._git(repository, "show", f"{ref}:{secondary}", deadline=deadline)
        secondary_plugins = _parse_marketplace_plugins(secondary_text, label=secondary)
        if secondary_plugins != expected:
            raise LocalPromotionError(
                f"Marketplace manifests {primary} and {secondary} declare different plugin rosters"
            )
    return expected


def _is_excluded_marketplace_path(relative: str, *, plugin_roots: tuple[str, ...]) -> bool:
    parts = PurePosixPath(relative).parts
    if any(part in _IGNORED_DIR_NAMES or part.endswith(".egg-info") for part in parts):
        return True
    if parts[-1].endswith((".pyc", ".pyo")):
        return True
    for root in plugin_roots:
        root_parts = PurePosixPath(root).parts
        if len(parts) > len(root_parts) and parts[:len(root_parts)] == root_parts:
            sub = parts[len(root_parts):]
            if sub[0] == "tests":
                return True
            if len(sub) >= 3 and sub[0] == "libs" and sub[2] == "tests":
                return True
    return False


def _parse_ls_tree_entries(raw: str) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for chunk in raw.split("\0"):
        if not chunk:
            continue
        metadata, _, path = chunk.partition("\t")
        parts = metadata.split()
        if len(parts) == 3 and path:
            entries.append((parts[0], parts[1], path))
    return entries


def _inspect_composition_entries(
    repository: Path,
    composition_tree: str,
    *,
    manifest_paths: list[str],
    plugins: tuple[tuple[str, str], ...],
    deadline: float,
) -> tuple[set[str], list[dict[str, str]]]:
    """Validate every file in ``composition_tree`` under the marketplace prefixes."""
    plugin_roots = tuple(source for _, source in plugins)
    prefixes = sorted({*manifest_paths, *plugin_roots})
    raw = preparation._git(
        repository, "ls-tree", "-r", "-z", composition_tree, "--", *prefixes,
        deadline=deadline,
    )
    entries = _parse_ls_tree_entries(raw)
    selected: set[str] = set()
    for mode, obj_kind, path in entries:
        preparation._remaining(deadline)
        parts = PurePosixPath(path).parts
        if not parts or any(part in {".", ".."} for part in parts) or "\\" in path or ":" in path:
            raise LocalPromotionError(f"Promoted marketplace contains an unsafe path: {path!r}")
        if ".changefiles" in parts:
            raise LocalPromotionError(
                f"Promoted marketplace unexpectedly contains .changefiles: {path}"
            )
        if parts[-1] == "VENDOR_POINTER.json":
            raise LocalPromotionError(
                f"Promoted marketplace unexpectedly contains unmaterialized VENDOR_POINTER.json: {path}"
            )
        if mode not in {"100644", "100755"} or obj_kind != "blob":
            raise LocalPromotionError(
                f"Promoted marketplace contains a linked or non-regular entry ({mode} {obj_kind}): {path}"
            )
        if _is_excluded_marketplace_path(path, plugin_roots=plugin_roots):
            continue
        selected.add(path)

    for manifest_path in manifest_paths:
        if manifest_path not in selected:
            raise LocalPromotionError(f"Promoted composition tree is missing {manifest_path}")

    plugin_records: list[dict[str, str]] = []
    for name, source_rel in plugins:
        plugin_json = next(
            (f"{source_rel}/{candidate}" for candidate in _PLUGIN_JSON_CANDIDATES
             if f"{source_rel}/{candidate}" in selected),
            None,
        )
        if plugin_json is None:
            raise LocalPromotionError(
                f"Promoted marketplace plugin {name!r} at {source_rel!r} is missing plugin.json"
            )
        plugin_records.append({"name": name, "source": source_rel, "plugin_json": plugin_json})
    return selected, plugin_records


def _extract_selected_archive(
    archive_path: Path,
    market_root: Path,
    *,
    selected_paths: set[str],
    deadline: float,
) -> tuple[dict[str, str], list[str]]:
    """Extract only ``selected_paths`` as ordinary files and return ``({rel: sha256}, executable_files)``."""
    digests: dict[str, str] = {}
    executable_files: list[str] = []
    created_dirs: set[Path] = set()
    with tarfile.open(archive_path, "r:") as archive:
        for member in archive:
            preparation._remaining(deadline)
            rel = PurePosixPath(member.name)
            if (
                rel.is_absolute()
                or not rel.parts
                or any(part in {".", ".."} for part in rel.parts)
                or "\\" in member.name
                or ":" in member.name
            ):
                raise LocalPromotionError(
                    f"Promoted marketplace archive contains an unsafe path: {member.name!r}"
                )
            posix_rel = rel.as_posix()
            if member.isdir():
                continue
            if not member.isfile():
                raise LocalPromotionError(
                    f"Promoted marketplace archive contains a non-regular entry: {member.name!r}"
                )
            if posix_rel not in selected_paths:
                continue
            if posix_rel in digests:
                raise LocalPromotionError(
                    f"Promoted marketplace archive contains duplicate path: {posix_rel!r}"
                )
            target = market_root.joinpath(*rel.parts)
            if target.parent not in created_dirs:
                target.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.add(target.parent)
            stream = archive.extractfile(member)
            if stream is None:
                raise LocalPromotionError(
                    f"Promoted marketplace archive member has no readable content: {posix_rel!r}"
                )
            hasher = hashlib.sha256()
            with stream, target.open("xb") as output:
                while chunk := stream.read(1 << 20):
                    preparation._remaining(deadline)
                    hasher.update(chunk)
                    output.write(chunk)
            is_executable = bool(member.mode & 0o111)
            if is_executable:
                executable_files.append(posix_rel)
            if os.name != "nt":
                target.chmod(0o755 if is_executable else 0o644)
            digests[posix_rel] = f"sha256:{hasher.hexdigest()}"
    missing = selected_paths - set(digests)
    if missing:
        raise LocalPromotionError(
            f"Promoted marketplace extraction omitted expected file(s): {', '.join(sorted(missing)[:5])}"
        )
    return digests, sorted(executable_files)


def export_marketplace(
    repository: Path,
    *,
    source_commit: str,
    source_tree: str,
    composition_tree: str,
    staged: Path,
    deadline: float,
) -> dict[str, Any] | None:
    """Export the full promoted marketplace tree from ``composition_tree`` into ``staged``."""
    preparation._remaining(deadline)
    try:
        object_type = preparation._git(
            repository, "cat-file", "-t", composition_tree, deadline=deadline,
        )
    except preparation.SourcePreparationError as error:
        raise LocalPromotionError(
            f"Promoted composition_tree {composition_tree[:12]} is unavailable in {repository}: {error}"
        ) from error
    if object_type != "tree":
        raise LocalPromotionError(
            f"Promoted composition_tree {composition_tree[:12]} is not a Git tree ({object_type!r})"
        )

    manifest_paths = _marketplace_json_paths(repository, composition_tree, deadline=deadline)
    if not manifest_paths:
        return None
    primary = manifest_paths[0]
    raw_text = preparation._git(repository, "show", f"{composition_tree}:{primary}", deadline=deadline)
    plugins = _parse_marketplace_plugins(raw_text, label=primary)
    for secondary in manifest_paths[1:]:
        secondary_text = preparation._git(
            repository, "show", f"{composition_tree}:{secondary}", deadline=deadline,
        )
        if _parse_marketplace_plugins(secondary_text, label=secondary) != plugins:
            raise LocalPromotionError(
                f"Promoted composition tree manifests {primary} and {secondary} disagree"
            )

    selected_paths, plugin_records = _inspect_composition_entries(
        repository,
        composition_tree,
        manifest_paths=manifest_paths,
        plugins=plugins,
        deadline=deadline,
    )
    market_root = staged / MARKETPLACE_DIR
    market_root.mkdir(mode=0o700)
    archive_path = staged / ".marketplace-export.tar"
    prefixes = sorted({*manifest_paths, *(source for _, source in plugins)})
    try:
        file_owner = procutil_module("_daemon_instance_owner")
        descriptor = file_owner.open_private(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        raw_archive = str(archive_path)
        if os.name == "nt" and raw_archive.startswith("\\\\?\\"):
            raw_archive = (
                "\\\\" + raw_archive[8:]
                if raw_archive[:8].casefold() == "\\\\?\\unc\\"
                else raw_archive[4:]
            )
        with os.fdopen(descriptor, "wb"):
            preparation._git(
                repository,
                "-c", "tar.umask=0022", "-c", "core.eol=lf",
                "archive", "--format=tar", f"--output={raw_archive}",
                composition_tree, "--", *prefixes,
                deadline=deadline,
            )
        file_digests, executable_files = _extract_selected_archive(
            archive_path, market_root, selected_paths=selected_paths, deadline=deadline,
        )
    finally:
        archive_path.unlink(missing_ok=True)

    receipt: dict[str, Any] = {
        "schema": MARKETPLACE_MANIFEST_SCHEMA,
        "version": MARKETPLACE_MANIFEST_VERSION,
        "source_commit": source_commit,
        "source_tree": source_tree,
        "composition_tree": composition_tree,
        "marketplace_files": manifest_paths,
        "plugins": plugin_records,
        "executable_files": executable_files,
        "files": dict(sorted(file_digests.items())),
    }
    (staged / MARKETPLACE_MANIFEST_NAME).write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    return receipt


def _read_receipt(path: Path) -> dict[str, Any]:
    _fs.ordinary(path)
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError as error:
        raise LocalPromotionError(f"Missing {MARKETPLACE_MANIFEST_NAME}: {path}") from error
    if not stat.S_ISREG(info.st_mode):
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} must be a regular file: {path}")
    if info.st_size > MAX_MARKETPLACE_MANIFEST_BYTES:
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} exceeds size budget: {path}")
    try:
        parsed = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object_pairs,
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise LocalPromotionError(f"Invalid {MARKETPLACE_MANIFEST_NAME}: {error}") from error
    if not isinstance(parsed, dict):
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} must be a JSON object")
    return parsed


def verify_marketplace(
    gen_root: Path,
    *,
    source_commit: str,
    source_tree: str,
    composition_tree: str,
    expected_plugins: tuple[tuple[str, str], ...] | None,
    deadline: float,
) -> None:
    """Verify ``gen_root/marketplace`` and its integrity receipt against ``expected_plugins``."""
    preparation._remaining(deadline)
    market_root = gen_root / MARKETPLACE_DIR
    receipt_path = gen_root / MARKETPLACE_MANIFEST_NAME
    if expected_plugins is None:
        if os.path.lexists(market_root) or os.path.lexists(receipt_path):
            raise LocalPromotionError(
                "Promoted generation unexpectedly contains marketplace artifacts for a commit without one"
            )
        return

    _fs.ordinary(market_root)
    if not market_root.is_dir():
        raise LocalPromotionError(f"Promoted generation is missing marketplace directory: {market_root}")
    _fs.ordinary_tree(market_root, deadline=deadline)
    if os.path.lexists(market_root / ".changefiles"):
        raise LocalPromotionError(
            f"Promoted marketplace unexpectedly contains .changefiles: {market_root / '.changefiles'}"
        )

    receipt = _read_receipt(receipt_path)
    if (
        receipt.get("schema") != MARKETPLACE_MANIFEST_SCHEMA
        or type(receipt.get("version")) is not int
        or receipt["version"] != MARKETPLACE_MANIFEST_VERSION
        or receipt.get("source_commit") != source_commit
        or receipt.get("source_tree") != source_tree
        or receipt.get("composition_tree") != composition_tree
    ):
        raise LocalPromotionError(
            f"{MARKETPLACE_MANIFEST_NAME} does not match promoted generation identity"
        )

    marketplace_files = receipt.get("marketplace_files")
    if (
        not isinstance(marketplace_files, list)
        or not marketplace_files
        or any(path not in _MARKETPLACE_JSON_CANDIDATES for path in marketplace_files)
    ):
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} has invalid marketplace_files")

    plugins = receipt.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} has invalid plugins list")
    recorded_pairs: list[tuple[str, str]] = []
    required_paths: set[str] = set(marketplace_files)
    for entry in plugins:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or not isinstance(entry.get("source"), str)
            or not isinstance(entry.get("plugin_json"), str)
        ):
            raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} has malformed plugin entry")
        recorded_pairs.append((entry["name"], entry["source"]))
        required_paths.add(entry["plugin_json"])
    if tuple(sorted(recorded_pairs)) != expected_plugins:
        raise LocalPromotionError(
            "Promoted marketplace plugin roster differs from commit marketplace.json"
        )

    files = receipt.get("files")
    if not isinstance(files, dict) or not files:
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} has invalid files inventory")
    if not required_paths <= set(files):
        raise LocalPromotionError(
            f"{MARKETPLACE_MANIFEST_NAME} files inventory omits required marketplace/plugin manifests"
        )
    raw_executables = receipt.get("executable_files")
    if (
        not isinstance(raw_executables, list)
        or any(not isinstance(item, str) or item not in files for item in raw_executables)
        or len(set(raw_executables)) != len(raw_executables)
    ):
        raise LocalPromotionError(f"{MARKETPLACE_MANIFEST_NAME} has invalid executable_files inventory")
    executable_set = frozenset(raw_executables)

    actual_files: set[str] = set()
    for directory, _children, filenames in os.walk(market_root, followlinks=False):
        preparation._remaining(deadline)
        current = Path(directory)
        for filename in filenames:
            path = current / filename
            rel = path.relative_to(market_root).as_posix()
            actual_files.add(rel)

    expected_file_set = set(files)
    if actual_files != expected_file_set:
        raise LocalPromotionError(
            "Promoted marketplace files on disk differ from marketplace-manifest.json"
        )

    for rel, expected_digest in files.items():
        preparation._remaining(deadline)
        if not isinstance(expected_digest, str):
            raise LocalPromotionError(f"Invalid digest entry for marketplace file {rel!r}")
        member = _fs.relative_member(market_root, rel, label=f"marketplace {rel}")
        if not member.is_file():
            raise LocalPromotionError(f"Missing promoted marketplace file: {rel}")
        if os.name != "nt":
            actual_exec = bool(stat.S_IMODE(member.lstat().st_mode) & 0o111)
            if actual_exec != (rel in executable_set):
                raise LocalPromotionError(
                    f"Promoted marketplace file mode mismatch for {rel}: "
                    f"executable={actual_exec} != expected={rel in executable_set}"
                )
        actual_digest = _fs.sha256_file(member, deadline=deadline)
        if actual_digest != expected_digest:
            raise LocalPromotionError(
                f"Promoted marketplace file digest mismatch for {rel}: {actual_digest} != {expected_digest}"
            )


def publish_persistent_marketplace(
    target: Path,
    generation_root: Path,
    *,
    deadline: float,
) -> Path:
    """Publish ``generation_root/marketplace`` into the constant ``target/marketplace`` directory.

    Uses an ordinary sibling staging directory and atomic directory swap (zero symlinks)
    so worktree ``settings.local.json`` overlays reference one constant, persistent path
    that never goes stale when older generations are pruned.
    """
    preparation._remaining(deadline)
    src_market = generation_root / MARKETPLACE_DIR
    src_receipt = generation_root / MARKETPLACE_MANIFEST_NAME
    _fs.ordinary(src_market)
    _fs.ordinary(src_receipt)
    if not src_market.is_dir() or not src_receipt.is_file():
        raise LocalPromotionError(
            f"Generation is missing marketplace artifacts to publish: {generation_root}"
        )

    nonce = uuid.uuid4().hex[:12]
    staged_market = target / f".{MARKETPLACE_DIR}-stage-{nonce}"
    prev_market = target / f".{MARKETPLACE_DIR}-prev-{nonce}"
    live_market = target / MARKETPLACE_DIR
    live_receipt = target / MARKETPLACE_MANIFEST_NAME
    temp_receipt: Path | None = target / f".{MARKETPLACE_MANIFEST_NAME}.{nonce}.tmp"

    _fs.ordinary(live_market)
    _fs.ordinary(live_receipt)
    swapped_out = False
    try:
        shutil.copytree(src_market, staged_market, symlinks=False)
        _fs.ordinary_tree(staged_market, deadline=deadline)
        receipt_bytes = src_receipt.read_bytes()
        assert temp_receipt is not None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp_receipt, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(receipt_bytes)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

        if os.path.lexists(live_market):
            _fs.rename_directory(live_market, prev_market, deadline=deadline)
            swapped_out = True
        _fs.rename_directory(staged_market, live_market, deadline=deadline)
        swapped_out = False
        os.replace(temp_receipt, live_receipt)
        temp_receipt = None
    except BaseException:
        if swapped_out and os.path.lexists(prev_market) and not os.path.lexists(live_market):
            try:
                os.replace(prev_market, live_market)
            except OSError:
                pass
        raise
    finally:
        if temp_receipt is not None and os.path.lexists(temp_receipt):
            try:
                temp_receipt.unlink(missing_ok=True)
            except OSError:
                pass
        if os.path.lexists(staged_market):
            shutil.rmtree(staged_market, ignore_errors=True)
        if os.path.lexists(prev_market):
            shutil.rmtree(prev_market, ignore_errors=True)
    return live_market


def remove_persistent_marketplace(target: Path) -> None:
    """Remove any stale constant ``target/marketplace`` when a commit ships no marketplace."""
    for candidate in (target / MARKETPLACE_DIR, target / MARKETPLACE_MANIFEST_NAME):
        if os.path.lexists(candidate):
            _fs.ordinary(candidate)
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
            else:
                candidate.unlink(missing_ok=True)
