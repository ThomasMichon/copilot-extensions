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
from typing import Any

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
class WheelSourceBinding:
    wheel_dist: str
    wheel_path: Path
    marker: str | None
    extra: str | None


@dataclass(frozen=True)
class LocalProjectInfo:
    path: Path
    dist_name: str
    version: Version
    dependencies: tuple[str, ...]
    optional_dependencies: dict[str, tuple[str, ...]]
    wheel_bindings: dict[str, tuple[WheelSourceBinding, ...]]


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


def _matching_wheel_paths(
    bindings: tuple[WheelSourceBinding, ...],
    *,
    current_extra: str,
    env: dict[str, str],
) -> list[Path]:
    matched: list[Path] = []
    for binding in bindings:
        if binding.extra is not None and normalize_dist_name(binding.extra) != current_extra:
            continue
        if binding.marker is not None:
            try:
                if not Marker(binding.marker).evaluate(env):
                    continue
            except InvalidMarker as exc:
                raise RuntimeError(
                    f"Invalid tool.uv.sources marker {binding.marker!r} for {binding.wheel_dist}: {exc}"
                ) from exc
        if binding.wheel_path not in matched:
            matched.append(binding.wheel_path)
    return matched


def _binding_matches_context(
    bindings: tuple[WheelSourceBinding, ...],
    *,
    current_extra: str,
    env: dict[str, str],
) -> bool:
    return bool(_matching_wheel_paths(bindings, current_extra=current_extra, env=env))


