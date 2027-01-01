"""Front-door invocation routing extracted from ``__main__``."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

from agent_procutil import no_window_kwargs  # noqa: F401 -- compatibility override seam

if TYPE_CHECKING:
    from . import config as cfg
    from . import git_ops, sessions
    from . import installer as inst
    from .manager_launch_cli import (
        _CONTROL_PLANE_PROVIDER_ENV as _CONTROL_PLANE_PROVIDER_ENV,
        _CONTROL_PLANE_PROVIDERS_DIR_ENV as _CONTROL_PLANE_PROVIDERS_DIR_ENV,
        _ControlPlaneProviderManifest as _ControlPlaneProviderManifest,
        _LeakedTestTmpPathManifestError as _LeakedTestTmpPathManifestError,
        _WORKTREE_MANAGER_BIN as _WORKTREE_MANAGER_BIN,
        _WORKTREE_MANAGER_ENGINE_ARGV_ENV as _WORKTREE_MANAGER_ENGINE_ARGV_ENV,
        _WORKTREE_MANAGER_INSTALL_PS1 as _WORKTREE_MANAGER_INSTALL_PS1,
        _WORKTREE_MANAGER_INSTALL_SH as _WORKTREE_MANAGER_INSTALL_SH,
        _WORKTREE_MANAGER_MIN_PICKER_VERSION as _WORKTREE_MANAGER_MIN_PICKER_VERSION,
        _WORKTREE_MANAGER_REPO_URL as _WORKTREE_MANAGER_REPO_URL,
        _WORKTREE_MANAGER_ROOT_ENV as _WORKTREE_MANAGER_ROOT_ENV,
        _agent_worktrees_launch_command as _agent_worktrees_launch_command,
        _bundled_picker_available as _bundled_picker_available,
        _control_plane_providers_dir as _control_plane_providers_dir,
        _current_version_slot as _current_version_slot,
        _discover_control_plane_provider_manifests as _discover_control_plane_provider_manifests,
        _exec_worktree_manager as _exec_worktree_manager,
        _is_headless_project as _is_headless_project,
        _is_noninteractive_invocation as _is_noninteractive_invocation,
        _launch_probe_env as _launch_probe_env,
        _parse_comparable_version as _parse_comparable_version,
        _parse_control_plane_provider_manifest as _parse_control_plane_provider_manifest,
        _probe_worktree_manager_version as _probe_worktree_manager_version,
        _provider_command_display_name as _provider_command_display_name,
        _resolve_direct_launch_plan as _resolve_direct_launch_plan,
        _run_direct_launch_fallback as _run_direct_launch_fallback,
        _run_post_exit_for_direct_launch as _run_post_exit_for_direct_launch,
        _select_control_plane_provider_manifest as _select_control_plane_provider_manifest,
        _usable_worktree_manager as _usable_worktree_manager,
        _usable_worktree_manager_launcher_dir as _usable_worktree_manager_launcher_dir,
        _wait_for_launch_child as _wait_for_launch_child,
        _worktree_manager_health as _worktree_manager_health,
        _worktree_manager_path as _worktree_manager_path,
        _worktree_manager_root as _worktree_manager_root,
        cmd_headless_bare as cmd_headless_bare,
        cmd_manager_install_trigger as cmd_manager_install_trigger,
        cmd_noninteractive_bare as cmd_noninteractive_bare,
        dispatch_bare_invocation as dispatch_bare_invocation,
    )

_LAZY_MODULES: dict[str, str] = {
    "cfg": ".config",
    "git_ops": ".git_ops",
    "inst": ".installer",
    "sessions": ".sessions",
    "_mlc": ".manager_launch_cli",
}
_LAZY_MLC_ATTRS: frozenset[str] = frozenset({
    "_WORKTREE_MANAGER_BIN",
    "_WORKTREE_MANAGER_MIN_PICKER_VERSION",
    "_WORKTREE_MANAGER_ENGINE_ARGV_ENV",
    "_WORKTREE_MANAGER_ROOT_ENV",
    "_CONTROL_PLANE_PROVIDER_ENV",
    "_WORKTREE_MANAGER_REPO_URL",
    "_WORKTREE_MANAGER_INSTALL_SH",
    "_WORKTREE_MANAGER_INSTALL_PS1",
    "_CONTROL_PLANE_PROVIDERS_DIR_ENV",
    "_ControlPlaneProviderManifest",
    "_parse_comparable_version",
    "_control_plane_providers_dir",
    "_LeakedTestTmpPathManifestError",
    "_parse_control_plane_provider_manifest",
    "_discover_control_plane_provider_manifests",
    "_select_control_plane_provider_manifest",
    "_provider_command_display_name",
    "_worktree_manager_path",
    "_launch_probe_env",
    "_probe_worktree_manager_version",
    "_worktree_manager_health",
    "_usable_worktree_manager",
    "_worktree_manager_root",
    "_current_version_slot",
    "_usable_worktree_manager_launcher_dir",
    "_agent_worktrees_launch_command",
    "_resolve_direct_launch_plan",
    "_wait_for_launch_child",
    "_run_post_exit_for_direct_launch",
    "_run_direct_launch_fallback",
    "_exec_worktree_manager",
    "_bundled_picker_available",
    "cmd_manager_install_trigger",
    "_is_headless_project",
    "_is_noninteractive_invocation",
    "cmd_noninteractive_bare",
    "cmd_headless_bare",
    "dispatch_bare_invocation",
})


def _need(*names: str) -> None:
    ns = globals()
    pkg = __package__ or "agent_worktrees"
    for name in names:
        if name in ns:
            continue
        mod_target = _LAZY_MODULES.get(name)
        if mod_target is not None:
            ns[name] = importlib.import_module(mod_target, pkg)
        elif name in _LAZY_MLC_ATTRS:
            mlc = ns.get("_mlc")
            if mlc is None:
                mlc = importlib.import_module(".manager_launch_cli", pkg)
                ns["_mlc"] = mlc
            ns[name] = getattr(mlc, name)


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name in _LAZY_MODULES or name in _LAZY_MLC_ATTRS:
        _need(name)
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_MODULES) | _LAZY_MLC_ATTRS)

from .invocation_project import (
    _anchor_for_project as _anchor_for_project,
    _cwd_is_inside_project as _cwd_is_inside_project,
    _extract_project_flag as _extract_project_flag,
    _git_toplevel as _git_toplevel,
    _resolve_active_project as _resolve_active_project,
    _safe_cwd as _safe_cwd,
    resolve_invocation_project as resolve_invocation_project,
)
from .project_routing import (
    _NO_PROJECT_COMMANDS as _NO_PROJECT_COMMANDS,
)
from .project_routing import (
    _is_no_project_invocation as _is_no_project_invocation,
)


def _core() -> Any:
    from . import __main__ as core

    return core


def agenda_project_unavailable(argv: list[str], message: str) -> int:
    from .agenda_cli import project_unavailable

    return int(cast(Callable[[list[str], str], int], project_unavailable)(argv, message))


def unavailable_project_response(argv: list[str], message: str) -> int | None:
    """Keep each bounded owner command's own error envelope on missing context."""
    if argv and argv[0] == "pr-complete" and any(
        word.split("=", 1)[0] in ("--repo", "--expected-branch", "--expected-head") for word in argv[1:]
    ):
        return project_resolution_failure(argv, RuntimeError(message))
    if argv and argv[0] in {
        "worktree-data-read", "worktree-data-allocate",
        "worktree-observations", "worktree-observation-history",
        "agenda-read", "agenda-publish", "agenda-feed",
        "pr-author-ready", "pr-author-nudge", "pr-thread-resolve", "pr-thread-reopen",
        "pr-author-comment", "pr-author-review", "pr-author-close",
    }:
        return project_resolution_failure(argv, RuntimeError(message))
    return None


