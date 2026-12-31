"""Prepare the first Manager using an independently selected promoted commit."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from typing import Any, TypedDict, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "tools"), str(ROOT / "libs/installer-engine"),
    str(ROOT / "libs/versioned-runtime"), str(ROOT / "libs/installation-context"),
]

import _local_promoted_footprint_fs as _local_fs
import artifact_release_discovery as discovery
from artifact_attestation import _run_win_serialized, verify_attestation_subject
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


def _check_local_manifest(
    pf: Any, target: Path, *, deadline: float, expected_commit: str | None = None,
    root_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    validated = pf.validate_promoted_directory(target, deadline=deadline)
    if validated.get("kind") != "local-promotion":
        raise ValueError(f"Local wheel preparation requires kind='local-promotion', got {validated.get('kind')!r}")
    manifest: dict[str, Any] = validated["manifest"]
    if expected_commit is not None and manifest["source_commit"] != expected_commit:
        raise ValueError(
            f"Local promoted footprint commit {manifest['source_commit'][:12]} "
            f"differs from requested {expected_commit[:12]}"
        )
    if root_manifest is not None and (
        manifest["source_commit"] != root_manifest["source_commit"]
        or manifest["source_tree"] != root_manifest["source_tree"]
    ):
        raise ValueError("Local promoted generation manifest differs from root selector")
    return manifest


@contextmanager
def lease_local_generation(
    local_folder: str | Path, *, deadline: float, expected_commit: str | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Acquire the shared reader lease before validating ``local_folder``."""
    pf = _promoted_footprint()
    folder = pf.parse_promoted_footprint_path(local_folder, source="--local-promoted-footprint")
    if folder.parent.name == _local_fs.GENERATIONS_DIR:
        owner_root = folder.parent.parent
        if (
            os.path.lexists(owner_root / _local_fs.MANIFEST_NAME)
            or os.path.lexists(owner_root / _local_fs.OWNER_MARKER_NAME)
        ):
            with _local_fs.hold_generation_lease(
                owner_root, f"{_local_fs.GENERATIONS_DIR}/{folder.name}", deadline=deadline,
            ) as gen_root:
                yield gen_root, _check_local_manifest(pf, gen_root, deadline=deadline, expected_commit=expected_commit)
                return

    last_error: Exception | None = None
    for attempt in range(2):
        with _local_fs.hold_footprint_lease(folder, exclusive=False, deadline=deadline) as leased_root:
            manifest = _check_local_manifest(pf, leased_root, deadline=deadline, expected_commit=expected_commit)
            generation_dir = manifest.get("generation_dir")
            if generation_dir is None:
                yield leased_root, manifest
                return
        try:
            with _local_fs.hold_generation_lease(folder, generation_dir, deadline=deadline) as gen_root:
                yield gen_root, _check_local_manifest(pf, gen_root, deadline=deadline, root_manifest=manifest)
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
    return _prepare_leased_local(
        local_folder, output, uv, deadline, (component,),
        {component: extras} if extras else None, expected_commit, nested=False, key_by_resolved=False,
    )[component]


def _emit_progress(message: str) -> None:
    print(f"[prepare] {message}", file=sys.stderr, flush=True)


def _resolve_local_pairs(
    components: tuple[str, ...], manifest: dict[str, Any],
    extras: dict[str, tuple[str, ...]] | None, *, key_by_resolved: bool,
) -> list[tuple[str, str, tuple[str, ...]]]:
    sel = extras or {}
    pairs: list[tuple[str, str, tuple[str, ...]]] = []
    seen: set[str] = set()
    for req in components:
        res = _resolve_local_component(req, manifest)
        key = res if key_by_resolved else req
        if key in seen:
            continue
        seen.add(key)
        ce = sel.get(key)
        pairs.append((key, res, sel.get(req if key_by_resolved else res, ()) if ce is None else ce))
    return pairs


