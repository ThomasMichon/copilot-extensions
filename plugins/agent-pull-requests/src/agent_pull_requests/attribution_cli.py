"""PR source-attribution parsing, fleet ownership sweep, and decoding CLI.

Preserves a-la-carte plugin independence by delegating sweep and decryption
operations across the explicit ``--worktrees-command`` process boundary rather
than importing ``agent_worktrees`` directly.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, TextIO
import unicodedata

from . import native_command
from .github_contract import validate_repo_slug
from .standalone_subscriptions import WatchRequest

SWEEP_SCHEMA = "copilot-extensions.repository-pr-sweep"
ATTR_SCHEMA = "agent-pull-requests.attribution-sweep"
_PEER_BATCH_SIZE = 8
_DEFAULT_FLEET_BATCHES = 4
_PROVIDER_AND_LOCAL_HEADROOM_SECONDS = 60.0
_DEFAULT_SWEEP_MAX_STDOUT_BYTES = 32 * 1024 * 1024

_MARKER_RE = re.compile(r"<!--\s*agent-worktrees:source\s+(?P<fields>.*?)\s*-->", re.DOTALL)
_FIELD_RE = re.compile(r"(\w+)=(\S+)")


def _escape_terminal(message: str) -> str:
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        else ch
        for ch in message
    )


def _print_human(message: str, *, file: TextIO | None = None) -> None:
    print(_escape_terminal(message), file=file)


def parse_source_markers(text: str) -> list[dict[str, Any]]:
    """Extract all standalone ``<!-- agent-worktrees:source ... -->`` markers from *text*."""
    markers: list[dict[str, Any]] = []
    for match in _MARKER_RE.finditer(text or ""):
        fields = dict(_FIELD_RE.findall(match.group("fields")))
        if not fields:
            continue
        entry: dict[str, Any] = {}
        if "workflow" in fields:
            entry["kind"] = "workflow"
            entry["workflow"] = fields["workflow"]
            if "run" in fields:
                entry["run"] = fields["run"]
        elif "codename" in fields:
            entry["kind"] = "codename"
            entry["codename"] = fields["codename"]
            if "root" in fields:
                entry["root"] = fields["root"]
            enc = fields.get("enc")
            entry["has_enc"] = bool(enc)
            if enc:
                entry["enc"] = enc
        elif "worktree" in fields:
            entry["kind"] = "raw"
            for key in ("worktree", "machine", "session", "head"):
                if key in fields:
                    entry[key] = fields[key]
        else:
            continue
        markers.append(entry)
    return markers


def _validate_command(value: str) -> str:
    if not value or any(ch in value for ch in "\0\r\n") or not Path(value).is_absolute():
        raise ValueError("--worktrees-command must be an absolute executable path")
    return value


def _resolve_best_owner(pr: dict[str, Any]) -> dict[str, Any] | None:
    """Select the highest-confidence ownership record for one swept PR.

    Precedence: decrypted-identity > unsettled-transitive-claim > local-git-worktree
    > local-git-ref > exact codename/session signals > tracked-candidate >
    workflow-automation. Ambiguous bare-codename candidates are never promoted.
    """
    decrypted = pr.get("decrypted_owner")
    if isinstance(decrypted, dict) and decrypted.get("worktree_id"):
        return {
            "source": "decrypted-identity",
            "machine": str(decrypted.get("machine") or ""),
            "project": str(decrypted.get("project") or ""),
            "worktree_id": str(decrypted.get("worktree_id") or ""),
            "session": str(decrypted.get("session") or ""),
            "origin": decrypted.get("origin"),
        }
    claimants = pr.get("claimants")
    if isinstance(claimants, list) and claimants:
        first = claimants[0]
        return {
            "source": "unsettled-transitive-claim",
            "machine": str(first.get("machine") or first.get("cell") or ""),
            "cell": str(first.get("cell") or ""),
            "project": str(first.get("project") or ""),
            "worktree_id": str(first.get("worktree_id") or ""),
        }
    signals = pr.get("signals")
    workflow_signal: dict[str, Any] | None = None
    if isinstance(signals, list) and signals:
        rank = {
            "decrypted-identity": 0,
            "raw-source-marker": 1,
            "local-git-worktree": 2,
            "local-git-ref": 3,
            "codename-exact": 4,
            "codename-branch-hex": 5,
            "codename-session": 6,
            "root-codename-exact": 7,
            "session-binding": 8,
        }
        non_workflow: list[dict[str, Any]] = []
        for s in signals:
            if not isinstance(s, dict):
                continue
            if s.get("evidence") == "workflow-automation":
                if workflow_signal is None:
                    workflow_signal = s
            else:
                non_workflow.append(s)
        ordered = sorted(
            non_workflow,
            key=lambda s: rank.get(str(s.get("evidence") or ""), 99),
        )
        if ordered:
            top = ordered[0]
            return {
                "source": str(top.get("evidence") or "signal"),
                "machine": str(top.get("machine") or top.get("cell") or ""),
                "cell": str(top.get("cell") or ""),
                "project": str(top.get("project") or ""),
                "worktree_id": str(top.get("worktree_id") or top.get("path") or ""),
            }
    candidates = pr.get("candidates")
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        return {
            "source": "tracked-candidate",
            "machine": str(first.get("machine") or first.get("cell") or ""),
            "cell": str(first.get("cell") or ""),
            "project": str(first.get("project") or ""),
            "worktree_id": str(first.get("worktree_id") or ""),
        }
    if workflow_signal is not None:
        return {
            "source": "workflow-automation",
            "machine": "",
            "cell": "",
            "project": "",
            "worktree_id": str(workflow_signal.get("workflow") or ""),
        }
    return None


def summarize_sweep(
    sweep: dict[str, Any], *, owner_machine: str | None = None, unattributed_only: bool = False,
) -> dict[str, Any]:
    """Build a normalized attribution-ownership view over a ``pr-sweep`` JSON payload."""
    if (
        not isinstance(sweep, dict)
        or sweep.get("schema") != SWEEP_SCHEMA
        or sweep.get("version") != 1
    ):
        raise ValueError("Selected worktrees peer did not return a valid pr-sweep v1 payload")
    if sweep.get("error"):
        raise ValueError(str(sweep["error"]))
    raw_prs = sweep.get("prs")
    if raw_prs is None:
        return {
            "schema": ATTR_SCHEMA,
            "version": 1,
            "repo": sweep.get("repo"),
            "complete": False,
            "provider": sweep.get("provider"),
            "prs": None,
            "summary": sweep.get("summary"),
        }
    legacy_peer_signals_unavailable = bool(raw_prs) and any(
        not isinstance(pr, dict) or "signals" not in pr or "attributed" not in pr
        for pr in raw_prs
    )
    items: list[dict[str, Any]] = []
    author_filter = (sweep.get("summary") or {}).get("author_filter")
    for pr in raw_prs:
        if author_filter and str(pr.get("author") or "").casefold() != str(author_filter).casefold():
            continue
        owner = _resolve_best_owner(pr)
        attributed = owner is not None
        if unattributed_only and attributed:
            continue
        if owner_machine:
            target = owner_machine.casefold()
            owner_m = str((owner or {}).get("machine") or "").casefold()
            owner_c = str((owner or {}).get("cell") or "").casefold()
            if target != owner_m and not owner_c.startswith(target + "/"):
                continue
        items.append({
            "number": pr.get("number"),
            "url": pr.get("url"),
            "title": pr.get("title"),
            "author": pr.get("author"),
            "head_ref": pr.get("head_ref"),
            "head_sha": pr.get("head_sha"),
            "source_attribution": pr.get("source_attribution"),
            "attributed": attributed,
            "resolved_owner": owner,
            "ambiguous_matches": pr.get("ambiguous_matches") or [],
        })
    complete = bool(sweep.get("complete")) and not legacy_peer_signals_unavailable
    return {
        "schema": ATTR_SCHEMA,
        "version": 1,
        "repo": sweep.get("repo"),
        "complete": complete,
        "legacy_peer_signals_unavailable": legacy_peer_signals_unavailable,
        "provider": sweep.get("provider"),
        "cells": [
            {"cell": c.get("cell"), "status": c.get("status")}
            for c in sweep.get("cells") or [] if isinstance(c, dict)
        ],
        "prs": items,
        "summary": {
            "matched_count": len(items),
            "attributed_count": sum(1 for i in items if i["attributed"]),
            "unattributed_count": sum(1 for i in items if not i["attributed"]),
            "author_filter": author_filter,
            "owner_machine_filter": owner_machine,
            "unattributed_only": unattributed_only,
        },
    }


def _overall_sweep_timeout(
    per_cell_timeout: float,
    *,
    fleet: bool,
    commands_path: Path | None,
    include: Sequence[str],
    exclude: Sequence[str],
    overall_timeout: float | None,
) -> float:
    """Compute overall wrapper deadline covering provider/local reads and queued remote batches."""
    if overall_timeout is not None:
        return overall_timeout
    if not fleet:
        return per_cell_timeout + _PROVIDER_AND_LOCAL_HEADROOM_SECONDS
    batches = _DEFAULT_FLEET_BATCHES
    excluded = set(exclude)
    included = set(include)
    if commands_path is not None:
        try:
            loaded = json.loads(commands_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            selected = [
                cell for cell in loaded
                if isinstance(cell, str)
                and cell not in excluded
                and (not included or cell in included)
            ]
            batches = max(1, math.ceil(len(selected) / _PEER_BATCH_SIZE))
    elif included:
        selected_count = len(included - excluded)
        batches = max(1, math.ceil(selected_count / _PEER_BATCH_SIZE))
    return batches * per_cell_timeout + _PROVIDER_AND_LOCAL_HEADROOM_SECONDS


def _run_peer(
    argv: list[str], *, timeout: float, max_stdout_bytes: int = 1_048_576,
) -> subprocess.CompletedProcess[str]:
    return native_command.run_observation_command(
        argv, timeout=timeout, max_stdout_bytes=max_stdout_bytes,
    )


def _cmd_parse(args: argparse.Namespace) -> int:
    text = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.text or "")
    markers = parse_source_markers(text)
    result: dict[str, Any] = {
        "version": 1,
        "count": len(markers),
        "latest": markers[-1] if markers else None,
        "markers": markers,
    }
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if not markers:
            _print_human("No source-attribution markers found.")
        else:
            latest = markers[-1]
            _print_human(f"Found {len(markers)} marker(s); latest kind={latest['kind']}: {latest}")
    return 0


def _emit_sweep_error(message: str, *, as_json: bool, unsupported: bool = False) -> int:
    if as_json:
        payload: dict[str, Any] = {"schema": ATTR_SCHEMA, "version": 1, "error": message}
        if unsupported:
            payload["unsupported"] = True
        print(json.dumps(payload))
    else:
        _print_human(f"attribution sweep: {message}", file=sys.stderr)
    return 2 if unsupported else 1


def _resolve_peer_prefix(args: argparse.Namespace) -> list[str]:
    """Use the managed installation's same-cell peer prefix when present; fall back to --worktrees-command."""
    factory = getattr(args, "prefix_factory", None)
    if callable(factory):
        managed = factory()
        if managed is not None:
            return list(managed)
    return [_validate_command(args.worktrees_command)]


