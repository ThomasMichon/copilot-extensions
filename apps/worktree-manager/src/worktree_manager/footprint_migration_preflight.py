"""Read-only preflight checks for ``footprint migrate --plan`` and ``--apply``.

Surfaces host prerequisites that would otherwise fail late during staging or
copying: producer-aligned governed package-feed configuration, exact-pin ``uv``
Python availability, volume-grouped free disk space, and WSL guest identity.
Every check is strictly read-only: no downloads, no self-updates, no writes,
and no package-index URLs printed in refusal details.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import agent_procutil

from . import footprint_migration_copy as copying
from . import footprint_migration_state as states

# Minimum headroom floors (bytes) per target volume.
_STAGE_DEST_MIN_BYTES = 1 << 30       # 1 GiB for forward staging + slots
_STAGE_TEMP_MIN_BYTES = 512 << 20     # 512 MiB for wheel/build temp scratch
_COPY_DEST_MIN_BYTES = 256 << 20      # 256 MiB for forward copy-only headroom
_ROLLBACK_SCRATCH_MIN_BYTES = 64 << 20  # 64 MiB for rollback journal/scratch
_PROBE_TIMEOUT_S = 10.0

DiskUsageFn = Callable[[Path], Any]
WhichFn = Callable[[str], str | None]
ProbeRunner = Callable[[Sequence[str], Mapping[str, str], Path | None, float], tuple[int, str]]


def require_legacy_dispatch_reader_boundary(home: Path) -> None:
    """Keep the app selected until every scoped attempt is durably retired."""
    if sys.platform != "linux":
        return
    root = states.suite_root(home) / "apps" / "agent-dispatch" / "run" / "script-worker-scopes"
    if root.resolve() != root:
        raise RuntimeError("cannot prove the Dispatch script-scope rollback boundary")
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or root.resolve(strict=True) != root:
        raise RuntimeError("cannot prove the Dispatch script-scope rollback boundary")
    if next(root.iterdir(), None) is not None:
        raise RuntimeError(
            "Dispatch script scopes still need the application reader; "
            "keep the application selected until its supervisor retires them before rollback"
        )


def _run_probe(
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: Path | None,
    timeout: float,
) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **agent_procutil.no_window_kwargs(),
        )
        return completed.returncode, completed.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def _existing_anchor(path: Path) -> Path:
    current = path.absolute()
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def _volume_key(path: Path) -> str:
    anchor = _existing_anchor(path)
    try:
        resolved = anchor.resolve()
    except OSError:
        resolved = anchor
    if os.name == "nt":
        drive = os.path.splitdrive(str(resolved))[0]
        if drive:
            return drive.casefold()
    try:
        return f"dev:{os.stat(resolved).st_dev}"
    except OSError:
        return os.path.normcase(str(resolved))


def _file_size(path: Path) -> int:
    try:
        total = path.stat().st_size
    except OSError:
        return 0
    # Online SQLite backups fold committed -wal / -journal pages into the destination copy.
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        try:
            if sidecar.is_file() and not sidecar.is_symlink():
                total += sidecar.stat().st_size
        except OSError:
            continue
    return total


def _forward_copy_demands(
    state: states.StateMap, *, step: str,
) -> tuple[list[tuple[Path, int]], list[dict[str, Any]]]:
    """Per-destination-root copy byte demands for a forward migration."""
    demands: list[tuple[Path, int]] = []
    refusals: list[dict[str, Any]] = []
    for root in state.roots:
        root_bytes = 0
        try:
            for _rel, path in states.walk(root.legacy, root.forward, []):
                root_bytes += _file_size(path)
        except OSError as error:
            refusals.append({
                "step": step,
                "reason": "disk-space-scan-failed",
                "path": str(root.legacy),
                "detail": f"{type(error).__name__}: {error}",
            })
            continue
        if root_bytes > 0:
            demands.append((root.new, root_bytes))
    return demands, refusals


def _rollback_copy_demands(
    home: Path, state: states.StateMap, *, step: str,
) -> tuple[list[tuple[Path, int]], list[dict[str, Any]]]:
    """Per-destination-root copy demands sized from rollback's actual copy candidates."""
    demands: list[tuple[Path, int]] = []
    refusals: list[dict[str, Any]] = []
    suite = states.suite_root(home)
    try:
        applied = states.latest_applied(home)
    except (OSError, ValueError) as error:
        return [], [{
            "step": step,
            "reason": "disk-space-scan-failed",
            "path": str(suite / "footprint-migration"),
            "detail": f"{type(error).__name__}: {error}",
        }]
    if applied is None:
        for root in state.roots:
            root_bytes = 0
            try:
                for _rel, path in states.walk(root.new, root.reverse, []):
                    root_bytes += _file_size(path)
            except OSError as error:
                refusals.append({
                    "step": step,
                    "reason": "disk-space-scan-failed",
                    "path": str(root.new),
                    "detail": f"{type(error).__name__}: {error}",
                })
                continue
            if root_bytes > 0:
                demands.append((root.legacy, root_bytes))
        return demands, refusals

    recorded: set[str] = set()
    for entry in applied.get("entries", []):
        target_raw = entry.get("target")
        source_raw = entry.get("source")
        if not isinstance(target_raw, str) or not isinstance(source_raw, str):
            continue
        target, legacy = Path(target_raw), Path(source_raw)
        recorded.add(states._key(target))
        if not states._admitted(state, target):
            continue
        if copying.first_indirect(states._root_of(entry, "target").parent, target) is not None:
            continue
        if not target.is_file():
            continue
        try:
            changed = states._changed(entry)
        except OSError as error:
            refusals.append({
                "step": step,
                "reason": "disk-space-scan-failed",
                "path": str(target),
                "detail": f"{type(error).__name__}: {error}",
            })
            continue
        if changed:
            size = _file_size(target)
            if size > 0:
                demands.append((legacy.parent, size))
                if legacy.is_file() and not legacy.is_symlink():
                    try:
                        displaced = (
                            copying.sha256(legacy) != entry.get("sha256Before")
                            or (entry.get("kind") == "sqlite" and states._pending_log(legacy))
                        )
                    except OSError:
                        displaced = True
                    if displaced:
                        demands.append((suite, _file_size(legacy)))

    for root in state.roots:
        try:
            for rel, path in states.walk(root.new, root.reverse, []):
                if states._key(path) in recorded:
                    continue
                size = _file_size(path)
                if size > 0:
                    legacy_target = root.legacy.joinpath(*rel)
                    demands.append((root.legacy, size))
                    if legacy_target.is_file():
                        demands.append((suite, _file_size(legacy_target)))
        except OSError as error:
            refusals.append({
                "step": step,
                "reason": "disk-space-scan-failed",
                "path": str(root.new),
                "detail": f"{type(error).__name__}: {error}",
            })
    return demands, refusals


