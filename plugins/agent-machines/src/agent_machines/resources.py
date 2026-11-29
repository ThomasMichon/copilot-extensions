"""Declarative machine-state resources.

The Copilot ``surfaces`` converge ``~/.copilot/`` config, and ``modules`` are the
repo-local escape hatch for arbitrary OS mutation. **Resources** sit between the
two: typed, identity-bearing declarations of *common* machine state that the
generic engine can converge itself -- so common facts (a package that must be
installed and pinned, a canonical config file) move out of opaque per-repo
scripts and into reviewable data.

A requirement package declares resources under a top-level ``resources:`` list::

    resources:
      - type: package
        id: marlocarlo.psmux        # identity within (type, manager)
        manager: winget             # winget | apt | pipx | uv-tool | pip | versioned-python-tool
        version: "3.3.5"           # exact pin (optional)
        state: present              # present (default) | absent
        pin: true                   # hold at version where the manager supports it
      - type: file
        id: psmux-settings          # display id (optional; defaults to path)
        path: "$HOME/.psmux.conf"  # $HOME / $REPO(<name>) anchored, or absolute
        format: text                # text (default) | json
        strategy: ensure-present    # enforce | ensure-present
        content: |
          set -g mouse on
      - type: file
        id: uv-feed
        path: "$HOME/AppData/Roaming/uv/uv.toml"
        strategy: enforce
        marker: "# Managed by <package>."   # ownership guard (enforce only)
        content: |
          # Managed by <package>.
          [[index]]
          url = "https://example.invalid/pypi/simple/"
          default = true

Handled kinds include ``package`` (winget/apt/pipx/uv-tool/pip, and the opt-in
``versioned-python-tool`` for a local Python project, see ``managed_python_tool``), ``file``
(whole-file or managed-block), ``registry`` (reg.exe), ``feature`` (DISM or
systemctl), ``power-setting`` (powercfg), ``self-update`` and ``fleet-update``
(machine-local opt-ins), ``copilot-cli-update``, and ``gh-account`` (read-only
prerequisites), and ``git-config`` (consent-bound user-global file edits).
Add a ``ResourceHandler`` subclass to :data:`HANDLERS` for a
new type; the resolution and restore pipeline remain shared.

A whole-file ``enforce`` declaration may set ``marker``: a substring that must
appear in an *existing* file's content for that file to be recognized as owned
by this package. When the marker is absent from an existing file, the file is
never overwritten -- it is reported as ``blocked`` (not ``ok``), so genuine
non-convergence against a hand-authored or externally-managed file stays
visible in ``restore`` instead of silently succeeding. Without ``marker``, a
plain ``enforce`` keeps its historical behavior: always converge to
``content`` (backing up whatever was there).

**Collision handling is field-local.** When two packages target the same resource
identity -- ``(manager, id)`` for a package; ``(path, block)`` for a file (the
block is empty for whole-file strategies); ``(key, value-name)`` for a registry
value; ``(manager, id)`` for a feature; or ``(scheme, subgroup, setting)`` for
a power setting -- each conflicting semantic field uses its highest-authority
participants. Equal-highest disagreement retains the existing error (or
advisory), while compatible union and safety fields retain every declaration.
Distinct managed blocks in one file are compatible; a whole-file owner and a
block on the same path are not, regardless of authority.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .authority import contributor, effective_authority, sort_decisions
from . import managed_python_tool, package_detection, package_source, package_versions
from .registry_values import parse_reg_query as _parse_reg_query, registry_values_equal
from .resource_file_ownership import (
    conflicting_git_config_files,
    file_ownership_findings as _file_ownership_findings,
)
from .manifest import (
    RequirementPackage,
)
from .surfaces._common import backup_file, read_json, write_json_atomic

_ANCHOR_RE = re.compile(r"^\$(HOME|REPO)(?:\(([^)]*)\))?(.*)$")
DEFAULT_TIMEOUT = 1800


# --------------------------------------------------------------------------- #
# Findings, results, and the run abstraction
# --------------------------------------------------------------------------- #
@dataclass
class ResourceFinding:
    """A collision/validation result (same shape as ``validator.Finding``)."""

    level: str  # error | advisory | info
    code: str
    message: str


@dataclass
class RunOutcome:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[list[str]], RunOutcome]


def default_runner(argv: list[str], timeout: int = DEFAULT_TIMEOUT) -> RunOutcome:
    """Run a package-manager command (argv list, never a shell string).

    ``argv[0]`` is resolved through :func:`shutil.which` before exec. On
    Windows, ``CreateProcess`` only auto-appends ``.exe`` to an unqualified
    command name -- unlike ``shutil.which()``, it does not consult
    ``PATHEXT`` -- so a manager binary that only exists as a ``.cmd``/``.bat``
    shim (a real, observed shape: Windows package-manager wrappers and
    test/CI stand-ins are commonly batch files) fails to launch with
    ``FileNotFoundError: [WinError 2]`` even though the same name resolves
    fine interactively. Passing the fully resolved, extension-qualified path
    lets Windows's batch-file CreateProcess handling (an automatic
    ``%ComSpec% /c``) take over correctly. Falls back to the bare name if
    resolution fails, preserving the prior behavior (and error) for a
    genuinely missing binary.
    """
    resolved = shutil.which(argv[0]) or argv[0]
    proc = subprocess.run(  # noqa: S603 - argv list, manager binary resolved via which()
        [resolved, *argv[1:]],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **no_window_kwargs(),
    )
    return RunOutcome(proc.returncode, proc.stdout or "", proc.stderr or "")


@dataclass
class ResolvedResource:
    """One resource identity after cross-package collision resolution."""

    type: str
    id: str  # display id
    identity: tuple[Any, ...]
    desired: dict[str, Any]
    contributors: list[str] = field(default_factory=list)
    contributor_details: list[dict[str, Any]] = field(default_factory=list)
    authority_decisions: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> str:
        """A one-word disposition-ish label for plan output."""
        if self.type == "gh-account":
            return "prerequisite-check"
        if self.type == "git-config":
            return "consent-required"
        if self.type == "package":
            state = self.desired.get("state", "present")
            ver = self.desired.get("version")
            minimum = self.desired.get("minimum_version")
            if minimum:
                blocked = self.desired.get("blocked_versions", [])
                return f"{state}>={minimum}" + (f" except {', '.join(blocked)}" if blocked else "")
            pinned = " pinned" if self.desired.get("pin") else ""
            return f"{state}{('@' + ver) if ver else ''}{pinned}"
        if self.type == "file":
            strategy = str(self.desired.get("strategy", "enforce"))
            if strategy == "managed-block":
                return f"managed-block[{self.desired.get('block', '')}]"
            return strategy
        if self.type == "feature":
            mgr = self.desired.get("manager", "")
            return f"{self.desired.get('state', 'present')} ({mgr})"
        if self.type == "power-setting":
            return " ".join(
                f"{source}={self.desired[source]}"
                for source in ("ac", "dc")
                if source in self.desired
            )
        if self.type == "self-update":
            return "enabled" if self.desired.get("state", "present") == "present" else "disabled"
        if self.type == "fleet-update":
            return "enabled" if self.desired.get("state", "present") == "present" else "disabled"
        fallback: str = self.desired.get("state", "present")
        return fallback


@dataclass
class ResourceResult:
    """The outcome of applying one resolved resource."""

    type: str
    id: str
    changed: bool
    dry_run: bool
    action: str  # install | pin | write | uninstall | repair | none | skip | blocked
    detail: str = ""
    skipped_reason: str | None = None
    deferred_reason: str | None = None
    blocked_reason: str | None = None
    backup_path: str | None = None
    commands: list[list[str]] = field(default_factory=list)
    change_plan: dict[str, Any] | None = None

    @property
    def status(self) -> str:
        """Stable machine-readable outcome independent of display wording."""
        if self.action == "error":
            return "error"
        if self.blocked_reason is not None:
            return "blocked"
        if self.deferred_reason is not None:
            return "deferred"
        if self.skipped_reason is not None:
            return "skipped"
        return "changed" if self.changed else "ok"

    @property
    def ok(self) -> bool:
        # "blocked" is distinct from "skipped": a skip means the resource
        # correctly opted out (wrong platform, unresolved anchor, nothing to
        # do); a block means the declared state genuinely cannot converge
        # because of a real precondition outside this run (e.g. a whole-file
        # `enforce` target already exists and isn't owned by any declared
        # marker) -- that must flip overall convergence to not-ok instead of
        # silently reporting success (agent-machines#uv-feed / dotfiles#2071).
        return self.status not in ("error", "blocked")


@dataclass
class ResourceContext:
    """Ambient state a handler needs to detect/apply on this machine."""

    home: Path
    repo_paths: dict[str, Path]
    platform: str
    runner: Runner = default_runner
    git_config_plan_sha256: str | None = None


@dataclass(frozen=True)
class ResourceContribution:
    """One package's declaration plus authority and display provenance."""

    package: RequirementPackage
    declaration: dict[str, Any]
    owner: str

    @property
    def authority(self) -> int:
        return effective_authority(self.package, self.declaration)

    @property
    def provenance(self) -> dict[str, Any]:
        return contributor(self.package, self.declaration)

    @property
    def sort_key(self) -> tuple[str, str, str]:
        return (self.owner, self.package.source_repo, self.package.name)


