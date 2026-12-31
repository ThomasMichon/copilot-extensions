"""Durable PR-primary association and cross-repo claim view via the Worktrees owner."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import copy
import json
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from agent_procutil.owned_process import OwnedCleanupError

from .native_author import claimant_run_kwargs
from .native_command import NativeCommandUnavailable, run_observation_command
from .watch_provider import NATIVE_SNAPSHOT_TIMEOUT, command_path, fetch_snapshot

SCHEMA = "agent-pull-requests.pr-associations"
COMPANION_CONTRACT = "companion-pr-observations-v1"
WORKTREES_ASSOCIATIONS_SCHEMA = "agent-worktrees.pr-associations"
SNAPSHOT_SCHEMA = "agent-worktrees.pr-snapshot"
MAX_BUNDLE_BYTES = 1_048_576
_LIVE_CLAIM_STATES = frozenset({"", "active", "at-rest"})
_CLAIM_STRING_FIELDS = (
    "note", "created_at", "claimed_at", "settled_at", "claim_nonce", "handoff_bundle",
)


def add_parser(
    subparsers: Any, *, handler: Callable[[argparse.Namespace], int],
) -> None:
    """Register the native-only durable PR-primary association view."""
    from .native_cli import validate_selector

    parser = subparsers.add_parser(
        "associations",
        allow_abbrev=False,
        help="read a worktree's durable PR associations and claimed PR obligations",
    )
    parser.add_argument(
        "--worktree",
        default=None,
        help="worktree ID (full or unique suffix; defaults to the claimant worktree)",
    )
    parser.add_argument(
        "--claimant-dir",
        default=None,
        help="absolute path to the tracked claimant worktree when running from an arbitrary directory",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="enrich bound tracked PR associations with on-demand native snapshots",
    )
    parser.add_argument("--worktrees-command", default=None, type=validate_selector)
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(handler=handler)


def _validate_worktree_selector(raw: str) -> str:
    if (
        not raw
        or not raw.strip()
        or raw != raw.strip()
        or raw.startswith("-")
        or any(ord(ch) < 32 for ch in raw)
    ):
        raise ValueError("--worktree must be a nonblank worktree identifier without control characters")
    return raw


def _decode_json_object(text: str, *, label: str) -> dict[str, Any]:
    if (
        not isinstance(text, str)
        or len(text) > MAX_BUNDLE_BYTES
        or len(text.encode("utf-8")) > MAX_BUNDLE_BYTES
    ):
        raise ValueError(f"{label} is unavailable or exceeds its size budget")
    try:
        parsed = json.loads(text)
        json.dumps(parsed, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise ValueError(f"{label} is not valid finite JSON") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def _validate_companion_contract(bundle: dict[str, Any]) -> None:
    decl = bundle.get("companion_pr_observations")
    snapshot = decl.get("snapshot") if isinstance(decl, dict) else None
    if (
        not isinstance(decl, dict)
        or decl.get("contract") != COMPANION_CONTRACT
        or type(decl.get("version")) is not int
        or decl["version"] != 1
        or decl.get("option") != "--pr-associations"
        or not isinstance(snapshot, dict)
        or snapshot.get("schema") != SNAPSHOT_SCHEMA
        or type(snapshot.get("version")) is not int
        or snapshot["version"] != 1
    ):
        raise ValueError(
            "Selected Worktrees runtime does not declare companion-pr-observations-v1 "
            "(--pr-associations); no fallback was attempted"
        )


def _extract_pr_claims(bundle: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
    facts = bundle.get("facts")
    if not isinstance(facts, dict):
        return False, []
    claims_fact = facts.get("claims")
    if not isinstance(claims_fact, dict) or claims_fact.get("confirmed") is not True:
        return False, []
    value = claims_fact.get("value")
    resources = value.get("resources") if isinstance(value, dict) else None
    if not isinstance(resources, list):
        return False, []
    pr_claims: list[dict[str, Any]] = []
    for item in resources:
        if not isinstance(item, dict) or item.get("kind") != "pr":
            continue
        raw_state = item.get("state", "")
        state = raw_state.strip().lower() if isinstance(raw_state, str) else ""
        ref = item["ref"] if isinstance(item.get("ref"), str) else ""
        opaque = bool(item.get("metadata_opaque"))
        has_producer = "producer" in item
        producer = item.get("producer")
        # Worktrees' facts.claims projects raw wire_metadata without authoritative
        # producer settlement or subject-binding (claim_ref(producer) == claim.ref);
        # fail closed rather than trusting generic state or unverified producer phase.
        held = True if (opaque or has_producer) else (state in _LIVE_CLAIM_STATES)
        entry: dict[str, Any] = {
            "kind": "pr",
            "ref": ref,
            "state": state or "active",
            "held": held,
        }
        for key in _CLAIM_STRING_FIELDS:
            if isinstance(item.get(key), str) and item[key]:
                entry[key] = item[key]
        if opaque:
            entry["metadata_opaque"] = True
        if has_producer:
            entry["producer"] = (
                copy.deepcopy(producer)
                if isinstance(producer, dict)
                else {"error": "invalid-producer-metadata"}
            )
        pr_claims.append(entry)
    return True, pr_claims


def _match_bundle_worktree(
    bundle: dict[str, Any], *, requested_worktree: str, exact_worktree: bool,
) -> str:
    bundle_wt = bundle.get("worktree_id")
    if not isinstance(bundle_wt, str) or not bundle_wt.strip():
        raise ValueError("Worktrees status bundle lacks a valid worktree_id")
    if exact_worktree:
        if bundle_wt != requested_worktree:
            raise ValueError("Worktrees association bundle does not match the selected worktree")
    elif bundle_wt != requested_worktree and not bundle_wt.endswith(requested_worktree):
        raise ValueError("Worktrees association bundle does not match the requested worktree")
    return bundle_wt


def _validate_associations_bundle(
    bundle: dict[str, Any], *, canonical_worktree_id: str,
) -> dict[str, Any]:
    _validate_companion_contract(bundle)
    bundle_wt = _match_bundle_worktree(
        bundle, requested_worktree=canonical_worktree_id, exact_worktree=True,
    )

    facts = bundle.get("facts")
    assoc_fact = facts.get("pr_associations") if isinstance(facts, dict) else None
    assoc_val = assoc_fact.get("value") if isinstance(assoc_fact, dict) else None
    if (
        not isinstance(assoc_val, dict)
        or assoc_val.get("schema") != WORKTREES_ASSOCIATIONS_SCHEMA
        or type(assoc_val.get("version")) is not int
        or assoc_val["version"] != 1
        or assoc_val.get("worktree_id") != bundle_wt
        or not isinstance(assoc_val.get("project"), str)
        or not assoc_val["project"].strip()
        or not isinstance(assoc_val.get("creation_nonce"), str)
        or type(assoc_val.get("available")) is not bool
        or type(assoc_val.get("complete")) is not bool
        or not isinstance(assoc_val.get("associations"), list)
        or any(not isinstance(row, dict) for row in assoc_val["associations"])
        or type(assoc_val.get("omitted")) is not int
        or assoc_val["omitted"] < 0
    ):
        raise ValueError("Worktrees pr_associations envelope is incompatible or malformed")
    return assoc_val


def _decode_peer_bundle(
    proc: subprocess.CompletedProcess[str], *, label: str, fallback_error: str,
) -> dict[str, Any]:
    try:
        parsed = _decode_json_object(proc.stdout, label=label)
    except ValueError:
        if proc.returncode:
            detail = (proc.stderr or "").strip() or fallback_error
            raise ValueError(detail) from None
        raise
    if proc.returncode or parsed.get("error"):
        detail = (
            str(parsed.get("error") or "").strip()
            or (proc.stderr or "").strip()
            or fallback_error
        )
        raise ValueError(detail)
    return parsed


def _run_read(
    argv: list[str], *, timeout: float, **run_kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run one read-only peer call and settle any retained cleanup before returning."""
    try:
        return run_observation_command(argv, timeout=timeout, **run_kwargs)
    except OwnedCleanupError as error:
        while True:
            try:
                error.retry_cleanup(deadline=time.monotonic() + 2)
                break
            except Exception:
                time.sleep(0.05)
        raise NativeCommandUnavailable("native read cleanup was delayed") from None


