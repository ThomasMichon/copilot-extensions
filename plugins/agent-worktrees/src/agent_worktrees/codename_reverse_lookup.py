"""Cross-machine codename reverse lookup (pr-attribution-codenames Phase 3).

Phase 1/2 assign a codename to a worktree and let it be resolved LOCALLY
(``resolve --codename`` on the same machine). A codename published to a
public PR (via ``source_attribution: codename``, Phase 4) is meaningless to
an outside reader -- that is the whole point -- but the AUTHOR also needs to
be able to look it back up when the codename's worktree lives on a
**different machine** than the one they are currently at.

**Design (descoped from the original Phase 3 draft).** The original Phase 3
checklist called for a typed cross-machine codename REGISTRY with atomic
reservation semantics (a shared store every machine writes to at assignment
time, read at lookup time). The operator explicitly steered away from that:
the "cross-machine registry" is exactly what it sounds like -- **SSH into
each known machine and read its own local tracking store** -- not a new
shared atomic-reservation primitive. This module implements that: a
best-effort SSH fan-out to every other known, ssh-ready machine, each asked
(via the ``codename-lookup`` CLI endpoint, mirroring ``claimant.py``'s
``claimant-liveness`` pattern) whether ITS local tracking store has a
worktree with the given codename.

**Accepted tradeoff: collision detection, not collision prevention.** Phase
1's local-only collision-retry (``codename.assign_codename``) cannot prevent
two machines from independently generating the same codename concurrently --
only an atomic shared reservation could, and that is exactly the primitive
this descope rejects. A cross-machine scan can still DETECT a collision
after the fact (more than one machine reports a match) and must never
silently resolve to one of them; see :class:`AmbiguousCodenameError`.

**Remote-embody stays fail-closed, not delegated.** When a codename resolves
to a worktree on a DIFFERENT machine, this module deliberately does not
attempt to auto-delegate through agent-bridge or start anything remotely --
callers must report the resolving machine and worktree id and let the
operator/agent decide how to get there (SSH there directly, or a future
agent-bridge dispatch). This is the explicit choice the Phase 3 checklist
asked for ("either delegate ... or fail closed with a clear message. Define
which explicitly.").
"""

from __future__ import annotations

import contextvars
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from agent_procutil import no_window_kwargs

from . import claimant
from . import config as cfg
from . import machine_identity
from .codename_attribution import split_codename_selector, worktree_short_id

_PRE_RESOLVED_PROBES: contextvars.ContextVar[
    dict[str, tuple[bool, tuple[str, str] | None]] | None
] = contextvars.ContextVar("_PRE_RESOLVED_PROBES", default=None)

#: Escape hatch: set truthy to disable the cross-machine SSH scan entirely
#: (mirrors ``claimant.py``'s ``AGENT_WORKTREES_NO_REMOTE_CLAIMANT``), so a
#: codename with no local match always resolves to "not found anywhere"
#: without a network call.
NO_REMOTE_ENV = "AGENT_WORKTREES_NO_REMOTE_CODENAME"

#: Default per-machine SSH timeout (seconds). A scan probes every other known
#: machine sequentially, so this is deliberately short -- an unreachable
#: machine must not stall the whole lookup for long.
REMOTE_TIMEOUT = 8.0


@dataclass(frozen=True)
class RemoteCodenameMatch:
    """One machine's local tracking store reporting a codename match."""

    machine: str
    worktree_id: str


@dataclass(frozen=True)
class _LookupResponse:
    worktree_id: str | None
    compound_handles: bool


class AmbiguousCodenameError(ValueError):
    """More than one machine reports the same codename.

    A genuine cross-machine collision (accepted risk of the descoped
    collision-DETECTION-not-PREVENTION design). Callers must surface this to
    the operator, never silently pick one of the matches.
    """

    def __init__(self, codename: str, matches: list[RemoteCodenameMatch]):
        self.codename = codename
        self.matches = matches
        machines = ", ".join(sorted(m.machine for m in matches))
        super().__init__(
            f"Codename '{codename}' matches more than one worktree on "
            f"machine(s): {machines}. Public handles are not globally unique "
            f"-- resolve manually."
        )


