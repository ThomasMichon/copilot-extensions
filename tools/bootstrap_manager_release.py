"""Prepare the first Manager using an independently selected promoted commit."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from typing import Any, Literal, TypedDict, overload

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "tools"), str(ROOT / "libs/installer-engine"),
    str(ROOT / "libs/versioned-runtime"), str(ROOT / "libs/installation-context"),
]

import _local_promoted_footprint_fs as _local_fs
import artifact_release_discovery as discovery
from artifact_attestation import verify_attestation_subject
import local_install_profile as profiles
import local_install_source as source
from promotion_source_history import PIPELINE_STATE_PATH


def _promoted_footprint() -> Any:
    try:
        from worktree_manager import promoted_footprint

        return promoted_footprint
    except ImportError:
        manager_src = ROOT / "worktree-manager" / "src"
        if manager_src.is_dir() and str(manager_src) not in sys.path:
            sys.path.insert(0, str(manager_src))
        from worktree_manager import promoted_footprint

        return promoted_footprint


@contextmanager
def lease_local_generation(
    local_folder: str | Path, *, deadline: float, expected_commit: str | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Acquire the shared reader lease before validating ``local_folder``."""
    pf = _promoted_footprint()
    folder = pf.parse_promoted_footprint_path(local_folder, source="--local-promoted-footprint")
    # Direct legacy generations/<id> subdir: lease its generation lock before validating.
    if folder.parent.name == _local_fs.GENERATIONS_DIR:
        owner_root = folder.parent.parent
        if (
            os.path.lexists(owner_root / _local_fs.MANIFEST_NAME)
            or os.path.lexists(owner_root / _local_fs.OWNER_MARKER_NAME)
        ):
            direct_rel = f"{_local_fs.GENERATIONS_DIR}/{folder.name}"
            with _local_fs.hold_generation_lease(owner_root, direct_rel, deadline=deadline) as gen_root:
                gen_validated = pf.validate_promoted_directory(gen_root, deadline=deadline)
                if gen_validated.get("kind") != "local-promotion":
                    raise ValueError("Selected local promotion generation has unexpected manifest kind")
                gen_manifest = gen_validated["manifest"]
                if expected_commit is not None and gen_manifest["source_commit"] != expected_commit:
                    raise ValueError(
                        f"Local promoted footprint commit {gen_manifest['source_commit'][:12]} "
                        f"differs from requested {expected_commit[:12]}"
                    )
                yield gen_root, gen_manifest
                return

    last_error: Exception | None = None
    for attempt in range(2):
        # Acquire the root shared rw lease BEFORE validating contents so concurrent
        # constant-target mirrors never race with initial directory/manifest validation.
        with _local_fs.hold_footprint_lease(folder, exclusive=False, deadline=deadline) as leased_root:
            validated = pf.validate_promoted_directory(leased_root, deadline=deadline)
            if validated.get("kind") != "local-promotion":
                raise ValueError(
                    f"Local wheel preparation requires kind='local-promotion', got {validated.get('kind')!r}"
                )
            manifest = validated["manifest"]
            if expected_commit is not None and manifest["source_commit"] != expected_commit:
                raise ValueError(
                    f"Local promoted footprint commit {manifest['source_commit'][:12]} "
                    f"differs from requested {expected_commit[:12]}"
                )
            generation_dir = manifest.get("generation_dir")
            if generation_dir is None:
                yield leased_root, manifest
                return
        # Legacy generation-backed layout: hold the per-generation lease.
        try:
            with _local_fs.hold_generation_lease(folder, generation_dir, deadline=deadline) as gen_root:
                gen_validated = pf.validate_promoted_directory(gen_root, deadline=deadline)
                if gen_validated.get("kind") != "local-promotion":
                    raise ValueError("Selected local promotion generation has unexpected manifest kind")
                gen_manifest = gen_validated["manifest"]
                if (
                    gen_manifest["source_commit"] != manifest["source_commit"]
                    or gen_manifest["source_tree"] != manifest["source_tree"]
                ):
                    raise ValueError("Local promoted generation manifest differs from root selector")
                yield gen_root, gen_manifest
                return
        except _local_fs.LocalPromotionError as error:
            last_error = error
            if attempt == 0 and "Promoted generation is unavailable" in str(error):
                continue
            raise
    assert last_error is not None
    raise last_error