def _prepare_local_profiles(
    gen_root: Path, output: Path, uv: Path, deadline: float,
    pairs: list[tuple[str, str, tuple[str, ...]]], *, nested_profiles: bool,
) -> dict[str, Path]:
    output.mkdir(parents=True, exist_ok=False)
    snapshots: dict[str, Path] = {}
    for index, (label, component, comp_extras) in enumerate(pairs, start=1):
        _emit_progress(f"({index}/{len(pairs)}) {label}")
        profile_dir = output / "profiles" / label if nested_profiles else (output / label / "profile" if len(pairs) > 1 else output / "profile")
        profile_dir.parent.mkdir(parents=True, exist_ok=True)
        result = profiles.prepare_registry_lock(
            gen_root, profile_dir, uv=str(uv), deadline=deadline,
            prepare_profile=True, component=component, extras=comp_extras,
        )
        snapshots[label] = Path(result["snapshot"])
        _emit_progress(f"({index}/{len(pairs)}) {label}: ready")
    return snapshots


def _prepare_leased_local(
    local_folder: Path, output: Path, uv: Path, deadline: float,
    components: tuple[str, ...], extras: dict[str, tuple[str, ...]] | None,
    expected_commit: str | None, *, nested: bool, key_by_resolved: bool | None = None,
) -> dict[str, Path]:
    if not components:
        raise ValueError("Local promoted preparation requires at least one component")
    with _leased_local_generation(local_folder, deadline=deadline, expected_commit=expected_commit) as (gen_root, manifest):
        _verify_local_install_source(gen_root, manifest, deadline=deadline)
        pairs = _resolve_local_pairs(components, manifest, extras, key_by_resolved=not nested if key_by_resolved is None else key_by_resolved)
        return _prepare_local_profiles(gen_root, output, uv, deadline, pairs, nested_profiles=nested)


def prepare_local_snapshots(
    local_folder: Path, output: Path, uv: Path, deadline: float, *,
    components: tuple[str, ...], extras: dict[str, tuple[str, ...]] | None = None,
    expected_commit: str | None = None,
) -> dict[str, Path]:
    """Prepare a portfolio of component snapshots in one leased local-promotion pass."""
    return _prepare_leased_local(local_folder, output, uv, deadline, components, extras, expected_commit, nested=True)


def prepare_local(
    local_folder: Path, output: Path, uv: Path, deadline: float, *,
    components: tuple[str, ...] = ("worktree-manager",),
    extras: dict[str, tuple[str, ...]] | None = None,
    expected_commit: str | None = None, published_applications: bool = False,
) -> Path:
    """Export an application footprint from one leased local-promotion generation."""
    import application_footprint

    snaps = _prepare_leased_local(local_folder, output, uv, deadline, components, extras, expected_commit, nested=False)
    _emit_progress(f"exporting footprint ({len(snaps)} application(s))")
    return application_footprint.export_prepared(
        {k: str(v) for k, v in snaps.items()}, output,
        published_applications=published_applications, deadline=deadline,
    )


def export_local_marketplace(
    local_folder: Path, output: Path, deadline: float, *, expected_commit: str | None = None,
) -> Path:
    """Materialize the marketplace tree from a validated local promoted footprint."""
    with _leased_local_generation(local_folder, deadline=deadline, expected_commit=expected_commit) as (gen_root, _):
        candidate = gen_root / "marketplace"
        tree = candidate if os.path.lexists(candidate) else gen_root / "source"
        _local_fs.ordinary(tree)
        if not tree.is_dir():
            raise ValueError(f"Local promoted {'marketplace' if tree == candidate else 'source'} directory missing: {tree}")
        _local_fs.ordinary_tree(tree, deadline=deadline)
        if os.path.lexists(tree / ".changefiles"):
            raise ValueError(f"Local promoted footprint unexpectedly contains .changefiles: {tree}")

        def _copy_regular(src: str, dst: str) -> str:
            source.preparation._remaining(deadline)
            info = os.lstat(src)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Local promoted marketplace contains a non-ordinary file: {src}")
            with open(src, "rb") as r, open(dst, "xb") as w:
                source.preparation._copy(r, w, deadline=deadline)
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


