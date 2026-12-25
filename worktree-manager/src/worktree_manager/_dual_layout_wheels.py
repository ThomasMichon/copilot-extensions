"""Local wheel dependency-graph validation, manifest rewriting, and metadata preservation."""
from __future__ import annotations

import base64
import csv
import email.parser
import hashlib
import io
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

from agent_procutil import no_window_kwargs
from packaging.markers import InvalidMarker, Marker, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from ._dual_layout_fs import check_ordinary_path, is_link_or_reparse_point

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_DIST_NAME_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def normalize_dist_name(name: str) -> str:
    return _DIST_NAME_RE.sub("-", name.strip()).lower()


@dataclass(frozen=True)
class LocalWheelInfo:
    path: Path
    dist_name: str
    version: Version
    requires_python: str
    provides_extras: frozenset[str]
    requires_dist: tuple[str, ...]
    digest: str


@dataclass(frozen=True)
class LocalSourceBinding:
    dist_name: str
    target_path: Path
    kind: Literal["wheel", "dir"]
    marker: str | None
    extra: str | None
    group: str | None = None


@dataclass(frozen=True)
class LocalProjectInfo:
    path: Path
    dist_name: str
    version: Version
    dependencies: tuple[str, ...]
    optional_dependencies: dict[str, tuple[str, ...]]
    source_bindings: dict[str, tuple[LocalSourceBinding, ...]]


@dataclass(frozen=True)
class ResolvedLocalGraph:
    active_projects: tuple[LocalProjectInfo, ...]
    active_dir_paths: tuple[Path, ...]
    active_wheel_infos: dict[str, LocalWheelInfo]
    unclosed_reqs: tuple[str, ...]
    project_requested_extras: dict[str, set[str]]
    wheel_requested_extras: dict[str, set[str]]


def _clean_env() -> dict[str, str]:
    clean_env = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
    }
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONUTF8"] = "1"
    return clean_env