class IncompleteCodenameLookupError(ValueError):
    """A compound selector cannot be declared unique across unavailable stores."""


def _known_machine_keys(*, exclude: str | None, strict: bool = False) -> list[str]:
    """Every Copilot-enabled, ssh-ready machine key from ``machines.yaml``,
    excluding *exclude* (typically the local machine). An unavailable
    registry yields no keys unless strict compound lookup requires completeness."""
    try:
        config = cfg.load_config()
        entries = cfg.load_machines_yaml(config.default_repo.anchor)
    except Exception:
        if strict:
            raise IncompleteCodenameLookupError("Codename lookup machine registry is unavailable")
        return []
    keys = []
    for key, entry in entries.items():
        # Canonicalize before excluding -- a naive `key == exclude` string
        # check misses the local machine whenever it's spelled differently
        # than `exclude` (e.g. a machines.yaml key vs. its alias, or a raw
        # COMPUTERNAME vs. the canonical alias), silently keeping it in the
        # cross-machine SSH scan and probing this very machine over SSH.
        if exclude and machine_identity.is_local_machine(key, config):
            continue
        if not getattr(entry, "copilot", True) or not entry.ssh_ready:
            continue
        keys.append(key)
    return keys


def _remote_probe_cmd(shell: str, project: str, codename: str) -> str:
    """Build the remote command string that runs ``codename-lookup``.

    Mirrors ``claimant.py``'s ``_remote_probe_cmd`` exactly (pwsh
    EncodedCommand on Windows, ``bash -lc`` elsewhere) for the same reason:
    robust against a cmd.exe default sshd shell.
    """
    inner = f"{project} codename-lookup {codename} --json"
    if shell == "pwsh":
        import base64
        enc = base64.b64encode(inner.encode("utf-16-le")).decode("ascii")
        return f"pwsh -NoProfile -WindowStyle Hidden -EncodedCommand {enc}"
    return f"bash -lc '{inner}'"


def _parse_lookup_response(stdout: str, *, strict: bool = False) -> _LookupResponse | None:
    """Read identity and capability from the executing endpoint's JSON response."""
    start = stdout.find("{")
    end = stdout.rfind("}")
    try:
        if start < 0 or end <= start:
            raise ValueError("missing lookup response")
        data = json.loads(stdout[start:end + 1])
        if not isinstance(data, dict) or type(data.get("found")) is not bool:
            raise ValueError("invalid lookup response")
        if type(data.get("compound_handles", False)) is not bool:
            raise ValueError("invalid lookup capability")
        if data["found"] and not (
            isinstance(data.get("worktree_id"), str) and data["worktree_id"]
        ):
            raise ValueError("missing matched identity")
    except (ValueError, TypeError):
        if strict:
            raise IncompleteCodenameLookupError("Codename lookup returned an invalid response")
        return None
    worktree_id = data.get("worktree_id") if data["found"] else None
    return _LookupResponse(
        worktree_id if isinstance(worktree_id, str) and worktree_id else None,
        data.get("compound_handles") is True,
    )


def _parse_lookup(stdout: str, *, strict: bool = False) -> str | None:
    """Extract a matched identity, retaining the legacy reader's return shape."""
    response = _parse_lookup_response(stdout, strict=strict)
    return response.worktree_id if response else None