_RELEASE_DOWNLOAD_WORKERS = 4


def _populate_released_inputs(
    checkout: Path, commit: str, repository: str, output: Path, deadline: float, *,
    components: tuple[str, ...],
    main_head: str | None = None,
    runner: discovery.ReleaseRunner | None = None,
) -> tuple[Path, dict[str, Any]]:
    if not components or len(components) > 64 or len(set(components)) != len(components):
        raise ValueError("Released preparation requires bounded unique components")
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
    _emit_progress(f"discovering release ({len(components)} component(s))")
    discovered = discovery.discover_promoted_source(
        release, repository=repository, repo=checkout, main_commit=commit, deadline=deadline,
        **access,
    )
    if discovered is None:
        raise ReleaseInputsUnavailable("Selected commit has no published release index")
    index, assets = discovered
    matched: list[tuple[str, dict[str, Any], bool, str]] = []
    for comp in components:
        entries = [e for e in index["artifacts"] if e.get("component", e.get("plugin")) == comp]
        if not entries:
            raise ReleaseInputsUnavailable(f"Selected release has no {comp} artifact")
        if len(entries) != 1:
            raise ValueError(f"Selected release has ambiguous {comp} artifacts")
        entry, = entries
        standalone = "component" in entry
        matched.append((comp, entry, standalone, ("standalone:" if standalone else "") + comp))
    projects = tuple(key for _comp, _entry, _standalone, key in matched)
    inputs = output / "inputs"
    _emit_progress(f"composing source closure ({len(components)} component(s))")
    record = source.compose(
        checkout, commit, main_head, inputs, finalized_main=main_head is not None,
        projects=projects, closed_wheel_source=True, deadline=deadline,
    )
    inputs = Path(source.native_retained_path(inputs))
    tree = inputs / "source"
    _emit_progress(f"verifying release artifacts ({len(matched)} component(s))")

    def _verify(item: tuple[str, dict[str, Any], bool, str]) -> tuple[str, dict[str, Any], str, dict[str, Any], str]:
        comp, entry, standalone, key = item
        source.preparation._remaining(deadline)
        binding = discovery.read_selected_source_artifact(
            release, index=index, assets=assets, repository=repository,
            component=("standalone-" if standalone else "") + comp,
            version=entry["version"], candidate_root=tree, **access,
        )
        if binding is None:
            raise ValueError(f"Selected {comp} artifact disappeared after release admission")
        return comp, entry, key, binding[0], binding[1]

    verified: dict[str, tuple[dict[str, Any], str, dict[str, Any], str]] = {}
    if len(matched) == 1:
        c, e, k, m, d = _verify(matched[0])
        verified[c] = (e, k, m, d)
    else:
        errors: list[BaseException] = []
        with ThreadPoolExecutor(max_workers=min(_RELEASE_DOWNLOAD_WORKERS, len(matched))) as pool:
            for future in as_completed([pool.submit(_verify, item) for item in matched]):
                try:
                    c, e, k, m, d = future.result()
                    verified[c] = (e, k, m, d)
                except BaseException as exc:
                    errors.append(exc)
        if errors:
            fatal = [err for err in errors if not isinstance(err, ReleaseInputsUnavailable)]
            raise fatal[0] if fatal else errors[0]
    _, _, payloads, identities = source._source_projects(tree, record, projects)
    for comp, _entry, standalone, key in matched:
        entry, _k, manifest, manifest_digest = verified[comp]
        if identities[key].package_version != manifest["version"]:
            raise ValueError(f"{comp} version differs from its selected source")
        pool_dir = inputs / "wheels" / comp
        pool_dir.mkdir(parents=True)
        with zipfile.ZipFile(release / entry["filename"]) as archive:
            for row in manifest["wheels"]:
                filename = row["filename"]
                if Path(filename).name != filename:
                    raise ValueError("Invalid wheel filename")
                with archive.open(filename) as src, (pool_dir / filename).open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        primary_role = "standalone" if standalone else "plugin"
        primary_rows = [row for row in manifest["wheels"] if row.get("role") == primary_role] or manifest["wheels"][:1]
        if len(primary_rows) != 1:
            raise ValueError(f"Selected {comp} artifact has ambiguous primary wheel")
        primary = primary_rows[0]
        record_key = "worktree-manager" if key == "standalone:worktree-manager" else key
        source_doc = identities[key].document()
        record["projects"][record_key] = {
            "payload": payloads[key].relative_to(inputs).as_posix(),
            "source": source_doc,
            "wheels": pool_dir.relative_to(inputs).as_posix(),
            "artifact": manifest,
            "input_mode": "closed-wheels",
            "source_artifact": {
                "schema": "copilot-extensions.source-associated-wheel",
                "version": 1,
                "source": source_doc,
                "wheel": {
                    "name": primary.get("name", comp),
                    "version": manifest["version"],
                    "filename": primary["filename"],
                    "sha256": primary.get("sha256", ""),
                },
                "provenance": {
                    "repository": repository,
                    "tag": f"python-artifacts-{index.get('dev_head', '')}",
                    "artifact_id": entry.get("artifact_id", ""),
                    "filename": entry["filename"],
                    "sha256": entry.get("sha256", ""),
                    "manifest_sha256": manifest_digest,
                },
            },
        }
    (inputs / source.MANIFEST).write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    return inputs, record