def venv_site_packages(venv_python: Path, *, root: Path | None = None) -> Path:
    proc = subprocess.run(
        [str(venv_python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=30,
        check=False,
        **no_window_kwargs(),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(
            f"Cannot locate site-packages for slot venv {venv_python}: "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    site_packages = Path(proc.stdout.strip().splitlines()[-1])
    if root is not None:
        check_ordinary_path(site_packages, root=root)
    else:
        check_ordinary_path(site_packages)
    if not site_packages.is_dir():
        raise RuntimeError(f"Slot venv site-packages directory is missing: {site_packages}")
    return site_packages


def _parse_requirement(raw: str) -> Requirement:
    try:
        return Requirement(raw)
    except InvalidRequirement as exc:
        raise RuntimeError(f"Invalid PEP 508 dependency requirement {raw!r}: {exc}") from exc


def _parse_version(raw: str, *, label: str) -> Version:
    try:
        return Version(raw)
    except InvalidVersion as exc:
        raise RuntimeError(f"Invalid PEP 440 version {raw!r} for {label}: {exc}") from exc


def target_marker_env() -> dict[str, str]:
    return {key: str(value) for key, value in default_environment().items()}


def _target_python_version() -> Version:
    return Version(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")


def _walk_relative_ordinary(base: Path, raw_path: str, *, boundary: Path) -> Path | None:
    if not raw_path or Path(raw_path).is_absolute():
        return None
    boundary_r = boundary.resolve()
    current = base.resolve()
    for part in Path(raw_path).parts:
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
        else:
            current = current / part
        if is_link_or_reparse_point(current):
            raise ValueError(f"Local uv.sources path traverses a link or reparse point: {current}")
        resolved = current.resolve()
        if resolved != boundary_r and boundary_r not in resolved.parents:
            return None
    return current


def inspect_local_wheels(
    wheel_paths: list[Path], *, wheel_inputs: Any, deadline: float,
) -> dict[Path, LocalWheelInfo]:
    limits = wheel_inputs.WheelLimits(64 << 20, 256 << 20, 64 << 20, 4 << 20, 20_000, 100, 1 << 20)
    info_by_path: dict[Path, LocalWheelInfo] = {}
    for whl in wheel_paths:
        check_ordinary_path(whl)
        if not whl.is_file() or whl.suffix != ".whl":
            raise RuntimeError(f"Expected ordinary wheel archive: {whl}")
        whl_resolved = whl.resolve()
        if whl_resolved in info_by_path:
            continue
        with whl.open("rb") as stream:
            facts = wheel_inputs.inspect_archive(stream, limits=limits, deadline=deadline)
        digest = "sha256:" + hashlib.sha256(whl.read_bytes()).hexdigest()
        dist_name = normalize_dist_name(facts.name)
        provides_extras = frozenset(
            normalize_dist_name(extra)
            for extra in facts.provides_extras
            if isinstance(extra, str) and extra.strip()
        )
        requires_dist = tuple(req for req in facts.requires_dist if isinstance(req, str) and req.strip())
        info_by_path[whl_resolved] = LocalWheelInfo(
            path=whl,
            dist_name=dist_name,
            version=_parse_version(str(facts.version), label=f"local wheel {whl.name}"),
            requires_python=str(facts.requires_python or "").strip(),
            provides_extras=provides_extras,
            requires_dist=requires_dist,
            digest=digest,
        )
    return info_by_path


def _format_optional_requires_dist(raw_req: str, group_key: str) -> str:
    req = _parse_requirement(raw_req)
    base = req.name
    if req.extras:
        base += f"[{','.join(sorted(req.extras))}]"
    if str(req.specifier):
        base += str(req.specifier)
    if req.url:
        base += f" @ {req.url}"
    extra_clause = f'extra == "{group_key}"'
    if req.marker is not None:
        return f"{base}; ({req.marker}) and {extra_clause}"
    return f"{base}; {extra_clause}"


def _matching_source_bindings(
    bindings: tuple[LocalSourceBinding, ...],
    *,
    current_extra: str,
    env: dict[str, str],
) -> list[LocalSourceBinding]:
    matched: list[LocalSourceBinding] = []
    seen: set[tuple[str, Path]] = set()
    for binding in bindings:
        if binding.group is not None:
            continue
        if binding.extra is not None and normalize_dist_name(binding.extra) != current_extra:
            continue
        if binding.marker is not None:
            try:
                if not Marker(binding.marker).evaluate(env):
                    continue
            except InvalidMarker as exc:
                raise RuntimeError(
                    f"Invalid tool.uv.sources marker {binding.marker!r} for {binding.dist_name}: {exc}"
                ) from exc
        key = (binding.kind, binding.target_path)
        if key not in seen:
            seen.add(key)
            matched.append(binding)
    return matched


def _raise_conflicting_sources(dep_name: str, matched: list[LocalSourceBinding]) -> NoReturn:
    kinds = {b.kind for b in matched}
    if kinds == {"wheel"}:
        raise RuntimeError(f"Duplicate active local wheel distribution in closure: {dep_name}")
    if kinds == {"dir"}:
        raise RuntimeError(f"Duplicate active local directory distribution in closure: {dep_name}")
    raise RuntimeError(
        f"Conflicting active local wheel and directory sources for distribution: {dep_name}"
    )


def _binding_matches_context(
    bindings: tuple[LocalSourceBinding, ...],
    *,
    current_extra: str,
    env: dict[str, str],
) -> bool:
    return bool(_matching_source_bindings(bindings, current_extra=current_extra, env=env))


def collect_projects_and_validate_graph(
    project_dirs: list[Path],
    wheel_info_by_path: dict[Path, LocalWheelInfo],
    *,
    build_root: Path,
    target_env: dict[str, str],
) -> ResolvedLocalGraph:
    if not project_dirs:
        raise RuntimeError("No primary project directory supplied for local graph resolution")
    wheels_by_name: dict[str, list[LocalWheelInfo]] = {}
    for info in wheel_info_by_path.values():
        wheels_by_name.setdefault(info.dist_name, []).append(info)

    raw_projects: list[
        tuple[Path, Path, str, Version, tuple[str, ...], dict[str, tuple[str, ...]], dict[str, Any]]
    ] = []
    seen_proj_paths: set[Path] = set()
    for proj_dir in project_dirs:
        proj_resolved = proj_dir.resolve()
        if proj_resolved in seen_proj_paths:
            continue
        manifest = proj_dir / "pyproject.toml"
        if not manifest.is_file():
            continue
        data: dict[str, Any] = tomllib.loads(manifest.read_text(encoding="utf-8"))
        project = data.get("project")
        if not isinstance(project, dict):
            continue
        raw_name = project.get("name")
        raw_ver = project.get("version")
        if not isinstance(raw_name, str) or not isinstance(raw_ver, str):
            continue
        dist_name = normalize_dist_name(raw_name)
        version = _parse_version(raw_ver, label=f"local project {raw_name}")
        raw_deps = project.get("dependencies")
        deps = tuple(r for r in raw_deps if isinstance(r, str)) if isinstance(raw_deps, list) else ()
        opt_deps: dict[str, tuple[str, ...]] = {}
        raw_opt = project.get("optional-dependencies")
        if isinstance(raw_opt, dict):
            for grp_key, grp_reqs in raw_opt.items():
                if isinstance(grp_key, str) and isinstance(grp_reqs, list):
                    opt_deps[normalize_dist_name(grp_key)] = tuple(
                        r for r in grp_reqs if isinstance(r, str)
                    )
        seen_proj_paths.add(proj_resolved)
        raw_projects.append((proj_dir, proj_resolved, dist_name, version, deps, opt_deps, data))

    known_project_dirs: dict[Path, str] = {
        proj_resolved: dist_name for _, proj_resolved, dist_name, *_ in raw_projects
    }
    projects_by_path: dict[Path, LocalProjectInfo] = {}
    for proj_dir, proj_resolved, dist_name, version, deps, opt_deps, data in raw_projects:
        bindings: dict[str, list[LocalSourceBinding]] = {}
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        if isinstance(sources, dict):
            for key, raw_decl in sources.items():
                entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    raw_path = entry.get("path")
                    if not isinstance(raw_path, str) or not raw_path.strip():
                        continue
                    cand = _walk_relative_ordinary(proj_dir, raw_path, boundary=build_root)
                    if cand is None:
                        continue
                    cand_resolved = cand.resolve()
                    marker_val = entry.get("marker")
                    extra_val = entry.get("extra")
                    group_val = entry.get("group")
                    marker = marker_val if isinstance(marker_val, str) else None
                    extra = extra_val if isinstance(extra_val, str) else None
                    group = group_val if isinstance(group_val, str) else None
                    if cand_resolved in wheel_info_by_path:
                        whl_info = wheel_info_by_path[cand_resolved]
                        if normalize_dist_name(key) != whl_info.dist_name:
                            raise RuntimeError(
                                f"Local wheel source {key!r} does not match wheel distribution {whl_info.dist_name!r}"
                            )
                        bindings.setdefault(whl_info.dist_name, []).append(
                            LocalSourceBinding(
                                dist_name=whl_info.dist_name,
                                target_path=cand_resolved,
                                kind="wheel",
                                marker=marker,
                                extra=extra,
                                group=group,
                            )
                        )
                    elif cand_resolved in known_project_dirs:
                        dep_dist = known_project_dirs[cand_resolved]
                        if normalize_dist_name(key) != dep_dist:
                            raise RuntimeError(
                                f"Local directory source {key!r} does not match project distribution {dep_dist!r}"
                            )
                        bindings.setdefault(dep_dist, []).append(
                            LocalSourceBinding(
                                dist_name=dep_dist,
                                target_path=cand_resolved,
                                kind="dir",
                                marker=marker,
                                extra=extra,
                                group=group,
                            )
                        )
        projects_by_path[proj_resolved] = LocalProjectInfo(
            path=proj_dir,
            dist_name=dist_name,
            version=version,
            dependencies=deps,
            optional_dependencies=opt_deps,
            source_bindings={k: tuple(v) for k, v in bindings.items()},
        )

    primary_resolved = project_dirs[0].resolve()
    if primary_resolved not in projects_by_path:
        raise RuntimeError(
            f"Primary project manifest is missing [project].name or [project].version: {project_dirs[0]}"
        )
    primary_proj = projects_by_path[primary_resolved]
    python_ver = _target_python_version()
    queue: list[tuple[Literal["project", "wheel"], Path | str, str]] = [("project", primary_resolved, "")]
    visited: set[tuple[str, Path | str, str]] = set()
    active_dir_projects: dict[str, LocalProjectInfo] = {primary_proj.dist_name: primary_proj}
    active_dir_paths: list[Path] = []
    active_dir_seen: set[Path] = {primary_resolved}
    active_wheel_infos: dict[str, LocalWheelInfo] = {}
    wheel_requested_extras: dict[str, set[str]] = {}
    project_requested_extras: dict[str, set[str]] = {}
    extra_install_reqs: list[str] = []
    seen_extra_reqs: set[str] = set()

    def _select_active_source(
        dep_name: str,
        *,
        kind: Literal["project", "wheel"],
        node_key: Path | str,
        extra_name: str,
    ) -> tuple[Literal["wheel", "dir"], Path] | None:
        if kind == "project" and isinstance(node_key, Path):
            proj_bindings = projects_by_path[node_key].source_bindings.get(dep_name)
            if proj_bindings is not None:
                matched = _matching_source_bindings(
                    proj_bindings, current_extra=extra_name, env=target_env,
                )
                if not matched:
                    return None
                if len(matched) > 1:
                    _raise_conflicting_sources(dep_name, matched)
                return matched[0].kind, matched[0].target_path

        declaring_active = [
            proj for proj in active_dir_projects.values() if dep_name in proj.source_bindings
        ]
        if declaring_active:
            matched_active: list[LocalSourceBinding] = []
            seen_active: set[tuple[str, Path]] = set()
            for proj in declaring_active:
                extras_ctx = ["", *sorted(project_requested_extras.get(proj.dist_name, ()))]
                for ctx_extra in extras_ctx:
                    for item in _matching_source_bindings(
                        proj.source_bindings[dep_name], current_extra=ctx_extra, env=target_env,
                    ):
                        item_key = (item.kind, item.target_path)
                        if item_key not in seen_active:
                            seen_active.add(item_key)
                            matched_active.append(item)
            if not matched_active:
                return None
            if len(matched_active) > 1:
                _raise_conflicting_sources(dep_name, matched_active)
            return matched_active[0].kind, matched_active[0].target_path

        if dep_name in active_wheel_infos:
            return "wheel", active_wheel_infos[dep_name].path.resolve()
        if dep_name in active_dir_projects:
            return "dir", active_dir_projects[dep_name].path.resolve()

        if any(dep_name in proj.source_bindings for proj in projects_by_path.values()):
            return None

        unmapped_wheels = wheels_by_name.get(dep_name, [])
        unmapped_dirs = [
            proj for proj in projects_by_path.values() if proj.dist_name == dep_name
        ]
        if unmapped_wheels and unmapped_dirs:
            raise RuntimeError(
                f"Conflicting active local wheel and directory sources for distribution: {dep_name}"
            )
        if len(unmapped_wheels) > 1:
            raise RuntimeError(f"Duplicate active local wheel distribution in closure: {dep_name}")
        if unmapped_wheels:
            return "wheel", unmapped_wheels[0].path.resolve()
        if len(unmapped_dirs) > 1:
            raise RuntimeError(f"Duplicate active local directory distribution in closure: {dep_name}")
        if unmapped_dirs:
            return "dir", unmapped_dirs[0].path.resolve()
        return None

    while queue:
        kind, node_key, extra_name = queue.pop(0)
        if (kind, node_key, extra_name) in visited:
            continue
        visited.add((kind, node_key, extra_name))
        if kind == "project":
            if not isinstance(node_key, Path):
                continue
            proj = projects_by_path[node_key]
            if extra_name:
                if extra_name not in proj.optional_dependencies:
                    raise RuntimeError(
                        f"Local project {proj.dist_name!r} does not provide requested extra {extra_name!r}"
                    )
                raw_reqs = proj.optional_dependencies[extra_name]
            else:
                raw_reqs = proj.dependencies
            eval_env = target_env
        else:
            if not isinstance(node_key, str):
                continue
            whl = active_wheel_infos[node_key]
            raw_reqs = whl.requires_dist
            eval_env = {**target_env, "extra": extra_name}

        for req_str in raw_reqs:
            req = _parse_requirement(req_str)
            if req.marker is not None and not req.marker.evaluate(eval_env):
                continue
            dep_name = normalize_dist_name(req.name)
            req_extras = sorted({normalize_dist_name(e) for e in req.extras})

            selected = _select_active_source(
                dep_name, kind=kind, node_key=node_key, extra_name=extra_name,
            )
            if selected is not None and selected[0] == "wheel":
                if dep_name in active_dir_projects:
                    raise RuntimeError(
                        f"Conflicting active local wheel and directory sources for distribution: {dep_name}"
                    )
                selected_whl = wheel_info_by_path[selected[1]]
                prior_whl = active_wheel_infos.get(dep_name)
                if prior_whl is not None and prior_whl.path.resolve() != selected_whl.path.resolve():
                    raise RuntimeError(
                        f"Duplicate active local wheel distribution in closure: {dep_name}"
                    )
                if selected_whl.requires_python:
                    try:
                        py_spec = SpecifierSet(selected_whl.requires_python)
                    except InvalidSpecifier as exc:
                        raise RuntimeError(
                            f"Invalid Requires-Python {selected_whl.requires_python!r} on wheel "
                            f"{selected_whl.path.name}: {exc}"
                        ) from exc
                    if not py_spec.contains(python_ver, prereleases=True):
                        raise RuntimeError(
                            f"Local wheel {selected_whl.dist_name}=={selected_whl.version} requires Python "
                            f"{selected_whl.requires_python!r}, incompatible with {python_ver}"
                        )
                if not req.specifier.contains(selected_whl.version, prereleases=True):
                    raise RuntimeError(
                        f"Local wheel {selected_whl.dist_name}=={selected_whl.version} does not satisfy "
                        f"requirement {req_str!r}"
                    )
                for req_extra in req_extras:
                    if req_extra not in selected_whl.provides_extras:
                        raise RuntimeError(
                            f"Local wheel {selected_whl.dist_name}=={selected_whl.version} does not provide "
                            f"requested extra {req_extra!r} from requirement {req_str!r}"
                        )
                    wheel_requested_extras.setdefault(dep_name, set()).add(req_extra)
                active_wheel_infos[dep_name] = selected_whl
                queue.append(("wheel", dep_name, ""))
                for req_extra in req_extras:
                    queue.append(("wheel", dep_name, req_extra))
            elif selected is not None and selected[0] == "dir":
                if dep_name in active_wheel_infos:
                    raise RuntimeError(
                        f"Conflicting active local wheel and directory sources for distribution: {dep_name}"
                    )
                dir_resolved = selected[1]
                dep_proj = projects_by_path[dir_resolved]
                prior_proj = active_dir_projects.get(dep_name)
                if prior_proj is not None and prior_proj.path.resolve() != dir_resolved:
                    raise RuntimeError(
                        f"Duplicate active local directory distribution in closure: {dep_name}"
                    )
                if not req.specifier.contains(dep_proj.version, prereleases=True):
                    raise RuntimeError(
                        f"Local project {dep_proj.dist_name}=={dep_proj.version} does not satisfy "
                        f"requirement {req_str!r}"
                    )
                active_dir_projects[dep_name] = dep_proj
                if dir_resolved not in active_dir_seen:
                    active_dir_seen.add(dir_resolved)
                    active_dir_paths.append(dep_proj.path)
                queue.append(("project", dir_resolved, ""))
                for req_extra in req_extras:
                    if req_extra not in dep_proj.optional_dependencies:
                        raise RuntimeError(
                            f"Local project {dep_proj.dist_name} does not provide requested extra "
                            f"{req_extra!r} from requirement {req_str!r}"
                        )
                    project_requested_extras.setdefault(dep_name, set()).add(req_extra)
                    queue.append(("project", dir_resolved, req_extra))
            elif kind == "wheel":
                if req.url:
                    raise RuntimeError(
                        f"Local wheel {node_key} declares unsupported direct URL dependency: {req_str!r}"
                    )
                extras_part = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
                clean_req = f"{req.name}{extras_part}{req.specifier}"
                if clean_req not in seen_extra_reqs:
                    seen_extra_reqs.add(clean_req)
                    extra_install_reqs.append(clean_req)

    return ResolvedLocalGraph(
        active_projects=tuple(active_dir_projects.values()),
        active_dir_paths=tuple(active_dir_paths),
        active_wheel_infos=active_wheel_infos,
        unclosed_reqs=tuple(extra_install_reqs),
        project_requested_extras=project_requested_extras,
        wheel_requested_extras=wheel_requested_extras,
    )


def _should_drop_wheel_req(
    dep_name: str,
    *,
    active_wheels: set[str],
    proj_bindings_map: dict[str, tuple[LocalSourceBinding, ...]],
    current_extra: str,
    target_env: dict[str, str],
) -> bool:
    if dep_name not in active_wheels:
        return False
    proj_bindings = proj_bindings_map.get(dep_name)
    if proj_bindings is not None:
        return _binding_matches_context(
            proj_bindings, current_extra=current_extra, env=target_env,
        )
    return True


def _split_wheel_reqs(
    reqs: list[Any],
    *,
    active_wheels: set[str],
    proj_bindings_map: dict[str, tuple[LocalSourceBinding, ...]],
    current_extra: str,
    target_env: dict[str, str],
) -> tuple[list[Any], list[str]]:
    kept: list[Any] = []
    dropped: list[str] = []
    for req in reqs:
        if (
            isinstance(req, str)
            and (m := _REQ_NAME_RE.match(req)) is not None
            and _should_drop_wheel_req(
                normalize_dist_name(m.group(1)),
                active_wheels=active_wheels,
                proj_bindings_map=proj_bindings_map,
                current_extra=current_extra,
                target_env=target_env,
            )
        ):
            dropped.append(req)
        else:
            kept.append(req)
    return kept, dropped


def rewrite_manifests_for_closed_wheels(
    project_dirs: list[Path],
    wheel_info_by_path: dict[Path, LocalWheelInfo],
    *,
    active_wheels: set[str],
    active_project_paths: set[Path],
    target_env: dict[str, str],
    build_root: Path,
    policy: Any,
) -> dict[str, list[str]]:
    """Strip local wheel source entries from build-context manifests, keeping inactive requirements."""
    omitted_requires: dict[str, list[str]] = {}
    for proj_dir in project_dirs:
        manifest = proj_dir / "pyproject.toml"
        if not manifest.is_file():
            continue
        data: dict[str, Any] = tomllib.loads(manifest.read_text(encoding="utf-8"))
        changed = False
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        proj_bindings: dict[str, list[LocalSourceBinding]] = {}
        if isinstance(sources, dict):
            for key in list(sources):
                raw_decl = sources[key]
                entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
                kept: list[Any] = []
                for entry in entries:
                    raw_path = entry.get("path") if isinstance(entry, dict) else None
                    if isinstance(raw_path, str) and raw_path.strip():
                        cand = _walk_relative_ordinary(proj_dir, raw_path, boundary=build_root)
                        if cand is not None and cand.resolve() in wheel_info_by_path:
                            cand_resolved = cand.resolve()
                            expected_dist = wheel_info_by_path[cand_resolved].dist_name
                            if normalize_dist_name(key) != expected_dist:
                                raise RuntimeError(
                                    f"Local wheel source {key!r} does not match wheel distribution {expected_dist!r}"
                                )
                            marker_val = entry.get("marker") if isinstance(entry, dict) else None
                            extra_val = entry.get("extra") if isinstance(entry, dict) else None
                            group_val = entry.get("group") if isinstance(entry, dict) else None
                            proj_bindings.setdefault(expected_dist, []).append(
                                LocalSourceBinding(
                                    dist_name=expected_dist,
                                    target_path=cand_resolved,
                                    kind="wheel",
                                    marker=marker_val if isinstance(marker_val, str) else None,
                                    extra=extra_val if isinstance(extra_val, str) else None,
                                    group=group_val if isinstance(group_val, str) else None,
                                )
                            )
                            changed = True
                            continue
                    kept.append(entry)
                if len(kept) != len(entries):
                    if not kept:
                        del sources[key]
                    else:
                        sources[key] = kept if isinstance(raw_decl, list) else kept[0]
        project = data.get("project")
        if (
            isinstance(project, dict)
            and active_wheels
            and proj_dir.resolve() in active_project_paths
        ):
            raw_proj_name = project.get("name")
            proj_dist = normalize_dist_name(raw_proj_name) if isinstance(raw_proj_name, str) else ""
            proj_bindings_map = {k: tuple(v) for k, v in proj_bindings.items()}
            deps = project.get("dependencies")
            if isinstance(deps, list):
                new_deps, dropped_deps = _split_wheel_reqs(
                    deps,
                    active_wheels=active_wheels,
                    proj_bindings_map=proj_bindings_map,
                    current_extra="",
                    target_env=target_env,
                )
                if dropped_deps:
                    project["dependencies"] = new_deps
                    changed = True
                    if proj_dist:
                        omitted_requires.setdefault(proj_dist, []).extend(dropped_deps)
            opt_deps = project.get("optional-dependencies")
            if isinstance(opt_deps, dict):
                for group_key, group_reqs in list(opt_deps.items()):
                    if isinstance(group_key, str) and isinstance(group_reqs, list):
                        new_reqs, dropped_opt = _split_wheel_reqs(
                            group_reqs,
                            active_wheels=active_wheels,
                            proj_bindings_map=proj_bindings_map,
                            current_extra=normalize_dist_name(group_key),
                            target_env=target_env,
                        )
                        if dropped_opt:
                            opt_deps[group_key] = new_reqs
                            changed = True
                            if proj_dist:
                                omitted_requires.setdefault(proj_dist, []).extend(
                                    _format_optional_requires_dist(req, group_key)
                                    for req in dropped_opt
                                )
        if changed:
            policy._write_toml(manifest, data)
    return omitted_requires


def restore_preserved_requires_dist(
    site_packages: Path, omitted_requires: dict[str, list[str]],
) -> None:
    """Restore original wheel Requires-Dist metadata into built packages and refresh RECORD."""
    if not omitted_requires:
        return
    parser = email.parser.Parser()
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        metadata_path = dist_info / "METADATA"
        if not metadata_path.is_file() or is_link_or_reparse_point(metadata_path):
            continue
        raw_text = metadata_path.read_text(encoding="utf-8")
        msg = parser.parsestr(raw_text)
        raw_name = msg.get("Name")
        if not isinstance(raw_name, str):
            continue
        dist_name = normalize_dist_name(raw_name)
        to_add = omitted_requires.get(dist_name)
        if not to_add:
            continue
        existing = set(msg.get_all("Requires-Dist", []))
        missing_lines = [f"Requires-Dist: {req}" for req in to_add if req not in existing]
        if not missing_lines:
            continue
        line_sep = "\r\n" if "\r\n" in raw_text else "\n"
        blank_sep = line_sep + line_sep
        if blank_sep in raw_text:
            headers, body = raw_text.split(blank_sep, 1)
            updated = headers + line_sep + line_sep.join(missing_lines) + blank_sep + body
        else:
            stripped = raw_text.rstrip("\r\n")
            updated = stripped + line_sep + line_sep.join(missing_lines) + line_sep
        updated_bytes = updated.encode("utf-8")
        metadata_path.write_bytes(updated_bytes)
        record_path = dist_info / "RECORD"
        if record_path.is_file() and not is_link_or_reparse_point(record_path):
            meta_rel = f"{dist_info.name}/METADATA"
            digest_b64 = base64.urlsafe_b64encode(
                hashlib.sha256(updated_bytes).digest()
            ).rstrip(b"=").decode("ascii")
            rows: list[list[str]] = []
            with record_path.open("r", encoding="utf-8", newline="") as stream:
                for row in csv.reader(stream):
                    if row and row[0] == meta_rel:
                        rows.append([meta_rel, f"sha256={digest_b64}", str(len(updated_bytes))])
                    else:
                        rows.append(row)
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerows(rows)
            record_path.write_text(buf.getvalue(), encoding="utf-8")


def verify_installed_wheel_graph(
    site_packages: Path,
    active_wheel_infos: dict[str, LocalWheelInfo],
    *,
    wheel_requested_extras: dict[str, set[str]],
    target_env: dict[str, str],
) -> None:
    """Verify every installed distribution satisfies active closed-wheel version and extra constraints."""
    parser = email.parser.Parser()
    installed_versions: dict[str, Version] = {}
    installed_requires: dict[str, list[str]] = {}
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        metadata_path = dist_info / "METADATA"
        if not metadata_path.is_file() or is_link_or_reparse_point(metadata_path):
            continue
        msg = parser.parsestr(metadata_path.read_text(encoding="utf-8"))
        raw_name = msg.get("Name")
        raw_ver = msg.get("Version")
        if not isinstance(raw_name, str) or not isinstance(raw_ver, str):
            continue
        dist_name = normalize_dist_name(raw_name)
        installed_versions[dist_name] = _parse_version(raw_ver, label=f"installed {raw_name}")
        installed_requires[dist_name] = [
            str(r) for r in msg.get_all("Requires-Dist", []) if isinstance(r, str)
        ]

    for whl_name, whl_info in active_wheel_infos.items():
        actual_ver = installed_versions.get(whl_name)
        if actual_ver != whl_info.version:
            raise RuntimeError(
                f"Installed wheel {whl_name!r} version mismatch: expected {whl_info.version}, got {actual_ver}"
            )

    for dist_name, reqs in installed_requires.items():
        extras_to_check = [""]
        if dist_name in wheel_requested_extras:
            extras_to_check.extend(sorted(wheel_requested_extras[dist_name]))
        for extra_name in extras_to_check:
            eval_env = {**target_env, "extra": extra_name}
            for req_str in reqs:
                req = _parse_requirement(req_str)
                if req.marker is not None and not req.marker.evaluate(eval_env):
                    continue
                dep_name = normalize_dist_name(req.name)
                if dep_name in active_wheel_infos:
                    whl = active_wheel_infos[dep_name]
                    if not req.specifier.contains(whl.version, prereleases=True):
                        raise RuntimeError(
                            f"Installed distribution {dist_name!r} requires {req_str!r}, "
                            f"incompatible with closed wheel {whl.dist_name}=={whl.version}"
                        )
                    for req_extra in req.extras:
                        if normalize_dist_name(req_extra) not in whl.provides_extras:
                            raise RuntimeError(
                                f"Installed distribution {dist_name!r} requires extra {req_extra!r} "
                                f"missing from closed wheel {whl.dist_name}=={whl.version}"
                            )
                elif dist_name in active_wheel_infos:
                    dep_ver = installed_versions.get(dep_name)
                    if dep_ver is None:
                        raise RuntimeError(
                            f"Closed wheel {dist_name!r} requires {req_str!r}, which is not installed in slot venv"
                        )
                    if not req.specifier.contains(dep_ver, prereleases=True):
                        raise RuntimeError(
                            f"Closed wheel {dist_name!r} requires {req_str!r}, "
                            f"incompatible with installed {dep_name}=={dep_ver}"
                        )