def _semantic_key(value: Any) -> tuple[str, str]:
    return type(value).__name__, repr(value)


def _select_field(
    members: list[ResourceContribution],
    identity: tuple[Any, ...],
    field_name: str,
    value_of: Callable[[ResourceContribution], Any],
    *,
    include: Callable[[ResourceContribution], bool] = lambda _member: True,
) -> tuple[
    Any,
    list[ResourceContribution],
    list[ResourceContribution],
    bool,
    dict[str, Any] | None,
    ResourceFinding | None,
]:
    """Select one semantic field from its highest-authority participants."""
    participants = sorted(
        [member for member in members if include(member)],
        key=lambda member: member.sort_key,
    )
    if not participants:
        return None, [], [], False, None, None
    highest = max(member.authority for member in participants)
    selected = [member for member in participants if member.authority == highest]
    selected_values = {_semantic_key(value_of(member)) for member in selected}
    chosen = value_of(selected[0])
    if len(selected_values) > 1:
        return chosen, selected, [], True, None, None
    chosen_key = _semantic_key(chosen)
    superseded = [
        member
        for member in participants
        if member.authority < highest and _semantic_key(value_of(member)) != chosen_key
    ]
    if not superseded:
        return chosen, selected, [], False, None, None
    decision = {
        "domain": "resource",
        "identity": {
            "type": str(identity[0]),
            "key": [str(part) for part in identity[1:]],
            "field": field_name,
        },
        "selected": [member.provenance for member in selected],
        "superseded": [member.provenance for member in superseded],
    }
    label = ":".join(str(part) for part in identity)
    finding = ResourceFinding(
        "info",
        "authority-supersession",
        f"resource '{label}' field '{field_name}' uses authority {highest} from "
        f"{', '.join(member.package.name for member in selected)} over "
        f"{', '.join(member.package.name for member in superseded)}",
    )
    return chosen, selected, superseded, False, decision, finding


# --------------------------------------------------------------------------- #
# Path resolution (file resources)
# --------------------------------------------------------------------------- #
def normalize_path_spec(spec: str) -> str:
    """A stable, cross-platform identity for a file path spec."""
    return spec.replace("\\", "/").rstrip("/")


def resolve_file_path(spec: str, home: Path, repo_paths: dict[str, Path]) -> Path | None:
    """Resolve a ``$HOME``/``$REPO(<name>)``-anchored or literal path to concrete."""
    match = _ANCHOR_RE.match(spec)
    if not match:
        return Path(spec)
    anchor, arg, tail = match.groups()
    tail = (tail or "").lstrip("/\\")
    if anchor == "HOME":
        return home / tail if tail else home
    base = repo_paths.get(arg or "")
    if base is None:
        return None
    return base / tail if tail else base


# --------------------------------------------------------------------------- #
# Managed-block rendering (text file, engine-owned marked block)
# --------------------------------------------------------------------------- #
def _block_present(text: str, begin: str, end: str) -> bool:
    """True when both markers are present as their own lines in ``text``."""
    if not text:
        return False
    lines = text.splitlines()
    return begin in lines and end in lines


def _render_managed_block(current: str, begin: str, end: str, body: str, present: bool) -> str:
    """Return ``current`` with the engine-owned block dropped, then re-appended.

    Preserves all non-block content verbatim, trims trailing blank lines so
    repeated runs never accumulate them, and (when ``present``) re-appends the
    block after a single blank separator. When ``present`` is False the block is
    simply removed. Output always ends in a trailing newline when non-empty.
    """
    kept: list[str] = []
    skip = False
    for line in current.splitlines() if current else []:
        if line == begin:
            skip = True
            continue
        if line == end:
            skip = False
            continue
        if not skip:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()

    if not present:
        return ("\n".join(kept) + "\n") if kept else ""

    out = list(kept)
    if kept:
        out.append("")  # one blank separator between prior content and the block
    out.append(begin)
    out.extend(body.splitlines())
    out.append(end)
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
class ResourceHandler:
    """Base handler: identity, deterministic merge, detect, apply."""

    TYPE = ""

    def identity(self, decl: dict[str, Any]) -> tuple[Any, ...]:  # pragma: no cover - abstract
        raise NotImplementedError

    def display_id(self, decl: dict[str, Any]) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        platforms = decl.get("platforms")
        return not platforms or plat in platforms

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[
        dict[str, Any], list[ResourceFinding], list[dict[str, Any]]
    ]:  # pragma: no cover - abstract
        raise NotImplementedError

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:  # pragma: no cover - abstract
        raise NotImplementedError

    def maintenance_safe_decision(
        self, resolved: ResolvedResource, ctx: ResourceContext
    ) -> tuple[bool, str | None]:
        if resolved.desired.get("maintenance_safe"):
            return True, None
        return (
            False,
            "not maintenance-safe (would mutate; declare maintenance_safe: true "
            "to include it in unattended runs)",
        )