def collect_projects_and_validate_graph(
    project_dirs: list[Path],
    wheel_info_by_path: dict[Path, LocalWheelInfo],
    *,
    build_root: Path,
    target_env: dict[str, str],
) -> tuple[
    list[LocalProjectInfo],
    dict[str, LocalWheelInfo],
    list[str],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    wheels_by_name: dict[str, list[LocalWheelInfo]] = {}
    for info in wheel_info_by_path.values():
        wheels_by_name.setdefault(info.dist_name, []).append(info)
    projects: list[LocalProjectInfo] = []
    for proj_dir in project_dirs:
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
        bindings: dict[str, list[WheelSourceBinding]] = {}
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
                    if cand is not None and cand.resolve() in wheel_info_by_path:
                        cand_resolved = cand.resolve()
                        whl_info = wheel_info_by_path[cand_resolved]
                        if normalize_dist_name(key) != whl_info.dist_name:
                            raise RuntimeError(
                                f"Local wheel source {key!r} does not match wheel distribution {whl_info.dist_name!r}"
                            )
                        marker_val = entry.get("marker")
                        extra_val = entry.get("extra")
                        bindings.setdefault(whl_info.dist_name, []).append(
                            WheelSourceBinding(
                                wheel_dist=whl_info.dist_name,
                                wheel_path=cand_resolved,
                                marker=marker_val if isinstance(marker_val, str) else None,
                                extra=extra_val if isinstance(extra_val, str) else None,
                            )
                        )
        projects.append(
            LocalProjectInfo(
                path=proj_dir,
                dist_name=dist_name,
                version=version,
                dependencies=deps,
                optional_dependencies=opt_deps,
                wheel_bindings={k: tuple(v) for k, v in bindings.items()},
            )
        )

    projects_by_name = {proj.dist_name: proj for proj in projects}
    python_ver = _target_python_version()
    queue: list[tuple[str, str, str]] = [("project", proj.dist_name, "") for proj in projects]
    visited: set[tuple[str, str, str]] = set()
    active_wheel_infos: dict[str, LocalWheelInfo] = {}
    wheel_requested_extras: dict[str, set[str]] = {}
    project_requested_extras: dict[str, set[str]] = {}
    extra_install_reqs: list[str] = []
    seen_extra_reqs: set[str] = set()

    def _select_active_wheel(
        dep_name: str,
        *,
        kind: str,
        node_name: str,
        extra_name: str,
    ) -> LocalWheelInfo | None:
        if dep_name not in wheels_by_name:
            return None
        if kind == "project":
            proj_bindings = projects_by_name[node_name].wheel_bindings.get(dep_name)
            if proj_bindings is not None:
                matched = _matching_wheel_paths(
                    proj_bindings, current_extra=extra_name, env=target_env,
                )
                if not matched:
                    return None
                if len(matched) > 1:
                    raise RuntimeError(
                        f"Duplicate active local wheel distribution in closure: {dep_name}"
                    )
                return wheel_info_by_path[matched[0]]
        if dep_name in active_wheel_infos:
            return active_wheel_infos[dep_name]
        all_bindings = tuple(
            binding
            for project in projects
            for binding in project.wheel_bindings.get(dep_name, ())
        )
        if all_bindings:
            matched = _matching_wheel_paths(all_bindings, current_extra="", env=target_env)
            if not matched:
                return None
            if len(matched) > 1:
                raise RuntimeError(
                    f"Duplicate active local wheel distribution in closure: {dep_name}"
                )
            return wheel_info_by_path[matched[0]]
        candidates = wheels_by_name[dep_name]
        if len(candidates) > 1:
            raise RuntimeError(
                f"Duplicate active local wheel distribution in closure: {dep_name}"
            )
        return candidates[0]

    while queue:
        kind, node_name, extra_name = queue.pop(0)
        if (kind, node_name, extra_name) in visited:
            continue
        visited.add((kind, node_name, extra_name))
        if kind == "project":
            proj = projects_by_name[node_name]
            if extra_name:
                if extra_name not in proj.optional_dependencies:
                    raise RuntimeError(
                        f"Local project {node_name!r} does not provide requested extra {extra_name!r}"
                    )
                raw_reqs = proj.optional_dependencies[extra_name]
            else:
                raw_reqs = proj.dependencies
            eval_env = target_env
        else:
            whl = active_wheel_infos[node_name]
            raw_reqs = whl.requires_dist
            eval_env = {**target_env, "extra": extra_name}

        for req_str in raw_reqs:
            req = _parse_requirement(req_str)
            if req.marker is not None and not req.marker.evaluate(eval_env):
                continue
            dep_name = normalize_dist_name(req.name)
            req_extras = sorted({normalize_dist_name(e) for e in req.extras})

            selected_whl = _select_active_wheel(
                dep_name, kind=kind, node_name=node_name, extra_name=extra_name,
            )
            if selected_whl is not None:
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
                if selected_whl.version not in req.specifier:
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
            elif dep_name in projects_by_name:
                dep_proj = projects_by_name[dep_name]
                if dep_proj.version not in req.specifier:
                    raise RuntimeError(
                        f"Local project {dep_proj.dist_name}=={dep_proj.version} does not satisfy "
                        f"requirement {req_str!r}"
                    )
                queue.append(("project", dep_name, ""))
                for req_extra in req_extras:
                    if req_extra not in dep_proj.optional_dependencies:
                        raise RuntimeError(
                            f"Local project {dep_proj.dist_name} does not provide requested extra "
                            f"{req_extra!r} from requirement {req_str!r}"
                        )
                    project_requested_extras.setdefault(dep_name, set()).add(req_extra)
                    queue.append(("project", dep_name, req_extra))
            elif kind == "wheel":
                if req.url:
                    raise RuntimeError(
                        f"Local wheel {node_name} declares unsupported direct URL dependency: {req_str!r}"
                    )
                extras_part = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
                clean_req = f"{req.name}{extras_part}{req.specifier}"
                if clean_req not in seen_extra_reqs:
                    seen_extra_reqs.add(clean_req)
                    extra_install_reqs.append(clean_req)

    return projects, active_wheel_infos, extra_install_reqs, project_requested_extras, wheel_requested_extras


def _should_drop_wheel_req(
    dep_name: str,
    *,
    active_wheels: set[str],
    proj_bindings_map: dict[str, tuple[WheelSourceBinding, ...]],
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
    proj_bindings_map: dict[str, tuple[WheelSourceBinding, ...]],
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
        proj_bindings: dict[str, list[WheelSourceBinding]] = {}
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
                            proj_bindings.setdefault(expected_dist, []).append(
                                WheelSourceBinding(
                                    wheel_dist=expected_dist,
                                    wheel_path=cand_resolved,
                                    marker=marker_val if isinstance(marker_val, str) else None,
                                    extra=extra_val if isinstance(extra_val, str) else None,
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
        if isinstance(project, dict) and active_wheels:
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
                    if whl.version not in req.specifier:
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
                    if dep_ver not in req.specifier:
                        raise RuntimeError(
                            f"Closed wheel {dist_name!r} requires {req_str!r}, "
                            f"incompatible with installed {dep_name}=={dep_ver}"
                        )
