"""Claim-provider drop-in registry (claim-provider-pattern effort).

``agent-worktrees`` owns the claims ledger (``claims add|release|settle|
sweep|mirror-status|cleanup|orphans``), but several claimable resource kinds
-- a CodeSpace, a container, a dispatch task -- are actually owned by
higher-tier siblings in the suite's plugin stack (agent-codespaces,
agent-containers, agent-dispatch). Rather than agent-worktrees hardcoding a
call to each sibling's CLI (an **upward** call, forbidden by the plugin-stack
layering rule -- see ``docs/patterns/a-la-carte-independence.md``), a
claim-owning plugin registers as a **claim provider**: it ships a small
drop-in manifest declaring the claim **namespace** it serves (the ``<prefix>:``
of a namespaced claim ref, e.g. ``codespace:``) and one or both **callback**
argv templates agent-worktrees invokes on demand.

This mirrors the existing cross-plugin **pivot** registry
(:mod:`agent_worktrees.picker_support.pivot_manifest`) and **claim-kind**
registry (:mod:`agent_worktrees.claim_kinds_registry`) already used elsewhere
in this same plugin: a contributing plugin drops a static template at
``<plugin_root>/claim-providers/<namespace>.json`` in its own payload (no
sessionStart hook, no separate registration step -- the manifest ships with
the plugin's own installed version and is always current). By default,
agent-worktrees discovers active plugin roots from
``plugin_activation.resolve_active_plugins()`` (preferring local directory
marketplace roots over legacy ``installed-plugins`` roots for the same plugin),
verifies each contributing plugin's identity against its selected live root,
and resolves each declared command to the plugin's own **payload-local**
binstub (``<plugin_root>/bin/<command>[.cmd]``) -- never an ambient ``PATH``
lookup of a higher-tier sibling, matching the marketplace-scoped-installations
Phase 2 payload-local-invocation policy. Callers and isolated tests may also
pass an explicit ``plugins_root`` (or ``AGENT_WORKTREES_PLUGINS_DIR``) to scan
a single legacy ``<plugins_root>/<marketplace>/<plugin>`` tree directly.

Manifest schema (``<plugin_root>/claim-providers/<namespace>.json``)::

    {
      "schema_version": 1,
      "namespace": "codespace",              # required: the claim-ref prefix
      "status_command": ["agent-codespaces"],  # optional: see below
      "reclaim_command": ["agent-codespaces"], # optional: see below
      "description": "GitHub Codespaces"       # optional: human label
    }

At least one of ``status_command``/``reclaim_command`` is required. Callback
contract (invoked with the claim ref's bare identifier, namespace prefix
already stripped):

* ``<status_command...> claim-status <ref>`` -> a JSON object on stdout, at
  minimum ``{"exists": bool}``; optional ``"state"``/``"detail"`` strings.
  Any parse failure, non-zero exit, or timeout degrades to
  ``{"available": False, "reason": "..."}"`` -- never raises.
* ``<reclaim_command...> claim-reclaim <ref> [--apply]`` -> a JSON object,
  at minimum ``{"reclaimed": bool}``; optional ``"detail"``. Without
  ``--apply`` the provider must not act (dry-run preview only), matching
  agent-worktrees' own ``claims cleanup`` dry-run-by-default convention.

A missing, absent, or malformed provider manifest degrades only that one
namespace's status/reclaim resolution -- never any of agent-worktrees' own
claims commands, exactly like the pivot and claim-kind registries.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from agent_procutil import no_window_kwargs
from dropin_registry import EntryDecision, EntryStatus, Finding
from plugin_activation import ActivationReport, resolve_active_plugins

from . import app_footprint, config as cfg
from ._claim_provider_discovery import discover_active_claim_providers
from ._peer_launch import ContextRefused, PEERS
from .claim_kinds_registry import PLUGINS_ROOT_ENV, installed_plugins_dir
from . import peer_launch_adapter

log = logging.getLogger("agent-worktrees")

CLAIM_PROVIDERS_SUBDIR = "claim-providers"
REGISTRY_NAME = "claim-providers"
_CALLBACK_TIMEOUT_SECONDS = 30.0 if os.name == "nt" else 15.0
#: A reclaim (delete/destroy + provider-side pre-destroy safety steps, e.g.
#: agent-codespaces' own pre-delete Copilot-session recovery) is inherently
#: slower than a status check and typically crosses the network -- a 15s
#: budget is realistically too short (claim-provider-pattern effort review
#: finding: a normal-duration reclaim could be killed mid-operation before
#: it ever reports a result). agent-codespaces' own claim-reclaim callback
#: chains ``sync_codespace_sessions`` (internally up to its OWN 180s boot/
#: connect-retry timeout, THEN its 300s pull timeout, THEN its 60s
#: session-sync-push timeout) THEN ``delete_codespace`` (a further 60s
#: subprocess timeout) -- every one of those phases must be able to
#: complete in FULL sequence within this budget, not just the first, or a
#: slow-but-progressing recovery gets killed before deletion/lease cleanup
#: ever runs (review finding: "Align reclaim timeout with full recovery
#: and deletion phases" -- an earlier revision of this constant summed
#: only the pull+delete phases, undercounting boot and the (then-
#: unbounded) push step). 180 + 300 + 60 + 60 = 600s of phase budget;
#: this leaves a full extra minute of margin on top.
_RECLAIM_CALLBACK_TIMEOUT_SECONDS = 660.0

#: cmd.exe's own structurally-significant characters, scanned for in a
#: resolved ``.cmd``/``.bat`` path before ever routing it through
#: ``cmd.exe /c`` (see ``_resolve_command``'s own doc comment for why
#: ordinary ``subprocess`` argv quoting cannot make this safe on its own).
#: ``!`` is included because this call site never disables delayed
#: variable expansion, under which cmd.exe treats ``!`` as significant too.
_CMD_METACHAR_RE = re.compile(r'[&|<>^%!"]')


#: Namespace and identifier characters this module ever passes through to a
#: callback command line. Deliberately conservative (matches typical
#: CodeSpace/container/task-id shapes: alnum plus a small, unambiguous
#: punctuation set) -- rejecting anything else, rather than trying to escape
#: it, is what actually closes cmd.exe metacharacter injection at the
#: source rather than merely narrowing it. The FIRST character may not be
#: `-`: a leading-dash identifier (e.g. a ref like "codespace:--apply")
#: could otherwise be parsed as an option/flag by a callback's own CLI
#: argument parser instead of a positional ref -- for
#: ``resolve_claim_reclaim`` specifically, a caller-controlled
#: ``"--apply"`` identifier would let a dry-run call
#: (``apply=False``) still append a literal ``--apply`` token the
#: callback's own parser could interpret as ITS ``--apply`` flag,
#: silently turning a preview into a real reclaim. Anchored with ``\Z``
#: (an absolute end-of-string boundary), never bare ``$`` -- Python's ``$``
#: also matches immediately before a single trailing newline, so
#: ``"name\n"`` would otherwise pass despite a control character outside
#: the documented safe-token alphabet.
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._/][A-Za-z0-9._/-]*\Z")


class ManifestError(ValueError):
    """A claim-provider manifest was structurally invalid."""


class TargetUnusableError(ValueError):
    """A declared command exists but cannot satisfy its contract."""


@dataclass(frozen=True)
class ClaimProviderManifest:
    """A validated, identity-attributed claim-provider drop-in manifest."""

    namespace: str
    plugin: str
    plugin_root: str
    status_command: tuple[str, ...] | None = None
    reclaim_command: tuple[str, ...] | None = None
    description: str = ""
    source_path: str = ""
    no_self_provision_env: str | None = None


def parse_manifest(data: object, *, source_path: str = "") -> ClaimProviderManifest:
    """Build a :class:`ClaimProviderManifest` from parsed JSON.

    Raises :class:`ManifestError` on any structural problem so the caller can
    skip a single bad manifest without aborting discovery.
    """
    if not isinstance(data, dict):
        raise ManifestError("manifest root must be a JSON object")

    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
        raise ManifestError("`schema_version` must be the integer 1")

    ns = data.get("namespace")
    if not isinstance(ns, str) or not ns.strip():
        raise ManifestError("`namespace` is required and must be a non-empty string")
    ns = ns.strip().rstrip(":")
    if not ns:
        raise ManifestError("`namespace` must not be empty after stripping ':'")
    if not _SAFE_TOKEN_RE.match(ns):
        raise ManifestError(
            "`namespace` must match the safe-token pattern (matches "
            "split_namespaced_ref's own validation, so a valid manifest "
            "namespace can always actually be selected by a ref)"
        )

    def _argv(field: str) -> tuple[str, ...] | None:
        value = data.get(field)
        if value is None:
            return None
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(x, str) and x and "\x00" not in x for x in value)
        ):
            raise ManifestError(
                f"`{field}` must be a non-empty array of non-empty strings "
                "with no embedded NUL when present"
            )
        return tuple(value)

    status_command = _argv("status_command")
    reclaim_command = _argv("reclaim_command")
    if status_command is None and reclaim_command is None:
        raise ManifestError(
            "at least one of `status_command`/`reclaim_command` is required"
        )

    desc = data.get("description", "")
    if not isinstance(desc, str):
        raise ManifestError("`description` must be a string when present")
    no_provision = data.get("no_self_provision_env")
    if no_provision is not None and (
        not isinstance(no_provision, str)
        or re.fullmatch(r"[A-Z][A-Z0-9_]*_NO_SELFPROVISION", no_provision) is None
    ):
        raise ManifestError("`no_self_provision_env` must name an uppercase *_NO_SELFPROVISION variable")

    return ClaimProviderManifest(
        namespace=ns,
        plugin="",  # filled in by the caller once the plugin_root is known
        plugin_root="",
        status_command=status_command,
        reclaim_command=reclaim_command,
        description=desc,
        source_path=source_path,
        no_self_provision_env=no_provision,
    )


def _pure_path_name(value: str) -> str:
    """``PurePath(value).name`` under the CURRENT platform's path syntax.

    Never a bare ``Path()``: its ``WindowsPath``/``PosixPath`` selection is
    based on live ``os.name``, but ``WindowsPath``'s own flavour support is
    frozen ``False`` at interpreter-start time on a real POSIX process --
    constructing one raises even when a test fakes ``os.name == "nt"`` to
    exercise Windows-only routing on any platform. ``PureWindowsPath``/
    ``PurePosixPath`` are lexical-only and always instantiable, keeping that
    simulation correct while matching real production behavior (which
    always calls this with the true ``os.name``)."""
    flavour = PureWindowsPath if os.name == "nt" else PurePosixPath
    return flavour(value).name


def _payload_command(root: Path, command: str) -> Path | None:
    """Resolve a bare command name to the plugin's own payload-local binstub.

    Mirrors ``picker_support.pivot_targets._payload_command``: only
    ``root/bin/<command>[.cmd]`` is ever considered -- never ambient ``PATH``
    -- so a claim-provider callback can only ever run the exact binstub the
    identity-verified plugin itself shipped.
    """
    if _pure_path_name(command) != command:
        return None
    candidates = [root / "bin" / command]
    if os.name == "nt":
        candidates = [root / "bin" / f"{command}.cmd", *candidates]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _is_reparse(info: os.stat_result) -> bool:
    """Whether a Windows stat result names a reparse point (mirrors
    ``picker_support.pivot_targets._is_reparse``)."""
    return bool(
        getattr(info, "st_file_attributes", 0) & 0x400 or getattr(info, "st_reparse_tag", 0)
    )


def _resolve_command(command: tuple[str, ...], *, root: Path) -> tuple[str, ...]:
    first = command[0]
    payload = _payload_command(root, first)
    if payload is None:
        raise FileNotFoundError(first)
    # lstat the candidate itself -- BEFORE any resolve() -- so a symlink or
    # reparse point planted at bin/<command> is rejected outright rather
    # than silently followed to whatever it points at (which could sit
    # outside the identity-verified plugin root entirely).
    pre_resolve_info = payload.lstat()
    if stat.S_ISLNK(pre_resolve_info.st_mode) or _is_reparse(pre_resolve_info):
        raise TargetUnusableError("command must not be a symlink or reparse point")
    canonical = payload.resolve(strict=True)
    info = canonical.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or _is_reparse(info):
        raise TargetUnusableError("command must be a regular, non-symlink file")
    if os.name != "nt" and not os.access(canonical, os.X_OK):
        raise TargetUnusableError("command is not executable")
    if os.name == "nt" and canonical.suffix.casefold() == ".ps1":
        raise TargetUnusableError(
            "PowerShell scripts must be invoked through an executable wrapper"
        )
    # `payload` itself was never a symlink (checked above), but an
    # ANCESTOR directory (e.g. `root/bin` or `root` itself) could still be
    # one, letting resolve() silently escape the identity-verified root
    # even though the leaf file is an ordinary regular file. Verify the
    # fully-resolved path is still contained in `root`'s own resolved
    # form -- mirrors `picker_support.pivot_targets._resolve_command`'s own
    # containment check.
    try:
        canonical.relative_to(root.resolve(strict=True))
    except ValueError as exc:
        raise TargetUnusableError(
            "command resolves outside the identity-verified plugin root"
        ) from exc
    # A `.cmd`/`.bat` command is routed through cmd.exe on Windows (see
    # `_windows_batch_argv`), whose own lexer treats `& | < > ^ %` and `"`
    # as structurally significant REGARDLESS of any quoting `subprocess`
    # itself applies when building the actual CreateProcess command line
    # (`subprocess`'s quoting assumes the target parses via
    # CommandLineToArgvW-style conventions, which cmd.exe's own `/C`
    # parsing does not use). A path containing one of these characters
    # could therefore split or reinterpret the command line even though
    # the claim ref's own namespace/identifier are already validated
    # elsewhere -- refuse outright (fail closed) rather than let it reach
    # cmd.exe at all.
    if (
        os.name == "nt"
        and canonical.suffix.casefold() in (".cmd", ".bat")
        and any(
            _CMD_METACHAR_RE.search(token) or any(ord(char) < 32 for char in token)
            for token in (str(canonical), *command[1:])
        )
    ):
        raise TargetUnusableError(
            "command path or prefix contains a cmd.exe metacharacter or control character"
        )
    return (str(canonical), *command[1:])


def _inactive(path: Path, reason: str, *, detail: str | None = None) -> EntryDecision[ClaimProviderManifest]:
    return EntryDecision.inactive(
        Finding(
            registry=REGISTRY_NAME,
            entry=str(path),
            status="inactive",
            reason=reason,
            remedy="Reinstall/re-enable the contributing plugin.",
            detail=detail,
        )
    )


def _indeterminate(path: Path, *, detail: str | None = None) -> EntryDecision[ClaimProviderManifest]:
    return EntryDecision.indeterminate(
        Finding(
            registry=REGISTRY_NAME,
            entry=str(path),
            status="indeterminate",
            reason="entry-indeterminate",
            detail=detail,
        )
    )


def _classify(
    path: Path,
    plugin_root: Path,
    activation: ActivationReport,
    *,
    expected_source: str | None = None,
    expected_root: Path | None = None,
) -> EntryDecision[ClaimProviderManifest]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        manifest = parse_manifest(data, source_path=str(path))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ManifestError) as exc:
        return _inactive(path, "invalid-entry", detail=str(exc))

    if expected_source is not None:
        source = expected_source
    else:
        marketplace = plugin_root.parent.name
        plugin_name = plugin_root.name
        source = f"{plugin_name}@{marketplace}"

    if activation.authority.value == "indeterminate":
        return _indeterminate(path, detail="plugin activation evidence is indeterminate")
    decision = activation.decisions.get(source)
    if decision is None or decision.status is EntryStatus.INACTIVE:
        return _inactive(path, "not-enabled", detail=f"{source} is not enabled")
    if decision.status is EntryStatus.INDETERMINATE:
        return _indeterminate(path, detail=f"{source} activation is indeterminate")
    if decision.value is None:
        return _indeterminate(path, detail=f"{source} activation has no selected identity")
    expected_roots = {selected.root for selected in decision.value.live_roots}
    try:
        canonical_root = plugin_root.resolve(strict=True)
    except OSError as exc:
        return _inactive(path, "missing-target", detail=str(exc))
    if canonical_root not in expected_roots or (
        expected_root is not None and canonical_root != expected_root
    ):
        return _inactive(
            path,
            "identity-mismatch",
            detail=f"{plugin_root} is not among {source}'s live roots",
        )

    try:
        status_command = (
            _resolve_command(manifest.status_command, root=canonical_root)
            if manifest.status_command is not None
            else None
        )
        reclaim_command = (
            _resolve_command(manifest.reclaim_command, root=canonical_root)
            if manifest.reclaim_command is not None
            else None
        )
    except FileNotFoundError as exc:
        return _inactive(path, "missing-target", detail=str(exc))
    except TargetUnusableError as exc:
        return _inactive(path, "target-unusable", detail=str(exc))

    resolved = ClaimProviderManifest(
        namespace=manifest.namespace,
        plugin=source,
        plugin_root=str(canonical_root),
        status_command=status_command,
        reclaim_command=reclaim_command,
        description=manifest.description,
        source_path=manifest.source_path,
        no_self_provision_env=manifest.no_self_provision_env,
    )
    return EntryDecision.active(resolved)


def discover_claim_providers(
    plugins_root: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, ClaimProviderManifest], tuple[Finding, ...]]:
    """Every valid ``claim-providers/*.json`` drop-in, keyed by namespace.

    When ``plugins_root`` is omitted (and ``AGENT_WORKTREES_PLUGINS_DIR`` is
    unset), discovers manifests across the authoritative active plugin
    ``live_roots`` returned by :func:`plugin_activation.resolve_active_plugins`
    -- including local directory marketplaces such as ``main-marketplace`` --
    preferring ``kind == "directory"`` roots over ``installed-plugins`` roots
    within each plugin source while keeping deterministic source ordering
    across plugins. When an explicit ``plugins_root`` (or
    ``AGENT_WORKTREES_PLUGINS_DIR``) is supplied, scans only that directory's
    ``<marketplace>/<plugin>`` entries.

    Never raises: an absent/unreadable plugins root, an activation I/O error,
    an absent ``claim-providers`` subdirectory, or any single malformed
    manifest simply yields no entry for that namespace, with a :class:`Finding`
    recorded for diagnostics. The first plugin found (in deterministic order)
    to declare a given namespace wins; a later duplicate is recorded as a
    finding rather than silently overriding the first.
    """
    return discover_active_claim_providers(
        plugins_root,
        plugins_root_env=PLUGINS_ROOT_ENV,
        installed_plugins_dir_fn=installed_plugins_dir,
        home_fn=cfg._home,
        copilot_home_fn=cfg.copilot_home,
        resolve_active_plugins_fn=resolve_active_plugins,
        classify_fn=_classify,
        registry_name=REGISTRY_NAME,
        subdir=CLAIM_PROVIDERS_SUBDIR,
    )


def is_safe_argument(value: str) -> bool:
    """Whether ``value`` is safe to append to a :func:`resolve_provider_argv`
    result before invoking it.

    :func:`resolve_claim_status`/:func:`resolve_claim_reclaim` only ever pass
    a ref's namespace/identifier to a callback after
    :func:`split_namespaced_ref` validates both against the same safe-token
    pattern -- a caller of :func:`resolve_provider_argv` (which drives a
    DIFFERENT subcommand shape, e.g. a plain positional name or a
    ``--machine``/``--worktree`` value) must apply this same check itself to
    every untrusted value it appends, or a persisted value containing a
    cmd.exe metacharacter could be interpreted as shell syntax when the
    resolved command is a Windows ``.cmd``/``.bat`` shim (see
    :func:`_windows_batch_argv`)."""
    return bool(_SAFE_TOKEN_RE.match(value))


def resolve_provider_argv(
    namespace: str,
    *,
    kind: str = "status",
    plugins_root: str | os.PathLike[str] | None = None,
) -> tuple[str, ...] | None:
    """Resolve a claim provider's registered binstub argv (Windows-batch
    wrapped as needed), for a caller that needs to drive a DIFFERENT
    subcommand than the standard ``claim-status``/``claim-reclaim`` contract
    (e.g. agent-worktrees' own pre-existing ``worktree-status``/``delete``
    call sites, converted by the claim-provider-pattern effort to stop
    resolving these sibling binstubs via ambient ``PATH``). ``kind`` selects
    ``status_command`` or ``reclaim_command``. Returns ``None`` when no
    provider is registered for ``namespace``, or it declares no command of
    the requested ``kind`` -- the caller degrades exactly as it would for an
    absent ambient binstub."""
    if kind not in ("status", "reclaim"):
        raise ValueError("kind must be 'status' or 'reclaim'")
    providers, _findings = discover_claim_providers(plugins_root)
    provider = providers.get(namespace)
    if provider is None:
        return None
    return build_provider_argv_for_manifest(provider, kind=kind)


def build_provider_argv_for_manifest(
    provider: ClaimProviderManifest,
    *extra: tuple[str, bool],
    kind: str = "status",
) -> tuple[str, ...] | None:
    """Build a provider command from an already-resolved manifest.

    Mirrors :func:`build_provider_argv`, but lets a caller reuse the manifest
    it already resolved (for example to pair the legacy wrapped command with
    raw callback args for peer-launch).
    """
    if kind not in ("status", "reclaim"):
        raise ValueError("kind must be 'status' or 'reclaim'")
    command = provider.status_command if kind == "status" else provider.reclaim_command
    if command is None:
        return None
    tokens: list[str] = []
    for token, trusted in extra:
        if not trusted and not is_safe_argument(token):
            return None
        tokens.append(token)
    return (*_windows_batch_argv(command), *tokens)


def build_provider_argv(
    namespace: str,
    *extra: tuple[str, bool],
    kind: str = "status",
    plugins_root: str | os.PathLike[str] | None = None,
) -> tuple[str, ...] | None:
    """Resolve a claim provider's binstub AND append ``extra`` argv tokens in
    one guarded step, for a caller driving a DIFFERENT subcommand than the
    standard ``claim-status``/``claim-reclaim`` contract (which already
    validates its own ref via :func:`split_namespaced_ref`). This is the
    preferred entry point over calling :func:`resolve_provider_argv`
    directly and appending tokens by hand -- it makes the same
    :func:`is_safe_argument` validation structural rather than something
    each caller must remember to apply itself.

    Each item in ``extra`` is an explicit ``(token, trusted)`` pair --
    ``trusted=True`` for a static/literal subcommand name or flag the call
    site itself wrote into source (e.g. ``"delete"``, ``"--force"``,
    ``"--machine"``), ``trusted=False`` for anything derived from
    persisted/external data (a CodeSpace name, a machine/worktree id, ...).
    Deliberately explicit rather than inferring trust from a leading ``-``:
    a real call site's argv interleaves static flags AND untrusted values
    (e.g. ``--worktree <worktree_id>``), so a leading-dash heuristic would
    both let an untrusted value that happens to start with ``-`` (e.g. a
    crafted ``--apply``) through unvalidated, and is simply the wrong axis
    -- "starts with -" has nothing to do with "did this call site write it
    as a literal". Every ``trusted=False`` token is validated with
    :func:`is_safe_argument` regardless of its own content, INCLUDING a
    leading dash.

    Returns ``None`` when no provider is registered, it declares no command
    of the requested ``kind``, OR any ``trusted=False`` token fails
    :func:`is_safe_argument`."""
    providers, _findings = discover_claim_providers(plugins_root)
    provider = providers.get(namespace)
    if provider is None:
        return None
    return build_provider_argv_for_manifest(provider, *extra, kind=kind)


def _windows_batch_argv(command: tuple[str, ...]) -> list[str]:
    """Route a ``.cmd``/``.bat`` command through ``cmd.exe`` on Windows.

    ``CreateProcess`` (what ``subprocess.run(..., shell=False)`` ultimately
    calls) cannot execute a batch file directly -- only ``cmd.exe``'s own
    interpreter understands it -- so every real claim-provider callback
    (whose resolved binstub is a `.cmd` shim on Windows, per
    ``_payload_command``) would otherwise fail to launch at all and degrade
    to ``available: False`` before its logic ever ran. ``/d`` skips
    ``AutoRun`` registry commands (never let an ambient AutoRun script
    inject itself into this call).

    Literal ``call`` prevents ``/s /c`` from treating the quoted batch path as
    the command's outer quotes and stripping them, truncating a path with
    spaces. Keep every token separate for native serialization, not a
    pre-quoted composite string. Paths and registered prefixes have already
    rejected cmd metacharacters (including percent expansion); callback
    identifiers pass the safe-token validator.
    """
    # PureWindowsPath, not Path: this only parses a Windows-style path
    # string's suffix -- no filesystem access is needed, and Path() would
    # resolve to WindowsPath (whose flavour is frozen unsupported at
    # interpreter startup on a real POSIX process), raising even though
    # os.name reports "nt" here.
    if os.name != "nt" or PureWindowsPath(command[0]).suffix.casefold() not in (".cmd", ".bat"):
        return list(command)
    comspec = os.environ.get("ComSpec", "cmd.exe")
    return [comspec, "/d", "/s", "/c", "call", *command]


def peer_env() -> dict[str, str] | None:
    """Legacy environment for invoking a resolved SIBLING plugin's binstub.

    Cell callbacks use receipt-validated peer launch instead; refusal never
    downgrades here. Legacy callbacks strip caller installation routing and
    credentials, retaining other environment data. Whitespace is still explicit
    routing, not absence. Return None only when no stripping is necessary.
    """
    stripped = ("COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT", "GH_TOKEN", "GITHUB_TOKEN")
    if not any(os.environ.get(name, "") for name in stripped):
        return None
    env = dict(os.environ)
    for name in stripped:
        env.pop(name, None)
    return env


def _provider_plugin_id(provider: ClaimProviderManifest) -> str:
    plugin, sep, _marketplace = provider.plugin.partition("@")
    if sep and plugin:
        return plugin
    root_name = _pure_path_name(provider.plugin_root)
    return root_name or provider.plugin


def _note_failure(failure: dict[str, Any] | None, detail: object) -> None:
    """Record a bounded, non-authoritative explanation of a callback failure."""
    if failure is None or not isinstance(detail, str):
        return
    lines = detail.strip().splitlines()
    if lines:
        failure["callback_error"] = lines[-1][:512]


def _run_legacy_command(
    command: tuple[str, ...], *, timeout: float, cwd: str | None = None,
    no_self_provision_env: str | None = None,
    failure: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    env = peer_env()
    if no_self_provision_env is not None:
        env = dict(os.environ) if env is None else env
        env[no_self_provision_env] = "1"
    try:
        return subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=cwd,
            **no_window_kwargs(),
        )
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        _note_failure(failure, f"provider launch failed: {type(error).__name__}: {error}")
        return None


_APP_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_APP_SLOT_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*\Z")
_APP_SLOT_ROOT_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
_APP_SLOT_ENV_SCRUB = (
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_NO_SYNC",
    "UV_NO_PROJECT",
    "UV_WORKING_DIR",
    "UV_FROZEN",
    "UV_NO_CACHE",
    "UV_LINK_MODE",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "PYTHONPYCACHEPREFIX",
    "__PYVENV_LAUNCHER__",
    "UV_PYTHON",
    "UV_PYTHON_PREFERENCE",
    "UV_MANAGED_PYTHON",
    "UV_NO_MANAGED_PYTHON",
)


def _is_ordinary_path(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return expected(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not _is_reparse(info)


def _same_trimmed_path(left: str, right: str) -> bool:
    a = left.rstrip("\\/")
    b = right.rstrip("\\/")
    return a.casefold() == b.casefold() if os.name == "nt" else a == b


def _resolve_app_slot_launch(
    provider: ClaimProviderManifest,
    command: tuple[str, ...],
    callback_args: tuple[str, ...],
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Resolve a claim provider's standalone app-slot Python invocation directly.

    Mirrors the app-route fast path in generated payload shims when both
    agent-worktrees and the contributing plugin are running from the standalone
    ``<suite>/apps/<plugin>`` footprint, bypassing the Windows
    ``cmd -> where pwsh -> pwsh -> .ps1 -> .ps1 -> python`` shell chain.
    Returns ``None`` on any mismatch, override, or non-ordinary path so the
    caller cleanly falls back to the verified payload binstub.
    """
    if os.environ.get(PLUGINS_ROOT_ENV):
        return None
    try:
        app = app_footprint.current()
    except (OSError, ValueError):
        return None
    if app is None:
        return None

    home_raw = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "")
    agent_home = os.environ.get("AGENT_HOME", "")
    if agent_home and (not home_raw or not _same_trimmed_path(agent_home, home_raw)):
        return None

    suite = app.suite
    try:
        if (suite / "marketplaces").exists() or (suite / "marketplaces").is_symlink():
            return None
    except OSError:
        return None

    plugin_id = _provider_plugin_id(provider)
    if not _APP_SLOT_NAME_RE.match(plugin_id) or plugin_id.endswith("."):
        return None
    cmd_name = _pure_path_name(command[0])
    if os.name == "nt" and cmd_name.casefold().endswith(".cmd"):
        cmd_stem = cmd_name[:-4]
    else:
        cmd_stem = cmd_name
    if not _APP_SLOT_NAME_RE.match(cmd_stem) or cmd_stem.endswith("."):
        return None

    apps_dir = suite / "apps"
    app_root = apps_dir / plugin_id
    if not _is_ordinary_path(apps_dir, directory=True) or not _is_ordinary_path(app_root, directory=True):
        return None

    if provider.plugin_root:
        try:
            payload_resolved = Path(provider.plugin_root).resolve(strict=True)
            apps_resolved = apps_dir.resolve(strict=True)
            if payload_resolved.is_relative_to(apps_resolved):
                return None
        except OSError:
            return None

    version_file = app_root / "current-version"
    if not _is_ordinary_path(version_file, directory=False):
        return None
    try:
        version = version_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not _APP_SLOT_VERSION_RE.match(version) or version.endswith("."):
        return None

    versions_dir = app_root / "versions"
    slot_dir = versions_dir / version
    venv_dir = slot_dir / ".venv"
    if (
        not _is_ordinary_path(versions_dir, directory=True)
        or not _is_ordinary_path(slot_dir, directory=True)
        or not _is_ordinary_path(venv_dir, directory=True)
    ):
        return None

    app_json_path = slot_dir / "application.json"
    uv_lock_path = slot_dir / "uv.lock"
    pyvenv_cfg_path = venv_dir / "pyvenv.cfg"
    entry_script = slot_dir / f"{cmd_stem}.py"
    if not all(
        _is_ordinary_path(path, directory=False)
        for path in (app_json_path, uv_lock_path, pyvenv_cfg_path, entry_script)
    ):
        return None

    python: Path | None = None
    for sub in ("Scripts/python.exe", "bin/python") if os.name == "nt" else ("bin/python", "Scripts/python.exe"):
        candidate = venv_dir / sub
        if (
            _is_ordinary_path(candidate.parent, directory=True)
            and _is_ordinary_path(candidate, directory=False)
            and (os.name == "nt" or os.access(candidate, os.X_OK))
        ):
            python = candidate
            break
    if python is None:
        return None
    if os.name == "nt" and len(str(python)) >= 250:
        return None

    try:
        canonical_root = app_root.resolve(strict=True)
        canonical_slot = slot_dir.resolve(strict=True)
        canonical_venv = venv_dir.resolve(strict=True)
        canonical_python = python.resolve(strict=True)
        canonical_entry = entry_script.resolve(strict=True)
        canonical_app_json = app_json_path.resolve(strict=True)
        canonical_slot.relative_to(canonical_root)
        canonical_venv.relative_to(canonical_slot)
        canonical_python.relative_to(canonical_venv)
        canonical_entry.relative_to(canonical_slot)
        canonical_app_json.relative_to(canonical_slot)
        meta = json.loads(canonical_app_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(meta, dict) or meta.get("name") != plugin_id:
        return None
    commands = meta.get("commands")
    if not isinstance(commands, list) or cmd_stem not in commands:
        return None
    root_env = meta.get("root_environment")
    if root_env is not None:
        if not isinstance(root_env, str) or not _APP_SLOT_ROOT_ENV_RE.match(root_env):
            return None
        existing_root = os.environ.get(root_env, "")
        if existing_root and not _same_trimmed_path(existing_root, str(app_root)):
            return None

    pycache_args: tuple[str, ...]
    cache_dir = app_root / "cache" / "python" / version
    cache_str = str(cache_dir)
    if os.name == "nt" and not cache_str.startswith("\\\\?\\"):
        cache_str = (
            "\\\\?\\UNC\\" + cache_str[2:] if cache_str.startswith("\\\\") else "\\\\?\\" + cache_str
        )
    pycache_args = ("-X", f"pycache_prefix={cache_str}")

    base_env = peer_env()
    env = dict(os.environ) if base_env is None else base_env
    for key in _APP_SLOT_ENV_SCRUB:
        env.pop(key, None)
    env.pop(f"{plugin_id.upper().replace('-', '_')}_PAYLOAD_ROOT", None)
    env["PYTHONUTF8"] = "1"
    if root_env:
        env[root_env] = str(app_root)
    if provider.no_self_provision_env is not None:
        env[provider.no_self_provision_env] = "1"

    argv = (
        str(python),
        "-I",
        "-X",
        "utf8",
        *pycache_args,
        str(entry_script),
        *command[1:],
        *callback_args,
    )
    return argv, env


def _run_provider_process(
    provider: ClaimProviderManifest,
    *,
    callback_args: tuple[str, ...],
    legacy_command: tuple[str, ...],
    timeout: float,
    cwd: str | None = None,
    kind: str = "status",
    failure: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    if kind not in ("status", "reclaim"):
        raise ValueError("provider callback kind must be status or reclaim")
    command = provider.status_command if kind == "status" else provider.reclaim_command
    if command is None:
        _note_failure(failure, f"provider declares no {kind} command")
        return None
    plugin_id = _provider_plugin_id(provider)
    if peer_launch_adapter.explicit_context():
        if plugin_id not in PEERS:
            _note_failure(failure, f"{plugin_id} is not a same-cell peer")
            return None
        # Peer launch executes the primary module, not arbitrary payload shims.
        if _pure_path_name(command[0]) not in (plugin_id, f"{plugin_id}.cmd"):
            log.debug("Claim provider command has no same-cell module route: %s", command[0])
            _note_failure(failure, f"{plugin_id} command has no same-cell module route")
            return None
        try:
            proc = peer_launch_adapter.run(
                plugin_id, *command[1:], *callback_args, timeout=timeout, cwd=cwd,
            )
        except ContextRefused as error:
            _note_failure(failure, str(error) or "same-cell peer context refused")
            return None
        if proc is None:
            _note_failure(failure, f"{plugin_id} is absent from this cell")
        return proc
    app_launch = _resolve_app_slot_launch(provider, command, callback_args)
    if app_launch is not None:
        argv, env = app_launch
        try:
            return subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=cwd,
                **no_window_kwargs(),
            )
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            _note_failure(failure, f"provider launch failed: {type(error).__name__}: {error}")
            return None
    return _run_legacy_command(
        legacy_command, timeout=timeout, cwd=cwd,
        no_self_provision_env=provider.no_self_provision_env,
        failure=failure,
    )


def _run_callback(
    provider: ClaimProviderManifest,
    *,
    callback_args: tuple[str, ...],
    legacy_command: tuple[str, ...],
    timeout: float,
    required_bool_field: str,
    cwd: str | None = None,
    kind: str = "status",
    failure: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    proc = _run_provider_process(
        provider,
        callback_args=callback_args,
        legacy_command=legacy_command,
        timeout=timeout,
        cwd=cwd,
        kind=kind,
        failure=failure,
    )
    if proc is None:
        return None
    if proc.returncode != 0:
        stderr = getattr(proc, "stderr", None)
        stderr = stderr.strip() if isinstance(stderr, str) else ""
        _note_failure(failure, stderr or f"provider exited {proc.returncode}")
        return None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get(required_bool_field), bool):
        return None
    # The callback contract documents "state"/"detail" as optional STRING
    # fields -- validate them too, not just the required boolean, so a
    # malformed provider (e.g. {"exists": true, "state": {}}) cannot be
    # reported as a successful, well-shaped result.
    for optional_field in ("state", "detail"):
        value = data.get(optional_field)
        if value is not None and not isinstance(value, str):
            return None
    return data


def split_namespaced_ref(ref: str) -> tuple[str, str] | None:
    """Split ``"<namespace>:<identifier>"`` into its two parts, or ``None``
    if ``ref`` carries no recognizable namespace prefix (a legacy,
    pre-namespacing claim ref) or either part contains a character outside
    :data:`_SAFE_TOKEN_RE`.

    The identifier ultimately reaches a callback command line -- on
    Windows, `.cmd`/`.bat` callbacks are routed through ``cmd.exe``, whose
    metacharacter parsing (``&``, ``|``, ``<``, ``>``, ``^``, ``%``, ``!``)
    happens independently of, and before, any C-runtime argv quoting
    (`subprocess.list2cmdline`) -- so a crafted ref such as
    ``"codespace:foo&whoami"`` could otherwise terminate the intended
    command and inject another. Rejecting any ref whose namespace or
    identifier contains such a character (rather than attempting to escape
    it perfectly for cmd.exe's own parser) closes this off at the source,
    for every platform, not just Windows.
    """
    if ":" not in ref:
        return None
    namespace, _, identifier = ref.partition(":")
    namespace = namespace.strip()
    identifier = identifier.strip()
    if not namespace or not identifier:
        return None
    if not _SAFE_TOKEN_RE.match(namespace) or not _SAFE_TOKEN_RE.match(identifier):
        return None
    return namespace, identifier


def resolve_claim_status(
    ref: str,
    *,
    plugins_root: str | os.PathLike[str] | None = None,
    timeout: float = _CALLBACK_TIMEOUT_SECONDS,
    native_restart_policy: bool = False,
    waiter_generation: int | None = None,
    providers: dict[str, ClaimProviderManifest] | None = None,
) -> dict[str, Any]:
    """Best-effort claim status via the registered claim provider for ``ref``'s
    namespace. Never raises -- degrades to ``{"available": False, "reason":
    "..."}"`` on any absence, malformed manifest, or callback failure.

    ``native_restart_policy`` and ``waiter_generation`` require a guarded
    payload and append their opt-in literals to both invocation routes.
    Unsupported callbacks never retry with ordinary status; callers must
    validate the owner's versioned policy/status envelope.
    """
    if waiter_generation is not None:
        if native_restart_policy:
            return {"available": False, "reason": "waiter_generation cannot combine with native_restart_policy"}
        if type(waiter_generation) is not int or not 1 <= waiter_generation < 2**63:
            return {"available": False, "reason": "waiter_generation must be a positive integer"}
    split = split_namespaced_ref(ref)
    if split is None:
        return {"available": False, "reason": "ref has no namespace prefix, or contains unsafe characters"}
    namespace, identifier = split
    if namespace == "worktree-scratch":
        if native_restart_policy or waiter_generation is not None:
            return {"available": False, "reason": "scratch does not implement task policy callbacks"}
        from .artifact_scratch import callback_status
        return callback_status(ref)
    if namespace == "worktree-output":
        if native_restart_policy or waiter_generation is not None:
            return {"available": False, "reason": "user output does not implement task policy callbacks"}
        from .artifact_output import callback_status
        return callback_status(ref)
    discovered = providers if providers is not None else discover_claim_providers(plugins_root)[0]
    provider = discovered.get(namespace)
    if provider is None:
        return {
            "available": False,
            "reason": f"no claim provider registered for namespace '{namespace}:'",
        }
    if provider.status_command is None:
        return {
            "available": False,
            "reason": f"{provider.plugin} is a claim provider for '{namespace}:' but declares no status_command",
        }
    if (native_restart_policy or waiter_generation is not None) and provider.no_self_provision_env is None:
        return {"available": False, "reason": "guarded status callback requires a no-self-provision provider"}
    callback_args: tuple[str, ...] = ("claim-status", identifier)
    extra_legacy: list[tuple[str, bool]] = [("claim-status", True), (identifier, False)]
    if native_restart_policy:
        callback_args += ("--native-restart-policy",)
        extra_legacy.append(("--native-restart-policy", True))
    if waiter_generation is not None:
        gen_token = str(waiter_generation)
        callback_args += ("--waiter-generation", gen_token)
        extra_legacy.extend([("--waiter-generation", True), (gen_token, False)])
    legacy_command = build_provider_argv_for_manifest(
        provider,
        *extra_legacy,
        kind="status",
    )
    if legacy_command is None:
        return {"available": False, "reason": f"{provider.plugin} claim-status callback failed"}
    failure: dict[str, Any] = {}
    result = _run_callback(
        provider,
        callback_args=callback_args,
        legacy_command=legacy_command,
        timeout=timeout,
        required_bool_field="exists",
        failure=failure,
    )
    if result is None:
        return {
            "available": False, "reason": f"{provider.plugin} claim-status callback failed",
            **failure,
        }
    # "available" is the envelope's own key, set here (never sourced from
    # the callback) -- a provider that happens to emit its own "available"
    # key in ``result`` must never be able to shadow it.
    return {**{k: v for k, v in result.items() if k != "available"}, "available": True}


def resolve_claim_reclaim(
    ref: str,
    *,
    apply: bool,
    plugins_root: str | os.PathLike[str] | None = None,
    timeout: float = _RECLAIM_CALLBACK_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Best-effort claim reclaim via the registered claim provider for
    ``ref``'s namespace. Never raises -- degrades to ``{"available": False,
    "reason": "..."}"`` on any absence, malformed manifest, or callback
    failure. Without ``apply``, the provider must not act (dry-run).

    Defaults to a materially larger timeout than :func:`resolve_claim_status`
    -- a real reclaim (destroy + provider-side pre-destroy safety steps)
    typically crosses the network and is inherently slower than a status
    check; see :data:`_RECLAIM_CALLBACK_TIMEOUT_SECONDS`'s own comment."""
    split = split_namespaced_ref(ref)
    if split is None:
        return {"available": False, "reason": "ref has no namespace prefix, or contains unsafe characters"}
    namespace, identifier = split
    providers, _findings = discover_claim_providers(plugins_root)
    provider = providers.get(namespace)
    if provider is None:
        return {
            "available": False,
            "reason": f"no claim provider registered for namespace '{namespace}:'",
        }
    if provider.reclaim_command is None:
        return {
            "available": False,
            "reason": f"{provider.plugin} is a claim provider for '{namespace}:' but declares no reclaim_command",
        }
    callback_args = ("claim-reclaim", identifier, *(("--apply",) if apply else ()))
    legacy_tokens: list[tuple[str, bool]] = [("claim-reclaim", True), (identifier, False)]
    if apply:
        legacy_tokens.append(("--apply", True))
    legacy_command = build_provider_argv_for_manifest(
        provider, *legacy_tokens, kind="reclaim",
    )
    if legacy_command is None:
        return {"available": False, "reason": f"{provider.plugin} claim-reclaim callback failed"}
    result = _run_callback(
        provider,
        callback_args=callback_args,
        legacy_command=legacy_command,
        timeout=timeout,
        required_bool_field="reclaimed",
        kind="reclaim",
    )
    if result is None:
        return {"available": False, "reason": f"{provider.plugin} claim-reclaim callback failed"}
    return {**{k: v for k, v in result.items() if k != "available"}, "available": True}