class PackageResourceHandler(ResourceHandler):
    TYPE = "package"

    def identity(self, decl: dict[str, Any]) -> tuple[Any, ...]:
        return ("package", str(decl.get("manager")), str(decl.get("id")))

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("id"))

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        if not super().applies_on(decl, plat):
            return False
        mgr = MANAGERS.get(str(decl.get("manager")))
        # An unknown manager still 'applies' (so a missing handler is reported at
        # apply); a known manager filters by the platforms it supports.
        return mgr is None or plat in mgr["platforms"]

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        return package_versions.merge(members, self.identity(members[0].declaration))

    # -- detect / apply -----------------------------------------------------
    def _detect(self, ctx: ResourceContext, mgr: dict[str, Any], pkg_id: str) -> dict[str, Any]:
        argv = mgr["detect"](pkg_id, None)
        try:
            out = ctx.runner(argv)
        except (OSError, subprocess.SubprocessError):
            return {"known": False, "present": False, "version": None}
        detected: dict[str, Any] = mgr["parse_detect"](out, pkg_id)
        detected["known"] = detected.get("known", out.returncode == 0 or (
            not detected["present"] and out.returncode in mgr.get("absent_returncodes", set())
        ))
        return detected

    def _detect_pin(self, ctx: ResourceContext, mgr: dict[str, Any], pkg_id: str) -> dict[str, Any]:
        detect_pin = mgr.get("detect_pin")
        parse_pin = mgr.get("parse_pin")
        if not detect_pin or not parse_pin:
            return {"known": True, "present": False, "version": None}
        try:
            out = ctx.runner(detect_pin(pkg_id))
        except (OSError, subprocess.SubprocessError):
            return {"known": False, "present": False, "version": None}
        detected: dict[str, Any] = parse_pin(out, pkg_id)
        detected["known"] = out.returncode == 0 or (
            not detected["present"] and out.returncode in mgr.get("absent_returncodes", set())
        )
        return detected

    @staticmethod
    def _matches_desired(live: dict[str, Any], version: str | None) -> bool:
        return bool(
            live.get("known", True)
            and live["present"]
            and (not version or live.get("version") == version)
        )

    def _matches_package(self, live: dict[str, Any], desired: dict[str, Any]) -> bool:
        if not self._matches_desired(live, desired.get("version")):
            return False
        minimum = desired.get("minimum_version")
        return not minimum or package_versions.compatible(
            live.get("version"), minimum, desired.get("blocked_versions", []),
        )

    def maintenance_safe_decision(
        self, resolved: ResolvedResource, ctx: ResourceContext
    ) -> tuple[bool, str | None]:
        allowed, reason = super().maintenance_safe_decision(resolved, ctx)
        if allowed:
            return allowed, reason
        d = resolved.desired
        manager = str(d.get("manager"))
        pkg_id = str(d.get("id"))
        mgr = MANAGERS.get(manager)
        if mgr is None or ctx.platform not in mgr["platforms"] or shutil.which(mgr["bin"]) is None:
            return False, reason
        live = self._detect(ctx, mgr, pkg_id)
        version = d.get("version")
        if d.get("pin") and version and live.get("present") and live.get("version") != version:
            return True, None
        verb = "mutate"
        if d.get("state") == "absent":
            verb = "uninstall"
        elif not live.get("present"):
            verb = "install"
        elif not self._matches_package(live, d):
            verb = "mutate"
        elif d.get("unpin") and mgr.get("unpin"):
            pin = self._detect_pin(ctx, mgr, pkg_id)
            verb = "mutate" if not pin.get("known", True) or pin["present"] else ""
        elif d.get("pin") and mgr.get("pin"):
            pin = self._detect_pin(ctx, mgr, pkg_id)
            if not self._matches_desired(pin, version):
                verb = "mutate"
            else:
                verb = ""
        else:
            verb = ""
        if verb:
            return (
                False,
                f"not maintenance-safe (would {verb}; declare maintenance_safe: true "
                "to include it in unattended runs)",
            )
        return (
            False,
            "not maintenance-safe (resource is outside unattended scope; declare "
            "maintenance_safe: true to include it in unattended runs)",
        )

    @staticmethod
    def _process_guard(
        ctx: ResourceContext, names: list[str]
    ) -> tuple[bool, list[str], str | None]:
        """Return guard-known, matching process names, and an unknown reason."""
        if not names:
            return True, [], None
        probe = PROCESS_GUARD_PROBES.get(ctx.platform)
        if probe is None:
            return False, [], f"process guards are not supported on '{ctx.platform}'"
        if shutil.which(probe["bin"]) is None:
            return False, [], f"process guard binary '{probe['bin']}' is not on PATH"
        try:
            out = ctx.runner(probe["command"]())
        except (OSError, subprocess.SubprocessError) as exc:
            return False, [], f"process guard probe failed: {exc}"
        if out.returncode != 0:
            detail = (out.stderr or out.stdout).strip()[:200]
            return (
                False,
                [],
                (
                    f"process guard probe exited {out.returncode}"
                    + (f": {detail}" if detail else "")
                ),
            )
        running = probe["parse"](out)
        wanted = {name.casefold() for name in names}
        return True, sorted(wanted & running), None

    def _apply_versioned_python_tool(
        self, d: dict[str, Any], ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        """Reconcile an opt-in ``versioned-python-tool`` package (see ``managed_python_tool``)."""
        outcome = managed_python_tool.reconcile(
            d, platform=ctx.platform, home=ctx.home, dry_run=dry_run,
        )
        if outcome.action == "skip":
            return ResourceResult(
                self.TYPE, d["id"], False, dry_run, "skip", skipped_reason=outcome.reason,
            )
        if outcome.action == "blocked":
            return ResourceResult(
                self.TYPE, d["id"], False, dry_run, "blocked",
                detail=outcome.detail, blocked_reason=outcome.reason,
            )
        if outcome.action == "error":
            return ResourceResult(self.TYPE, d["id"], True, False, "error", detail=outcome.detail)
        return ResourceResult(
            self.TYPE, d["id"], outcome.changed, dry_run, outcome.action, detail=outcome.detail,
        )

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        d = resolved.desired
        if d["manager"] == managed_python_tool.MANAGER:
            return self._apply_versioned_python_tool(d, ctx, dry_run)
        manager, pkg_id = d["manager"], d["id"]
        mgr = MANAGERS.get(manager)
        if mgr is None:
            return ResourceResult(
                self.TYPE,
                pkg_id,
                False,
                dry_run,
                "skip",
                skipped_reason=f"no handler for package manager '{manager}'",
            )
        if ctx.platform not in mgr["platforms"]:
            return ResourceResult(
                self.TYPE,
                pkg_id,
                False,
                dry_run,
                "skip",
                skipped_reason=f"manager '{manager}' not supported on '{ctx.platform}'",
            )
        if shutil.which(mgr["bin"]) is None:
            return ResourceResult(
                self.TYPE,
                pkg_id,
                False,
                dry_run,
                "skip",
                skipped_reason=f"manager binary '{mgr['bin']}' not on PATH",
            )

        if package_versions.conflicts(d):
            return ResourceResult(
                self.TYPE, pkg_id, False, dry_run, "blocked",
                blocked_reason="exact pin conflicts with package compatibility constraints",
            )
        live = self._detect(ctx, mgr, pkg_id)
        ver = d.get("version")
        want_absent = d.get("state") == "absent"
        commands: list[list[str]] = []
        guard = d.get("process_guard") or {}

        if guard.get("names") and not live.get("known", True):
            return ResourceResult(
                self.TYPE,
                pkg_id,
                False,
                dry_run,
                "defer",
                detail="deferred package mutation because installed state is unknown",
                deferred_reason=(
                    f"package probe `{' '.join(mgr['detect'](pkg_id, None))}` "
                    "did not establish installed state"
                ),
            )

        if not want_absent and d.get("minimum_version"):
            if not live.get("known", True):
                return ResourceResult(
                    self.TYPE, pkg_id, False, dry_run, "defer",
                    deferred_reason="package compatibility cannot be established: installed state is unknown",
                )
            if live["present"] and package_versions.version_parts(live.get("version")) is None:
                return ResourceResult(
                    self.TYPE, pkg_id, False, dry_run, "blocked",
                    blocked_reason="package compatibility cannot be established: installed version is not numeric",
                )

        if want_absent:
            if not live["present"]:
                return ResourceResult(
                    self.TYPE, pkg_id, False, dry_run, "none", detail="already absent"
                )
            commands.append(mgr["uninstall"](pkg_id, ver))
            action = "uninstall"
        else:
            needs_install = not live["present"]
            needs_update = bool(
                live["present"] and (ver or d.get("minimum_version"))
                and not self._matches_package(live, d)
            )
            if needs_install or needs_update:
                commands.append(package_source.install_argv(d) or mgr[
                    "install" if needs_install else "update"](pkg_id, ver))
            if d.get("pin") and mgr.get("pin"):
                pin = self._detect_pin(ctx, mgr, pkg_id)
                if not self._matches_desired(pin, ver):
                    commands.append(mgr["pin"](pkg_id, ver))
            elif d.get("unpin"):
                if not mgr.get("unpin"):
                    return ResourceResult(
                        self.TYPE, pkg_id, False, dry_run, "blocked",
                        blocked_reason=f"pin removal is not supported for manager '{manager}'",
                    )
                pin = self._detect_pin(ctx, mgr, pkg_id)
                if not pin.get("known", True):
                    return ResourceResult(
                        self.TYPE, pkg_id, False, dry_run, "defer",
                        deferred_reason="package pin state is unknown",
                    )
                if pin["present"]:
                    commands.insert(0, mgr["unpin"](pkg_id))
            if not commands:
                return ResourceResult(
                    self.TYPE,
                    pkg_id,
                    False,
                    dry_run,
                    "none",
                    detail=(
                        f"present@{live.get('version')} (compatible)"
                        if d.get("minimum_version")
                        else f"present{('@' + ver) if ver else ''}"
                    ),
                )
            action = "install" if needs_install else (
                "update" if needs_update else ("unpin" if d.get("unpin") else "pin")
            )

        guarded_replacement = action in {"update", "uninstall"}
        if guarded_replacement and guard.get("names"):
            known, running, unknown_reason = self._process_guard(ctx, guard["names"])
            if not known or running:
                if running:
                    reason = f"process guard matched running: {', '.join(running)}"
                else:
                    reason = f"process guard state is unknown: {unknown_reason}"
                return ResourceResult(
                    self.TYPE,
                    pkg_id,
                    False,
                    dry_run,
                    "defer",
                    detail=(
                        f"deferred {action} from {live.get('version') or 'present'}"
                        f"{(' to ' + ver) if ver else ''}"
                    ),
                    deferred_reason=reason,
                    commands=commands,
                )

        if dry_run:
            detail = " ; ".join(" ".join(c) for c in commands)
            return ResourceResult(
                self.TYPE, pkg_id, True, True, action, detail=detail, commands=commands
            )

        verified_nonzero: list[str] = []
        for argv in commands:
            out = ctx.runner(argv)
            if (
                manager == "winget"
                and len(argv) > 1
                and argv[1] in {"install", "upgrade", "uninstall", "pin"}
            ):
                operation = argv[1]
                label = "pin" if operation == "pin" else "package"
                postcondition = (
                    self._detect_pin(ctx, mgr, pkg_id)
                    if label == "pin"
                    else self._detect(ctx, mgr, pkg_id)
                )
                satisfied = (
                    bool(postcondition.get("known", True) and not postcondition["present"])
                    if operation == "uninstall" or (operation == "pin" and argv[2] == "remove")
                    else (
                        self._matches_desired(postcondition, ver)
                        if operation == "pin" else self._matches_package(postcondition, d)
                    )
                )
                if satisfied:
                    if out.returncode != 0:
                        verified_nonzero.append(label)
                    continue
                command_detail = (
                    f"exited {out.returncode}: {(out.stderr or out.stdout).strip()[:200]}"
                    if out.returncode != 0
                    else (
                        "completed without satisfying the compatibility postcondition"
                        if d.get("minimum_version")
                        else "completed without satisfying the exact postcondition"
                    )
                )
                return ResourceResult(
                    self.TYPE,
                    pkg_id,
                    True,
                    False,
                    "error",
                    commands=commands,
                    detail=f"`{' '.join(argv)}` {command_detail}",
                )
            if out.returncode != 0:
                return ResourceResult(
                    self.TYPE,
                    pkg_id,
                    True,
                    False,
                    "error",
                    commands=commands,
                    detail=f"`{' '.join(argv)}` exited {out.returncode}: "
                    f"{(out.stderr or out.stdout).strip()[:200]}",
                )
        detail = "applied"
        if d.get("minimum_version") and manager != "winget" and not want_absent:
            if not self._matches_package(self._detect(ctx, mgr, pkg_id), d):
                return ResourceResult(
                    self.TYPE, pkg_id, True, False, "error", commands=commands,
                    detail="package operation did not satisfy compatibility constraints",
                )
        if verified_nonzero:
            detail += f" (verified {' and '.join(verified_nonzero)} postcondition)"
        return ResourceResult(
            self.TYPE, pkg_id, True, False, action, detail=detail, commands=commands
        )


class FileResourceHandler(ResourceHandler):
    TYPE = "file"

    @staticmethod
    def _marker_begin(decl: dict[str, Any]) -> str:
        override = decl.get("begin")
        return str(override) if override else f"# >>> {decl.get('block')} >>>"

    @staticmethod
    def _marker_end(decl: dict[str, Any]) -> str:
        override = decl.get("end")
        return str(override) if override else f"# <<< {decl.get('block')} <<<"

    def identity(self, decl: dict[str, Any]) -> tuple[Any, ...]:
        # A managed-block declaration owns only its marked block, so its identity
        # carries the block id -- distinct blocks in one file are separate
        # (compatible) identities, while whole-file strategies use the empty id.
        block = ""
        if str(decl.get("strategy")) == "managed-block":
            block = str(decl.get("block") or "")
        return ("file", normalize_path_spec(str(decl.get("path"))), block)

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("id") or decl.get("path"))

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        decls = [member.declaration for member in members]
        owners = [member.owner for member in members]
        if str(decls[0].get("strategy")) == "managed-block":
            return self._merge_managed_block(members)
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        path = str(decls[0].get("path"))
        who = ", ".join(sorted(set(owners)))
        ident = self.identity(decls[0])

        ordered = sorted(members, key=lambda member: member.sort_key)
        enforce = [
            member
            for member in ordered
            if member.declaration.get("strategy", "enforce") == "enforce"
        ]
        floor = [
            member
            for member in ordered
            if member.declaration.get("strategy", "enforce") == "ensure-present"
        ]

        if enforce:
            format_members = enforce
            fmt, selected, _, conflict, decision, info = _select_field(
                format_members,
                ident,
                "format",
                lambda member: str(member.declaration.get("format", "text")),
            )
            if conflict:
                formats = sorted(
                    {str(member.declaration.get("format", "text")) for member in selected}
                )
                findings.append(
                    ResourceFinding(
                        "error",
                        "resource-conflict",
                        f"file '{path}' is declared with conflicting formats {formats} "
                        f"across packages: "
                        f"{', '.join(sorted(member.owner for member in selected))}.",
                    )
                )
            if decision and info is not None:
                decisions.append(decision)
                findings.append(info)
            content, selected, _, conflict, decision, info = _select_field(
                enforce,
                ident,
                "content",
                lambda member: member.declaration.get("content", ""),
            )
            if conflict:
                findings.append(
                    ResourceFinding(
                        "error",
                        "resource-conflict",
                        f"file '{path}' is enforced to conflicting content by "
                        f"{', '.join(sorted(member.owner for member in selected))}.",
                    )
                )
            if decision and info is not None:
                decisions.append(decision)
                findings.append(info)
            if floor:
                findings.append(
                    ResourceFinding(
                        "advisory",
                        "resource-precedence",
                        f"file '{path}' has both enforce and ensure-present declarations; "
                        f"enforce content wins.",
                    )
                )
            strategy = "enforce"
            # `marker`: an optional ownership guard for whole-file `enforce`.
            # When set, an *existing* file lacking the marker is treated as
            # hand-authored/owned-elsewhere and is never overwritten (see
            # `_apply_text`) -- distinct from a bare `enforce`, which always
            # converges to `content` regardless of what is already there.
            marker, selected, _, conflict, decision, info = _select_field(
                enforce,
                ident,
                "marker",
                lambda member: member.declaration.get("marker"),
            )
            if conflict:
                findings.append(
                    ResourceFinding(
                        "error",
                        "resource-conflict",
                        f"file '{path}' is declared with conflicting ownership markers "
                        f"across packages: "
                        f"{', '.join(sorted(member.owner for member in selected))}.",
                    )
                )
            if decision and info is not None:
                decisions.append(decision)
                findings.append(info)
        else:
            marker = None
            format_members = floor
            fmt, selected, _, conflict, decision, info = _select_field(
                format_members,
                ident,
                "format",
                lambda member: str(member.declaration.get("format", "text")),
            )
            if conflict:
                formats = sorted(
                    {str(member.declaration.get("format", "text")) for member in selected}
                )
                findings.append(
                    ResourceFinding(
                        "error",
                        "resource-conflict",
                        f"file '{path}' is declared with conflicting formats {formats} "
                        f"across packages: "
                        f"{', '.join(sorted(member.owner for member in selected))}.",
                    )
                )
            if decision and info is not None:
                decisions.append(decision)
                findings.append(info)
            content, selected, _, conflict, decision, info = _select_field(
                floor,
                ident,
                "content",
                lambda member: member.declaration.get("content", ""),
            )
            if conflict:
                findings.append(
                    ResourceFinding(
                        "advisory",
                        "resource-precedence",
                        f"file '{path}' has ensure-present declarations with differing "
                        f"content across {who}; the first by owner order is used.",
                    )
                )
            if decision and info is not None:
                decisions.append(decision)
                findings.append(info)
            strategy = "ensure-present"

        desired = {
            "path": path,
            "format": fmt,
            "strategy": strategy,
            "content": content,
            "maintenance_safe": any(bool(d.get("maintenance_safe")) for d in decls),
        }
        if marker:
            desired["marker"] = marker
        return desired, findings, decisions

    def _merge_managed_block(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        """Resolve a group that all target the *same* ``(path, block)`` identity."""
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        decls = [member.declaration for member in members]
        path = str(decls[0].get("path"))
        block = str(decls[0].get("block"))
        ident = self.identity(decls[0])

        marker_sets = {
            (
                self._marker_begin(member.declaration),
                self._marker_end(member.declaration),
            )
            for member in members
        }
        begin, end = sorted(marker_sets)[0]
        if len(marker_sets) > 1:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"managed block '{block}' in '{path}' has conflicting begin/end markers "
                    f"across packages: {', '.join(sorted(member.owner for member in members))}.",
                )
            )

        state, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "state",
            lambda member: str(member.declaration.get("state", "present")),
        )
        if conflict:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"managed block '{block}' in '{path}' is declared both present and absent "
                    f"across packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)

        content, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "content",
            lambda member: member.declaration.get("content", ""),
        )
        if conflict:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"managed block '{block}' in '{path}' has conflicting content across "
                    f"packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)
        desired = {
            "path": path,
            "format": "text",
            "strategy": "managed-block",
            "block": block,
            "begin": begin,
            "end": end,
            "state": state,
            "content": content,
            "maintenance_safe": any(bool(d.get("maintenance_safe")) for d in decls),
        }
        return desired, findings, decisions

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        d = resolved.desired
        target = resolve_file_path(str(d["path"]), ctx.home, ctx.repo_paths)
        if target is None:
            return ResourceResult(
                self.TYPE,
                resolved.id,
                False,
                dry_run,
                "skip",
                skipped_reason=f"could not resolve path '{d['path']}' (unknown repo anchor)",
            )
        from .resource_health_job import is_enrollment_state

        if is_enrollment_state(target):
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run, "blocked",
                blocked_reason="local health-job consent is reserved to the health-job lifecycle",
            )
        strategy = d.get("strategy", "enforce")
        exists = target.exists()

        if strategy == "managed-block":
            return self._apply_managed_block(resolved, target, exists, dry_run)
        fmt = d.get("format", "text")
        if fmt == "json":
            return self._apply_json(resolved, target, exists, strategy, dry_run)
        return self._apply_text(resolved, target, exists, strategy, dry_run)

    def _apply_managed_block(
        self, resolved: ResolvedResource, target: Path, exists: bool, dry_run: bool
    ) -> ResourceResult:
        d = resolved.desired
        begin, end = str(d["begin"]), str(d["end"])
        body = str(d.get("content", ""))
        present = d.get("state", "present") != "absent"
        current = target.read_text(encoding="utf-8") if exists else ""

        if not present:
            if not _block_present(current, begin, end):
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "none", detail="block already absent"
                )
            desired_text = _render_managed_block(current, begin, end, body, present=False)
            action = "remove-block"
        else:
            desired_text = _render_managed_block(current, begin, end, body, present=True)
            if exists and current == desired_text:
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "none", detail="up-to-date"
                )
            action = "write-block"

        if dry_run:
            return ResourceResult(
                self.TYPE,
                resolved.id,
                True,
                True,
                action,
                detail=f"would update block '{d.get('block')}' in {target}",
            )
        backup = backup_file(target) if exists else None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(desired_text, encoding="utf-8")
        tmp.replace(target)
        return ResourceResult(
            self.TYPE,
            resolved.id,
            True,
            False,
            action,
            detail=f"wrote block '{d.get('block')}' in {target}",
            backup_path=str(backup) if backup else None,
        )

    def _apply_text(
        self, resolved: ResolvedResource, target: Path, exists: bool, strategy: str, dry_run: bool
    ) -> ResourceResult:
        desired = str(resolved.desired.get("content", ""))
        marker = resolved.desired.get("marker")
        current = target.read_text(encoding="utf-8") if exists else None
        if strategy == "ensure-present":
            if exists:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    False,
                    dry_run,
                    "none",
                    detail="present (ensure-present, left as-is)",
                )
            action = "write"
        else:  # enforce
            if exists and marker and marker not in (current or ""):
                # An unrecognized existing file: never clobber hand-authored
                # or externally-managed content. Report as `blocked` (not
                # `ok`) so a real, indefinite non-convergence is visible
                # instead of silently reporting success (dotfiles#2071).
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    False,
                    dry_run,
                    "blocked",
                    blocked_reason="exists and is not managed by this package "
                    "(missing ownership marker)",
                    detail=f"{target} exists and is not managed; leaving it "
                    "untouched. Add the desired content manually, or "
                    "remove the file to let restore manage it.",
                )
            if current == desired:
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "none", detail="up-to-date"
                )
            action = "write"
        if dry_run:
            return ResourceResult(
                self.TYPE, resolved.id, True, True, action, detail=f"would write {target}"
            )
        backup = backup_file(target) if exists else None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(desired, encoding="utf-8")
        tmp.replace(target)
        return ResourceResult(
            self.TYPE,
            resolved.id,
            True,
            False,
            action,
            detail=f"wrote {target}",
            backup_path=str(backup) if backup else None,
        )

    def _apply_json(
        self, resolved: ResolvedResource, target: Path, exists: bool, strategy: str, dry_run: bool
    ) -> ResourceResult:
        from .surfaces._common import merge_enforce, merge_floor

        content = resolved.desired.get("content")
        if isinstance(content, str):
            import json

            try:
                content = json.loads(content) if content.strip() else {}
            except json.JSONDecodeError as exc:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    False,
                    dry_run,
                    "error",
                    detail=f"content is not valid JSON: {exc}",
                )
        live = read_json(target) if exists else {}
        merged = (
            merge_floor(live, content)
            if strategy == "ensure-present"
            else merge_enforce(live, content)
        )
        if merged == live and exists:
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run, "none", detail="up-to-date"
            )
        if dry_run:
            return ResourceResult(
                self.TYPE, resolved.id, True, True, "write", detail=f"would write {target}"
            )
        backup = backup_file(target) if exists else None
        write_json_atomic(target, merged)
        return ResourceResult(
            self.TYPE,
            resolved.id,
            True,
            False,
            "write",
            detail=f"wrote {target}",
            backup_path=str(backup) if backup else None,
        )


