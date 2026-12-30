"""Canonical enforcement for an explicitly selected portable receiving owner."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import shlex
import zipfile
from typing import cast

from . import AgentHostingError, RepositoryAgentPolicy, require_agent_hosting


def receiving_marketplace(context: str) -> str:
    """Decode peer-selected scope; this declaration grants no execution authority."""
    try:
        selected = json.loads(context)
    except (TypeError, ValueError) as exc:
        raise AgentHostingError("Invalid Bridge receiving policy context") from exc
    if (
        not isinstance(selected, dict)
        or selected.get("schema") != "agent-bridge.receiving-policy"
        or type(selected.get("version")) is not int or selected["version"] != 1
        or not isinstance(selected.get("marketplaceId"), str)
    ):
        raise AgentHostingError("Unsupported Bridge receiving policy context")
    return cast(str, selected["marketplaceId"])


def require_receiving_policy(
    cwd: str | os.PathLike[str] | None, context: str, *, operation: str = "launch",
) -> RepositoryAgentPolicy:
    """Read the actual checkout using the selected owner's canonical evaluator."""
    if not cwd:
        raise AgentHostingError("Repository hosting receiver requires an actual execution directory")
    return require_agent_hosting(
        cwd, marketplace_id=receiving_marketplace(context), operation=operation,
    )


def build_receiving_policy_archive() -> tuple[str, bytes]:
    """Reuse the legacy archive's source/license closure with an explicit receiver."""
    from .guest_probe import build_guest_policy_probe

    _reader, payload = build_guest_policy_probe()
    stream = io.BytesIO(payload)
    with zipfile.ZipFile(stream, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(Path(__file__), "repository_policy/receiving.py")
    reader = Path(__file__).with_name("_receiving_reader.py").read_text(encoding="utf-8")
    return reader, stream.getvalue()


def build_receiving_policy_check(
    workspace: str,
    context: str,
    operation: str = "launch",
    *,
    text_transport: bool = False,
    allow_shell_snapshot: bool = False,
) -> tuple[str, bytes]:
    """Return one isolated receiving command and its bounded stdin payload."""
    if not isinstance(workspace, str) or not workspace.startswith("/") or "\0" in workspace:
        raise AgentHostingError("Repository hosting requires an absolute guest execution checkout")
    receiving_marketplace(context)
    reader, payload = build_receiving_policy_archive()
    encoding = "base64" if text_transport else "zip"
    if text_transport:
        payload = base64.b64encode(payload)
    py_cmd = (
        f"python3 -I -S -c {shlex.quote(reader)} "
        + " ".join(shlex.quote(value) for value in (workspace, context, operation, encoding))
    )
    if not allow_shell_snapshot:
        return f"cd -- {shlex.quote(workspace)} && {py_cmd}", payload
    from .receiving_snapshot import build_receiving_policy_snapshot_command

    snapshot_cmd = build_receiving_policy_snapshot_command(workspace, context, drain_stdin=True)
    command = (
        f"cd -- {shlex.quote(workspace)} && "
        "if command -v python3 >/dev/null 2>&1 "
        "&& python3 -I -S -c '' </dev/null >/dev/null 2>&1; then "
        f"{py_cmd}; "
        f"else {snapshot_cmd}; fi"
    )
    return command, payload


def resolve_receiving_policy_output(
    output: str,
    context: str,
    *,
    operation: str = "launch",
) -> dict[str, object]:
    """Validate Python-receiver JSON or evaluate a Python-free shell snapshot on the host."""
    from .receiving_snapshot import resolve_receiving_policy_output as _resolve

    return _resolve(output, context, operation=operation)


def summarize_receiving_policy_error(output: str, error: str, rc: int) -> str:
    """Return a bounded, content-free diagnostic without exposing partial snapshot payloads."""
    from .receiving_snapshot import summarize_receiving_policy_error as _summarize

    return _summarize(output, error, rc)