_leased_local_generation = lease_local_generation


def _resolve_local_component(name: str, manifest: dict[str, Any]) -> str:
    """Translate an application name (e.g. ``agent-chat-service``) to its component name."""
    applications = manifest.get("applications")
    if isinstance(applications, dict):
        entry = applications.get(name)
        if isinstance(entry, dict):
            component = entry.get("component")
            if isinstance(component, str) and component:
                return component
    return name


def _verify_local_install_source(
    gen_root: Path, manifest: dict[str, Any], *, deadline: float,
) -> dict[str, Any]:
    source.preparation._remaining(deadline)
    manifest_path = gen_root / source.MANIFEST
    _local_fs.ordinary(manifest_path)
    if not manifest_path.is_file():
        raise ValueError(f"Local promoted footprint is missing {source.MANIFEST}: {gen_root}")
    try:
        record = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid {source.MANIFEST} in local promoted footprint: {error}") from error
    if (
        not isinstance(record, dict)
        or record.get("source_commit") != manifest["source_commit"]
        or record.get("source_tree") != manifest["source_tree"]
    ):
        raise ValueError(
            f"Local promoted footprint {source.MANIFEST} does not match manifest commit "
            f"{manifest['source_commit'][:12]}"
        )
    return record


def prepare_local_snapshot(
    local_folder: Path, output: Path, uv: Path, deadline: float, *,
    component: str, extras: tuple[str, ...] = (), expected_commit: str | None = None,
) -> Path:
    """Prepare one component snapshot using local promoted wheels, with zero GitHub calls."""
    with _leased_local_generation(
        local_folder, deadline=deadline, expected_commit=expected_commit,
    ) as (gen_root, manifest):
        _verify_local_install_source(gen_root, manifest, deadline=deadline)
        resolved_component = _resolve_local_component(component, manifest)
        output.mkdir(parents=True, exist_ok=False)
        result = profiles.prepare_registry_lock(
            gen_root, output / "profile", uv=str(uv), deadline=deadline,
            prepare_profile=True, component=resolved_component, extras=extras,
        )
        return Path(result["snapshot"])


def _emit_progress(message: str) -> None:
    """Write a flushed real-work progress marker to stderr without touching stdout."""
    print(f"[prepare] {message}", file=sys.stderr, flush=True)


def prepare_local_snapshots(
    local_folder: Path, output: Path, uv: Path, deadline: float, *,
    components: tuple[str, ...],
    extras: dict[str, tuple[str, ...]] | None = None,
    expected_commit: str | None = None,
) -> dict[str, Path]:
    """Prepare a portfolio of component snapshots in one leased local-promotion pass."""
    if not components:
        raise ValueError("Local promoted snapshot preparation requires at least one component")
    selected_extras = extras or {}
    with _leased_local_generation(
        local_folder, deadline=deadline, expected_commit=expected_commit,
    ) as (gen_root, manifest):
        _verify_local_install_source(gen_root, manifest, deadline=deadline)
        resolved_pairs: list[tuple[str, str, tuple[str, ...]]] = []
        seen_components: set[str] = set()
        for requested in components:
            resolved_component = _resolve_local_component(requested, manifest)
            if requested in seen_components:
                continue
            seen_components.add(requested)
            component_extras = selected_extras.get(requested)
            if component_extras is None:
                component_extras = selected_extras.get(resolved_component, ())
            resolved_pairs.append((requested, resolved_component, component_extras))
        output.mkdir(parents=True, exist_ok=False)
        snapshots: dict[str, Path] = {}
        for index, (requested, resolved_component, component_extras) in enumerate(resolved_pairs, start=1):
            _emit_progress(f"({index}/{len(resolved_pairs)}) {requested}")
            profile_dir = output / "profiles" / requested
            profile_dir.parent.mkdir(parents=True, exist_ok=True)
            result = profiles.prepare_registry_lock(
                gen_root, profile_dir, uv=str(uv), deadline=deadline,
                prepare_profile=True, component=resolved_component, extras=component_extras,
            )
            snapshots[requested] = Path(result["snapshot"])
            _emit_progress(f"({index}/{len(resolved_pairs)}) {requested}: ready")
        return snapshots