# --------------------------------------------------------------------------- #
# Registry handler (Windows, via reg.exe through the injectable runner)
# --------------------------------------------------------------------------- #
#: Hive short-name aliases -> canonical ``HKEY_*`` names.
_HIVE_ALIASES = {
    "HKCU": "HKEY_CURRENT_USER",
    "HKLM": "HKEY_LOCAL_MACHINE",
    "HKCR": "HKEY_CLASSES_ROOT",
    "HKU": "HKEY_USERS",
    "HKCC": "HKEY_CURRENT_CONFIG",
}

#: Friendly ``value_type`` -> ``reg.exe`` ``REG_*`` type.
REGISTRY_TYPE_MAP = {
    "String": "REG_SZ",
    "ExpandString": "REG_EXPAND_SZ",
    "MultiString": "REG_MULTI_SZ",
    "DWord": "REG_DWORD",
    "QWord": "REG_QWORD",
    "Binary": "REG_BINARY",
}


def canonical_reg_key(path: str) -> str:
    """A stable ``HKEY_*\\Sub\\Key`` form (drops any PSDrive colon, expands hive)."""
    raw = str(path).replace("/", "\\").strip().strip("\\")
    parts = raw.split("\\", 1)
    hive = parts[0].rstrip(":").upper()
    hive = _HIVE_ALIASES.get(hive, hive)
    rest = parts[1] if len(parts) > 1 else ""
    return f"{hive}\\{rest}" if rest else hive