def project_resolution_failure(argv: list[str], error: Exception) -> int:
    if argv and argv[0] == "pr-complete" and any(
        word.split("=", 1)[0] in ("--repo", "--expected-branch", "--expected-head") for word in argv[1:]
    ):
        from .pr_source_complete import project_unavailable
        return int(cast(Callable[[list[str], str], int], project_unavailable)(argv, str(error)))
    if argv and argv[0] in (
        "pr-author-ready", "pr-author-nudge", "pr-thread-resolve", "pr-thread-reopen",
        "pr-author-comment", "pr-author-review", "pr-author-close",
    ):
        from .pr_author_cli import readiness_project_unavailable

        return readiness_project_unavailable(argv, str(error))
    if argv and argv[0] in {"worktree-data-read", "worktree-data-allocate"}:
        from .worktree_data_cli import project_unavailable

        return int(cast(Callable[[list[str], str], int], project_unavailable)(argv, str(error)))
    if argv and argv[0] in {"agenda-read", "agenda-publish", "agenda-feed"}:
        return agenda_project_unavailable(argv, str(error))
    if argv and argv[0] in {"worktree-observations", "worktree-observation-history"}:
        from .owner_observation_cli import project_unavailable

        return int(cast(Callable[[list[str], str], int], project_unavailable)(argv, str(error)))
    if not argv or argv[0] != "record":
        raise error
    from . import output

    _need("cfg")
    cfg.set_active_project(None)
    output._json_output({
        "ok": False, "worktree": None,
        "error": {"code": "project-unavailable", "message": str(error)},
    })
    return 1