def prepare_local(
    local_folder: Path, output: Path, uv: Path, deadline: float, *,
    components: tuple[str, ...] = ("worktree-manager",),
    extras: dict[str, tuple[str, ...]] | None = None,
    expected_commit: str | None = None,
    published_applications: bool = False,
) -> Path:
    """Export an application footprint from one leased local-promotion generation."""
    import application_footprint

    if not components:
        raise ValueError("Local promoted preparation requires at least one component")
    selected_extras = extras or {}
    with _leased_local_generation(
        local_folder, deadline=deadline, expected_commit=expected_commit,
    ) as (gen_root, manifest):
        _verify_local_install_source(gen_root, manifest, deadline=deadline)
        resolved_pairs: list[tuple[str, tuple[str, ...]]] = []
        seen_components: set[str] = set()
        for requested in components:
            resolved_component = _resolve_local_component(requested, manifest)
            if resolved_component in seen_components:
                continue
            seen_components.add(resolved_component)
            component_extras = selected_extras.get(resolved_component)
            if component_extras is None:
                component_extras = selected_extras.get(requested, ())
            resolved_pairs.append((resolved_component, component_extras))
        output.mkdir(parents=True, exist_ok=False)
        snapshots: dict[str, str] = {}
        for index, (name, component_extras) in enumerate(resolved_pairs, start=1):
            _emit_progress(f"({index}/{len(resolved_pairs)}) {name}")
            profile_dir = output / name / "profile" if len(resolved_pairs) > 1 else output / "profile"
            profile_dir.parent.mkdir(parents=True, exist_ok=True)
            result = profiles.prepare_registry_lock(
                gen_root, profile_dir, uv=str(uv), deadline=deadline,
                prepare_profile=True, component=name, extras=component_extras,
            )
            snapshots[name] = str(result["snapshot"])
            _emit_progress(f"({index}/{len(resolved_pairs)}) {name}: ready")
        _emit_progress(f"exporting footprint ({len(resolved_pairs)} application(s))")
        return application_footprint.export_prepared(
            snapshots, output, published_applications=published_applications, deadline=deadline,
        )


def export_local_marketplace(
    local_folder: Path, output: Path, deadline: float, *, expected_commit: str | None = None,
) -> Path:
    """Materialize the marketplace tree from a validated local promoted footprint."""
    with _leased_local_generation(
        local_folder, deadline=deadline, expected_commit=expected_commit,
    ) as (gen_root, _manifest):
        candidate = gen_root / "marketplace"
        if os.path.lexists(candidate):
            _local_fs.ordinary(candidate)
            if not candidate.is_dir():
                raise ValueError(f"Local promoted marketplace path is not a directory: {candidate}")
            tree = candidate
        else:
            tree = gen_root / "source"
            _local_fs.ordinary(tree)
            if not tree.is_dir():
                raise ValueError(f"Local promoted footprint is missing source directory: {tree}")
        _local_fs.ordinary_tree(tree, deadline=deadline)
        if os.path.lexists(tree / ".changefiles"):
            raise ValueError(f"Local promoted footprint unexpectedly contains .changefiles: {tree}")

        def _copy_regular(src: str, dst: str) -> str:
            source.preparation._remaining(deadline)
            info = os.lstat(src)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Local promoted marketplace contains a non-ordinary file: {src}")
            with open(src, "rb") as reader, open(dst, "xb") as writer:
                source.preparation._copy(reader, writer, deadline=deadline)
            if os.name != "nt":
                os.chmod(dst, 0o755 if info.st_mode & 0o111 else 0o644)
            return dst

        shutil.copytree(tree, output, symlinks=False, copy_function=_copy_regular)
        return output


class ReleaseInputsUnavailable(ValueError):
    """The selected source has no published first-party artifact."""


class _ReleaseAccess(TypedDict, total=False):
    runner: discovery.ReleaseRunner
    verify_subject: discovery.SubjectVerifier