def disk_space_refusals(
    home: Path,
    state: states.StateMap,
    *,
    forward: bool,
    staging_required: bool,
    disk_usage: DiskUsageFn = shutil.disk_usage,
    temp_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Verify free space grouped by the OS volumes hosting each destination and temp."""
    step = "stage" if staging_required else "copy"
    if forward:
        copy_demands, refusals = _forward_copy_demands(state, step=step)
    else:
        copy_demands, refusals = _rollback_copy_demands(home, state, step=step)

    suite = states.suite_root(home)
    demands: list[tuple[Path, int]] = list(copy_demands)
    if forward:
        demands.append((suite, _STAGE_DEST_MIN_BYTES if staging_required else _COPY_DEST_MIN_BYTES))
    else:
        demands.append((suite, _ROLLBACK_SCRATCH_MIN_BYTES))
    if staging_required:
        scratch = temp_dir if temp_dir is not None else Path(tempfile.gettempdir())
        demands.append((scratch, _STAGE_TEMP_MIN_BYTES))

    by_volume: dict[str, tuple[Path, int]] = {}
    for target, needed in demands:
        key = _volume_key(target)
        anchor = _existing_anchor(target)
        if key in by_volume:
            first_anchor, prev = by_volume[key]
            by_volume[key] = (first_anchor, prev + needed)
        else:
            by_volume[key] = (anchor, needed)

    for anchor, required in by_volume.values():
        try:
            free = int(disk_usage(anchor).free)
        except OSError:
            continue
        if free < required:
            refusals.append({
                "step": step,
                "reason": "insufficient-disk-space",
                "path": str(anchor),
                "freeBytes": free,
                "requiredBytes": required,
                "detail": (
                    f"free disk space on {anchor} ({free} bytes) is below the "
                    f"required {required} bytes"
                ),
                "advice": "free disk space on the listed volume, then run --plan again",
            })
    return refusals


def guest_identity_refusals(
    home: Path,
    *,
    environment: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read-only WSL guest-identity check via the canonical installation-context resolver."""
    from . import _installation_context as facade

    env = dict(os.environ) if environment is None else dict(environment)
    resolver = getattr(facade, "_resolve_wsl_distribution", None)
    if not callable(resolver):
        return []
    try:
        resolver(home, environment=env, explicit=None)
    except Exception as error:  # noqa: BLE001 - surface canonical guest-identity refusal verbatim
        message = str(error)
        prefix = message.split(":", 1)[0].strip()
        reason = prefix if prefix.startswith("guest-identity-") else "guest-identity-unregistered"
        return [{
            "step": "plan",
            "reason": reason,
            "detail": message,
            "advice": (
                "run installation-context.sh guest-register --distribution <name> "
                "through a direct WSL entry (wsl -d <name>), then run --plan again"
            ),
        }]
    return []


def governed_feed_refusals(
    tool: Path,
    *,
    environment: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    runner: ProbeRunner = _run_probe,
) -> list[dict[str, Any]]:
    """Check governed package-feed readiness using the producer's own trust module.

    Runs read-only in a child Python process with the exact ``env`` and ``cwd``
    ``prepare_footprint()`` uses so project-level ``uv.toml`` discovery matches
    staging without mutating this process or printing any index URL.
    """
    tools_dir = tool.parent
    if not (tools_dir / "governed_feed_trust.py").is_file():
        return []
    env = dict(os.environ) if environment is None else dict(environment)
    script = (
        "import os, sys; "
        f"sys.path.insert(0, {str(tools_dir)!r}); "
        "import governed_feed_trust as gft; "
        "print('ok' if gft._validated_trusted_index_url(dict(os.environ)) is not None else 'missing')"
    )
    code, output = runner(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", script],
        env,
        cwd,
        _PROBE_TIMEOUT_S,
    )
    verdict = output.strip().splitlines()[-1].strip() if output.strip() else ""
    if code == 0 and verdict == "ok":
        return []
    if code == 0 and verdict == "missing":
        return [{
            "step": "stage",
            "reason": "stage-governed-feed-unconfigured",
            "detail": (
                "no non-public HTTPS default governed package feed is configured for uv "
                "in the staging environment"
            ),
            "advice": (
                "configure a governed HTTPS default [[index]] in uv.toml or UV_DEFAULT_INDEX "
                "(or pass a prepared --footprint / local-promotion override), then run --plan again"
            ),
        }]
    return []


def _pinned_python_version(tool: Path) -> str | None:
    """Resolve the managed-Python pin across source-checkout and packaged producer layouts."""
    root = tool.parent.parent  # <repo>/ or <scripts>/runtime-source-tools/
    scripts_dir = root.parent  # <scripts>/ in packaged wheel/slot layout
    candidates = [
        root / "libs" / "installer-engine" / "installer-instance-python-version.txt",
        root / "libs" / "installer-engine" / "bootstrap-python-version.txt",
        scripts_dir / "installer-instance-python-version.txt",
        scripts_dir / "bootstrap-python-version.txt",
        scripts_dir / "bootstrap-killswitch-python-version.txt",
        root / ".python-version",
    ]
    for path in candidates:
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except OSError:
            continue
    return None


def uv_python_refusals(
    tool: Path,
    *,
    environment: Mapping[str, str] | None = None,
    pinned_python: str | None = None,
    which: WhichFn | None = None,
    runner: ProbeRunner = _run_probe,
) -> list[dict[str, Any]]:
    """Read-only check that ``uv`` can satisfy the pinned managed Python without downloading.

    Accepts an already-installed exact interpreter even on older ``uv`` versions;
    otherwise checks whether ``uv``'s download catalog includes the pinned build.
    """
    env = dict(os.environ) if environment is None else dict(environment)
    uv_bin = which("uv") if which is not None else shutil.which("uv", path=env.get("PATH"))
    if uv_bin is None:
        return [{
            "step": "stage",
            "reason": "stage-uv-unavailable",
            "detail": "uv is not available on PATH for footprint staging",
            "advice": "install uv and ensure it is on PATH, then run --plan again",
        }]
    pin = pinned_python if pinned_python is not None else _pinned_python_version(tool)
    if not pin:
        return []
    # 1. Accept a locally installed exact interpreter even with an older uv binary.
    find_code, _find_out = runner(
        [uv_bin, "python", "find", "--no-python-downloads", "--managed-python", pin],
        env,
        None,
        _PROBE_TIMEOUT_S,
    )
    if find_code == 0:
        return []
    # 2. Otherwise verify uv's download catalog knows about this platform's pinned build.
    list_code, list_out = runner(
        [uv_bin, "python", "list", "--only-downloads", "--managed-python", pin],
        env,
        None,
        _PROBE_TIMEOUT_S,
    )
    if list_code == 0 and any(line.strip() for line in list_out.splitlines()):
        return []
    return [{
        "step": "stage",
        "reason": "stage-uv-python-unavailable",
        "python": pin,
        "detail": (
            f"installed uv cannot locate or download the required managed Python '{pin}' "
            "for this platform"
        ),
        "advice": (
            "upgrade uv (for example 'uv self update') or install the pinned managed Python, "
            "then run --plan again"
        ),
    }]


def host_preflight_refusals(
    home: Path,
    state: states.StateMap,
    *,
    forward: bool,
    staging_required: bool,
) -> list[dict[str, Any]]:
    """Combined read-only host preflight checks (WSL guest identity + disk space)."""
    return [
        *guest_identity_refusals(home),
        *disk_space_refusals(home, state, forward=forward, staging_required=staging_required),
    ]


def producer_preflight_refusals(
    tool: Path,
    *,
    environment: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Producer-aligned feed and uv-pin checks using ``prepare_footprint()``'s child env/cwd."""
    from .engine_environment import _engine_environment
    from .runtime_source_prepare import _windows_safe_cwd

    provider = tool.parent / "application_footprint.py"
    child_env = _engine_environment(dict(environment) if environment is not None else None)
    child_cwd = Path(_windows_safe_cwd(provider)) if provider.is_file() else tool.parent
    refusals = governed_feed_refusals(tool, environment=child_env, cwd=child_cwd)
    refusals += uv_python_refusals(tool, environment=child_env)
    return refusals
