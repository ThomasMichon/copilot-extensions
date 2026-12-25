"""Observe standalone Manager compatibility without dispatching an update."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .automatic_update_ownership import (
    _unique_object,
    read_update_ownership,
    validate_ownership_payload,
)
from .manager_selection import (
    ManagerSelection,
    read_manager_selection,
    require_same_selection,
)

ManagerProtocol = Literal["legacy", "guarded"]


class CommandOutcome(Protocol):
    @property
    def returncode(self) -> int: ...

    @property
    def stdout(self) -> str: ...

    @property
    def stderr(self) -> str: ...


class ProbeRunner(Protocol):
    def __call__(self, argv: list[str], *, timeout: int) -> CommandOutcome: ...


class ManagerCapabilityRefused(RuntimeError):
    """The observation is not positive evidence of a supported protocol."""


class OwnershipChanged(RuntimeError):
    """An explicit owner or disable superseded standalone observation."""


@dataclass(frozen=True)
class ManagerCapability:
    """A generation-bound observation, not an update or ownership grant."""

    selection: ManagerSelection
    mode: ManagerProtocol
    queued_automatic_ownership: bool = False


def _require_standalone(home: Path | None) -> None:
    ownership = read_update_ownership(home)
    if ownership.state == "refused":
        raise ManagerCapabilityRefused(ownership.detail)
    if ownership.state != "standalone":
        raise OwnershipChanged(ownership.detail + "; standalone capability observation superseded")


def _probe(
    selection: ManagerSelection,
    args: list[str],
    *,
    runner: ProbeRunner,
    home: Path | None,
) -> str:
    _require_standalone(home)
    require_same_selection(selection, home)
    result = runner([*selection.invocation, *args], timeout=60)
    require_same_selection(selection, home)
    _require_standalone(home)
    if result.returncode != 0 or result.stderr.strip():
        raise ManagerCapabilityRefused(
            f"read-only Manager probe {args!r} failed ({result.returncode}): "
            f"{result.stdout[:2048]}{result.stderr[:2048]}"
        )
    if len(result.stdout) > 65536:
        raise ManagerCapabilityRefused("read-only Manager probe exceeded its output bound")
    return result.stdout


def _command_rows(lines: list[str], name: str) -> list[str]:
    heading = re.compile(rf"^[ \t]*{re.escape(name)}(?:[ \t]|$)")
    return [line for line in lines if heading.match(line)]


def _help_protocol(text: str) -> ManagerProtocol:
    lines = text.splitlines()
    known_entry = (
        "A bare invocation reads current installation state without changing it." in lines
        or (
            "Bare interactive entry opens Worktrees for one ready project, or Setup / Doctor." in lines
            and "Redirected invocation prints installation status. Setup browsing never installs or adopts." in lines
        )
    )
    if (
        not lines
        or lines[0] != "usage: worktree-manager [--version] [--help] <command>"
        or "commands:" not in lines
        or not known_entry
    ):
        raise ManagerCapabilityRefused("Manager global --help is not a known read-only protocol")
    projects = _command_rows(lines, "--project")
    if len(projects) != 1 or not re.fullmatch(r"  --project NAME[ \t]+\S.*", projects[0]):
        raise ManagerCapabilityRefused("ambiguous Manager global --help entry: --project")
    for name in ("doctor", "setup", "self-install", "projects", "repos", "worktrees"):
        rows = _command_rows(lines, name)
        if len(rows) != 1 or not re.fullmatch(rf"  {re.escape(name)}[ \t]+\S.*", rows[0]):
            raise ManagerCapabilityRefused(f"ambiguous Manager global --help entry: {name}")
    update_rows = _command_rows(lines, "update")
    updates: list[str] = []
    for row in update_rows:
        match = re.fullmatch(r"  update[ \t]+(\S.*)", row)
        if match is None:
            raise ManagerCapabilityRefused("ambiguous Manager global --help entry: update")
        updates.append(match.group(1))
    single_update = len(update_rows) == 1 and bool(
        re.fullmatch(r"  update[ \t]{2,}[A-Za-z].*", update_rows[0])
    )
    durable_prefixes = (
        "[--wait|--detach|--supervised-debug]  ",
        "--request-status ID [--json]  ",
        "--recovery-status|--recover-after-restart [--json]  ",
        "--recover-for-repair [--json]  ",
    )
    known_durable = len(updates) in (3, 4) and all(
        update.startswith(prefix) for update, prefix in zip(updates, durable_prefixes)
    )
    if not single_update and not known_durable:
        raise ManagerCapabilityRefused("ambiguous Manager global --help entry: update")
    automatic = _command_rows(lines, "automatic-updates")
    if len(automatic) == 1 and re.fullmatch(r"  automatic-updates[ \t]+\S.*", automatic[0]):
        return "guarded"
    if automatic or "automatic-updates" in text:
        raise ManagerCapabilityRefused("ambiguous Manager automatic-update capability")
    return "legacy"


def _declared_names(value: object, field: str) -> set[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of nonempty strings")
    names: set[str] = set()
    for name in value:
        if not isinstance(name, str) or not name.strip() or any(ord(c) < 32 for c in name):
            raise ValueError(f"{field} must be a list of nonempty strings")
        names.add(name)
    return names


def negotiate_manager_capability(
    *,
    runner: ProbeRunner,
    home: Path | None = None,
) -> ManagerCapability:
    """Probe only known read-only forms; never fall back from a failed probe.

    The injected runner owns bounded process execution and output capture.
    No lock or lease is held: a later effect needs its owner's fresh admission.
    """
    _require_standalone(home)
    selection = read_manager_selection(home)
    version = _probe(selection, ["--version"], runner=runner, home=home)
    if version.strip() != f"worktree-manager {selection.version}":
        raise ManagerCapabilityRefused("Manager --version disagrees with the installed selection")
    mode = _help_protocol(_probe(selection, ["--help"], runner=runner, home=home))
    if mode == "legacy":
        return ManagerCapability(selection, mode)
    if not selection.retained_command:
        raise ManagerCapabilityRefused("guarded Manager requires an immutable retained runtime")
    text = _probe(
        selection,
        ["automatic-updates", "ownership", "--json"],
        runner=runner,
        home=home,
    )
    try:
        reply = json.loads(text, object_pairs_hook=_unique_object)
        required = {"schema", "version", "capabilities", "automatic_triggers", "root", "policy"}
        if not isinstance(reply, dict) or not required.issubset(reply):
            raise ValueError("ownership reply is missing versioned observation fields")
        if (
            reply["schema"] != "copilot-extensions.automatic-update-observation"
            or type(reply["version"]) is not int or reply["version"] != 1
        ):
            raise ValueError("unsupported automatic-update observation schema/version")
        supported = _declared_names(reply["capabilities"], "capabilities")
        if not {"ownership-v1", "automatic-trigger-receiver-v1"}.issubset(supported):
            raise ValueError("Manager does not declare the required automatic-update receiver")
        triggers = _declared_names(reply["automatic_triggers"], "automatic_triggers")
        if "legacy-agent-machines" not in triggers:
            raise ValueError("Manager does not declare the legacy fleet trigger")
        root = reply["root"]
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise ValueError("ownership root must be an absolute path")
        if Path(root) != selection.root:
            raise ValueError("ownership root disagrees with the installed standard root")
        owner = validate_ownership_payload(reply["policy"])
        if (
            owner != "disabled"
            or reply["policy"]["user_disabled"]
            or reply["policy"]["provenance"] != "default"
        ):
            raise ValueError("ownership reply disagrees with the absent local policy")
    except (ValueError, TypeError, OSError) as exc:
        raise ManagerCapabilityRefused(f"Manager ownership reply refused: {exc}") from exc
    return ManagerCapability(
        selection, mode,
        queued_automatic_ownership="queued-automatic-ownership/v1" in supported,
    )