def _core_helper(name: str, local: Any) -> Any:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return candidate
    return local


def policy_invocation(args: list[str]) -> tuple[list[str], str | None] | None:
    """Recognize policy reads without activating or adopting a project."""
    args = args[1:] if args[:1] == ["agent-worktrees"] else args
    if args[:1] == ["agent-policy"]:
        return args[1:], None
    if args and (args[0] in {"--project", "-p"} or args[0].startswith("--project=")):
        extract = cast(Callable[[list[str]], tuple[list[str], str | None]], _extract_project_flag)
        remaining, project = extract(args)
        if remaining[:1] == ["agent-policy"]:
            return remaining[1:], project
    return None


def fire_launch_resolution_watchdog(timeout: float) -> None:
    """Self-terminate a hung bare-launch invocation.

    A Windows console close can leave a native pre-handoff call blocked even
    after the console-control handler returns. Exit without relying on that
    call to unwind; this watchdog never covers a healthy attached session.
    """
    try:
        sys.stderr.write(
            "[agent-worktrees] bare-launch resolution exceeded "
            f"{timeout}s -- self-terminating a likely "
            "hang instead of blocking forever.\n"
        )
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(1)


# ── `<repo> <slug>` command-surface router ───────────────────────────────────
# The router DERIVES its routable set from the installed ``agent-<slug>``
# binstubs (so a newly-installed agent-* plugin auto-gets a `<repo> <slug>`
# namespace), unioned with a curated core set as a floor. A leading token that
# names a routable slug -- and is NOT a real worktrees verb (the collision guard)
# -- is dispatched to that sibling plugin. `worktrees` folds back into this
# binstub so `<repo> worktrees <verb>` == the bare `<repo> <verb>` alias.
_CORE_SLUGS = frozenset(
    {
        "worktrees",
        "bridge",
        "ssh",
        "dispatch",
        "codespaces",
        "containers",
        "logger",
        "vault",
        "mcp",
        "pull-requests",
    }
)

# Bridge/CodeSpaces/PullRequests accept a project name. Vault accepts an
# already-resolved configuration directory and preserves the caller's working
# directory.
_PROJECT_ARG_SLUGS = frozenset({"bridge", "codespaces", "vault", "pull-requests"})

# Slugs the router pins to the resolved project's checkout by chdir'ing the
# child process, rather than forwarding ``--project`` for the sibling to
# resolve itself (#2426 candidate 2). ``ssh`` is below ``agent-worktrees`` in
# the plugin-stack tier (docs/patterns/a-la-carte-independence.md), so it must
# never reach upward to resolve a project name itself; agent-worktrees already
# owns that registry, so the router resolves it and hands the child an
# already-correct cwd: the caller's own worktree when its cwd is inside that
# project, else the project anchor. Scoped per-verb, not per-slug: only
# ``mesh-status``/``refresh-mesh``/``setup``/``status`` resolve
# ``machines.yaml`` by ascending from cwd -- every
# other ``ssh`` verb (``emit-profile``, ``doctor``, ``verify``, ``explore``,
# ``restore-host``, ``copilot-config``) either takes its own explicit paths
# (relative to the caller's actual cwd, which chdir'ing would silently break)
# or operates on machine-global state with no project concept at all, so it
# must stay a plain cwd-preserving alias -- including never failing closed on
# an unresolvable project, since those verbs don't need one. An unresolvable
# project fails *only* a matched verb's routed call closed, rather than
# silently running it against the caller's original cwd.
_PROJECT_CHDIR_VERBS: dict[str, frozenset[str]] = {
    "ssh": frozenset({"mesh-status", "refresh-mesh", "setup", "status"}),
}