class RegistryResourceHandler(ResourceHandler):
    TYPE = "registry"

    def identity(self, decl: dict[str, Any]) -> tuple[Any, ...]:
        # Registry keys and value names are case-insensitive, so identity folds
        # case; the concrete (cased) key is carried in ``desired`` for reg.exe.
        key = canonical_reg_key(str(decl.get("path"))).lower()
        name = str(decl.get("name") or "").lower()
        return ("registry", key, name)

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("id") or decl.get("path"))

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        if not super().applies_on(decl, plat):
            return False
        return plat == "windows"

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        decls = [member.declaration for member in members]
        key = canonical_reg_key(str(decls[0].get("path")))
        name = str(decls[0].get("name") or "")
        label = f"{key}\\{name or '(Default)'}"
        ident = self.identity(decls[0])

        state, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "state",
            lambda member: str(member.declaration.get("state", "present")),
        )
        if conflict:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"registry value '{label}' is declared both present and absent across "
                    f"packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)
        value, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "value",
            lambda member: member.declaration.get("value"),
            include=lambda member: member.declaration.get("value") is not None,
        )
        if conflict:
            values = sorted({str(member.declaration.get("value")) for member in selected})
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"registry value '{label}' is set to conflicting values {values} "
                    f"across packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)
        vtype, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "value_type",
            lambda member: str(member.declaration.get("value_type", "String")),
        )
        if conflict:
            vtypes = sorted(
                {str(member.declaration.get("value_type", "String")) for member in selected}
            )
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"registry value '{label}' has conflicting value types {vtypes} "
                    f"across packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)
        desired = {
            "key": key,
            "name": name,
            "value": value,
            "value_type": vtype,
            "state": state,
            "maintenance_safe": any(bool(d.get("maintenance_safe")) for d in decls),
        }
        return desired, findings, decisions

    def _detect(self, ctx: ResourceContext, key: str, name: str) -> dict[str, Any]:
        argv = ["reg", "query", key] + (["/v", name] if name else ["/ve"])
        try:
            out = ctx.runner(argv)
        except (OSError, subprocess.SubprocessError):
            return {"present": False, "value": None, "reg_type": None}
        if out.returncode != 0:
            return {"present": False, "value": None, "reg_type": None}
        value, reg_type = _parse_reg_query(out.stdout, name)
        return {"present": True, "value": value, "reg_type": reg_type}

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        d = resolved.desired
        if ctx.platform != "windows":
            return ResourceResult(
                self.TYPE,
                resolved.id,
                False,
                dry_run,
                "skip",
                skipped_reason="registry resources apply on Windows only",
            )
        if shutil.which("reg") is None:
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run, "skip", skipped_reason="'reg' not on PATH"
            )
        key, name = d["key"], d.get("name", "")
        live = self._detect(ctx, key, name)
        commands: list[list[str]] = []

        if d.get("state") == "absent":
            if not live["present"]:
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "none", detail="already absent"
                )
            commands.append(["reg", "delete", key] + (["/v", name] if name else ["/ve"]) + ["/f"])
            action = "delete"
        else:
            reg_type = REGISTRY_TYPE_MAP.get(str(d.get("value_type", "String")), "REG_SZ")
            value = "" if d.get("value") is None else str(d.get("value"))
            needs = (
                (not live["present"])
                or not registry_values_equal(live.get("value"), value, reg_type)
                or (live.get("reg_type") not in (None, reg_type))
            )
            if not needs:
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "none", detail="up-to-date"
                )
            commands.append(
                ["reg", "add", key]
                + (["/v", name] if name else ["/ve"])
                + ["/t", reg_type, "/d", value, "/f"]
            )
            action = "write"

        if dry_run:
            return ResourceResult(
                self.TYPE,
                resolved.id,
                True,
                True,
                action,
                detail=" ; ".join(" ".join(c) for c in commands),
                commands=commands,
            )
        for argv in commands:
            out = ctx.runner(argv)
            if out.returncode != 0:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    True,
                    False,
                    "error",
                    commands=commands,
                    detail=f"`{' '.join(argv)}` exited {out.returncode}: "
                    f"{(out.stderr or out.stdout).strip()[:200]}",
                )
        return ResourceResult(
            self.TYPE, resolved.id, True, False, action, detail="applied", commands=commands
        )


