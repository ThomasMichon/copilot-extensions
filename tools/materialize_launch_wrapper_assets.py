"""Materialize agent-worktrees' packaged launch-wrapper assets."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launch_wrapper_assets_ref as lwar  # noqa: E402
import uv_editable_ref as uer  # noqa: E402
from standalone_consumers import STANDALONE_CONSUMERS  # noqa: E402


def _find_symlinked_ancestor(path: Path, root: Path) -> Path | None:
    root_r = root.resolve()
    current = path
    while True:
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            return current
        if current.resolve() == root_r or current.parent == current:
            return None
        current = current.parent


def _resolve_within(root: Path, source_rel: str) -> Path | None:
    candidate = Path(source_rel)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved_candidate = candidate.resolve()
        resolved_root = root.resolve()
    except OSError:
        return None
    if uer.escapes_root(resolved_candidate, resolved_root):
        return None
    return resolved_candidate


def materialize_into(
    *, source_consumer_dir: Path, dest_consumer_dir: Path, canonical_root: Path,
    dest_root: Path | None = None,
    manifest_name: str | None = None,
    reuse_existing: bool = False,
) -> list[str]:
    if manifest_name is None:
        return [
            entry
            for name in lwar.MANIFEST_NAMES
            for entry in materialize_into(
                source_consumer_dir=source_consumer_dir,
                dest_consumer_dir=dest_consumer_dir,
                canonical_root=canonical_root, dest_root=dest_root,
                manifest_name=name, reuse_existing=reuse_existing,
            )
        ]
    try:
        manifests = lwar.load_manifest_groups(source_consumer_dir, manifest_name=manifest_name)
    except ValueError as exc:
        return [f"SKIP {source_consumer_dir}: {exc}"]
    if not manifests:
        return []

    for manifest in manifests:
        refused = _materialize_group(
            manifest, dest_consumer_dir, canonical_root, dest_root, reuse_existing, check_only=True,
        )
        if refused:
            return refused
    return [
        entry for manifest in manifests
        for entry in _materialize_group(
            manifest, dest_consumer_dir, canonical_root, dest_root, reuse_existing,
        )
    ]


def _materialize_group(
    manifest: lwar.LaunchWrapperAssets, dest_consumer_dir: Path, canonical_root: Path,
    dest_root: Path | None, reuse_existing: bool, *, check_only: bool = False,
) -> list[str]:
    log: list[str] = []
    dest_root_r = (dest_root or dest_consumer_dir).resolve()
    bad_ancestor = _find_symlinked_ancestor(dest_consumer_dir, dest_root_r)
    if bad_ancestor is not None:
        return [f"SKIP {dest_consumer_dir}: {bad_ancestor} is a symlink -- refusing"]

    if canonical_root.is_symlink():
        return [f"SKIP {dest_consumer_dir}: {canonical_root} is a symlink -- refusing"]
    canonical_root_r = canonical_root.resolve()
    unresolved_source_dir = canonical_root / manifest.canonical_dir_raw
    bad_ancestor = _find_symlinked_ancestor(unresolved_source_dir, canonical_root_r)
    if bad_ancestor is not None:
        return [f"SKIP {manifest.manifest_path}: {bad_ancestor} is a symlink -- refusing"]

    source_dir = _resolve_within(canonical_root, manifest.canonical_dir_raw)
    if source_dir is None:
        return [
            f"SKIP {manifest.manifest_path}: canonicalDir {manifest.canonical_dir_raw!r} "
            "escapes the canonical root -- refusing"
        ]
    if not source_dir.is_dir():
        return [
            f"SKIP {manifest.manifest_path}: canonical source missing: "
            f"{manifest.canonical_dir_raw}"
        ]

    dest_bin = manifest.payload_dir(plugin_dir=dest_consumer_dir)
    if uer.escapes_root(dest_bin.resolve(), dest_root_r):
        return [f"SKIP {dest_bin}: resolves outside the destination root -- refusing"]
    if dest_bin.is_symlink():
        return [f"SKIP {dest_bin}: is a symlink -- refusing"]
    bad_ancestor = _find_symlinked_ancestor(dest_bin.parent, dest_root_r)
    if bad_ancestor is not None:
        return [f"SKIP {dest_bin}: {bad_ancestor} is a symlink -- refusing"]

    retained: set[str] = set()
    for name in manifest.files:
        source = source_dir / name
        bad_ancestor = _find_symlinked_ancestor(source, canonical_root_r)
        if bad_ancestor is not None:
            return [f"SKIP {source}: {bad_ancestor} is a symlink -- refusing"]
        if uer.escapes_root(source.resolve(), canonical_root_r):
            return [f"SKIP {source}: resolves outside the canonical root -- refusing"]
        if not source.is_file():
            return [
                f"SKIP {dest_bin / name}: canonical source missing: "
                f"{manifest.canonical_dir_raw}/{name}"
            ]
        dest_file = dest_bin / name
        bad_ancestor = _find_symlinked_ancestor(dest_file, dest_root_r)
        if bad_ancestor is not None:
            return [f"SKIP {dest_file}: {bad_ancestor} is a symlink -- refusing"]
        if uer.escapes_root(dest_file.resolve(), dest_root_r):
            return [f"SKIP {dest_file}: resolves outside the destination root -- refusing"]
        if any(parent.exists() and not parent.is_dir()
               for parent in dest_file.parents if parent.is_relative_to(dest_bin)):
            return [f"SKIP {dest_file}: destination ancestor is not a directory -- refusing"]
        if dest_file.exists() or dest_file.is_symlink():
            if (
                reuse_existing and not dest_file.is_symlink() and dest_file.is_file()
                and dest_file.read_bytes() == source.read_bytes()
            ):
                retained.add(name)
                continue
            return [f"SKIP {dest_file}: already exists -- refusing to overwrite"]

    if check_only:
        return []
    dest_bin.mkdir(parents=True, exist_ok=True)
    for name in manifest.files:
        if name in retained:
            continue
        source = source_dir / name
        dest_file = dest_bin / name
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with source.open("rb") as incoming, dest_file.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
        except FileExistsError:
            return [f"SKIP {dest_file}: already exists -- refusing to overwrite"]
        if os.name != "nt" and name.endswith(".sh"):
            shutil.copymode(source, dest_file)
        log.append(
            f"OK   {dest_file} <- "
            f"{Path(manifest.canonical_dir_raw) / name}"
        )
    return log


def materialize_all(dest: Path, *, canonical_root: Path) -> list[str]:
    log: list[str] = []
    consumers: list[Path] = []
    seen: set[Path] = set()
    for tier in ("plugins", "apps", "services"):
        source_tier = canonical_root / tier
        dest_tier = dest / tier
        if source_tier.is_dir() and dest_tier.is_dir():
            for path in sorted(source_tier.iterdir()):
                if path.is_dir() and path not in seen:
                    consumers.append(path)
                    seen.add(path)
    for name in STANDALONE_CONSUMERS:
        candidate = canonical_root / name
        if candidate.is_dir() and candidate not in seen:
            consumers.append(candidate)
            seen.add(candidate)
    for source_consumer in consumers:
        dest_consumer_dir = dest / source_consumer.relative_to(canonical_root)
        if not dest_consumer_dir.is_dir():
            continue
        log.extend(materialize_into(
            source_consumer_dir=source_consumer,
            dest_consumer_dir=dest_consumer_dir,
            canonical_root=canonical_root,
            dest_root=dest,
        ))
    return log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-consumer", type=Path, required=True)
    parser.add_argument("--destination-consumer", type=Path, required=True)
    parser.add_argument("--canonical-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = materialize_into(
            source_consumer_dir=args.source_consumer,
            dest_consumer_dir=args.destination_consumer,
            canonical_root=args.canonical_root,
            dest_root=args.destination_consumer,
            reuse_existing=True,
        )
    except (OSError, ValueError) as error:
        print(f"packaged-assets: {error}", file=sys.stderr)
        return 1
    for line in report:
        print(line)
    return int(any(line.startswith("SKIP ") for line in report))


if __name__ == "__main__":
    raise SystemExit(main())