def _caller_project_worktree(anchor: Path) -> Path | None:
    """The caller's own checkout when its cwd is inside ``anchor``'s project
    (a linked worktree resolves to its anchor), else ``None``. Lets a
    chdir-pinned verb run against the worktree the operator is working in
    instead of the anchor."""
    from . import invocation_project

    try:
        inside_project = cast(Callable[[Path], bool], invocation_project._cwd_is_inside_project)
        if not inside_project(anchor):
            return None
        _need("git_ops")
        done = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
            env=git_ops.repository_identity_env(), **no_window_kwargs(),
        )
        top = Path(str(done.stdout).strip()) if done.returncode == 0 else None
    except Exception:
        return None
    return top if top is not None and str(top) not in {"", "."} and top.is_dir() else None


def _chdir_verb_for(slug: str, rest: list[str]) -> str | None:
    """Return the first non-flag token in ``rest`` iff it is a verb that
    ``slug`` chdir-pins (see ``_PROJECT_CHDIR_VERBS``), else ``None``."""
    verbs = _PROJECT_CHDIR_VERBS.get(slug)
    if not verbs:
        return None
    for tok in rest:
        if tok.startswith("-"):
            continue
        return tok if tok in verbs else None
    return None


def _sibling_binstub_dirs(slug: str | None = None) -> list[Path]:
    """Candidate directories holding sibling ``agent-<slug>`` command doors.

    Checks ``inst.local_bin()`` first (preserving test overrides and legacy
    installations). When running from an application-footprint slot
    (``<suite>/apps/agent-worktrees``), ``inst.local_bin()`` is Worktrees' own
    private ``bin/`` directory; sibling applications live under
    ``<suite>/apps/agent-<slug>/bin`` and the user's shared ``~/.local/bin``
    door directory.
    """
    from . import app_footprint

    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            dirs.append(path)

    _need("inst")
    _add(inst.local_bin())
    app = app_footprint.current()
    if app is not None:
        apps_root = app.suite / "apps"
        if slug is not None:
            _add(apps_root / f"agent-{slug}" / "bin")
        elif apps_root.is_dir():
            try:
                for child in sorted(apps_root.iterdir()):
                    if child.name.startswith("agent-") and child.name != "agent-worktrees":
                        _add(child / "bin")
            except OSError:
                pass
        _need("cfg")
        _add(cfg._home() / ".local" / "bin")
    return dirs


def _installed_sibling_slugs() -> set[str]:
    """Discover ``<slug>`` for every installed ``agent-<slug>`` binstub across
    local and app-footprint command directories, so the routable set is derived
    from what's installed rather than hardcoded. Excludes ``agent-worktrees``
    itself (which folds back)."""
    import re as _re

    slugs: set[str] = set()
    for directory in _sibling_binstub_dirs():
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for p in entries:
            m = _re.match(
                r"^agent-([a-z0-9][a-z0-9-]*?)(?:\.(?:ps1|cmd|exe|sh))?$",
                p.name.lower(),
            )
            if m and m.group(1) != "worktrees":
                slugs.add(m.group(1))
    return slugs


_WORKTREES_VERBS: set[str] | None = None


def _worktrees_verbs() -> set[str]:
    """The agent-worktrees subcommand names (cached). The router excludes these
    from routing so a plugin slug can never shadow a real worktrees verb."""
    override = _core_helper("_worktrees_verbs", _worktrees_verbs)
    if override is not _worktrees_verbs:
        return cast(set[str], override())
    global _WORKTREES_VERBS
    if _WORKTREES_VERBS is None:
        try:
            _WORKTREES_VERBS = set(_core()._ALL_KNOWN_VERBS)
        except Exception:
            _WORKTREES_VERBS = set()
    return _WORKTREES_VERBS