# --------------------------------------------------------------------------- #
# Feature handler (Windows optional features / capabilities; Linux/WSL units)
# --------------------------------------------------------------------------- #
def _parse_dism_feature(out: RunOutcome, fid: str) -> dict[str, Any]:
    present = out.returncode == 0 and bool(
        re.search(r"State\s*:\s*Enabled", out.stdout, re.IGNORECASE)
    )
    return {"present": present}


def _parse_dism_capability(out: RunOutcome, fid: str) -> dict[str, Any]:
    present = out.returncode == 0 and bool(
        re.search(r"State\s*:\s*Installed", out.stdout, re.IGNORECASE)
    )
    return {"present": present}


def _parse_systemctl(out: RunOutcome, fid: str) -> dict[str, Any]:
    first = out.stdout.strip().splitlines()[0].strip() if out.stdout.strip() else ""
    return {"present": out.returncode == 0 and first in ("enabled", "enabled-runtime")}


FEATURE_MANAGERS: dict[str, dict[str, Any]] = {
    "windows-optional-feature": {
        "platforms": {"windows"},
        "bin": "dism",
        "parse_detect": _parse_dism_feature,
        "detect": lambda i: ["dism", "/online", "/get-featureinfo", f"/featurename:{i}"],
        "enable": lambda i: [
            "dism",
            "/online",
            "/enable-feature",
            f"/featurename:{i}",
            "/norestart",
        ],
        "disable": lambda i: [
            "dism",
            "/online",
            "/disable-feature",
            f"/featurename:{i}",
            "/norestart",
        ],
    },
    "windows-capability": {
        "platforms": {"windows"},
        "bin": "dism",
        "parse_detect": _parse_dism_capability,
        "detect": lambda i: ["dism", "/online", "/get-capabilityinfo", f"/capabilityname:{i}"],
        "enable": lambda i: ["dism", "/online", "/add-capability", f"/capabilityname:{i}"],
        "disable": lambda i: ["dism", "/online", "/remove-capability", f"/capabilityname:{i}"],
    },
    "linux-systemd": {
        "platforms": {"linux", "wsl"},
        "bin": "systemctl",
        "parse_detect": _parse_systemctl,
        "detect": lambda i: ["systemctl", "is-enabled", i],
        "enable": lambda i: ["systemctl", "enable", i],
        "disable": lambda i: ["systemctl", "disable", i],
    },
}