def prepare_snapshot(checkout: Path, commit: str, repository: str, output: Path, uv: Path, deadline: float,
                     *, component: str, extras: tuple[str, ...] = (),
                     runner: discovery.ReleaseRunner | None = None) -> Path:
    provenance = source.preparation._git(
        checkout, "ls-tree", "--name-only", commit, "--", PIPELINE_STATE_PATH,
        deadline=deadline,
    )
    if not provenance:
        raise ReleaseInputsUnavailable("Selected source predates the published wheel channel")
    if provenance != PIPELINE_STATE_PATH:
        raise ValueError("Selected source returned ambiguous promotion provenance")
    source.preparation._private_output_directory(output.parent)
    source.preparation_process.procutil_module("_daemon_instance_owner").mkdir_private(output)
    release = output / "release"
    release.mkdir()
    access: _ReleaseAccess = {
        "runner": runner,
        "verify_subject": partial(verify_attestation_subject, runner=runner),
    } if runner is not None else {}
    _emit_progress(f"{component}: discovering release")
    discovered = discovery.discover_promoted_source(
        release, repository=repository, repo=checkout, main_commit=commit, deadline=deadline,
        **access,
    )
    if discovered is None:
        raise ReleaseInputsUnavailable("Selected commit has no published release index")
    index, assets = discovered
    entries = [e for e in index["artifacts"] if e.get("component", e.get("plugin")) == component]
    if not entries:
        raise ReleaseInputsUnavailable(f"Selected release has no {component} artifact")
    if len(entries) != 1:
        raise ValueError(f"Selected release has ambiguous {component} artifacts")
    entry, = entries
    standalone = "component" in entry
    key = ("standalone:" if standalone else "") + component
    inputs = output / "inputs"
    _emit_progress(f"{component}: composing source closure")
    record = source.compose(checkout, commit, None, inputs, projects=(key,),
                            closed_wheel_source=True, deadline=deadline)
    inputs = Path(source.native_retained_path(inputs))
    tree = inputs / "source"
    _emit_progress(f"{component}: verifying release artifact")
    binding = discovery.read_selected_source_artifact(
        release, index=index, assets=assets, repository=repository, component=("standalone-" if standalone else "") + component,
        version=entry["version"], candidate_root=tree,
        **access,
    )
    if binding is None:
        raise ValueError(f"Selected {component} artifact disappeared after release admission")
    manifest, _ = binding
    _, _, payloads, identities = source._source_projects(tree, record, (key,))
    if identities[key].package_version != manifest["version"]:
        raise ValueError(f"{component} version differs from its selected source")
    pool = inputs / "wheels" / component
    pool.mkdir(parents=True)
    with zipfile.ZipFile(release / entry["filename"]) as archive:
        for row in manifest["wheels"]:
            filename = row["filename"]
            if Path(filename).name != filename:
                raise ValueError("Invalid wheel filename")
            with archive.open(filename) as src, (pool / filename).open("xb") as dst:
                shutil.copyfileobj(src, dst)
    record["projects"][key] = {
        "payload": payloads[key].relative_to(inputs).as_posix(), "source": identities[key].document(),
        "wheels": pool.relative_to(inputs).as_posix(), "artifact": manifest,
    }
    (inputs / source.MANIFEST).write_text(json.dumps(record), encoding="utf-8")
    _emit_progress(f"{component}: resolving native dependencies")
    result = profiles.prepare_registry_lock(inputs, output / "profile", uv=str(uv), deadline=deadline,
                                           prepare_profile=True, component=component, extras=extras)
    return Path(result["snapshot"])


