"""Python-free POSIX shell snapshot collector and host-side canonical evaluator (#17851).

When a slim Linux container guest does not ship ``python3``, the host collects
only the resolved checkout root and at most two bounded regular policy YAML
files (canonical/legacy base plus optional selected marketplace overlay) over
pure ASCII framing, then evaluates them on the host with the exact canonical
``repository_policy`` parser and merge logic.

Security contract:
- Read-only in the guest: zero writes, zero temp files, zero package installs.
- Bounded reads: each policy file is capped at ``MAX_POLICY_FILE_BYTES`` (256 KiB)
  with a single bounded ``dd`` read and host-side decoded-size enforcement.
- Symlink confinement: any symlink in a checked policy path or intermediate
  directory component fails closed so arbitrary guest files outside the
  checkout can never be streamed back to the host.
- Error diagnostics never echo raw policy file contents.
"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import PurePosixPath
import shlex
from typing import cast

from . import (
    POLICY_VERSION,
    AgentHostingDenied,
    AgentHostingError,
    RepositoryPolicyError,
    _BASES,
    _CONFIG,
    _MARKETPLACE,
    _evaluate_policy_values,
    _parse_policy_text,
    validate_hosting_result,
)
from .receiving import receiving_marketplace

SNAPSHOT_HEADER = "REPOSITORY_POLICY_SNAPSHOT_V1"
MAX_POLICY_FILE_BYTES = 262_144
# Two 256 KiB policy files under `od -An -v -tx1` (3 ASCII bytes/byte) take ~1.5 MiB plus framing.
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
# 65 * 4096 = 266,240 bytes (> MAX_POLICY_FILE_BYTES so concurrent growth is caught host-side).
_DD_BLOCK_SIZE = 4096
_DD_BLOCK_COUNT = 65

_BASE_REL_PATHS: tuple[str, ...] = tuple(path.as_posix() for path in _BASES)
_CONFIG_REL = _CONFIG.as_posix()


def _overlay_rel_path(marketplace_id: str) -> str | None:
    if not marketplace_id:
        return None
    if not _MARKETPLACE.fullmatch(marketplace_id):
        raise RepositoryPolicyError("Repository policy requires a valid marketplace identity")
    return f"{_CONFIG_REL}/marketplaces/{marketplace_id}/config.yaml"


def _parent_prefixes(rel_path: str) -> tuple[str, ...]:
    parts = PurePosixPath(rel_path).parts[:-1]
    prefixes: list[str] = []
    for idx in range(len(parts)):
        prefixes.append("/".join(parts[: idx + 1]))
    return tuple(prefixes)


def build_receiving_policy_snapshot_command(
    workspace: str,
    context: str,
    *,
    drain_stdin: bool = False,
) -> str:
    """Return a pure POSIX ``sh`` command emitting a bounded ASCII policy snapshot."""
    if not isinstance(workspace, str) or not workspace.startswith("/") or "\0" in workspace:
        raise AgentHostingError("Repository hosting requires an absolute guest execution checkout")
    marketplace_id = receiving_marketplace(context)
    overlay_rel = _overlay_rel_path(marketplace_id)

    lines: list[str] = [
        "(",
        "LC_ALL=C; export LC_ALL",
    ]
    if drain_stdin:
        lines.append("[ ! -t 0 ] && cat >/dev/null 2>&1 || true")
    lines.extend([
        "if command -v base64 >/dev/null 2>&1; then _rp_enc=base64",
        "elif command -v od >/dev/null 2>&1; then _rp_enc=hex",
        "else printf 'ERR no_encoder\\n' >&2; exit 3; fi",
        "_rp_encode() { if [ \"$_rp_enc\" = base64 ]; then base64; else od -An -v -tx1; fi; }",
        f"cd -P -- {shlex.quote(workspace)} 2>/dev/null || {{ printf 'ERR workspace_invalid\\n' >&2; exit 3; }}",
        "_rp_nl='\n'",
        "_rp_sx=$(pwd -P; printf x) || { printf 'ERR workspace_invalid\\n' >&2; exit 3; }",
        "_rp_start=${_rp_sx%x}; _rp_start=${_rp_start%\"$_rp_nl\"}",
        "_rp_dir=\"$_rp_start\"; _rp_root=\"$_rp_start\"",
        "while :; do",
        "  [ -x \"$_rp_dir\" ] || { printf 'ERR inspect_denied .git\\n' >&2; exit 3; }",
        "  if [ -e \"$_rp_dir/.git\" ] || [ -L \"$_rp_dir/.git\" ]; then _rp_root=\"$_rp_dir\"; break; fi",
        "  [ \"$_rp_dir\" = / ] && break",
        "  _rp_parent=${_rp_dir%/*}; [ -n \"$_rp_parent\" ] || _rp_parent=/",
        "  [ \"$_rp_parent\" = \"$_rp_dir\" ] && break",
        "  _rp_dir=\"$_rp_parent\"",
        "done",
        "_rp_check_dir() {",
        "  _rp_d=\"$_rp_root/$1\"; _rp_rel=$2",
        "  [ -L \"$_rp_d\" ] && { printf 'ERR symlink_unsupported %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  if [ -d \"$_rp_d\" ]; then",
        "    [ -x \"$_rp_d\" ] || { printf 'ERR inspect_denied %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "    return 0",
        "  fi",
        "  [ -e \"$_rp_d\" ] && { printf 'ERR inspect_not_dir %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  return 1",
        "}",
        "_rp_emit_file() {",
        "  _rp_rel=$1; _rp_f=\"$_rp_root/$_rp_rel\"",
        "  [ -L \"$_rp_f\" ] && { printf 'ERR symlink_unsupported %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  [ -e \"$_rp_f\" ] || return 1",
        "  [ -f \"$_rp_f\" ] && [ ! -d \"$_rp_f\" ] && [ -r \"$_rp_f\" ] || { printf 'ERR unreadable %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  _rp_sz=$(wc -c < \"$_rp_f\" 2>/dev/null) || { printf 'ERR unreadable %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  _rp_sz=$(printf '%s' \"$_rp_sz\" | tr -d ' \\t\\r\\n')",
        "  case \"$_rp_sz\" in ''|*[!0-9]*) printf 'ERR unreadable %s\\n' \"$_rp_rel\" >&2; exit 3 ;; esac",
        f"  [ \"$_rp_sz\" -le {MAX_POLICY_FILE_BYTES} ] || {{ printf 'ERR too_large %s\\n' \"$_rp_rel\" >&2; exit 3; }}",
        "  printf 'FILE_BEGIN %s\\n' \"$_rp_rel\"",
        "  exec 3>&1",
        f"  _rp_dd_rc=$( {{ {{ dd bs={_DD_BLOCK_SIZE} count={_DD_BLOCK_COUNT} < \"$_rp_f\" 2>/dev/null; printf '%s' $? >&4; }} | _rp_encode >&3; }} 4>&1 )",
        "  _rp_enc_rc=$?",
        "  exec 3>&-",
        "  [ \"$_rp_dd_rc\" = 0 ] && [ \"$_rp_enc_rc\" -eq 0 ] || { printf 'ERR read_failed %s\\n' \"$_rp_rel\" >&2; exit 3; }",
        "  printf '\\nFILE_END %s\\n' \"$_rp_rel\"",
        "  return 0",
        "}",
        f"printf '{SNAPSHOT_HEADER}\\nENC %s\\nROOT_BEGIN\\n' \"$_rp_enc\"",
        "printf '%s' \"$_rp_root\" | _rp_encode || { printf 'ERR encode_failed\\n' >&2; exit 3; }",
        "printf '\\nROOT_END\\n'",
        "_rp_base_found=0",
    ])

    for rel in _BASE_REL_PATHS:
        parents = _parent_prefixes(rel)
        q_rel = shlex.quote(rel)
        checks = " && ".join(f"_rp_check_dir {shlex.quote(p)} {q_rel}" for p in parents)
        if checks:
            lines.append(
                f"if [ \"$_rp_base_found\" -eq 0 ] && {checks} && _rp_emit_file {q_rel}; then _rp_base_found=1; fi"
            )
        else:
            lines.append(
                f"if [ \"$_rp_base_found\" -eq 0 ] && _rp_emit_file {q_rel}; then _rp_base_found=1; fi"
            )

    if overlay_rel is not None:
        q_ov = shlex.quote(overlay_rel)
        ov_checks = " && ".join(
            f"_rp_check_dir {shlex.quote(p)} {q_ov}" for p in _parent_prefixes(overlay_rel)
        )
        lines.append(f"if {ov_checks}; then _rp_emit_file {q_ov} || true; fi")

    lines.extend([
        "printf 'END\\n'",
        ")",
    ])
    return "\n".join(lines)


def _decode_payload(chunks: list[str], encoding: str, *, label: str) -> bytes:
    compact = "".join(chunks)
    compact = "".join(compact.split())
    try:
        if encoding == "base64":
            return base64.b64decode(compact.encode("ascii"), validate=True)
        if encoding == "hex":
            return bytes.fromhex(compact)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise RepositoryPolicyError(f"Malformed snapshot payload for {label}") from exc
    raise RepositoryPolicyError(f"Unsupported snapshot encoding: {encoding!r}")


def _parse_snapshot(
    snapshot: str, *, allowed_bases: set[str], allowed_overlay: str | None,
) -> tuple[str, list[tuple[str, bytes]]]:
    if not isinstance(snapshot, str):
        raise RepositoryPolicyError("Repository policy snapshot must be text")
    if len(snapshot.encode("utf-8", errors="replace")) > MAX_SNAPSHOT_BYTES:
        raise RepositoryPolicyError("Repository policy snapshot exceeds transport limit")
    raw_lines = snapshot.replace("\r\n", "\n").split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    if not raw_lines or raw_lines[0] != SNAPSHOT_HEADER:
        raise RepositoryPolicyError("Invalid repository policy snapshot header")

    idx = 1
    if idx >= len(raw_lines) or not raw_lines[idx].startswith("ENC "):
        raise RepositoryPolicyError("Repository policy snapshot missing encoding header")
    encoding = raw_lines[idx][4:].strip()
    if encoding not in {"base64", "hex"}:
        raise RepositoryPolicyError("Unsupported repository policy snapshot encoding")
    idx += 1

    if idx >= len(raw_lines) or raw_lines[idx] != "ROOT_BEGIN":
        raise RepositoryPolicyError("Repository policy snapshot missing root block")
    idx += 1
    root_chunks: list[str] = []
    while idx < len(raw_lines) and raw_lines[idx] != "ROOT_END":
        root_chunks.append(raw_lines[idx])
        idx += 1
    if idx >= len(raw_lines) or raw_lines[idx] != "ROOT_END":
        raise RepositoryPolicyError("Repository policy snapshot has unterminated root block")
    idx += 1

    root_bytes = _decode_payload(root_chunks, encoding, label="repository root")
    try:
        root = root_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RepositoryPolicyError("Repository root path is not valid UTF-8") from exc
    if not root.startswith("/") or "\0" in root:
        raise RepositoryPolicyError("Repository root path must be an absolute POSIX path")

    files: list[tuple[str, bytes]] = []
    seen_base = False
    seen_overlay = False
    seen_rels: set[str] = set()
    ended = False
    while idx < len(raw_lines):
        line = raw_lines[idx]
        idx += 1
        if line == "END":
            ended = True
            break
        if not line.startswith("FILE_BEGIN "):
            raise RepositoryPolicyError("Unexpected record in repository policy snapshot")
        rel = line[len("FILE_BEGIN "):]
        if rel in seen_rels:
            raise RepositoryPolicyError(f"Duplicate policy file in snapshot: {rel}")
        if rel in allowed_bases:
            if seen_base:
                raise RepositoryPolicyError("Repository policy snapshot returned multiple base files")
            seen_base = True
        elif allowed_overlay is not None and rel == allowed_overlay:
            if seen_overlay:
                raise RepositoryPolicyError("Repository policy snapshot returned duplicate overlay")
            seen_overlay = True
        else:
            raise RepositoryPolicyError(f"Unexpected policy source in snapshot: {rel}")
        seen_rels.add(rel)

        file_chunks: list[str] = []
        end_marker = f"FILE_END {rel}"
        while idx < len(raw_lines) and raw_lines[idx] != end_marker:
            file_chunks.append(raw_lines[idx])
            idx += 1
        if idx >= len(raw_lines) or raw_lines[idx] != end_marker:
            raise RepositoryPolicyError(f"Unterminated policy file record in snapshot: {rel}")
        idx += 1

        data = _decode_payload(file_chunks, encoding, label=rel)
        if len(data) > MAX_POLICY_FILE_BYTES:
            raise RepositoryPolicyError(
                f"Repository policy {rel} exceeds {MAX_POLICY_FILE_BYTES} byte limit"
            )
        files.append((rel, data))

    if not ended or idx != len(raw_lines):
        raise RepositoryPolicyError("Repository policy snapshot is truncated or has trailing data")
    return root, files


def evaluate_receiving_policy_snapshot(
    snapshot: str,
    context: str,
    *,
    operation: str = "launch",
) -> dict[str, object]:
    """Evaluate a guest POSIX shell snapshot using canonical ``repository_policy`` rules."""
    marketplace_id = receiving_marketplace(context)
    overlay_rel = _overlay_rel_path(marketplace_id)
    try:
        root, files = _parse_snapshot(
            snapshot,
            allowed_bases=set(_BASE_REL_PATHS),
            allowed_overlay=overlay_rel,
        )
        root_posix = PurePosixPath(root)
        values: list[tuple[str, bool | None]] = []
        sources: list[str] = []
        for rel, data in files:
            source_path = str(root_posix / rel)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RepositoryPolicyError(
                    f"Cannot read repository policy {source_path}: invalid UTF-8"
                ) from exc
            values.append((source_path, _parse_policy_text(text, source_path)))
            sources.append(source_path)
    except RepositoryPolicyError as exc:
        raise RepositoryPolicyError(
            f"Cannot admit managed agent {operation}: {exc}. Repair the repository policy "
            "or use an eligible external harness for source-only work."
        ) from exc

    effective, denied = _evaluate_policy_values(values)
    if effective is False:
        denied_sources = ", ".join(denied)
        raise AgentHostingDenied(
            f"Managed agent {operation} refused: expose_agent: false in {denied_sources}. "
            "Use an eligible external harness for source-only work; allocation, inspection "
            "and contribution operations remain available."
        )

    answer: dict[str, object] = {
        "version": POLICY_VERSION,
        "repository": root,
        "expose_agent": effective,
        "sources": sources,
        "denied_by": [],
        "allowed": True,
    }
    validate_hosting_result(answer)
    return answer


def summarize_receiving_policy_error(output: str, error: str, rc: int) -> str:
    """Return a bounded, content-free error summary that never echoes snapshot file payloads."""
    cleaned_err = (error or "").strip()
    if cleaned_err and SNAPSHOT_HEADER not in cleaned_err:
        return cleaned_err[:256]
    cleaned_out = (output or "").strip()
    if SNAPSHOT_HEADER in cleaned_out or SNAPSHOT_HEADER in cleaned_err:
        for stream in (cleaned_err, cleaned_out):
            for line in reversed(stream.replace("\r\n", "\n").splitlines()):
                stripped = line.strip()
                if stripped.startswith("ERR "):
                    return stripped[:256]
        return f"receiving policy snapshot collection failed (exit {rc})"
    return cleaned_out[:256] if cleaned_out else f"exit {rc}"


def resolve_receiving_policy_output(
    output: str,
    context: str,
    *,
    operation: str = "launch",
) -> dict[str, object]:
    """Resolve either Python-receiver JSON or a Python-free shell snapshot into a v1 answer."""
    if isinstance(output, str) and (
        output.startswith(f"{SNAPSHOT_HEADER}\n")
        or output.startswith(f"{SNAPSHOT_HEADER}\r\n")
    ):
        return evaluate_receiving_policy_snapshot(output, context, operation=operation)
    try:
        payload = json.loads(output)
    except (TypeError, ValueError) as exc:
        raise AgentHostingError("Guest repository hosting returned invalid policy JSON") from exc
    validate_hosting_result(payload)
    return cast(dict[str, object], payload)