def _probe_machine_response(
    machine_key: str, project: str, codename: str, *, timeout: float, strict: bool = False,
) -> _LookupResponse | None:
    """SSH to *machine_key* and ask its local ``codename-lookup`` endpoint.

    Legacy lookup failures degrade to ``None``. Strict compound lookup raises
    on unavailable or invalid responses instead of treating them as no match.

    Defense in depth: refuses to SSH when *machine_key* actually resolves to
    THIS machine (canonicalized via :func:`machine_identity.is_local_machine`,
    not a bare
    string comparison) even when called directly rather than through
    :func:`resolve_codename_cross_machine`'s already-filtered scan.
    """
    pre_resolved = _PRE_RESOLVED_PROBES.get()
    if pre_resolved is not None and machine_key in pre_resolved:
        is_local, resolved = pre_resolved[machine_key]
        if is_local:
            return None
    else:
        try:
            config = cfg.load_config()
        except Exception:
            config = None
        if config is not None and machine_identity.is_local_machine(machine_key, config):
            return None
        resolved = claimant.resolve_machine_ssh(machine_key)
    if resolved is None:
        if strict:
            raise IncompleteCodenameLookupError(f"Codename lookup is unavailable on '{machine_key}'")
        return None
    alias, shell = resolved
    remote_cmd = _remote_probe_cmd(shell, project, codename)
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes",
             "-o", f"ConnectTimeout={max(1, int(timeout))}",
             alias, remote_cmd],
            capture_output=True, text=True, timeout=timeout if strict else timeout + 4,
            **no_window_kwargs(),
        )
    except (subprocess.SubprocessError, OSError):
        if strict:
            raise IncompleteCodenameLookupError(f"Codename lookup failed on '{machine_key}'")
        return None
    if proc.returncode != 0:
        if strict:
            raise IncompleteCodenameLookupError(
                f"Codename lookup on '{machine_key}' failed or reported an ambiguous selector"
            )
        return None
    return _parse_lookup_response(proc.stdout, strict=strict)


def _probe_machine(
    machine_key: str, project: str, codename: str, *, timeout: float, strict: bool = False,
) -> str | None:
    """Return a remote identity without exposing optional endpoint capabilities."""
    response = _probe_machine_response(
        machine_key, project, codename, timeout=timeout, strict=strict,
    )
    return response.worktree_id if response else None


def _probe_compound_machine(
    machine_key: str, project: str, selector: str, base: str, suffix: str, *, timeout: float,
) -> list[RemoteCodenameMatch]:
    """Trust capable endpoints; adapt only legacy literal-only responses."""
    deadline = time.monotonic() + timeout + 4
    identities: set[str] = set()
    for query in (selector, base):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IncompleteCodenameLookupError(f"Codename lookup timed out on '{machine_key}'")
        response = _probe_machine_response(
            machine_key, project, query, timeout=remaining, strict=True,
        )
        if response is None:
            continue
        if query == base and response.compound_handles:
            raise IncompleteCodenameLookupError(
                f"Codename lookup capability changed on '{machine_key}'"
            )
        identity = response.worktree_id
        if identity and (query == selector or worktree_short_id(identity) == suffix):
            identities.add(identity)
        if response.compound_handles:
            break
    return [
        RemoteCodenameMatch(machine=machine_key, worktree_id=identity)
        for identity in sorted(identities)
    ]