def _canonical_slug(tok: str) -> str | None:
    """Map a leading token to a routable slug, tolerating singular/plural
    variance so the surface is forgiving of the plugins' inconsistent
    pluralization (``bridge``/``ssh`` singular; ``codespaces``/``containers``/
    ``worktrees`` plural). Returns the canonical slug (matching the actual
    ``agent-<slug>`` binstub) or None. The caller still gates on the collision
    guard (a real worktrees verb is never passed here)."""
    if not tok or tok.startswith("-"):
        return None
    if tok in _CORE_SLUGS:
        return tok
    siblings = _core_helper("_installed_sibling_slugs", _installed_sibling_slugs)()
    if tok in siblings:
        return tok
    alt = tok[:-1] if (tok.endswith("s") and len(tok) > 1) else tok + "s"
    if alt in _CORE_SLUGS or alt in siblings:
        return alt
    return None


def _sibling_binstub(slug: str) -> Path | None:
    """Locate the ``agent-<slug>`` binstub across local and app-footprint
    command directories (it runs in its own venv, so the router shells out to
    it rather than importing it)."""
    filename = f"agent-{slug}.ps1" if sys.platform == "win32" else f"agent-{slug}"
    for directory in _sibling_binstub_dirs(slug):
        cand = directory / filename
        if cand.exists():
            return cand
    return None


def _resolve_project_checkout(project: str) -> Path | None:
    """Resolve ``project``'s checkout path from agent-worktrees' own repo
    registry (in-process -- agent-worktrees owns this registry, so it never
    needs to shell out to itself). Returns ``None`` if unresolved."""
    from . import repos

    path = repos.resolve_path(project)
    if not path:
        return None
    candidate = Path(path)
    return candidate if candidate.is_dir() else None


def _sibling_command(stub: Path, forwarded: list[str]) -> list[str]:
    if sys.platform == "win32":
        pwsh = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
        return [pwsh, "-NoProfile", "-NoLogo", "-File", str(stub), *forwarded]
    return [str(stub), *forwarded]