class FeatureResourceHandler(ResourceHandler):
    TYPE = "feature"

    def identity(self, decl: dict[str, Any]) -> tuple[Any, ...]:
        return ("feature", str(decl.get("manager")), str(decl.get("id")).lower())

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("id"))

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        if not super().applies_on(decl, plat):
            return False
        mgr = FEATURE_MANAGERS.get(str(decl.get("manager")))
        # An unknown manager still 'applies' (skip reported at apply); a known
        # manager filters by the platforms it supports.
        return mgr is None or plat in mgr["platforms"]

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        decls = [member.declaration for member in members]
        ident = self.identity(decls[0])
        state, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "state",
            lambda member: str(member.declaration.get("state", "present")),
        )
        if conflict:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"feature '{ident[2]}' ({ident[1]}) is declared both present and absent "
                    f"across packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision and info is not None:
            decisions.append(decision)
            findings.append(info)
        desired = {
            "manager": ident[1],
            "id": str(decls[0].get("id")),
            "state": state,
            "maintenance_safe": any(bool(d.get("maintenance_safe")) for d in decls),
        }
        return desired, findings, decisions

    def _detect(self, ctx: ResourceContext, mgr: dict[str, Any], fid: str) -> dict[str, Any]:
        try:
            out = ctx.runner(mgr["detect"](fid))
        except (OSError, subprocess.SubprocessError):
            return {"present": False}
        detected: dict[str, Any] = mgr["parse_detect"](out, fid)
        return detected

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        d = resolved.desired
        manager, fid = d["manager"], d["id"]
        mgr = FEATURE_MANAGERS.get(manager)
        if mgr is None:
            return ResourceResult(
                self.TYPE,
                fid,
                False,
                dry_run,
                "skip",
                skipped_reason=f"no handler for feature manager '{manager}'",
            )
        if ctx.platform not in mgr["platforms"]:
            return ResourceResult(
                self.TYPE,
                fid,
                False,
                dry_run,
                "skip",
                skipped_reason=f"manager '{manager}' not supported on '{ctx.platform}'",
            )
        if shutil.which(mgr["bin"]) is None:
            return ResourceResult(
                self.TYPE,
                fid,
                False,
                dry_run,
                "skip",
                skipped_reason=f"manager binary '{mgr['bin']}' not on PATH",
            )

        live = self._detect(ctx, mgr, fid)
        commands: list[list[str]] = []
        if d.get("state") == "absent":
            if not live["present"]:
                return ResourceResult(
                    self.TYPE, fid, False, dry_run, "none", detail="already absent"
                )
            commands.append(mgr["disable"](fid))
            action = "disable"
        else:
            if live["present"]:
                return ResourceResult(
                    self.TYPE, fid, False, dry_run, "none", detail="already present"
                )
            commands.append(mgr["enable"](fid))
            action = "enable"

        if dry_run:
            return ResourceResult(
                self.TYPE,
                fid,
                True,
                True,
                action,
                detail=" ; ".join(" ".join(c) for c in commands),
                commands=commands,
            )
        for argv in commands:
            out = ctx.runner(argv)
            if out.returncode != 0:
                return ResourceResult(
                    self.TYPE,
                    fid,
                    True,
                    False,
                    "error",
                    commands=commands,
                    detail=f"`{' '.join(argv)}` exited {out.returncode}: "
                    f"{(out.stderr or out.stdout).strip()[:200]}",
                )
        return ResourceResult(
            self.TYPE, fid, True, False, action, detail="applied", commands=commands
        )


# --------------------------------------------------------------------------- #
# Package-manager table (argv templates + detect parsers)
# --------------------------------------------------------------------------- #
def _winget_exact_row(out: RunOutcome, pkg_id: str) -> list[str] | None:
    """Return the WinGet row containing ``pkg_id`` as an exact token."""
    if out.returncode != 0:
        return None
    wanted = pkg_id.casefold()
    for line in out.stdout.splitlines():
        tokens = line.split()
        if any(token.casefold() == wanted for token in tokens):
            return tokens
    return None


def _parse_winget(out: RunOutcome, pkg_id: str) -> dict[str, Any]:
    row = _winget_exact_row(out, pkg_id)
    if row is None:
        return {"present": False, "version": None}
    index = next(i for i, token in enumerate(row) if token.casefold() == pkg_id.casefold())
    version = row[index + 1] if index + 1 < len(row) else None
    return {"present": True, "version": version}


def _parse_winget_pin(out: RunOutcome, pkg_id: str) -> dict[str, Any]:
    row = _winget_exact_row(out, pkg_id)
    if row is None:
        return {"present": False, "version": None}
    index = next(i for i, token in enumerate(row) if token.casefold() == pkg_id.casefold())
    tail = row[index + 1 :]
    version = tail[-1] if tail else None
    return {"present": True, "version": version}


def _parse_tasklist(out: RunOutcome) -> set[str]:
    """Parse Windows ``tasklist /FO CSV /NH`` output to folded image names."""
    running: set[str] = set()
    for row in csv.reader(io.StringIO(out.stdout)):
        if row and row[0].strip():
            running.add(row[0].strip().casefold())
    return running


PROCESS_GUARD_PROBES: dict[str, dict[str, Any]] = {
    "windows": {
        "bin": "tasklist",
        "command": lambda: ["tasklist", "/FO", "CSV", "/NH"],
        "parse": _parse_tasklist,
    },
}


_WINGET_NO_APPLICATIONS_FOUND = 0x8A150014
_WINGET_ABSENT_RETURN_CODES = {
    _WINGET_NO_APPLICATIONS_FOUND,
    _WINGET_NO_APPLICATIONS_FOUND - (1 << 32),
}


MANAGERS: dict[str, dict[str, Any]] = {
    "winget": {
        "platforms": {"windows"},
        "bin": "winget",
        "absent_returncodes": _WINGET_ABSENT_RETURN_CODES,
        "parse_detect": _parse_winget,
        "detect": lambda i, v: [
            "winget",
            "list",
            "--id",
            i,
            "--exact",
            "--accept-source-agreements",
        ],
        "parse_pin": _parse_winget_pin,
        "detect_pin": lambda i: ["winget", "pin", "list", "--id", i, "--exact"],
        "install": lambda i, v: [
            "winget",
            "install",
            "--id",
            i,
            "--exact",
            *(["--version", v] if v else []),
            "--accept-source-agreements",
            "--accept-package-agreements",
        ],
        "update": lambda i, v: [
            "winget",
            "upgrade",
            "--id",
            i,
            "--exact",
            *(["--version", v] if v else []),
            "--include-pinned",
            "--accept-source-agreements",
            "--accept-package-agreements",
        ],
        "pin": lambda i, v: [
            "winget",
            "pin",
            "add",
            "--id",
            i,
            "--exact",
            *(["--version", v] if v else []),
            "--force",
        ],
        "unpin": lambda i: ["winget", "pin", "remove", "--id", i, "--exact"],
        "uninstall": lambda i, v: ["winget", "uninstall", "--id", i, "--exact"],
    },
    "apt": {
        "platforms": {"linux", "wsl"},
        "bin": "apt-get",
        "parse_detect": package_detection.parse_dpkg,
        "detect": lambda i, v: ["dpkg-query", "-W", "-f=${Version}", i],
        "install": lambda i, v: ["apt-get", "install", "-y", f"{i}={v}" if v else i],
        "update": lambda i, v: ["apt-get", "install", "-y", f"{i}={v}" if v else i],
        "pin": lambda i, v: ["apt-mark", "hold", i],
        "uninstall": lambda i, v: ["apt-get", "remove", "-y", i],
    },
    "pipx": {
        "platforms": {"windows", "linux", "wsl"},
        "bin": "pipx",
        "parse_detect": package_detection.parse_tool_list,
        "detect": lambda i, v: ["pipx", "list", "--short"],
        "install": lambda i, v: ["pipx", "install", f"{i}=={v}" if v else i],
        "update": lambda i, v: ["pipx", "install", "--force", f"{i}=={v}" if v else i],
        "pin": None,
        "uninstall": lambda i, v: ["pipx", "uninstall", i],
    },
    "uv-tool": {
        "platforms": {"windows", "linux", "wsl"},
        "bin": "uv",
        "parse_detect": package_detection.parse_tool_list,
        "detect": lambda i, v: ["uv", "tool", "list"],
        "install": lambda i, v: ["uv", "tool", "install", f"{i}=={v}" if v else i],
        "update": lambda i, v: ["uv", "tool", "install", "--force", f"{i}=={v}" if v else i],
        "pin": None,
        "uninstall": lambda i, v: ["uv", "tool", "uninstall", i],
    },
    "pip": {
        "platforms": {"windows", "linux", "wsl"},
        "bin": "pip",
        "parse_detect": package_detection.parse_pip,
        "detect": lambda i, v: ["pip", "show", i],
        "install": lambda i, v: ["pip", "install", f"{i}=={v}" if v else i],
        "update": lambda i, v: ["pip", "install", "--upgrade", f"{i}=={v}" if v else i],
        "pin": None,
        "uninstall": lambda i, v: ["pip", "uninstall", "-y", i],
    },
}