def _canonical_endpoint(provider: str, raw: object) -> str:
    """Normalize provider endpoint identity without folding case-sensitive URL paths."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or any(ord(ch) < 32 for ch in value):
        return ""
    if provider == "github":
        parsed = urlsplit(value if "://" in value else f"//{value}")
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            return ""
        try:
            port = parsed.port
        except ValueError:
            return ""
        host = parsed.hostname.lower()
        endpoint = f"{host}:{port}" if port is not None else host
        return "github.com" if endpoint in ("api.github.com", "api.github.com:443") else endpoint
    parsed = urlsplit(value)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    host = parsed.hostname.lower()
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parsed.scheme.lower()}://{netloc}{parsed.path.rstrip('/')}"


def _snapshot_prefix(launch: list[str], project: str) -> list[str]:
    if not project or project != project.strip() or project.startswith("-") or any(ord(ch) < 32 for ch in project):
        raise ValueError("Worktrees association bundle lacks a valid project identifier")
    return [*launch, f"--project={project}"]


def _enrich_live(
    entries: list[dict[str, Any]],
    *,
    worktrees_command: str,
    prefix: list[str],
    project: str,
    run_kwargs: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    snapshot_prefix = _snapshot_prefix(prefix, project)
    cache: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    enriched: list[dict[str, Any]] = []
    live_complete = True
    for raw in entries:
        entry = copy.deepcopy(raw)
        binding = entry.get("binding")
        if not isinstance(binding, dict) or binding.get("available") is not True:
            reason = (
                binding.get("reason")
                if isinstance(binding, dict) and isinstance(binding.get("reason"), str) and binding["reason"]
                else "binding-unavailable"
            )
            entry["live"] = {"available": False, "reason": reason}
            live_complete = False
            enriched.append(entry)
            continue
        provider = binding.get("provider")
        raw_endpoint = binding.get("endpoint")
        binding_repo = binding.get("repo")
        entry_repo = entry.get("repo")
        if (
            isinstance(binding_repo, str) and binding_repo
            and isinstance(entry_repo, str) and entry_repo
            and binding_repo != entry_repo
        ):
            entry["live"] = {"available": False, "error": "association binding repo differs from entry repo"}
            live_complete = False
            enriched.append(entry)
            continue
        repo = binding_repo or entry_repo
        number = entry.get("number")
        binding_api_base = binding.get("api_base")
        expected_endpoint = _canonical_endpoint(provider, raw_endpoint) if isinstance(provider, str) else ""
        if (
            not isinstance(provider, str) or not provider
            or not expected_endpoint
            or not isinstance(repo, str) or not repo
            or type(number) is not int or number <= 0
        ):
            entry["live"] = {"available": False, "error": "association binding lacks target identity"}
            live_complete = False
            enriched.append(entry)
            continue
        if isinstance(binding_api_base, str) and binding_api_base.strip():
            canonical_binding_base = _canonical_endpoint(provider, binding_api_base)
            if canonical_binding_base != expected_endpoint:
                entry["live"] = {
                    "available": False,
                    "error": "association binding api_base disagrees with endpoint",
                }
                live_complete = False
                enriched.append(entry)
                continue
        key = (provider, expected_endpoint, repo, number)
        if key not in cache:
            try:
                snapshot = fetch_snapshot(
                    repo, number, worktrees_command, prefix=snapshot_prefix,
                    runner=lambda argv: _run_read(argv, timeout=NATIVE_SNAPSHOT_TIMEOUT, **run_kwargs),
                )
                snap_dict = snapshot.native_snapshot if isinstance(snapshot.native_snapshot, dict) else {}
                snap_endpoint_raw = snap_dict.get("endpoint")
                snap_api_base_raw = snap_dict.get("api_base")
                snap_endpoint = _canonical_endpoint(provider, snap_endpoint_raw)
                snap_api_base = _canonical_endpoint(provider, snap_api_base_raw)
                actual_endpoint = snap_endpoint or snap_api_base
                if snapshot.provider != provider:
                    cache[key] = {
                        "available": False,
                        "error": (
                            f"live snapshot provider {snapshot.provider!r} differs from "
                            f"recorded association binding {provider!r}"
                        ),
                    }
                elif not actual_endpoint:
                    cache[key] = {
                        "available": False,
                        "error": "live snapshot lacks endpoint identity",
                    }
                elif actual_endpoint != expected_endpoint:
                    cache[key] = {
                        "available": False,
                        "error": (
                            f"live snapshot endpoint {actual_endpoint!r} differs from "
                            f"recorded association binding {expected_endpoint!r}"
                        ),
                    }
                elif (
                    isinstance(snap_api_base_raw, str) and snap_api_base_raw.strip()
                    and snap_api_base != expected_endpoint
                ):
                    cache[key] = {
                        "available": False,
                        "error": (
                            f"live snapshot api_base {snap_api_base_raw!r} differs from "
                            f"recorded association binding {expected_endpoint!r}"
                        ),
                    }
                else:
                    cache[key] = {
                        "available": True,
                        "snapshot": copy.deepcopy(snapshot.native_snapshot),
                    }
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                cache[key] = {"available": False, "error": str(exc)}
        live_entry = copy.deepcopy(cache[key])
        if live_entry.get("available") is not True:
            live_complete = False
        entry["live"] = live_entry
        enriched.append(entry)
    return enriched, live_complete


def _render_plain(payload: dict[str, Any]) -> str:
    lines = [
        f"worktree: {payload['worktree_id']} (project: {payload['project']})",
    ]
    associations = payload.get("associations") or []
    lines.append(f"tracked PR associations ({len(associations)}):")
    if not associations:
        lines.append("  (none)")
    for entry in associations:
        provider = entry.get("provider") or "?"
        repo = entry.get("repo") or "?"
        number = entry.get("number")
        target = f"{repo}#{number}" if number is not None else repo
        recorded = entry.get("recorded_state") or "unknown"
        binding = entry.get("binding") if isinstance(entry.get("binding"), dict) else {}
        bind_text = "bound" if binding.get("available") is True else f"unbound:{binding.get('reason', 'unavailable')}"
        parts = [f"  [{provider}] {target}", f"recorded={recorded}", bind_text]
        live = entry.get("live")
        if isinstance(live, dict):
            if live.get("available") is True and isinstance(live.get("snapshot"), dict):
                snap = live["snapshot"]
                live_state = "merged" if snap.get("merged") else str(snap.get("pr_state", "unknown"))
                checks = str(snap.get("checks_state") or "unknown")
                parts.append(f"live={live_state} (checks={checks})")
            else:
                parts.append(f"live=unavailable ({live.get('error') or live.get('reason') or 'unknown'})")
        if entry.get("url"):
            parts.append(str(entry["url"]))
        lines.append(" · ".join(parts))
    if payload.get("omitted"):
        lines.append(f"  ({payload['omitted']} additional association(s) omitted)")
    pr_claims = payload.get("pr_claims") or []
    lines.append(f"claimed PR obligations ({len(pr_claims)}):")
    if not pr_claims:
        lines.append("  (none)" if payload.get("claims_confirmed") else "  (unavailable)")
    for claim in pr_claims:
        note = f" — {claim['note']}" if claim.get("note") else ""
        lines.append(f"  [{claim.get('state', 'active')}] {claim.get('ref', '')}{note}")
    return "\n".join(lines)


def _resolve_worktree_id(
    args: argparse.Namespace, launch: list[str], run_kwargs: dict[str, Any],
) -> tuple[str, bool]:
    if args.worktree is not None:
        return _validate_worktree_selector(args.worktree), False
    response = _run_read([*launch, "get", "worktree-id"], timeout=20.0, **run_kwargs)
    worktree_id = (response.stdout or "").strip()
    if response.returncode or not worktree_id:
        detail = (response.stderr or "").strip() or "current directory is not a tracked claimant worktree"
        raise ValueError(
            f"Could not resolve claimant worktree ID ({detail}); pass --worktree <id> or --claimant-dir <abs-path>"
        )
    return worktree_id, True


def run(
    args: argparse.Namespace, prefix_factory: Callable[[], list[str]] | None = None,
) -> int:
    """Negotiate companion-pr-observations-v1, read durable associations/claims, optionally enrich live."""
    try:
        run_kwargs = claimant_run_kwargs(args)
        from .worktree_author import resolve_worktrees_prefix
        launch = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_path_fn=command_path,
        )
        if not launch or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in launch):
            raise ValueError("invalid attributed native peer prefix")
        command_path(launch[0])

        worktree_id, exact = _resolve_worktree_id(args, launch, run_kwargs)

        discovery_proc = _run_read(
            [*launch, "worktree-status-bundle", f"--worktree={worktree_id}", "--json"],
            timeout=30.0,
            **run_kwargs,
        )
        discovery_bundle = _decode_peer_bundle(
            discovery_proc,
            label="Worktrees status bundle discovery",
            fallback_error="Worktrees status bundle discovery failed",
        )
        _validate_companion_contract(discovery_bundle)
        canonical_worktree_id = _match_bundle_worktree(
            discovery_bundle, requested_worktree=worktree_id, exact_worktree=exact,
        )

        assoc_proc = _run_read(
            [
                *launch, "worktree-status-bundle",
                f"--worktree={canonical_worktree_id}", "--pr-associations", "--json",
            ],
            timeout=30.0,
            **run_kwargs,
        )
        assoc_bundle = _decode_peer_bundle(
            assoc_proc,
            label="Worktrees PR association bundle",
            fallback_error="Worktrees PR association read failed",
        )

        assoc_val = _validate_associations_bundle(
            assoc_bundle, canonical_worktree_id=canonical_worktree_id,
        )
        claims_confirmed, pr_claims = _extract_pr_claims(assoc_bundle)
        entries: list[dict[str, Any]] = copy.deepcopy(assoc_val["associations"])
        enriched_complete = False
        if args.live and assoc_val["available"]:
            entries, enriched_complete = _enrich_live(
                entries,
                worktrees_command=args.worktrees_command,
                prefix=launch,
                project=assoc_val["project"],
                run_kwargs=run_kwargs,
            )
        live_complete = bool(
            args.live
            and assoc_val["available"]
            and assoc_val["complete"]
            and assoc_val["omitted"] == 0
            and enriched_complete
        )

        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "version": 1,
            "project": assoc_val["project"],
            "worktree_id": assoc_val["worktree_id"],
            "creation_nonce": assoc_val["creation_nonce"],
            "available": assoc_val["available"],
            "complete": assoc_val["complete"],
            "omitted": assoc_val["omitted"],
            "live_requested": bool(args.live),
            "live_complete": live_complete,
            "associations": entries,
            "pr_claims": pr_claims,
            "claims_confirmed": claims_confirmed,
        }
        if not assoc_val["available"]:
            reason = str(assoc_val.get("reason") or "association-read-unavailable")
            payload["reason"] = reason
            payload["error"] = f"Durable PR associations unavailable: {reason}"

        code = 0 if (payload["available"] and (not args.live or live_complete)) else 1
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(_render_plain(payload))
            if payload.get("error"):
                print(f"agent-pull-requests: {payload['error']}", file=sys.stderr)
            elif args.live and not live_complete:
                print(
                    "agent-pull-requests: one or more live PR snapshots were unavailable",
                    file=sys.stderr,
                )
        return code
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
        diagnostic = f"Durable PR associations unavailable: {exc}"
        if args.json:
            print(json.dumps({
                "schema": SCHEMA,
                "version": 1,
                "worktree_id": getattr(args, "worktree", None),
                "available": False,
                "error": diagnostic,
            }, indent=2, sort_keys=True))
        else:
            print(f"agent-pull-requests: {diagnostic}", file=sys.stderr)
        return 1