def _cmd_sweep(args: argparse.Namespace) -> int:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        _print_human("attribution sweep: --timeout must be finite and positive", file=sys.stderr)
        return 2
    if args.overall_timeout is not None and (
        not math.isfinite(args.overall_timeout) or args.overall_timeout <= 0
    ):
        _print_human("attribution sweep: --overall-timeout must be finite and positive", file=sys.stderr)
        return 2
    max_output_bytes = getattr(args, "max_output_bytes", _DEFAULT_SWEEP_MAX_STDOUT_BYTES)
    if not isinstance(max_output_bytes, int) or isinstance(max_output_bytes, bool) or max_output_bytes <= 0:
        _print_human("attribution sweep: --max-output-bytes must be a positive integer", file=sys.stderr)
        return 2
    try:
        prefix = _resolve_peer_prefix(args)
    except ValueError as exc:
        _print_human(f"attribution sweep: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        return _emit_sweep_error(str(exc), as_json=args.json)
    peer_argv = [*prefix, "pr-sweep", args.repo, "--json", "--timeout", str(args.timeout)]
    if args.fleet:
        peer_argv.append("--fleet")
    if args.commands:
        peer_argv.extend(["--commands", str(args.commands)])
    for cell in args.include or ():
        peer_argv.extend(["--include", cell])
    for cell in args.exclude or ():
        peer_argv.extend(["--exclude", cell])
    if args.author:
        peer_argv.extend(["--author", args.author])
    if args.match_patch_id:
        peer_argv.append("--match-patch-id")

    overall_budget = _overall_sweep_timeout(
        args.timeout,
        fleet=bool(args.fleet),
        commands_path=args.commands,
        include=args.include or (),
        exclude=args.exclude or (),
        overall_timeout=args.overall_timeout,
    )
    try:
        proc = _run_peer(peer_argv, timeout=overall_budget, max_stdout_bytes=max_output_bytes)
    except subprocess.TimeoutExpired:
        return _emit_sweep_error("selected worktrees pr-sweep timed out", as_json=args.json)
    except (
        native_command.NativeCommandNotStarted,
        native_command.NativeCommandUnavailable,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        return _emit_sweep_error(f"failed to launch selected worktrees command: {exc}", as_json=args.json)

    if args.match_patch_id and proc.returncode == 2 and "--match-patch-id" in (proc.stderr or ""):
        return _emit_sweep_error(
            "selected worktrees runtime does not support --match-patch-id",
            as_json=args.json,
            unsupported=True,
        )
    if not proc.stdout.strip():
        detail = proc.stderr.strip() or f"worktrees pr-sweep exited {proc.returncode}"
        return _emit_sweep_error(detail, as_json=args.json)
    try:
        raw = json.loads(proc.stdout.lstrip("\ufeff"))
        summary = summarize_sweep(
            raw, owner_machine=args.owner_machine, unattributed_only=args.unattributed_only,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        return _emit_sweep_error(str(exc), as_json=args.json)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        s = summary["summary"] or {}
        _print_human(
            f"{summary['repo']}: {s.get('attributed_count', 0)}/{s.get('matched_count', 0)} "
            f"attributed ({'complete' if summary['complete'] else 'partial'})"
        )
        if summary.get("legacy_peer_signals_unavailable"):
            _print_human(
                "  Note: selected worktrees peer returned legacy claim-only data without multi-signal attribution."
            )
        for item in summary["prs"] or []:
            owner = item["resolved_owner"]
            if owner:
                who = f"{owner.get('machine') or owner.get('cell') or '?'}/{owner.get('worktree_id') or '?'}"
                _print_human(f"  #{item['number']} [{owner['source']}] {who} :: {item['title']}")
            else:
                amb_n = len(item.get("ambiguous_matches") or [])
                extra = f" ({amb_n} ambiguous bare-codename candidate(s))" if amb_n else ""
                _print_human(f"  #{item['number']} [UNATTRIBUTED]{extra} :: {item['title']}")
    return 0 if summary["complete"] else 1


def _emit_decode_error(message: str, *, as_json: bool, unsupported: bool = False) -> int:
    if as_json:
        payload: dict[str, Any] = {"version": 1, "error": message}
        if unsupported:
            payload["unsupported"] = True
        print(json.dumps(payload), file=sys.stderr)
    else:
        _print_human(f"attribution decode: {message}", file=sys.stderr)
    return 2 if unsupported else 1


def _cmd_decode(args: argparse.Namespace) -> int:
    try:
        prefix = _resolve_peer_prefix(args)
    except ValueError as exc:
        _print_human(f"attribution decode: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        return _emit_decode_error(str(exc), as_json=args.json)
    try:
        proc = _run_peer([*prefix, "identity-github", "decode", args.token, "--json"], timeout=30.0)
    except subprocess.TimeoutExpired:
        return _emit_decode_error("selected worktrees decode timed out", as_json=args.json)
    except (
        native_command.NativeCommandNotStarted,
        native_command.NativeCommandUnavailable,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        return _emit_decode_error(f"failed to launch selected worktrees command: {exc}", as_json=args.json)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"decode exited {proc.returncode}"
        lower = detail.lower()
        unsupported = proc.returncode == 2 and (
            "invalid choice" in lower or "unrecognized" in lower or "unknown command" in lower
        )
        if unsupported:
            return _emit_decode_error(
                "selected worktrees runtime does not support 'identity-github decode'",
                as_json=args.json,
                unsupported=True,
            )
        return _emit_decode_error(detail, as_json=args.json)
    print(proc.stdout.strip())
    return 0


def add_parser(
    subparsers: Any,
    *,
    prefix_factory: Callable[[], list[str] | None] | None = None,
    watch_request: WatchRequest | None = None,
    state_root_resolver: Callable[[], Path] | None = None,
) -> None:
    parser = subparsers.add_parser(
        "attribution",
        help="Parse, sweep, and decode PR source-attribution ownership metadata",
    )
    sub = parser.add_subparsers(dest="attribution_command", required=True)

    parse_p = sub.add_parser("parse", help="Extract agent-worktrees source markers from text or file")
    src = parse_p.add_mutually_exclusive_group(required=True)
    src.add_argument("--text", help="Inline PR body or comment text")
    src.add_argument("--body-file", type=Path, help="UTF-8 file containing PR body or comment text")
    parse_p.add_argument("--json", action="store_true")
    parse_p.set_defaults(handler=_cmd_parse)

    sweep_p = sub.add_parser("sweep", help="Sweep open PRs and resolve fleet ownership via worktrees pr-sweep")
    sweep_p.add_argument("--repo", required=True, type=validate_repo_slug)
    sweep_p.add_argument("--worktrees-command", required=True, help="Absolute attributable agent-worktrees command")
    sweep_p.add_argument("--fleet", action="store_true")
    sweep_p.add_argument("--commands", type=Path)
    sweep_p.add_argument("--include", action="append", default=[])
    sweep_p.add_argument("--exclude", action="append", default=[])
    sweep_p.add_argument("--author")
    sweep_p.add_argument("--owner-machine", help="Filter output to PRs owned by this machine")
    sweep_p.add_argument("--unattributed-only", action="store_true")
    sweep_p.add_argument("--match-patch-id", action="store_true")
    sweep_p.add_argument("--timeout", type=float, default=120.0, help="Per-cell remote probe timeout in seconds")
    sweep_p.add_argument(
        "--overall-timeout", type=float, default=None,
        help="Overall wrapper timeout budget in seconds (defaults to batch-scaled budget for --fleet)",
    )
    sweep_p.add_argument(
        "--max-output-bytes", type=int, default=_DEFAULT_SWEEP_MAX_STDOUT_BYTES,
        help="Maximum stdout bytes captured from worktrees pr-sweep (default: 32 MiB)",
    )
    sweep_p.add_argument("--json", action="store_true")
    sweep_p.set_defaults(handler=_cmd_sweep, prefix_factory=prefix_factory)

    decode_p = sub.add_parser("decode", help="Decrypt an enc= token or source-attribution marker via worktrees")
    decode_p.add_argument("token")
    decode_p.add_argument("--worktrees-command", required=True, help="Absolute attributable agent-worktrees command")
    decode_p.add_argument("--json", action="store_true")
    decode_p.set_defaults(handler=_cmd_decode, prefix_factory=prefix_factory)

    from .attribution_recovery import add_parser as add_recovery_parser

    add_recovery_parser(
        sub, prefix_factory=prefix_factory, watch_request=watch_request, state_root_resolver=state_root_resolver,
    )