def _build_handlers() -> dict[str, ResourceHandler]:
    from .resource_copilot_cli_update import CopilotCliUpdateResourceHandler
    from .resource_fleet_update import FleetUpdateResourceHandler
    from .resource_gh_account import GhAccountResourceHandler
    from .resource_git_config import GitConfigResourceHandler
    from .resource_power import PowerSettingResourceHandler
    from .resource_self_update import SelfUpdateResourceHandler
    from .resource_health_job import HealthJobResourceHandler

    return {
        "package": PackageResourceHandler(),
        "file": FileResourceHandler(),
        "registry": RegistryResourceHandler(),
        "feature": FeatureResourceHandler(),
        "power-setting": PowerSettingResourceHandler(),
        "self-update": SelfUpdateResourceHandler(),
        "health-job": HealthJobResourceHandler(),
        "fleet-update": FleetUpdateResourceHandler(),
        "copilot-cli-update": CopilotCliUpdateResourceHandler(),
        "gh-account": GhAccountResourceHandler(),
        "git-config": GitConfigResourceHandler(),
    }


HANDLERS = _build_handlers()


# --------------------------------------------------------------------------- #
# Resolution across the package union
# --------------------------------------------------------------------------- #
def _resource_gate_ok(decl: dict[str, Any], pkg: RequirementPackage, machine: str) -> bool:
    gate = decl.get("gate")
    if gate:
        return machine in gate or "*" in gate
    return True  # package gate already applied by resolve_union


def group_resources(
    packages: list[RequirementPackage], machine: str, plat: str
) -> dict[tuple[Any, ...], list[tuple[RequirementPackage, dict[str, Any]]]]:
    """Group applicable resource declarations by cross-package identity."""
    groups: dict[tuple[Any, ...], list[tuple[RequirementPackage, dict[str, Any]]]] = {}
    for pkg in packages:
        for decl in pkg.resources:
            rtype = str(decl.get("type"))
            handler = HANDLERS.get(rtype)
            if not _resource_gate_ok(decl, pkg, machine):
                continue
            if handler is not None and not handler.applies_on(decl, plat):
                continue
            if handler is not None:
                ident = handler.identity(decl)
            else:  # reserved type (registry/feature): identity by type+id/path
                ident = (rtype, str(decl.get("id") or decl.get("path")))
            groups.setdefault(ident, []).append((pkg, decl))
    return groups


def resolve_resources(
    packages: list[RequirementPackage], machine: str, plat: str
) -> tuple[list[ResolvedResource], list[ResourceFinding]]:
    """Resolve every resource identity to a single desired state + findings."""
    resolved: list[ResolvedResource] = []
    findings: list[ResourceFinding] = []
    for ident, members in sorted(
        group_resources(packages, machine, plat).items(), key=lambda kv: [str(x) for x in kv[0]]
    ):
        rtype = ident[0]
        decls = [d for _, d in members]
        contributions = sorted(
            [
                ResourceContribution(
                    package=pkg,
                    declaration=decl,
                    owner=str(decl.get("owner") or pkg.name),
                )
                for pkg, decl in members
            ],
            key=lambda member: member.sort_key,
        )
        owners = [member.owner for member in contributions]
        contributor_details = [member.provenance for member in contributions]
        handler = HANDLERS.get(rtype)
        if handler is None:
            # Reserved type -- carry it through so plan lists it, but there is
            # nothing to merge or apply yet.
            resolved.append(
                ResolvedResource(
                    rtype,
                    str(decls[0].get("id") or decls[0].get("path")),
                    ident,
                    dict(decls[0]),
                    sorted(set(owners)),
                    contributor_details=contributor_details,
                )
            )
            continue
        desired, fnd, decisions = handler.merge(contributions)
        findings.extend(fnd)
        resolved.append(
            ResolvedResource(
                rtype,
                handler.display_id(contributions[0].declaration),
                ident,
                desired,
                sorted(set(owners)),
                contributor_details=contributor_details,
                authority_decisions=sort_decisions(decisions),
            )
        )
    findings.extend(_file_ownership_findings(resolved))
    return resolved, findings


def detect_conflicts(
    packages: list[RequirementPackage], machine: str, plat: str
) -> list[ResourceFinding]:
    """Manifest-only collision findings for the validator."""
    return resolve_resources(packages, machine, plat)[1]


def apply_resources(
    packages: list[RequirementPackage],
    machine: str,
    plat: str,
    ctx: ResourceContext,
    dry_run: bool = True,
    only: list[str] | None = None,
    maintenance_safe: bool = False,
    resource_types: frozenset[str] | None = None,
) -> list[ResourceResult]:
    """Apply every resolved resource (optionally filtered by ``only``)."""
    resolved, _ = resolve_resources(packages, machine, plat)
    overlapping = conflicting_git_config_files(resolved, ctx)
    results: list[ResourceResult] = []
    for res in resolved:
        if resource_types is not None and res.type not in resource_types:
            continue
        if only and not _resource_wanted(res, only):
            continue
        if res.identity in overlapping:
            results.append(ResourceResult(
                res.type, res.id, False, dry_run, "blocked",
                blocked_reason="git-config overlaps another declared file owner",
            ))
            continue
        handler = HANDLERS.get(res.type)
        if handler is None:
            results.append(
                ResourceResult(
                    res.type,
                    res.id,
                    False,
                    dry_run,
                    "skip",
                    skipped_reason=f"no handler for resource type '{res.type}'",
                )
            )
            continue
        if maintenance_safe:
            allowed, reason = handler.maintenance_safe_decision(res, ctx)
            if not allowed:
                results.append(
                    ResourceResult(
                        res.type,
                        res.id,
                        False,
                        dry_run,
                        "skip",
                        skipped_reason=reason,
                    )
                )
                continue
        results.append(handler.apply(res, ctx, dry_run))
    return results


def _resource_wanted(res: ResolvedResource, only: list[str]) -> bool:
    return res.id in only or res.type in only or f"{res.type}:{res.id}" in only


def resource_only_names(packages: list[RequirementPackage], machine: str, plat: str) -> set[str]:
    """Every ``only`` token that selects a resource (ids, types, type:id)."""
    names: set[str] = {"resources"}
    for res in resolve_resources(packages, machine, plat)[0]:
        names.update({res.id, res.type, f"{res.type}:{res.id}"})
    return names
