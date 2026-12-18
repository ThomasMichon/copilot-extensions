"""Shared helpers for the `uv`-editable canonical-reference vendor-pointer
form (``vendor-pointer-generalization`` effort, Phase 1) -- a consumer's
``pyproject.toml`` ``[tool.uv.sources]`` entry whose ``path`` escapes the
consumer's own root (e.g. ``{ path = "../../libs/<lib>", editable = true }``)
instead of vendoring a local ``libs/<lib>`` copy at all.

Split out of ``tools/sync-vendored-libs.py`` (which stays the CLI entry point
for ``--check``/``--uv-editable``) purely to keep that hyphenated script
under this repo's per-module line-count cap (see CONTRIBUTING.md § Code
Style) -- a normal ``import`` is possible here (unlike the hyphenated
scripts, which resort to duplicating tiny helpers) since this file's name has
no hyphen. ``tools/materialize_main.py`` imports this module too (rather
than duplicating ``find_uv_editable_refs``/``escapes_root`` a second time),
since both the dev-time drift guard and the promotion-time rewriter must
agree on exactly which entries this reference form covers.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

from standalone_consumers import STANDALONE_CONSUMERS

if sys.version_info >= (3, 11):
    import tomllib as tomllib
else:
    import tomli as tomllib

REPO = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO / "plugins"
LIBS_DIR = REPO / "libs"

# Consumer trees that sit outside plugins/ but still reference shared libs
# the same way, shared with release and vendored-source validators.
_EXTRA_CONSUMER_DIRS = STANDALONE_CONSUMERS

# Legacy service directory aliases whose paired app/plugin uses the full domain ID.
SERVICE_DOMAIN_ALIASES: dict[str, str] = {
    "pr": "pull-requests",
}

_DOMAIN_IDENTIFIER_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def service_domain_for_name(service_name: str) -> str:
    """Map a ``services/<name>`` directory name to its canonical domain ID."""
    return SERVICE_DOMAIN_ALIASES.get(service_name, service_name)


def domain_for_package(identifier: str) -> str:
    """Map a plugin/package/domain name to its bare domain ID."""
    bare = identifier.removeprefix("agent-")
    return SERVICE_DOMAIN_ALIASES.get(bare, bare)


def resolve_canonical_source_relative(
    source_consumer_dir: Path,
    canonical_root_r: Path,
    *,
    name: str,
    raw_path: str,
    lib: str,
) -> tuple[Path, bool]:
    """Return ``(canonical_relative, check_source_ancestors)`` for a uv source ref.

    Every consumer may reference shared libraries under ``libs/<lib>``.
    Under dual layout, a service wrapper at ``services/<service>`` may also
    embed its own paired domain package from either ``apps/<domain>`` (new
    layout) or ``plugins/agent-<domain>`` (legacy layout), rejecting any
    other consumer, alias, or cross-domain path fail-closed.
    """
    source_abs = source_consumer_dir.absolute()
    if (
        source_abs.parent == canonical_root_r / "services"
        and is_safe_lib_name(source_abs.name)
    ):
        domain = service_domain_for_name(source_abs.name)
        expected_pkg = f"agent-{domain}"
        if name == expected_pkg:
            if lib == domain and raw_path == f"../../apps/{domain}":
                return Path("apps") / domain, True
            if lib == expected_pkg and raw_path == f"../../plugins/{expected_pkg}":
                return Path("plugins") / expected_pkg, True
    return Path("libs") / lib, False


def _is_link_or_reparse_point(path: Path) -> bool:
    """True when ``path`` is a POSIX symlink or Windows junction/reparse point."""
    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if getattr(exc, "winerror", None) == 123:
            normalized = Path(os.path.normpath(str(path)))
            if normalized != path:
                return _is_link_or_reparse_point(normalized)
            return False
        raise
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    )


def resolve_dual_layout_consumer(
    root: Path, identifier: str, *, skip_published_apps: bool = False,
) -> Path | None:
    """Locate a runtime consumer under ``root`` preferring ``apps/<domain>`` over ``plugins/<name>``."""
    if not isinstance(identifier, str) or not _DOMAIN_IDENTIFIER_RE.fullmatch(identifier):
        return None
    if _is_link_or_reparse_point(root):
        return None
    if identifier == "worktree-manager":
        candidate = root / "worktree-manager"
        return (
            candidate
            if not _is_link_or_reparse_point(candidate) and (candidate / "pyproject.toml").is_file()
            else None
        )
    domain = domain_for_package(identifier)
    legacy_name = identifier if identifier.startswith("agent-") else f"agent-{domain}"
    candidates: list[Path] = []
    for rel in (
        Path("apps") / domain,
        Path("apps") / identifier,
        Path("plugins") / identifier,
        Path("plugins") / legacy_name,
    ):
        candidate = root / rel
        if candidate not in candidates:
            candidates.append(candidate)
    apps_dir = root / "apps"
    for candidate in candidates:
        if _is_link_or_reparse_point(candidate) or _is_link_or_reparse_point(candidate.parent):
            continue
        if skip_published_apps and candidate.parent == apps_dir:
            published_marker = candidate / "runtime-source.json"
            if published_marker.exists() or published_marker.is_symlink():
                continue
        manifest = candidate / "pyproject.toml"
        if not _is_link_or_reparse_point(manifest) and manifest.is_file():
            return candidate
    return None

_UV_SOURCES_HEADER_RE = re.compile(r'^\[tool\.uv\.sources\]\s*$', re.MULTILINE)
_TABLE_HEADER_RE = re.compile(r'^\[', re.MULTILINE)


class ManifestUnreadable(Exception):
    """Raised by ``find_uv_editable_refs`` when ``consumer_dir``'s
    ``pyproject.toml`` genuinely EXISTS but cannot be read or parsed --
    distinct from a genuinely absent manifest (a valid no-op for a
    payload-only consumer). A malformed/unreadable manifest must never be
    silently treated as "no references to validate": every caller catches
    this and surfaces it as an explicit problem/refusal instead."""


def escapes_root(candidate: Path, root: Path) -> bool:
    """True when ``candidate``'s resolved (symlink-followed) location is not
    ``root`` itself or a descendant of it. Mirrors ``materialize_main.py``'s
    own ``_escapes_root``/``sync-vendored-libs.py``'s own copy (kept
    separate for the same hyphenated-filename reason those two already
    duplicate small helpers between themselves)."""
    candidate_r = candidate.resolve()
    root_r = root.resolve()
    return candidate_r != root_r and root_r not in candidate_r.parents


def is_safe_lib_name(lib: str) -> bool:
    """True when ``lib`` is a plain single path component -- never empty,
    never ``.``/``..``, and never containing a path separator. A ``lib``
    interpolated into ``libs_dir / lib`` or ``consumer_dir / "libs" / lib``
    without this check lets a crafted value (e.g. ``"../outside"``) treat
    an arbitrary directory as the canonical lib, or delete/overwrite a path
    outside the intended ``libs/`` tree entirely (path traversal)."""
    return bool(lib) and lib not in (".", "..") and Path(lib).name == lib


def has_canonical_python_sources(root: Path) -> bool:
    """Accept src layouts or explicitly declared, ordinary flat setuptools modules."""
    if (root / "src").is_dir():
        return True
    project = root / "pyproject.toml"
    if project.is_symlink():
        return False
    try:
        data = tomllib.loads(project.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False
    tool = data.get("tool")
    setuptools = tool.get("setuptools") if isinstance(tool, dict) else None
    modules = setuptools.get("py-modules") if isinstance(setuptools, dict) else None
    if not isinstance(modules, list) or not modules or any(
        not isinstance(module, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", module)
        for module in modules
    ) or len(set(modules)) != len(modules):
        return False
    for module in modules:
        path = root / (module + ".py")
        try:
            attributes = path.lstat()
        except OSError:
            return False
        if (
            path.is_symlink() or not path.is_file()
            or getattr(attributes, "st_file_attributes", 0) & 0x400
        ):
            return False
    return True


def is_retained_flat_ref(consumer_dir: Path, name: str, canonical: Path) -> bool:
    """Admit explicit noneditable flat modules through the same canonical copy path."""
    if canonical.is_symlink() or (canonical / "src").exists():
        return False
    manifest = consumer_dir / "pyproject.toml"
    if manifest.is_symlink():
        return False
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        entry = data["tool"]["uv"]["sources"][name]
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return False
    return (
        isinstance(entry, dict) and entry.get("editable") is False
        and has_canonical_python_sources(canonical)
    )


def iter_consumer_dirs() -> list[tuple[str, Path]]:
    """``(consumer name, consumer dir)`` for every ``plugins/*``, ``apps/*``,
    ``services/*``, and extra top-level consumer tree (``_EXTRA_CONSUMER_DIRS``)
    that has a ``pyproject.toml``."""
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    if PLUGINS_DIR.is_dir():
        for plugin in sorted(PLUGINS_DIR.iterdir()):
            if (plugin / "pyproject.toml").is_file():
                out.append((plugin.name, plugin))
                seen.add(plugin)
    for tier in ("apps", "services"):
        tier_dir = REPO / tier
        if tier_dir.is_dir():
            for entry in sorted(tier_dir.iterdir()):
                if entry not in seen and (entry / "pyproject.toml").is_file():
                    out.append((f"{tier}/{entry.name}", entry))
                    seen.add(entry)
    for extra in _EXTRA_CONSUMER_DIRS:
        consumer_dir = REPO / extra
        if consumer_dir not in seen and (consumer_dir / "pyproject.toml").is_file():
            out.append((extra, consumer_dir))
            seen.add(consumer_dir)
    return out


def _read_pyproject(consumer_dir: Path) -> dict[str, Any]:
    pyproject = consumer_dir / "pyproject.toml"
    if pyproject.is_symlink() or not pyproject.is_file():
        return {}
    try:
        return tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestUnreadable(f"{pyproject}: could not read/parse: {exc}") from exc


def read_uv_sources(
    consumer_dir: Path, *, data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read declared sources, refusing unreadable or malformed manifests."""
    pyproject = consumer_dir / "pyproject.toml"
    if data is None:
        data = _read_pyproject(consumer_dir)
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        raise ManifestUnreadable(f"{pyproject}: [tool] is not a table")
    uv_table = tool.get("uv", {})
    if not isinstance(uv_table, dict):
        raise ManifestUnreadable(f"{pyproject}: [tool.uv] is not a table")
    sources = uv_table.get("sources", {})
    if not isinstance(sources, dict):
        raise ManifestUnreadable(f"{pyproject}: [tool.uv.sources] is not a table")
    return sources


def _direct_local_requirements(data: dict[str, Any]) -> list[str]:
    project = data.get("project", {})
    build = data.get("build-system", {})
    if not isinstance(project, dict) or not isinstance(build, dict):
        raise ManifestUnreadable("project and build-system must be tables")
    optional = project.get("optional-dependencies", {})
    dependency_groups = data.get("dependency-groups", {})
    uv = data.get("tool", {}).get("uv", {})
    extra_build = uv.get("extra-build-dependencies", {})
    if any(not isinstance(table, dict) for table in (optional, dependency_groups, extra_build)):
        raise ManifestUnreadable("dependency groups and extra build dependencies must be tables")
    groups = [
        project.get("dependencies", []), build.get("requires", []), *optional.values(),
        *dependency_groups.values(),
        *(uv.get(key, []) for key in (
            "dev-dependencies", "constraint-dependencies", "override-dependencies",
            "build-constraint-dependencies",
        )),
    ]
    metadata = uv.get("dependency-metadata", [])
    if not isinstance(metadata, list) or any(not isinstance(entry, dict) for entry in metadata):
        raise ManifestUnreadable("tool.uv.dependency-metadata must be a list of tables")
    groups.extend(entry.get("requires-dist", []) for entry in metadata)
    for entries in extra_build.values():
        if not isinstance(entries, list):
            raise ManifestUnreadable("extra build dependencies must be lists")
        groups.append([
            entry.get("requirement") if isinstance(entry, dict) else entry for entry in entries
        ])
    local: list[str] = []
    for requirements in groups:
        if not isinstance(requirements, list):
            raise ManifestUnreadable("dependency requirements must be lists")
        for requirement in requirements:
            if isinstance(requirement, dict) and set(requirement) == {"include-group"}:
                continue
            if not isinstance(requirement, str):
                raise ManifestUnreadable("dependency requirements must be strings")
            match = re.match(
                r"^[A-Za-z0-9_.-]+\s*(?:\[[^]]*\]\s*)?@\s*(\S+)", requirement.strip(),
            )
            if not match:
                continue
            location = match.group(1)
            scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", location)
            if (
                scheme is None or scheme.group().lower().rsplit("+", 1)[-1] == "file:"
                or PureWindowsPath(location).drive
            ):
                local.append(requirement)
    return local


def materialized_local_source_problems(consumer_dir: Path) -> list[str]:
    """Require the reachable local dependency closure to stay inside one payload."""
    linked = _find_symlink(consumer_dir)
    if linked is not None:
        return [f"local source {consumer_dir / linked}: linked payload content"]
    root = consumer_dir.resolve()
    pending = [root]
    seen: set[Path] = set()
    problems: list[str] = []
    while pending:
        current = pending.pop()
        resolved = current.resolve()
        manifest = current / "pyproject.toml"
        if _find_symlinked_ancestor(manifest, root) or not manifest.is_file():
            problems.append(f"local source {manifest}: missing or linked package manifest")
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            data = _read_pyproject(current)
            sources = read_uv_sources(current, data=data)
            for requirement in _direct_local_requirements(data):
                problems.append(
                    f"local source {manifest}: direct local requirement {requirement!r} "
                    "must be declared through tool.uv.sources for vendoring"
                )
        except ManifestUnreadable as exc:
            problems.append(f"local source {exc}")
            continue
        for name, declaration in sources.items():
            entries = declaration if isinstance(declaration, list) else [declaration]
            for entry in entries:
                if isinstance(entry, dict) and any(
                    isinstance(entry.get(key), str)
                    and re.match(r"(?i)(?:git\+)?file:", entry[key].strip())
                    for key in ("git", "url")
                ):
                    problems.append(f"local source {manifest}:{name}: file URI mapping remains")
                    continue
                if isinstance(entry, dict) and "workspace" in entry:
                    problems.append(f"local source {manifest}:{name}: workspace mapping remains")
                    continue
                if not isinstance(entry, dict) or "path" not in entry:
                    continue
                label = f"local source {manifest}:{name}"
                raw_path = entry["path"]
                if not isinstance(raw_path, str) or not raw_path:
                    problems.append(f"{label}: path must be a nonempty string")
                    continue
                if entry.get("editable", False) is not False:
                    problems.append(f"{label}: editable dependency remains after materialization")
                    continue
                target = current / raw_path
                if (
                    Path(raw_path).is_absolute() or PureWindowsPath(raw_path).drive
                    or escapes_root(target, root)
                ):
                    problems.append(f"{label}: {raw_path!r} is not relative to its own payload")
                    continue
                if _find_symlinked_ancestor(target, root):
                    problems.append(f"{label}: {raw_path!r} traverses a linked directory")
                    continue
                route = current
                for component in Path(raw_path).parts:
                    if component == ".." and not route.is_dir():
                        problems.append(f"{label}: {raw_path!r} has a missing path component")
                        break
                    route = route.parent if component == ".." else route / component
                    if escapes_root(route, root):
                        problems.append(f"{label}: {raw_path!r} leaves its owning payload")
                        break
                    if not route.exists():
                        problems.append(f"{label}: {raw_path!r} has a missing path component")
                        break
                else:
                    if route.is_file() and route.name.endswith(
                        (".whl", ".zip", ".tar.gz", ".tar.bz2", ".tar.xz")
                    ):
                        continue
                    pending.append(route)
    return problems


def find_uv_editable_refs(
    consumer_dir: Path, *, data: dict[str, Any] | None = None, resolve_symlinks: bool = True,
) -> list[tuple[str, str, str, bool]]:
    """Every ``[tool.uv.sources]`` entry in ``consumer_dir/pyproject.toml``
    whose ``path`` escapes ``consumer_dir``'s own root -- the `uv`-editable
    canonical-reference form (as opposed to the ordinary in-tree vendored-
    copy form, which stays within ``consumer_dir`` and is out of scope for
    this function). Returns ``(name, raw_path, lib, editable)`` tuples for
    EVERY escaping entry regardless of whether ``editable`` is actually set
    (a caller must not silently skip an escaping-but-non-editable entry --
    promotion in particular must fail closed on one rather than never
    seeing it at all, which would ship an external path unchanged). An
    absolute ``path`` is included too: joining an absolute path onto
    ``consumer_dir`` yields the absolute path itself, which almost always
    resolves outside ``consumer_dir`` and must be caught the same way a
    relative escaping path is, not silently treated as in-tree. ``editable``
    is exactly ``entry.get("editable") is True`` -- a truthy-but-non-boolean
    TOML value (``"false"``, ``1``) is never treated as the real, required
    ``editable = true``.

    Raises ``ManifestUnreadable`` (never returns ``[]``) when
    ``pyproject.toml`` EXISTS but cannot be read or parsed -- a genuinely
    absent manifest (a valid no-op for a payload-only consumer) is the only
    case that returns ``[]`` for that reason; a symlinked manifest also
    returns ``[]`` (a distinct, already-explicit refusal every caller
    checks for directly via ``.is_symlink()``)."""
    pyproject = consumer_dir / "pyproject.toml"
    sources = read_uv_sources(consumer_dir, data=data)
    def resolve(path: Path) -> Path:
        return path.resolve() if resolve_symlinks else Path(os.path.abspath(path))

    consumer_root = resolve(consumer_dir)
    out: list[tuple[str, str, str, bool]] = []
    for name, entry in sources.items():
        if not isinstance(entry, dict) or "path" not in entry:
            continue
        raw_path = entry["path"]
        if not isinstance(raw_path, str):
            # A malformed-but-TOML-valid entry (e.g. `path = 1`) must never
            # crash `--check`/promotion with a raw TypeError from
            # `Path / raw_path` below -- treat it as an unreadable manifest
            # so every caller emits its normal diagnostic and fails closed.
            raise ManifestUnreadable(
                f"{pyproject}: [tool.uv.sources] {name!r}'s path is not a "
                f"string ({raw_path!r})"
            )
        candidate = resolve(consumer_dir / raw_path)
        if candidate != consumer_root and consumer_root not in candidate.parents:
            out.append((name, raw_path, Path(raw_path).name, entry.get("editable") is True))
    return out


def _find_symlinked_ancestor(path: Path, root: Path) -> Path | None:
    """The first symlink or Windows junction/reparse point among ``path`` and its ancestors up to ``root``."""
    root_a = root.absolute()
    if (
        path.is_absolute() and path.is_relative_to(root_a)
        and ".." not in path.parts and ".." not in root_a.parts
    ):
        current = path
        while True:
            if _is_link_or_reparse_point(current):
                return current
            if current == root_a or current.parent == current:
                return None
            current = current.parent
    root_r = root.resolve()
    current = path
    while True:
        if _is_link_or_reparse_point(current):
            return current
        if current.resolve() == root_r or current.parent == current:
            return None
        current = current.parent


def _find_symlink(tree: Path, *, skip_test_runs: bool = True) -> str | None:
    """First relative path under ``tree`` (or ``"."``) that is a symlink or reparse point, or ``None``."""
    if _is_link_or_reparse_point(tree):
        return "."
    if not tree.is_dir():
        return None
    try:
        pending = [tree]
        links = []
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if skip_test_runs and entry.name == ".test-runs":
                        continue
                    entry_path = Path(entry.path)
                    if entry.is_symlink() or _is_link_or_reparse_point(entry_path):
                        links.append(entry_path.relative_to(tree))
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(entry_path)
        return str(min(links)) if links else None
    except OSError:
        pass  # Preserve pathlib's existing scan-error handling.
    for fallback in sorted(tree.rglob("*")):
        if skip_test_runs and ".test-runs" in fallback.relative_to(tree).parts:
            continue
        if _is_link_or_reparse_point(fallback):
            return str(fallback.relative_to(tree))
    return None


def uv_editable_problems(consumer: str, consumer_dir: Path, *, repo: Path | None = None) -> list[str]:
    """Validity problems in ``consumer``'s `uv`-editable canonical-reference entries.

    Uses the exact same canonical dual-layout resolver as ``materialize_main.py``
    so shared ``libs/<lib>`` references and paired ``services/<service>`` ->
    ``apps/<domain>`` / ``plugins/agent-<domain>`` references (including
    ``services/pr`` and ``services/pull-requests``) validate identically.
    """
    root = REPO if repo is None else repo
    root_r = root.resolve()
    pyproject = consumer_dir / "pyproject.toml"
    if _is_link_or_reparse_point(pyproject):
        return [
            f"{consumer}: pyproject.toml is a symlink -- refusing to trust "
            "it for uv-editable canonical-reference validation (could hide "
            "an unresolved external source entry from both --check and "
            "promotion)"
        ]
    try:
        refs = find_uv_editable_refs(consumer_dir)
    except ManifestUnreadable as exc:
        return [f"{consumer}: {exc}"]
    problems: list[str] = []
    for name, raw_path, lib, editable in refs:
        if not is_safe_lib_name(lib):
            problems.append(
                f"{consumer}: {name} references {raw_path}, whose final "
                f"path component {lib!r} is not a safe lib name (must be a "
                "single path component, never '..' or containing a "
                "separator) -- refusing"
            )
            continue
        canonical_relative, check_source_ancestors = resolve_canonical_source_relative(
            consumer_dir, root_r, name=name, raw_path=raw_path, lib=lib,
        )
        canonical_rel_posix = canonical_relative.as_posix()
        canonical_unresolved = root_r / canonical_relative
        if not editable and not is_retained_flat_ref(consumer_dir, name, canonical_unresolved):
            problems.append(
                f"{consumer}: {name} references {raw_path} outside its own "
                "root but is missing editable = true (would resolve to a "
                "frozen, non-live copy)"
            )
        if check_source_ancestors:
            bad_source = _find_symlinked_ancestor(consumer_dir, root_r)
            if bad_source is not None:
                problems.append(
                    f"{consumer}: {name} references {raw_path}, but "
                    f"{bad_source} is a symlink -- refusing (a paired service "
                    "consumer path must be a real directory)"
                )
                continue
        bad_ancestor = _find_symlinked_ancestor(canonical_unresolved, root_r)
        canonical = (consumer_dir / raw_path).resolve()
        if bad_ancestor is not None:
            problems.append(
                f"{consumer}: {name} references {raw_path}, but "
                f"{bad_ancestor} is a symlink -- refusing (a canonical lib "
                "root must be a real directory)"
            )
        elif not canonical.is_dir():
            problems.append(
                f"{consumer}: {name} references {raw_path} (resolved "
                f"{canonical}) which does not exist"
            )
        elif canonical_unresolved.resolve() != canonical:
            problems.append(
                f"{consumer}: {name} references {raw_path} (resolved "
                f"{canonical}) which is not {canonical_rel_posix}"
            )
        elif not has_canonical_python_sources(canonical):
            problems.append(
                f"{consumer}: {name} references {raw_path} (resolved "
                f"{canonical}), but {canonical_rel_posix}/src does not exist"
            )
        elif not (canonical / "pyproject.toml").is_file() or _is_link_or_reparse_point(canonical / "pyproject.toml"):
            problems.append(
                f"{consumer}: {name} references {raw_path} (resolved "
                f"{canonical}), but {canonical_rel_posix}/pyproject.toml is missing"
            )
        else:
            nested = _find_symlink(canonical)
            if nested is not None:
                where = canonical_rel_posix if nested == "." else f"{canonical_rel_posix}/{nested}"
                problems.append(
                    f"{consumer}: {name} references {raw_path}, but "
                    f"{where} is a symlink -- refusing (a canonical lib "
                    "tree must contain only real files)"
                )
    return problems


def uv_editable_relpath(consumer_dir: Path, lib: str, *, libs_dir: Path | None = None) -> str:
    """``libs/<lib>`` expressed relative to ``consumer_dir`` (the base every
    ``[tool.uv.sources]`` ``path`` is resolved against) -- e.g.
    ``../../libs/<lib>`` for a ``plugins/<plugin>`` consumer,
    ``../libs/<lib>`` for a ``worktree-manager`` consumer. Always forward-
    slashed: ``os.path.relpath()`` returns native (backslash) separators on
    Windows, which would embed invalid escapes into the TOML basic string
    this value gets written into -- a plain string replace normalizes
    regardless of host OS, matching `uv`'s own portable path form (using
    ``Path(...).as_posix()`` would NOT work here: ``PurePosixPath`` never
    splits on a literal backslash, so it would pass a Windows-shaped path
    through unchanged when running on a POSIX host).

    ``libs_dir`` defaults to the module-level ``LIBS_DIR`` (the real repo's
    own canonical root) -- ``convert_to_uv_editable()`` passes its own
    INJECTED ``libs_dir`` explicitly instead, since it validates and
    removes paths under that caller-provided root: computing the
    replacement path from the global constant instead would let a caller
    using an alternate repository root delete the correct copy while
    writing a reference relative to a different checkout entirely."""
    return os.path.relpath((libs_dir or LIBS_DIR) / lib, consumer_dir).replace("\\", "/")


def uv_sources_table_span(text: str) -> tuple[int, int] | None:
    """The ``(start, end)`` character span of the ``[tool.uv.sources]``
    table body within ``text`` -- from just after its own header line to
    the next ``[...]`` table header (or EOF). Scoping every rewrite to
    this span, rather than the whole file, is what prevents an unrelated
    table that happens to contain an identical-looking
    ``{ path = "libs/<lib>" }`` value from being rewritten by mistake."""
    m = _UV_SOURCES_HEADER_RE.search(text)
    if m is None:
        return None
    start = m.end()
    next_header = _TABLE_HEADER_RE.search(text, start)
    end = next_header.start() if next_header else len(text)
    return start, end


def _uv_source_pattern(lib: str) -> re.Pattern[str]:
    return re.compile(
        r'^([ \t]*[\w.-]+\s*=\s*)\{\s*path\s*=\s*"libs/' + re.escape(lib) + r'"\s*\}[ \t]*$',
        re.MULTILINE,
    )


def can_rewrite_uv_source_to_editable(pyproject_path: Path, lib: str) -> bool:
    """True when ``pyproject_path`` actually has a rewritable, local
    in-tree ``[tool.uv.sources]`` entry for ``lib`` -- a dry validation a
    caller runs BEFORE any destructive action (e.g. deleting the local
    vendored copy), so a real rewrite failure can never happen only after
    the data it would have preserved has already been discarded."""
    text = pyproject_path.read_text(encoding="utf-8")
    span = uv_sources_table_span(text)
    if span is None:
        return False
    start, end = span
    return _uv_source_pattern(lib).search(text[start:end]) is not None


def rewrite_uv_source_to_editable(pyproject_path: Path, lib: str, relpath: str) -> None:
    """Surgically rewrite ``pyproject_path``'s ``[tool.uv.sources]`` entry
    whose ``path`` is the local in-tree ``libs/<lib>`` form into the
    `uv`-editable canonical-reference form -- preserving every other line
    (comments included) and scoped ONLY to the ``[tool.uv.sources]`` table
    body (see ``uv_sources_table_span``), so an identical-looking value in
    an unrelated table is never touched. Matches this repo's existing
    convention (see ``materialize_main.py``'s own ``_VERSION_RE.sub``)
    rather than a full TOML round-trip that would discard hand-authored
    comments. Callers should validate with ``can_rewrite_uv_source_to_editable``
    BEFORE any destructive action -- this function still raises on failure,
    but only as a last-line defense."""
    text = pyproject_path.read_text(encoding="utf-8")
    span = uv_sources_table_span(text)
    if span is None:
        raise SystemExit(f"{pyproject_path}: no [tool.uv.sources] table found")
    start, end = span
    new_table_text, count = _uv_source_pattern(lib).subn(
        lambda m: f'{m.group(1)}{{ path = "{relpath}", editable = true }}',
        text[start:end],
        count=1,
    )
    if count != 1:
        raise SystemExit(
            f'{pyproject_path}: could not find a [tool.uv.sources] entry '
            f'"path = \\"libs/{lib}\\"" to rewrite'
        )
    pyproject_path.write_text(text[:start] + new_table_text + text[end:], encoding="utf-8")


def materialization_ignored_names(names: list[str]) -> set[str]:
    """Keep copying, native plans and canonical-tree comparison on one filter."""
    return {name for name in names if name in {
        ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".test-runs",
        "build", "dist", "uv.lock",
    } or name.endswith((".pyc", ".pyo", ".egg-info"))}


def _file_hashes(root: Path) -> dict[str, str]:
    """Relative-path -> sha256 for every real file anywhere under ``root``
    (recursively), ignoring only generated/ephemeral artifacts
    (``__pycache__``, ``.pyc``/``.pyo``, ``*.egg-info``, plus the same build/tool-cache
    directory names ``materialize_main.py``'s own copytree ``ignore``
    callback excludes -- ``.git``, ``.pytest_cache``, ``.ruff_cache``,
    ``build``, ``dist`` -- so a fresh copytree that already omits these is
    never falsely reported as "not matching" a canonical tree that still
    carries them as ordinary local dev artifacts) -- never a fixed
    allowlist of expected subpaths, so an unexpected extra file (a
    root-level LICENSE, package metadata, or anything else) is never
    silently invisible to a caller that compares two trees for equality.
    Checks the ignored names against the path RELATIVE to ``root`` only
    (never the full absolute path) -- otherwise a checkout merely
    *located* under a directory named e.g. ``build`` would have every
    file's ``.parts`` match that ancestor name too, silently emptying the
    whole result and making any two trees compare as falsely equal."""
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for f in root.rglob("*"):
        if materialization_ignored_names(list(f.relative_to(root).parts)):
            continue
        if not f.is_file():
            continue
        out[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def lib_tree_matches(canonical: Path, copy_dir: Path) -> bool:
    """True when ``copy_dir``'s complete tree is byte-identical to
    ``canonical``'s -- every file anywhere under either directory,
    including any unexpected extra content (a root-level LICENSE, package
    metadata, or anything else). Used to gate
    ``convert_to_uv_editable()``'s destructive deletion of a real copy:
    comparing only a fixed allowlist of expected subpaths (``src/``,
    ``tests/``, ``README.md``, ``pyproject.toml``) would treat a copy
    carrying ANY additional file as agreeing, then silently discard that
    content once the local copy is removed."""
    return _file_hashes(canonical) == _file_hashes(copy_dir)


def convert_to_uv_editable(
    consumer: str,
    lib: str,
    *,
    repo: Path,
    libs_dir: Path,
    consumer_dir_of: Callable[[str], Path],
    find_symlinked_ancestor: Callable[[Path, Path], Path | None],
    remove_path: Callable[[Path], None],
    is_pointer_copy: Callable[[Path], bool],
) -> tuple[Path, str]:
    """Convert ``<consumer's own dir>/libs/<lib>`` into the `uv`-editable
    canonical-reference form (vendor-pointer-generalization effort, Phase
    1): delete the local copy entirely (no directory, no stub -- nothing
    remains at that path) and rewrite the consuming ``pyproject.toml``'s
    ``[tool.uv.sources]`` entry from ``{ path = "libs/<lib>" }`` to
    ``{ path = "<relative-to-repo-root>/libs/<lib>", editable = true }``.

    Bidirectional by construction: works identically whether the local copy
    is a real copy (refuses if it has drifted from canonical -- converting
    a drifted copy would silently discard whatever local content it had
    that canonical didn't) or an already-``src-passthrough`` pointer copy
    (never the verified-agreeing "truth" itself, so no drift check applies
    -- it already forwards to canonical at runtime; this only replaces one
    live-reference mechanism with another).

    The rewrite is validated (``can_rewrite_uv_source_to_editable``) BEFORE
    the local copy is ever deleted, so a rewrite failure (e.g. an
    unexpectedly-formatted entry) never happens only after the data it
    would have preserved is already gone.

    The ``repo``/``libs_dir``/``consumer_dir_of``/``find_symlinked_ancestor``/
    ``remove_path``/``is_pointer_copy`` parameters are the caller's
    (``sync-vendored-libs.py``'s) own constants/helpers, injected rather
    than imported -- this module has no hyphen in its filename and could be
    imported directly by the hyphenated CLI script, but the reverse isn't
    true, and duplicating this much validation logic a second time would
    itself risk the two copies drifting apart."""
    if not is_safe_lib_name(lib):
        raise SystemExit(
            f"{lib!r}: not a valid lib name (must be a single path "
            "component, never '..' or containing a separator) -- refusing "
            "before touching any path built from it"
        )
    canonical = libs_dir / lib
    if not canonical.is_dir():
        raise SystemExit(f"{lib}: no canonical libs/{lib}/ to reference from")
    if canonical.is_symlink():
        raise SystemExit(
            f"libs/{lib} is a symlink -- refusing (a canonical lib root "
            "must be a real directory, not a link to an external tree)"
        )
    bad_ancestor = find_symlinked_ancestor(canonical, repo)
    if bad_ancestor is not None:
        raise SystemExit(
            f"{bad_ancestor} is a symlink -- refusing (a canonical lib "
            "root, and every ancestor between it and the repo root, must "
            "be a real directory)"
        )
    # A symlink NESTED somewhere below canonical (e.g.
    # libs/<lib>/src/foo.py -> /external/file) is a distinct hazard from
    # canonical itself (or an ancestor) being a symlink -- the resulting
    # `uv`-editable reference would expose it directly on `dev`, and
    # lib_tree_matches()'s own byte comparison would silently follow it
    # too. Matches materialize_main.py's equivalent recursive check.
    nested = _find_symlink(canonical)
    if nested is not None:
        where = f"libs/{lib}" if nested == "." else f"libs/{lib}/{nested}"
        raise SystemExit(
            f"{where} is a symlink -- refusing (a canonical lib tree must "
            "contain only real files)"
        )
    canon_pp = canonical / "pyproject.toml"
    if not canon_pp.is_file():
        raise SystemExit(f"{lib}: canonical libs/{lib}/pyproject.toml missing")

    consumer_dir = consumer_dir_of(consumer)
    pyproject = consumer_dir / "pyproject.toml"
    if not pyproject.is_file():
        raise SystemExit(f"{consumer}: no pyproject.toml found at {pyproject}")
    if pyproject.is_symlink():
        raise SystemExit(f"{pyproject}: is a symlink -- refusing to rewrite it blindly")
    if not can_rewrite_uv_source_to_editable(pyproject, lib):
        raise SystemExit(
            f'{pyproject}: no [tool.uv.sources] entry "path = \\"libs/{lib}\\"" '
            "to rewrite -- refusing before touching the local copy"
        )

    copy_dir = consumer_dir / "libs" / lib
    bad_ancestor = find_symlinked_ancestor(copy_dir, repo)
    if bad_ancestor is not None:
        raise SystemExit(
            f"{bad_ancestor} is a symlink -- refusing (a vendored copy "
            "root, and every ancestor between it and the repository root, "
            "must be a real directory)"
        )

    if copy_dir.exists() or copy_dir.is_symlink():
        if not is_pointer_copy(copy_dir):
            # A real (non-pointer) copy is this lib's verified-agreeing
            # truth -- refuse to discard it silently if it has drifted
            # from canonical across its COMPLETE tree (src/, tests/,
            # README.md, pyproject.toml -- not just src/, which would miss
            # an independently edited version/metadata/test file and then
            # silently discard it below). A nested symlink anywhere in
            # EITHER tree must be rejected first: lib_tree_matches()'s own
            # byte comparison would otherwise silently follow one,
            # transparently reading whatever external content it points at
            # instead of refusing outright.
            nested = _find_symlink(copy_dir)
            if nested is not None:
                where = str(copy_dir) if nested == "." else f"{copy_dir}/{nested}"
                raise SystemExit(
                    f"{where} is a symlink -- refusing (a vendored copy "
                    "must contain only real files)"
                )
            if not lib_tree_matches(canonical, copy_dir):
                raise SystemExit(
                    f"{lib}: {copy_dir} differs from canonical libs/{lib} -- "
                    "refusing to discard local changes (run "
                    "--restore-canonical first, or reconcile manually)"
                )
        remove_path(copy_dir)

    relpath = uv_editable_relpath(consumer_dir, lib, libs_dir=libs_dir)
    rewrite_uv_source_to_editable(pyproject, lib, relpath)
    return copy_dir, relpath