def prepare_snapshot(checkout: Path, commit: str, repository: str, output: Path, uv: Path, deadline: float,
                     *, component: str, extras: tuple[str, ...] = (),
                     runner: discovery.ReleaseRunner | None = None) -> Path:
    import inspect
    inputs, _record = _populate_released_inputs(
        checkout, commit, repository, output, deadline,
        components=(component,), main_head=None, runner=runner,
    )
    _emit_progress(f"{component}: resolving native dependencies")
    if "move_closed_source" in inspect.signature(profiles.prepare_registry_lock).parameters:
        result = profiles.prepare_registry_lock(
            inputs, output / "profile", uv=str(uv), deadline=deadline,
            prepare_profile=True, component=component, extras=extras,
            move_closed_source=True,
        )
    else:
        result = profiles.prepare_registry_lock(
            inputs, output / "profile", uv=str(uv), deadline=deadline,
            prepare_profile=True, component=component, extras=extras,
        )
    return Path(result["snapshot"])


_DEFAULT_PREPARE_SNAPSHOT = prepare_snapshot


def prepare_released_snapshots(
    checkout: Path, commit: str, repository: str, output: Path, uv: Path, deadline: float, *,
    components: tuple[str, ...],
    extras: dict[str, tuple[str, ...]] | None = None,
    main_head: str | None = None,
    runner: discovery.ReleaseRunner | None = None,
) -> dict[str, Path]:
    """Prepare 1..N component snapshots from CI-published attested release wheels."""
    import inspect
    inputs, record = _populate_released_inputs(
        checkout, commit, repository, output, deadline,
        components=components, main_head=main_head, runner=runner,
    )
    selected_extras = {c: list(v) for c, v in (extras or {}).items() if v}
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode("utf-8")).hexdigest()
    _emit_progress(f"resolving native dependencies ({len(components)} component(s))")
    if "move_closed_source" in inspect.signature(profiles.prepare_applications).parameters:
        snapshots = profiles.prepare_applications(
            inputs, output / "profiles", list(components),
            extras=selected_extras, uv=str(uv), deadline=deadline,
            source_record_sha256=digest, move_closed_source=True,
        )
    else:
        snapshots = profiles.prepare_applications(
            inputs, output / "profiles", list(components),
            extras=selected_extras, uv=str(uv), deadline=deadline,
            source_record_sha256=digest,
        )
    return {name: Path(path) for name, path in snapshots.items()}


_UNAVAILABLE_GH_MARKERS = (
    "could not mint",
    "using ambient auth",
    "refusing ambient authentication",
    "gh cli not found on path",
    "repository-scoped github access requires a configured account",
)