def _github_runner(command: list[str]) -> discovery.ReleaseRunner:
    @overload
    def run(
        argv: list[str], *, timeout: float = 120, binary: Literal[False] = False,
        verification: bool = False,
    ) -> subprocess.CompletedProcess[str]: ...

    @overload
    def run(
        argv: list[str], *, timeout: float = 120, binary: Literal[True],
        verification: bool = False,
    ) -> subprocess.CompletedProcess[bytes]: ...

    def run(
        argv: list[str], *, timeout: float = 120, binary: bool = False,
        verification: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        environment = os.environ.copy()
        environment.pop("ARTIFACT_VERIFY_TOKEN", None)
        result = subprocess.run(
            [*command, *argv], capture_output=True, text=not binary,
            env=environment, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        diagnostics = [result.stderr]
        if result.returncode:
            diagnostics.append(result.stdout[:8192] if binary else result.stdout)
        for stream in diagnostics:
            messages = ("could not mint", "using ambient auth")
            refused = (
                any(message.encode("ascii") in stream.lower() for message in messages)
                if isinstance(stream, bytes)
                else any(message in stream.lower() for message in messages)
            )
            if refused:
                raise ValueError("Repository-scoped GitHub authentication is unavailable")
        return result
    return run


def prepare(checkout: Path, commit: str, repository: str, output: Path, uv: Path, deadline: float) -> Path:
    import application_footprint

    snapshot = prepare_snapshot(checkout, commit, repository, output, uv, deadline, component="worktree-manager")
    _emit_progress("exporting footprint (worktree-manager)")
    return application_footprint.export({"worktree-manager": snapshot}, output / "footprint", deadline=deadline)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path)
    parser.add_argument("--commit")
    parser.add_argument("--repository")
    parser.add_argument("--local-promoted-footprint")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--component", action="append")
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--snapshots", action="store_true")
    parser.add_argument("--application-extras", type=json.loads)
    parser.add_argument("--uv", type=Path)
    parser.add_argument("--deadline", type=float)
    parser.add_argument("--github-command", type=json.loads)
    parser.add_argument("--index-host", action="store_true")
    parser.add_argument("--chat-host", action="store_true")
    parser.add_argument("--frozen-seeds", nargs=2, metavar=("MAIN", "DEV"))
    parser.add_argument("--published-applications", action="store_true")
    parser.add_argument(
        "--toolchain-source", choices=("governed", "seasoned-public"), default="governed",
        help="frozen build-toolchain source; seasoned-public is for GitHub-hosted runners only",
    )
    args = parser.parse_args(argv)
    if args.local_promoted_footprint is not None:
        if args.checkout is not None or args.repository is not None:
            parser.error("--local-promoted-footprint cannot be combined with --checkout or --repository")
        if args.frozen_seeds or args.github_command is not None or args.toolchain_source != "governed":
            parser.error(
                "--local-promoted-footprint cannot be combined with --frozen-seeds, "
                "--github-command, or --toolchain-source"
            )
    else:
        if args.checkout is None or not args.commit or not args.repository:
            parser.error("--checkout, --commit, and --repository are required unless --local-promoted-footprint is set")
    if args.published_applications and not (
        args.component and (args.frozen_seeds or args.local_promoted_footprint is not None)
    ):
        parser.error("--published-applications requires a component roster and --frozen-seeds or --local-promoted-footprint")
    if args.toolchain_source != "governed" and not (args.frozen_seeds and args.component):
        parser.error("--toolchain-source requires a component roster and --frozen-seeds")
    if args.toolchain_source != "governed" and not (
        os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    ):
        parser.error("--toolchain-source seasoned-public is only for GitHub-hosted runners; "
                     "managed machines keep the governed package feed")
    if args.snapshot and (
        len(args.component or []) != 1 or args.snapshots or args.marketplace or args.frozen_seeds
    ):
        parser.error("--snapshot requires one component and no footprint or marketplace export")
    if args.snapshots and (
        not args.component or args.local_promoted_footprint is None
        or args.marketplace or args.frozen_seeds or args.published_applications
    ):
        parser.error("--snapshots requires --local-promoted-footprint and at least one --component")
    if args.github_command is not None and (
        not args.snapshot or not isinstance(args.github_command, list)
        or not 1 <= len(args.github_command) <= 64
        or any(not isinstance(value, str) or not value or any(char in value for char in "\r\n\0")
               for value in args.github_command)
    ):
        parser.error("--github-command requires a bounded command vector and --snapshot")
    if args.index_host and "agent-index" not in (args.component or []):
        parser.error("--index-host requires agent-index")
    if args.chat_host and "chat-service" not in (args.component or []):
        parser.error("--chat-host requires chat-service")
    extras: dict[str, tuple[str, ...]] = {}
    if args.application_extras is not None:
        if (
            not isinstance(args.application_extras, dict)
            or len(args.application_extras) > 64
            or set(args.application_extras) - set(args.component or [])
        ):
            parser.error("--application-extras must be an object mapping selected components to extra lists")
        for comp_name, raw_values in args.application_extras.items():
            if (
                not isinstance(comp_name, str)
                or not isinstance(raw_values, list)
                or len(raw_values) > 64
                or any(
                    not isinstance(v, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", v)
                    for v in raw_values
                )
                or len(set(raw_values)) != len(raw_values)
            ):
                parser.error(f"Invalid --application-extras entry for {comp_name!r}")
            if raw_values:
                extras[comp_name] = tuple(raw_values)
    if args.index_host:
        extras["agent-index"] = tuple(dict.fromkeys((*extras.get("agent-index", ()), "server", "store")))
    if args.chat_host:
        extras["chat-service"] = tuple(dict.fromkeys((*extras.get("chat-service", ()), "service")))
    output = args.output.absolute()
    deadline = args.deadline if args.deadline is not None else time.monotonic() + 1500
    source.preparation._remaining(deadline)
    if args.local_promoted_footprint is not None:
        local_folder = _promoted_footprint().parse_promoted_footprint_path(
            args.local_promoted_footprint, source="--local-promoted-footprint",
        )
        if args.marketplace:
            if args.component:
                parser.error("marketplace export takes no component selection")
            export_local_marketplace(local_folder, output, deadline, expected_commit=args.commit)
            return 0
        uv = str(args.uv) if args.uv is not None else shutil.which("uv")
        if not uv:
            parser.error("Manager preparation requires uv")
        if args.snapshot:
            snapshot = prepare_local_snapshot(
                local_folder, output, Path(uv), deadline,
                component=args.component[0], extras=extras.get(args.component[0], ()),
                expected_commit=args.commit,
            )
            print(json.dumps({"snapshot": str(snapshot)}, sort_keys=True))
        elif args.snapshots:
            snaps = prepare_local_snapshots(
                local_folder, output, Path(uv), deadline,
                components=tuple(args.component), extras=extras,
                expected_commit=args.commit,
            )
            print(json.dumps({name: str(path) for name, path in snaps.items()}, sort_keys=True))
        elif args.component:
            print(prepare_local(
                local_folder, output, Path(uv), deadline,
                components=tuple(args.component), extras=extras,
                expected_commit=args.commit,
                published_applications=args.published_applications,
            ))
        else:
            print(prepare_local(
                local_folder, output, Path(uv), deadline,
                expected_commit=args.commit,
            ))
        return 0
    uv = str(args.uv) if args.uv is not None else shutil.which("uv")
    if not uv:
        parser.error("Manager preparation requires uv")
    assert args.checkout is not None and isinstance(args.commit, str) and isinstance(args.repository, str)
    checkout = args.checkout.resolve(strict=True)
    if args.snapshot:
        try:
            snapshot = prepare_snapshot(
                checkout, args.commit, args.repository, output, Path(uv), deadline,
                component=args.component[0], extras=extras.get(args.component[0], ()),
                **({"runner": _github_runner(args.github_command)}
                   if args.github_command is not None else {}),
            )
        except ReleaseInputsUnavailable as error:
            print(f"Released wheel inputs unavailable: {error}", file=sys.stderr)
            return 3
        print(json.dumps({"snapshot": str(snapshot)}, sort_keys=True))
    elif args.marketplace:
        if args.component or args.frozen_seeds:
            parser.error("marketplace export takes no component selection")
        archive = output.with_suffix(".tar")
        source.preparation._archive(checkout, args.commit, archive, deadline=deadline)
        output.mkdir()
        source.preparation._extract_archive(archive, output, deadline=deadline)
    elif args.component:
        import application_footprint

        components = tuple(args.component)
        if args.frozen_seeds:
            snapshots = application_footprint.prepare_frozen(
                checkout, args.commit, args.frozen_seeds[0], args.frozen_seeds[1], output,
                components=components, uv=uv, deadline=deadline, extras=extras,
                published_applications=args.published_applications,
                source_policy=args.toolchain_source,
            )
        else:
            output.mkdir()
            snapshots = {}
            for index, name in enumerate(components, start=1):
                _emit_progress(f"({index}/{len(components)}) {name}")
                snapshots[name] = str(prepare_snapshot(
                    checkout, args.commit, args.repository, output / name, Path(uv),
                    deadline, component=name, extras=extras.get(name, ()),
                ))
                _emit_progress(f"({index}/{len(components)}) {name}: ready")
        _emit_progress(f"exporting footprint ({len(components)} application(s))")
        print(application_footprint.export_prepared(
            snapshots, output, published_applications=args.published_applications, deadline=deadline,
        ))
    elif args.frozen_seeds:
        parser.error("frozen preparation requires an explicit component roster")
    else:
        print(prepare(checkout, args.commit, args.repository, output, Path(uv), deadline))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