def _path_stat_token(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "missing"


def _sibling_capability_cache_path() -> Path:
    _need("inst")
    return inst.install_dir() / "cache" / "sibling-capabilities.json"


def _extract_launcher_runtime_root(stub_text: str) -> Path | None:
    """Extract the embedded runtime root (``_root=...`` or ``$_root = '...'``)
    from a generated POSIX or PowerShell binstub, if present."""
    import re as _re
    import shlex as _shlex

    ps_match = _re.search(r"(?m)^[ \t]*\$_root[ \t]*=[ \t]*'((?:''|[^'])*)'[ \t]*\r?$", stub_text)
    if ps_match:
        value = ps_match.group(1).replace("''", "'").strip()
        return Path(value) if value else None
    sh_match = _re.search(r"(?m)^[ \t]*_root=([^\r\n]+)\r?$", stub_text)
    if sh_match:
        raw = sh_match.group(1).strip()
        try:
            tokens = _shlex.split(raw, posix=True)
        except ValueError:
            tokens = []
        if tokens and tokens[0].strip():
            return Path(tokens[0].strip())
    return None


def _read_small_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except OSError:
        return ""


def _file_sha256(path: Path, *, limit: int = 65536) -> str:
    import hashlib as _hashlib

    try:
        with path.open("rb") as fh:
            return _hashlib.sha256(fh.read(limit)).hexdigest()
    except OSError:
        return "missing"


def _resolve_launcher_runtime_root(resolved_stub: Path, stub_text: str) -> Path:
    """Resolve the runtime root the launcher actually selects from (distinct
    from ``AGENT_PULL_REQUESTS_HOME``, which only configures state storage)."""
    embedded = _extract_launcher_runtime_root(stub_text)
    if embedded is not None:
        return embedded
    parent_root = resolved_stub.parent.parent
    if (parent_root / "current-version").is_file() or (parent_root / "deploy-manifest.json").is_file():
        return parent_root
    _need("cfg")
    return cfg._home() / ".agent-pull-requests"


def _pull_requests_runtime_fingerprint(stub: Path, _env: dict[str, str]) -> str:
    """Stable identity for the selected ``agent-pull-requests`` runtime generation.

    Keyed to the binstub itself and the runtime root embedded in (or enclosing)
    the launcher -- never ``AGENT_PULL_REQUESTS_HOME`` (which selects state
    storage, not the runtime). Changes whenever the binstub is rewritten or the
    selected runtime generation updates or rolls back.
    """
    import hashlib as _hashlib

    resolved_stub = stub.resolve() if stub.exists() else stub
    try:
        stub_bytes = resolved_stub.read_bytes()[:65536]
        stub_digest = _hashlib.sha256(stub_bytes).hexdigest()
        stub_text = stub_bytes.decode("utf-8", errors="replace")
    except OSError:
        stub_digest = "missing"
        stub_text = ""

    runtime_root = _resolve_launcher_runtime_root(resolved_stub, stub_text)
    current_file = runtime_root / "current-version"
    lkg_file = runtime_root / "last-known-good"
    root_manifest = runtime_root / "deploy-manifest.json"
    current_ver = _read_small_text(current_file)
    lkg_ver = _read_small_text(lkg_file)
    active_ver = current_ver or lkg_ver
    slot_manifest = (
        _path_stat_token(runtime_root / "versions" / active_ver / "deploy-manifest.json")
        if active_ver else "none"
    )
    slot_app = (
        _path_stat_token(runtime_root / "versions" / active_ver / "application.json")
        if active_ver else "none"
    )
    parts = (
        f"stub={resolved_stub}",
        f"stub_stat={_path_stat_token(resolved_stub)}",
        f"stub_sha={stub_digest}",
        f"runtime_root={runtime_root}",
        f"current_stat={_path_stat_token(current_file)}",
        f"current_ver={current_ver}",
        f"lkg_stat={_path_stat_token(lkg_file)}",
        f"lkg_ver={lkg_ver}",
        f"root_manifest_stat={_path_stat_token(root_manifest)}",
        f"root_manifest_sha={_file_sha256(root_manifest)}",
        f"slot_manifest_stat={slot_manifest}",
        f"slot_app_stat={slot_app}",
    )
    return _hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _read_cached_pull_requests_project_support(stub_key: str, fingerprint: str) -> bool | None:
    import json as _json

    cache_path = _sibling_capability_cache_path()
    try:
        payload = _json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return None
    entry = entries.get(stub_key)
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
        return None
    value = entry.get("supports_project")
    return value if isinstance(value, bool) else None


def _write_cached_pull_requests_project_support(
    stub_key: str, fingerprint: str, supports_project: bool,
) -> None:
    import json as _json

    cache_path = _sibling_capability_cache_path()
    entries: dict[str, dict[str, object]] = {}
    try:
        existing = _json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and isinstance(existing.get("entries"), dict):
            for k, v in existing["entries"].items():
                if isinstance(k, str) and isinstance(v, dict):
                    entries[k] = v
    except (OSError, ValueError):
        pass
    entries[stub_key] = {
        "fingerprint": fingerprint,
        "supports_project": supports_project,
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(f".tmp-{os.getpid()}")
        tmp.write_text(
            _json.dumps({"version": 1, "entries": entries}, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _pull_requests_supports_project(stub: Path, env: dict[str, str]) -> bool:
    """Return True iff the selected ``agent-pull-requests`` runtime advertises
    top-level ``--project`` support in its ``--help`` output.

    Reuses persisted capability evidence keyed to the selected runtime
    generation so repeated CLI invocations do not pay a per-call preflight
    subprocess while updates and rollbacks automatically invalidate the cache.
    """
    import re as _re

    resolved_stub = stub.resolve() if stub.exists() else stub
    stub_key = str(resolved_stub)
    fingerprint = _pull_requests_runtime_fingerprint(resolved_stub, env)
    cached = _read_cached_pull_requests_project_support(stub_key, fingerprint)
    if cached is not None:
        return cached

    probe_env = dict(env)
    probe_env.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    try:
        done = subprocess.run(
            _sibling_command(stub, ["--help"]),
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            env=probe_env,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    supports = done.returncode == 0 and bool(
        _re.search(r"(?:^|[\s,\[\(])--project(?:$|[\s=\],\)])", done.stdout or "")
    )
    if done.returncode == 0:
        _write_cached_pull_requests_project_support(stub_key, fingerprint, supports)
    return supports


def _route_to_sibling_plugin(slug: str, project: str | None, rest: list[str]) -> int:
    """Re-dispatch ``<repo> <slug> …`` to the ``agent-<slug>`` binstub,
    project-pinned when a project is known. Returns the child's exit code."""
    stub = _core_helper("_sibling_binstub", _sibling_binstub)(slug)
    if stub is None:
        print(
            f"  \u2717 '{slug}' needs the agent-{slug} command, which is not "
            f"installed here.\n"
            f"  \u2717 Install its plugin, or run 'agent-worktrees --help' for "
            f"local commands.",
            file=sys.stderr,
        )
        return 1
    forwarded: list[str] = []
    child_env = os.environ.copy()
    cwd: str | None = None
    chdir_verb = _chdir_verb_for(slug, rest) if project else None
    if project and slug == "vault":
        resolved = _core_helper(
            "_resolve_project_checkout", _resolve_project_checkout
        )(project)
        if resolved is None:
            print(
                f"  \u2717 --project {project!r}: no checkout found for 'vault' to run against.",
                file=sys.stderr,
            )
            return 1
        forwarded += ["--configuration-root", str(resolved)]
        child_env.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
        child_env.pop("_AGENT_WORKTREES_VAULT_RUNTIME_GUARD", None)
        # Legacy front doors must reach strict parsing without first provisioning
        # a runtime in the caller's unrelated repository context.
        if not child_env.get("AGENT_VAULT_NO_SELFPROVISION"):
            child_env["_AGENT_WORKTREES_VAULT_RUNTIME_GUARD"] = "1"
        child_env["AGENT_VAULT_NO_SELFPROVISION"] = "1"
    elif chdir_verb is not None:
        # Resolve and chdir the child process ourselves (agent-worktrees owns
        # the repo registry) rather than forwarding --project for a lower-tier
        # sibling to resolve itself -- see _PROJECT_CHDIR_VERBS. Fail the
        # routed call closed on an unresolvable project instead of silently
        # running it against the caller's original cwd (the wrong-project
        # behavior this routing exists to prevent). Every other ``slug`` verb
        # falls through below as a plain cwd-preserving alias.
        resolved = _core_helper(
            "_resolve_project_checkout", _resolve_project_checkout
        )(project)
        if resolved is None:
            print(
                f"  \u2717 --project {project!r}: no checkout found for "
                f"'{slug} {chdir_verb}' to run against.",
                file=sys.stderr,
            )
            return 1
        worktree = _core_helper("_caller_project_worktree", _caller_project_worktree)(resolved)
        cwd = str(worktree or resolved)
        child_env.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    elif project and slug == "pull-requests":
        supports_project = _core_helper(
            "_pull_requests_supports_project", _pull_requests_supports_project
        )(stub, child_env)
        if not supports_project:
            print(
                "  \u2717 Repository-scoped 'pull-requests' requires an "
                "agent-pull-requests runtime with --project support.\n"
                "  \u2717 Update agent-pull-requests (or invoke "
                "'agent-pull-requests ...' directly without project routing); "
                "project scope was not dropped.",
                file=sys.stderr,
            )
            return 2
        forwarded += ["--project", project]
        child_env["AGENT_WORKTREES_PROJECT_ROUTED"] = "1"
    elif project and slug in _PROJECT_ARG_SLUGS:
        forwarded += ["--project", project]
        child_env["AGENT_WORKTREES_PROJECT_ROUTED"] = "1"
    else:
        child_env.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    forwarded += list(rest)
    cmd = _sibling_command(stub, forwarded)
    result = subprocess.run(cmd, env=child_env, cwd=cwd).returncode
    if project and slug == "vault" and result in (2, 3):
        print(
            "Repository-scoped Vault requires native --configuration-root support. "
            "If that option was rejected, update agent-vault. No cwd fallback was attempted.",
            file=sys.stderr,
        )
    return result



_PROJECT_IRRELEVANT_COMMANDS = frozenset(
    {
        "repos",
        "accounts",
        "identifiers",
        "forks",
        "picker",
        "killswitch",
        "killswitches",
        "job",
        "jobs",
        "space",
        "spaces",
        "--version",
        "-V",
        "--help",
        "-h",
    }
)


def _is_registered_project(name: str) -> bool:
    """True if *name* is a known adopted project or a registered repo.

    A real project binstub only ever injects a REGISTERED project as
    ``--project``, so this is how the guard tells a legitimate (binstub-injected
    or real) project name from a likely hand-typed mistake -- without requiring
    any binstub or environment cooperation.
    """
    try:
        _need("inst")
        if name in inst.read_projects_registry().get("projects", {}):
            return True
    except Exception:
        pass
    try:
        from . import repos as _repos

        if name in _repos.read_registry().repos:
            return True
    except Exception:
        pass
    return False


def _guard_project_scope(project_override: str | None, command: str | None) -> None:
    """Softly note a likely-mistaken ``--project`` on a machine-global verb."""
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    if not project_override:
        return
    if command not in _PROJECT_IRRELEVANT_COMMANDS:
        return
    if _is_registered_project(project_override):
        return
    print(
        f"note: --project {project_override!r} has no effect on the "
        f"machine-global command '{command}' and is not a known project; "
        f"ignoring it.",
        file=sys.stderr,
    )


def _reverse_lookup_project(anchor: Path) -> str | None:
    """Map an anchor checkout path back to its adopted project name, or ``None``."""
    from . import projects_registry, repos

    _need("cfg", "git_ops", "inst")
    return projects_registry.project_for_anchor(
        anchor, read_projects=inst.read_projects_registry,
        read_repos=repos.read_registry, platform=cfg.detect_platform,
        normalize=git_ops._normalize_wt_path,
    )


def cmd_help_unrouted(requested: str | None = None) -> int:
    """Help shown when ``agent-worktrees`` runs without project context."""
    out = sys.stderr
    print("agent-worktrees -- worktree session lifecycle manager", file=out)
    print(file=out)
    if requested:
        print(
            f"Could not resolve a project for '{requested}'. Context is "
            f"discovered from the current directory (like git), but this "
            f"directory is not inside an adopted repo or worktree, and no "
            f"--project was given.",
            file=out,
        )
    else:
        print(
            "Could not resolve a project. Context is discovered from the "
            "current directory (like git), but this directory is not inside "
            "an adopted repo or worktree. Run from inside one, use a project "
            "binstub, or pass --project <name>.",
            file=out,
        )
    print(file=out)

    print("Commands:", file=out)
    groups = [
        ("Worktree lifecycle", "worktree, create, list, status, push-changes, finalize, cleanup"),
        (
            "Project / install",
            "register, install, uninstall, update, install-status, get, validate",
        ),
        ("Namespaces", "services ..., repos ..."),
        ("Diagnostics", "activity, pr-sweep"),
        ("Info", "--version, --help"),
    ]
    for title, cmds in groups:
        print(f"  {title + ':':<22}{cmds}", file=out)
    print(file=out)

    _need("inst", "sessions")
    try:
        projects = inst.read_projects_registry().get("projects", {})
    except Exception:
        projects = {}
    safe_cwd = cast(Callable[[], Path], _safe_cwd)
    git_toplevel = cast(Callable[[Path], Path | None], _git_toplevel)
    cwd_anchor = git_toplevel(safe_cwd())

    matched: str | None = None
    if cwd_anchor is not None:
        cwd_norm = sessions._normalize_path(str(cwd_anchor))
        for name, entry in projects.items():
            anchor = entry.get("anchor") if isinstance(entry, dict) else None
            if not anchor:
                continue
            if sessions._normalize_path(str(Path(anchor).resolve())) == cwd_norm:
                matched = name
                break

    print("Recommended next step:", file=out)
    if matched:
        print(
            f"  You are inside the '{matched}' project. Run:\n"
            f"    {matched}                         # interactive picker\n"
            f"    agent-worktrees --project {matched} worktree list",
            file=out,
        )
    elif cwd_anchor is not None:
        print(
            f"  This git repo ({cwd_anchor.name}) is not adopted yet. Adopt it:\n"
            f"    agent-worktrees register {cwd_anchor.name}",
            file=out,
        )
    elif projects:
        names = ", ".join(sorted(projects))
        print(
            f"  Pick an adopted project (run its binstub or use --project):\n"
            f"    Adopted: {names}\n"
            f"    e.g. agent-worktrees --project {sorted(projects)[0]} worktree list",
            file=out,
        )
    else:
        print(
            "  No projects adopted yet. From inside a git repo, run:\n"
            "    agent-worktrees register <name>",
            file=out,
        )
    return 1


# manager_launch_cli compatibility re-exports are served lazily via __getattr__
# (_LAZY_MLC_ATTRS above) so front-door routing never eagerly pulls in
# manager_launch_cli / config / yaml on import.