_STRIP_GH_ENV = frozenset(
    "ARTIFACT_VERIFY_TOKEN GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN "
    "GH_HOST GH_REPO GH_DEBUG GH_FORCE_TTY GH_HTTP_UNIX_SOCKET".split()
)


def _github_runner(command: list[str]) -> discovery.ReleaseRunner:
    lock, attest_lock, resolved, direct = threading.Lock(), threading.Lock(), [False], ["", ""]
    scoped = len(command) >= 6 and command[-5:-2] == ["repos", "gh", "--require-account"] and command[-1] == "--"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _chk(res: subprocess.CompletedProcess[Any], *, binary: bool) -> None:
        for s in (res.stderr, *([res.stdout[:8192] if binary else res.stdout] if res.returncode else [])):
            low = s.lower()
            if any((m.encode("ascii") if isinstance(low, bytes) else m) in low for m in _UNAVAILABLE_GH_MARKERS):
                raise ReleaseInputsUnavailable("Repository-scoped GitHub authentication is unavailable")

    def run(argv: list[str], *, timeout: float = 120, binary: bool = False, verification: bool = False) -> subprocess.CompletedProcess[Any]:
        if not resolved[0] and scoped:
            with lock:
                if not resolved[0]:
                    gh = shutil.which("gh") or ""
                    if gh:
                        pe = {k: v for k, v in os.environ.items() if k != "ARTIFACT_VERIFY_TOKEN"}
                        try:
                            p = subprocess.run([*command, "auth", "token"], capture_output=True, text=True, env=pe, timeout=min(timeout, 60), creationflags=flags)
                        except FileNotFoundError as e:
                            raise ReleaseInputsUnavailable("Repository-scoped GitHub CLI is unavailable") from e
                        _chk(p, binary=False)
                        t = p.stdout.strip() if p.returncode == 0 else ""
                        if 1 <= len(t) <= 512 and not any(c.isspace() or ord(c) < 32 for c in t):
                            direct[0], direct[1] = gh, t
                    resolved[0] = True
        tok = direct[1]
        if tok:
            env = {k: v for k, v in os.environ.items() if k.upper() not in _STRIP_GH_ENV and not k.upper().startswith("AGENT_WORKTREES_IDENTITY_VAULT_")}
            env.update(GH_TOKEN=tok, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_PAGER="cat")
            cmd = [direct[0], *argv]
        else:
            env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_VERIFY_TOKEN"}
            cmd = [*command, *argv]
        try:
            res = (
                _run_win_serialized(attest_lock, cmd, binary=binary, env=env, timeout=timeout, flags=flags)
                if os.name == "nt" and argv[:1] == ["attestation"]
                else subprocess.run(cmd, capture_output=True, text=not binary, env=env, timeout=timeout, creationflags=flags)
            )
        except FileNotFoundError as e:
            raise ReleaseInputsUnavailable("Repository-scoped GitHub CLI is unavailable") from e
        if tok and res.returncode:
            tv: Any = tok.encode("utf-8") if binary else tok
            rv: Any = b"[redacted]" if binary else "[redacted]"
            res = subprocess.CompletedProcess(res.args, res.returncode, res.stdout.replace(tv, rv) if res.stdout else res.stdout, res.stderr.replace(tv, rv) if res.stderr else res.stderr)
        _chk(res, binary=binary)
        return res
    return cast(discovery.ReleaseRunner, run)