def resolve_codename_cross_machine(
    codename: str,
    *,
    project: str | None = None,
    timeout: float = REMOTE_TIMEOUT,
) -> list[RemoteCodenameMatch]:
    """Scan every other known, ssh-ready machine's tracking store for
    *codename* under *project*.

    Returns the list of matches found (usually 0 or 1). More than one match
    is a genuine cross-machine collision -- this function reports it as-is;
    callers that need a single resolved worktree must raise
    :class:`AmbiguousCodenameError` on ``len(matches) > 1`` rather than
    picking one (see :func:`resolve_codename_cross_machine_unique`).

    ``project`` defaults to the current active project (``cfg.project_name()``);
    a codename is only assigned/collision-checked within one project's
    tracking directory (Phase 1/2), so a cross-machine lookup for "the same
    codename I have locally" is only meaningful against the SAME project name
    on the other machine. Set ``AGENT_WORKTREES_NO_REMOTE_CODENAME`` to
    disable the scan entirely (returns ``[]`` without any network call).

    ``codename`` is validated against :func:`codename.is_valid_handle`
    before any SSH fan-out. Every valid codename is already constrained to
    that shape (lowercase alnum + hyphens), so this is a defense-in-depth
    gate: ``codename`` is interpolated into a remote shell command
    (``_remote_probe_cmd``'s ``bash -lc '...'``/pwsh EncodedCommand
    payload), and an unvalidated string containing quotes or shell
    metacharacters would otherwise let a caller-supplied value inject
    commands on every scanned machine. An invalid codename can never
    legitimately match anything, so failing this check returns ``[]``
    exactly like "not found." An explicitly supplied ``project`` is
    interpolated into the same remote command and is validated the same
    way, against ``cfg._PROJECT_NAME_RE`` (the same shape
    ``cfg.project_name()``'s own resolution enforces) -- guarded with an
    ``isinstance`` check first since a non-``str`` value (the type hint
    is not runtime-enforced) would otherwise raise inside the regex match
    instead of degrading to ``[]``. The default (``project=None``,
    resolved via ``cfg.project_name()``) is already trusted and is not
    re-validated.
    """
    if not codename or os.environ.get(NO_REMOTE_ENV):
        return []
    from . import codename as codename_mod
    if not codename_mod.is_valid_handle(codename):
        return []
    compound = split_codename_selector(codename)
    if project is None:
        try:
            project = cfg.project_name()
        except Exception:
            if compound:
                raise IncompleteCodenameLookupError("Codename lookup project is unavailable")
            return []
    elif not isinstance(project, str) or not cfg._PROJECT_NAME_RE.fullmatch(project):
        return []
    try:
        loaded_config = cfg.load_config()
        self_machine = loaded_config.machine
    except Exception:
        if compound:
            raise IncompleteCodenameLookupError("Codename lookup local machine is unavailable")
        loaded_config = None
        self_machine = None
    matches: list[RemoteCodenameMatch] = []
    keys = (
        _known_machine_keys(exclude=self_machine, strict=True)
        if compound else _known_machine_keys(exclude=self_machine)
    )
    if not keys:
        return matches

    def _probe_one(machine_key: str) -> list[RemoteCodenameMatch]:
        if compound:
            return _probe_compound_machine(
                machine_key, project, codename, *compound, timeout=timeout,
            )
        worktree_id = _probe_machine(machine_key, project, codename, timeout=timeout)
        return [RemoteCodenameMatch(machine=machine_key, worktree_id=worktree_id)] if worktree_id else []

    if len(keys) == 1:
        matches.extend(_probe_one(keys[0]))
        return matches

    # Pre-resolve config locality and SSH routes on the caller thread so worker
    # threads never reload configuration or mutate process-global _ACTIVE_PROJECT.
    pre_resolved: dict[str, tuple[bool, tuple[str, str] | None]] = {}
    for key in keys:
        is_local = (
            loaded_config is not None
            and machine_identity.is_local_machine(key, loaded_config)
        )
        route = None if is_local else claimant.resolve_machine_ssh(key)
        pre_resolved[key] = (is_local, route)

    token = _PRE_RESOLVED_PROBES.set(pre_resolved)
    try:
        with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, _probe_one, key)
                for key in keys
            ]
            for fut in futures:
                matches.extend(fut.result())
    finally:
        _PRE_RESOLVED_PROBES.reset(token)
    return matches


def resolve_codename_cross_machine_unique(
    codename: str,
    *,
    project: str | None = None,
    timeout: float = REMOTE_TIMEOUT,
) -> RemoteCodenameMatch | None:
    """Like :func:`resolve_codename_cross_machine`, but resolves to exactly
    one match or ``None`` -- raising :class:`AmbiguousCodenameError` if more
    than one machine reports the same codename. The convenience entry point
    for callers (``resolve``/``embody``) that need a single answer.
    """
    matches = resolve_codename_cross_machine(codename, project=project, timeout=timeout)
    if not matches:
        return None
    if len(matches) > 1:
        raise AmbiguousCodenameError(codename, matches)
    return matches[0]
