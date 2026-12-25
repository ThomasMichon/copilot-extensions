#!/usr/bin/env python3
"""Prepare a self-contained runtime payload from a clean, merged Git commit."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
from typing import IO, BinaryIO, Callable, Iterator, TypedDict, cast

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import materialize_main as materializer
import uv_editable_ref

_TOOL_DIRECTORY = Path(__file__).resolve().parent
_RUNTIME_LIBRARY = (
    _TOOL_DIRECTORY.parent
    if (_TOOL_DIRECTORY.parent / "versioned_runtime.py").is_file()
    else _TOOL_DIRECTORY.parent / "libs" / "versioned-runtime"
)
sys.path.insert(0, str(_RUNTIME_LIBRARY))
from versioned_runtime import (
    _AV_RETRY_ATTEMPTS, _AV_RETRY_BACKOFF, _is_transient_lock,
    construction_lease,
)
from versioned_runtime_source import (
    SOURCE_FILE,
    SourceIdentity,
    SourceIdentityError,
    assembly_hash as _assembly_hash,
    payload_package_version,
    read_source_identity,
    runtime_version,
)

_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PLUGIN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class SourcePreparationError(RuntimeError):
    """Source admission or materialization refused the selected input."""


class _GitStreams(TypedDict, total=False):
    capture_output: bool
    stdout: BinaryIO
    stderr: int


@dataclass(frozen=True)
class PreparedSource:
    payload: Path
    identity: SourceIdentity
    reused: bool


def _remaining(deadline: float | None, cap: float = 120) -> float:
    if deadline is None:
        return cap
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise SourcePreparationError("Source preparation requires a finite deadline")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SourcePreparationError("Source preparation deadline exceeded")
    return min(cap, remaining)


def _rename_prepared(payload: Path, destination: Path, *, deadline: float | None) -> None:
    for attempt in range(_AV_RETRY_ATTEMPTS):
        _remaining(deadline)
        try:
            payload.rename(destination)
            return
        except OSError as error:
            if os.name != "nt" or not _is_transient_lock(error) or attempt == _AV_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(min(_remaining(deadline), _AV_RETRY_BACKOFF * (attempt + 1)))


def _git(
    source: Path, *arguments: str, deadline: float | None = None,
    output: BinaryIO | None = None,
) -> str:
    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
    }
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    creationflags = cast(int, getattr(subprocess, "CREATE_NO_WINDOW")) if os.name == "nt" else 0
    streams: _GitStreams = {"capture_output": True} if output is None else {
        "stdout": output, "stderr": subprocess.PIPE,
    }
    run = subprocess.run
    if deadline is not None:
        from source_preparation_process import run as owned_run

        run = partial(owned_run, deadline=deadline)
    result = run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
         "-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-C", str(source), *arguments],
        **streams, text=True, encoding="utf-8", errors="replace",
        timeout=_remaining(deadline), env=environment, check=False, creationflags=creationflags,
    )
    _remaining(deadline)
    if result.returncode:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise SourcePreparationError(f"Source Git probe failed: {detail}")
    return result.stdout.strip() if result.stdout is not None else ""


def _check_ordinary_directory_chain(path: Path) -> None:
    """Refuse symlinks, reparse points, and non-directory ancestors without enforcing owner-hostile mode locks."""
    import stat

    for candidate in (path, *path.parents):
        info = candidate.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise PermissionError(f"directory path is not ordinary: {candidate}")


def _private_output_directory(path: Path) -> None:
    from source_preparation_process import procutil_module

    owner = procutil_module("_daemon_instance_owner")
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    _check_ordinary_directory_chain(current)
    for directory in reversed(missing):
        owner.mkdir_private(directory)


def _archive(source: Path, commit: str, archive: Path, *, deadline: float | None = None) -> None:
    from source_preparation_process import procutil_module

    archive = archive.absolute()
    _check_ordinary_directory_chain(archive.parent)
    file_owner = procutil_module("_daemon_instance_owner")
    descriptor = file_owner.open_private(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with os.fdopen(descriptor, "wb") as output:
        _git(
            source, "-c", "tar.umask=0022", "-c", "core.eol=lf",
            "archive", "--format=tar", commit, deadline=deadline, output=output,
        )


@contextmanager
def _private_work_directory(parent: Path, prefix: str) -> Iterator[Path]:
    from source_preparation_process import procutil_module

    work = parent / (prefix + secrets.token_hex(16))
    procutil_module("_daemon_instance_owner").mkdir_private(work)
    try:
        yield work
    finally:
        shutil.rmtree(work)


def _admit(source: Path, commit: str, branch: str, *, deadline: float | None = None) -> tuple[str, str]:
    _remaining(deadline)
    git_command = _git if deadline is None else partial(_git, deadline=deadline)
    if branch not in ("dev", "main") or not _OBJECT_ID.fullmatch(commit):
        raise SourcePreparationError("Select a full commit from the fetched dev or main branch")
    git_dir = source / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink() or (
        getattr(git_dir.lstat(), "st_file_attributes", 0) & 0x400
    ):
        raise SourcePreparationError("Runtime source must be a standalone checkout, not a worktree")
    if Path(git_command(source, "rev-parse", "--show-toplevel")).resolve() != source:
        raise SourcePreparationError("Runtime source must name the exact checkout root")
    head = git_command(source, "rev-parse", "--verify", "HEAD")
    resolved = git_command(source, "rev-parse", "--verify", f"{commit}^{{commit}}")
    if resolved != commit:
        raise SourcePreparationError("Selected source does not resolve to the exact requested commit")
    merged_tip = git_command(source, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")
    if git_command(source, "merge-base", commit, merged_tip) != commit:
        raise SourcePreparationError("Selected commit is not merged into the fetched source branch")
    if git_command(source, "status", "--porcelain=v1", "--untracked-files=all", "--ignored"):
        raise SourcePreparationError("Runtime source contains modified, untracked or ignored files")
    if git_command(source, "rev-parse", "--verify", "HEAD") != head:
        raise SourcePreparationError("Source checkout moved during admission")
    return head, git_command(source, "rev-parse", "--verify", f"{commit}^{{tree}}")


_REMOTE_REF_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def _remote_tracking_ref(ref: str) -> bool:
    if not isinstance(ref, str) or len(ref) > 255:
        return False
    parts = ref.split("/")
    return (
        len(parts) >= 4 and parts[:2] == ["refs", "remotes"]
        and all(
            _REMOTE_REF_COMPONENT.fullmatch(part) is not None
            and ".." not in part and not part.endswith((".", ".lock"))
            for part in parts[2:]
        )
        and parts[-1] != "HEAD"
    )


def admit_adopter(
    source: Path, commit: str, ref: str, *, deadline: float | None = None,
) -> tuple[str, str]:
    """Admit an exact commit merged into one fetched remote-tracking ref of any repository.

    Extraction archives the commit from the object database, so bare repositories, linked
    worktrees and checkouts with local edits are equally admissible. Returns the ref's commit
    and the selected tree; callers re-admit after preparation to prove the ref did not move.
    """
    _remaining(deadline)
    git_command = _git if deadline is None else partial(_git, deadline=deadline)
    if not isinstance(commit, str) or not _OBJECT_ID.fullmatch(commit):
        raise SourcePreparationError("Adopter source requires a full commit object id")
    if not _remote_tracking_ref(ref):
        raise SourcePreparationError(
            "Adopter source requires an explicit fetched remote-tracking ref under refs/remotes/",
        )
    source = source.resolve(strict=True)
    if git_command(source, "rev-parse", "--is-bare-repository") == "true":
        root = Path(git_command(source, "rev-parse", "--absolute-git-dir")).resolve()
    else:
        root = Path(git_command(source, "rev-parse", "--show-toplevel")).resolve()
    if root != source:
        raise SourcePreparationError("Adopter source must name the exact repository or checkout root")
    listed = git_command(
        source, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref,
    ).splitlines()
    rows = [row.split("\0") for row in listed]
    matches = [row for row in rows if len(row) == 3 and row[0] == ref]
    if len(matches) != 1 or matches[0][2]:
        raise SourcePreparationError("Adopter source ref is absent or symbolic")
    if git_command(source, "rev-parse", "--verify", f"{commit}^{{commit}}") != commit:
        raise SourcePreparationError("Selected source does not resolve to the exact requested commit")
    ref_commit = git_command(source, "rev-parse", "--verify", f"{matches[0][1]}^{{commit}}")
    try:
        git_command(source, "merge-base", "--is-ancestor", commit, ref_commit)
    except SourcePreparationError as error:
        raise SourcePreparationError("Selected commit is not merged into the fetched adopter ref") from error
    return ref_commit, git_command(source, "rev-parse", "--verify", f"{commit}^{{tree}}")


def _copy(source: IO[bytes], destination: IO[bytes], *, deadline: float | None = None) -> None:
    while True:
        _remaining(deadline)
        block = source.read(1 << 20)
        if not block:
            return
        destination.write(block)


def _extract_archive(
    archive: Path, destination: Path, *, deadline: float | None = None,
    file_pointer_candidates: list[Path] | None = None,
    include_paths: tuple[str, ...] | None = None,
    archive_stream: tarfile.TarFile | None = None,
) -> None:
    selected: set[tuple[str, ...]] | None = None
    files: set[Path] = set()
    directories: set[Path] = set()
    if include_paths is not None:
        if not isinstance(include_paths, tuple):
            raise SourcePreparationError("Source archive selection requires portable relative paths")
        if not include_paths or any(destination.iterdir()):
            raise SourcePreparationError("Scoped source extraction requires paths and an empty destination")
        selected = set()
        for value in include_paths:
            if not isinstance(value, str) or not value:
                raise SourcePreparationError("Source extraction selection requires relative paths")
            path = PurePosixPath(value)
            if path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
                raise SourcePreparationError("Source extraction selection contains an unsafe path")
            selected.add(path.parts)
    previous_parent: Path | None = None
    with nullcontext(archive_stream) if archive_stream is not None else tarfile.open(archive, "r:") as source:
        for member in source:
            _remaining(deadline)
            name = PurePosixPath(member.name)
            if (
                name.is_absolute() or ".." in name.parts or not name.parts
                or "\\" in member.name or ":" in member.name
            ):
                raise SourcePreparationError("Source archive contains an unsafe path")
            if not (member.isdir() or member.isfile()):
                raise SourcePreparationError("Source archive links and special files are unsupported")
            target = destination.joinpath(*name.parts)
            if selected is not None:
                parents = [
                    destination.joinpath(*name.parts[:index])
                    for index in range(1, len(name.parts))
                ]
                if (
                    target in files or any(parent in files for parent in parents)
                    or member.isfile() and target in directories
                ):
                    raise SourcePreparationError("Source archive contains colliding paths")
                directories.update(parents)
                (directories if member.isdir() else files).add(target)
                if not any(name.parts[:length] in selected for length in range(len(name.parts) + 1)):
                    continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                if target.parent != previous_parent:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    previous_parent = target.parent
                content = source.extractfile(member)
                if content is None:
                    raise SourcePreparationError("Source archive file has no readable content")
                with content, target.open("xb") as output:
                    # The anchored file-pointer grammar starts with "<". Inspect
                    # the buffered archive bytes before copying, not thousands
                    # of freshly extracted files through another filesystem open.
                    if file_pointer_candidates is not None and cast(io.BufferedReader, content).peek(1).startswith(b"<"):
                        file_pointer_candidates.append(target)
                    _copy(content, output, deadline=deadline)
                # Windows chmod only changes read-only status; new files are writable.
                if os.name != "nt" or not member.mode & 0o200:
                    target.chmod(member.mode & 0o777)


def _materialize(
    snapshot: Path, plugin: str, destination: Path, *, deadline: float | None = None,
) -> None:
    _remaining(deadline)
    source = uv_editable_ref.resolve_dual_layout_consumer(
        snapshot, plugin, skip_published_apps=True,
    )
    if source is None:
        fallback = snapshot / plugin if plugin == "worktree-manager" else snapshot / "plugins" / plugin
        raise SourcePreparationError(f"No Python runtime consumer at {fallback.relative_to(snapshot)}")
    def copy_file(source: str, destination: str) -> str:
        with open(source, "rb") as incoming, open(destination, "wb") as output:
            _copy(incoming, output, deadline=deadline)
        shutil.copystat(source, destination)
        return destination

    shutil.copytree(source, destination, copy_function=copy_file if deadline is not None else shutil.copy2)
    materialize_consumer(snapshot, source, destination, deadline=deadline)


def materialize_consumer(
    snapshot: Path, source: Path, destination: Path, *, deadline: float | None = None,
    file_pointer_candidates: list[Path] | None = None,
) -> None:
    """Close one consumer through the same native owners, copied or in-place."""
    _remaining(deadline)
    for metadata in (SOURCE_FILE, "snapshot-provenance.json"):
        if (destination / metadata).exists() or (destination / metadata).is_symlink():
            raise SourcePreparationError("Source payload already contains reserved deployment metadata")
    retired = materializer.find_retired_directory_pointers_in_plugin(destination)
    if retired:
        raise SourcePreparationError("Source payload contains retired directory vendor pointers")
    log = materializer.materialize_file_pointers(
        destination, canonical_root=snapshot, candidates=file_pointer_candidates,
    )
    log.extend(materializer.materialize_uv_editable_ref_into(
        source_consumer_dir=source, dest_consumer_dir=destination, canonical_root=snapshot,
        dest_root=snapshot if destination.is_relative_to(snapshot) else destination,
    ))
    log.extend(materializer.materialize_installer_engine_ref_into(
        source_consumer_dir=source, dest_consumer_dir=destination, canonical_root=snapshot,
        dest_root=snapshot if destination.is_relative_to(snapshot) else destination,
    ))
    log.extend(materializer.materialize_launch_wrapper_assets_into(
        source_consumer_dir=source, dest_consumer_dir=destination, canonical_root=snapshot,
        dest_root=snapshot if destination.is_relative_to(snapshot) else destination,
        reuse_existing=True,
    ))
    log.extend(materializer.materialize_payload_invocation_into(
        source_consumer_dir=source, dest_consumer_dir=destination, canonical_root=snapshot,
    ))
    log.extend(
        f"SKIP {problem}"
        for problem in uv_editable_ref.materialized_local_source_problems(destination)
    )
    refusals = [entry for entry in log if entry.startswith("SKIP ")]
    _remaining(deadline)
    if refusals:
        raise SourcePreparationError("Source materialization refused:\n" + "\n".join(refusals))


def prepare(
    source: Path, commit: str, plugin: str, output: Path, *, branch: str = "dev",
    deadline: float | None = None,
) -> PreparedSource:
    _remaining(deadline)
    git_command = _git if deadline is None else partial(_git, deadline=deadline)
    source = source.resolve(strict=True)
    output = output.resolve()
    if not _PLUGIN.fullmatch(plugin):
        raise SourcePreparationError("Plugin must be one portable plugin identifier")
    publication_root = (output / plugin).resolve()
    if output == source or source in output.parents or (
        publication_root == source or source in publication_root.parents
    ):
        raise SourcePreparationError("Source preparation output must be outside the checkout")
    head, tree = _admit(source, commit, branch, deadline=deadline)
    if os.name == "nt":
        # Prefix the existing volume root before creating a long missing path.
        native_path = cast(Callable[[str], str], getattr(os.path, "_getfinalpathname"))
        output = Path(native_path(output.anchor)).joinpath(*output.parts[1:])
    _private_output_directory(output)
    if os.name == "nt":
        native_path = cast(Callable[[str], str], getattr(os.path, "_getfinalpathname"))
        output = Path(native_path(str(output)))
    prefix = f".prepare-{plugin}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-"
    with _private_work_directory(output, prefix) as work:
        archive = work / "source.tar"
        _archive(source, commit, archive, deadline=deadline)
        snapshot = work / "source"
        snapshot.mkdir()
        _extract_archive(archive, snapshot, deadline=deadline)
        payload = work / plugin
        _materialize(snapshot, plugin, payload, deadline=deadline)
        if git_command(source, "rev-parse", "--verify", "HEAD") != head or git_command(
            source, "status", "--porcelain=v1", "--untracked-files=all", "--ignored",
        ):
            raise SourcePreparationError("Source checkout changed while preparing the selected commit")
        try:
            version = payload_package_version(payload, plugin)
        except SourceIdentityError as error:
            raise SourcePreparationError(str(error)) from error
        digest = _assembly_hash(payload)
        identity = SourceIdentity(
            plugin, version, commit, tree, digest, runtime_version(version, commit, digest),
        )
        (payload / SOURCE_FILE).write_text(
            json.dumps(identity.document(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8", newline="\n",
        )
        read_source_identity(payload, version, plugin=plugin)
        destination = output / plugin / identity.runtime_version
        destination.parent.mkdir(parents=True, exist_ok=True)
        with construction_lease(
            destination.parent, identity.runtime_version, timeout=_remaining(deadline, 60),
        ):
            if destination.exists() or destination.is_symlink():
                if destination.is_symlink():
                    raise SourcePreparationError("Prepared runtime generation must not be linked")
                try:
                    existing = read_source_identity(destination, version, plugin=plugin)
                except SourceIdentityError as error:
                    raise SourcePreparationError(
                        f"Existing prepared generation conflicts with selected inputs: {error}"
                    ) from error
                if existing != identity:
                    raise SourcePreparationError(
                        "Existing prepared generation conflicts with selected inputs"
                    )
                return PreparedSource(destination, identity, reused=True)
            _rename_prepared(payload, destination, deadline=deadline)
            return PreparedSource(destination, identity, reused=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--plugin", required=True, help="Runtime plugin identifier or worktree-manager")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--branch", choices=("dev", "main"), default="dev")
    args = parser.parse_args(argv)
    try:
        prepared = prepare(args.source, args.commit, args.plugin, args.output, branch=args.branch)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"prepare-runtime-source: {error}", file=sys.stderr)
        return 1
    print(json.dumps({
        "payload": str(prepared.payload),
        "identity": prepared.identity.document(),
        "reused": prepared.reused,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