def prepare(checkout: Path, commit: str, repository: str, output: Path, uv: Path, deadline: float) -> Path:
    import application_footprint

    snapshot = prepare_snapshot(checkout, commit, repository, output, uv, deadline, component="worktree-manager")
    _emit_progress("exporting footprint (worktree-manager)")
    return application_footprint.export({"worktree-manager": snapshot}, output / "footprint", deadline=deadline)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for flag, kw in (
        ("--checkout", {"type": Path}), ("--commit", {}), ("--main-head", {}), ("--repository", {}),
        ("--local-promoted-footprint", {}), ("--output", {"type": Path, "required": True}),
        ("--marketplace", {"action": "store_true"}), ("--component", {"action": "append"}),
        ("--snapshot", {"action": "store_true"}), ("--snapshots", {"action": "store_true"}),
        ("--application-extras", {"type": json.loads}), ("--uv", {"type": Path}),
        ("--deadline", {"type": float}), ("--github-command", {"type": json.loads}),
        ("--index-host", {"action": "store_true"}), ("--chat-host", {"action": "store_true"}),
        ("--frozen-seeds", {"nargs": 2, "metavar": ("MAIN", "DEV")}),
        ("--published-applications", {"action": "store_true"}),
    ):
        parser.add_argument(flag, **cast(dict[str, Any], kw))
    parser.add_argument(
        "--toolchain-source", choices=("governed", "seasoned-public"), default="governed",
        help="frozen build-toolchain source; seasoned-public is for GitHub-hosted runners only",
    )
    args = parser.parse_args(argv)
    local_fp = args.local_promoted_footprint
    comps = args.component or []
    if local_fp is not None:
        if args.checkout is not None or args.repository is not None:
            parser.error("--local-promoted-footprint cannot be combined with --checkout or --repository")
        if args.frozen_seeds or args.github_command is not None or args.toolchain_source != "governed":
            parser.error("--local-promoted-footprint cannot be combined with --frozen-seeds, --github-command, or --toolchain-source")
    elif args.checkout is None or not args.commit or not args.repository:
        parser.error("--checkout, --commit, and --repository are required unless --local-promoted-footprint is set")
    if args.published_applications and not (comps and (args.frozen_seeds or local_fp is not None)):
        parser.error("--published-applications requires a component roster and --frozen-seeds or --local-promoted-footprint")
    if args.toolchain_source != "governed":
        if not (args.frozen_seeds and comps):
            parser.error("--toolchain-source requires a component roster and --frozen-seeds")
        if not (os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"):
            parser.error("--toolchain-source seasoned-public is only for GitHub-hosted runners; managed machines keep the governed package feed")
    if args.snapshot and (len(comps) != 1 or args.snapshots or args.marketplace or args.frozen_seeds):
        parser.error("--snapshot requires one component and no footprint or marketplace export")
    if args.snapshots and (not comps or args.marketplace or args.frozen_seeds or args.published_applications):
        parser.error("--snapshots requires at least one --component")
    if args.github_command is not None and (
        (not args.snapshot and not args.snapshots and not comps) or args.frozen_seeds
        or not isinstance(args.github_command, list) or not 1 <= len(args.github_command) <= 64
        or any(not isinstance(v, str) or not v or any(c in v for c in "\r\n\0") for v in args.github_command)
    ):
        parser.error("--github-command requires a bounded command vector and release selection")
    extras: dict[str, tuple[str, ...]] = {}
    if args.application_extras is not None:
        if not isinstance(args.application_extras, dict) or len(args.application_extras) > 64 or set(args.application_extras) - set(comps):
            parser.error("--application-extras must be an object mapping selected components to extra lists")
        for cn, rv in args.application_extras.items():
            if not isinstance(cn, str) or not isinstance(rv, list) or len(rv) > 64 or any(not isinstance(v, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", v) for v in rv) or len(set(rv)) != len(rv):
                parser.error(f"Invalid --application-extras entry for {cn!r}")
            if rv:
                extras[cn] = tuple(rv)
    for flag_on, flag_name, comp_key, extra_vals in (
        (args.index_host, "--index-host", "agent-index", ("server", "store")),
        (args.chat_host, "--chat-host", "chat-service", ("service",)),
    ):
        if flag_on:
            if comp_key not in comps:
                parser.error(f"{flag_name} requires {comp_key}")
            extras[comp_key] = tuple(dict.fromkeys((*extras.get(comp_key, ()), *extra_vals)))
    output = args.output.absolute()
    deadline = args.deadline if args.deadline is not None else time.monotonic() + 1500
    source.preparation._remaining(deadline)
    if local_fp is not None:
        local_folder = _promoted_footprint().parse_promoted_footprint_path(local_fp, source="--local-promoted-footprint")
        if args.marketplace:
            if comps:
                parser.error("marketplace export takes no component selection")
            export_local_marketplace(local_folder, output, deadline, expected_commit=args.commit)
            return 0
    uv = str(args.uv) if args.uv is not None else shutil.which("uv")
    if not uv:
        parser.error("Manager preparation requires uv")
    uv_path = Path(uv)
    if local_fp is not None:
        if args.snapshot:
            comp = comps[0]
            print(json.dumps({"snapshot": str(prepare_local_snapshot(local_folder, output, uv_path, deadline, component=comp, extras=extras.get(comp, ()), expected_commit=args.commit))}, sort_keys=True))
        elif args.snapshots:
            print(json.dumps({k: str(v) for k, v in prepare_local_snapshots(local_folder, output, uv_path, deadline, components=tuple(comps), extras=extras, expected_commit=args.commit).items()}, sort_keys=True))
        else:
            print(prepare_local(local_folder, output, uv_path, deadline, components=tuple(comps or ("worktree-manager",)), extras=extras, expected_commit=args.commit, published_applications=args.published_applications))
        return 0
    assert args.checkout is not None and isinstance(args.commit, str) and isinstance(args.repository, str)
    checkout, commit, repo = args.checkout.resolve(strict=True), args.commit, args.repository
    runner = _github_runner(args.github_command) if args.github_command is not None else None
    try:
        if args.snapshot:
            comp = args.component[0]
            snap = prepare_snapshot(checkout, commit, repo, output, uv_path, deadline, component=comp, extras=extras.get(comp, ()), **({"runner": runner} if runner is not None else {}))
            print(json.dumps({"snapshot": str(snap)}, sort_keys=True))
        elif args.snapshots:
            snaps = prepare_released_snapshots(checkout, commit, repo, output, uv_path, deadline, components=tuple(args.component), extras=extras, main_head=args.main_head, runner=runner)
            print(json.dumps({k: str(v) for k, v in snaps.items()}, sort_keys=True))
        elif args.marketplace:
            if args.component or args.frozen_seeds:
                parser.error("marketplace export takes no component selection")
            archive = output.with_suffix(".tar")
            source.preparation._archive(checkout, commit, archive, deadline=deadline)
            output.mkdir()
            source.preparation._extract_archive(archive, output, deadline=deadline)
        elif args.component:
            import application_footprint
            components = tuple(args.component)
            if args.frozen_seeds:
                snapshots = application_footprint.prepare_frozen(checkout, commit, args.frozen_seeds[0], args.frozen_seeds[1], output, components=components, uv=uv, deadline=deadline, extras=extras, published_applications=args.published_applications, source_policy=args.toolchain_source)
            elif prepare_snapshot is _DEFAULT_PREPARE_SNAPSHOT:
                snaps = prepare_released_snapshots(checkout, commit, repo, output, uv_path, deadline, components=components, extras=extras, main_head=args.main_head, runner=runner)
                snapshots = {k: str(v) for k, v in snaps.items()}
            else:
                output.mkdir()
                snapshots = {}
                for i, name in enumerate(components, start=1):
                    _emit_progress(f"({i}/{len(components)}) {name}")
                    snapshots[name] = str(prepare_snapshot(checkout, commit, repo, output / name, uv_path, deadline, component=name, extras=extras.get(name, ())))
                    _emit_progress(f"({i}/{len(components)}) {name}: ready")
            _emit_progress(f"exporting footprint ({len(components)} application(s))")
            print(application_footprint.export_prepared(snapshots, output, published_applications=args.published_applications, deadline=deadline))
        elif args.frozen_seeds:
            parser.error("frozen preparation requires an explicit component roster")
        else:
            print(prepare(checkout, commit, repo, output, uv_path, deadline))
    except ReleaseInputsUnavailable as error:
        if args.snapshot or args.snapshots or (args.component and not args.frozen_seeds):
            print(f"Released wheel inputs unavailable: {error}", file=sys.stderr)
            return 3
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
