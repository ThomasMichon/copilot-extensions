"""One-shot repository PR census and selected-cell claim observation."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sys
from typing import Any

import yaml

from . import config as cfg, pr_sweep, pr_sweep_transport as transport
from .pr_ownership_status import emit_binding, print_human as _print_human
from .providers.base import ProviderError


def emit_human(result: dict[str, Any]) -> None:
    summary = result["summary"]
    count = summary["open_count"]
    _print_human(f"{result['repo']}: {count if count is not None else 'unknown'} open PRs"
          f" ({'complete' if result['complete'] else 'partial'} observation)")
    provider = result["provider"]
    _print_human(f"Provider: {provider['status']}; checked {provider['checked_utc']}")
    if provider.get("error"):
        _print_human("  " + provider["error"])
    if summary["author_filter"]:
        _print_human(f"Author filter: {summary['author_filter']}; "
              f"all-author census: {summary['all_author_open_count']}")
        if not summary["author_filter_complete"]:
            _print_human(f"Author attribution is incomplete; known matches: {summary['known_matching_open_count']}")
    oldest = summary["oldest"]
    if oldest:
        _print_human(f"Oldest: {oldest['url']} created {oldest['created_at']}")
    for cell in result["cells"]:
        errors = (cell.get("observation") or {}).get("errors", [])
        _print_human(f"Cell {cell['cell']}: {cell['status']}; checked {cell['checked_utc']}"
              + (f"; {len(errors)} unresolved reads/edges" if errors else ""))
        if cell.get("error"):
            _print_human("  " + cell["error"])
    author = summary["author_filter"]
    for pr in result["prs"] or []:
        if author and (pr["author"] or "").casefold() != author.casefold():
            continue
        _print_human(f"{pr['url']} {(pr['head_sha'] or 'unknown head')[:12]} {pr['title'] or '(title unavailable)'}")
        if not pr["claimants"]:
            _print_human("  No observed graph claimant; unavailable cells remain unknown.")
        for claim in pr["claimants"]:
            _print_human(f"  {claim['cell']} {claim['project']}/{claim['worktree_id']}"
                  f" [{claim['evidence']}; {claim['checked_utc']}]"
                  f" {' -> '.join(claim['path'])}")
            emit_binding(claim.get("ownership"), prefix="    ")
        for candidate in pr["candidates"]:
            _print_human(f"  Candidate only: {candidate['cell']} "
                  f"{candidate['project']}/{candidate['worktree_id']}; not a held-claim proof.")
            emit_binding(candidate.get("ownership"), prefix="    ")
        for signal in pr.get("signals") or []:
            ev = signal.get("evidence", "signal")
            if ev == "decrypted-identity":
                origin = signal.get("origin") or {}
                origin_str = (
                    f" (origin={origin.get('machine','')}/{origin.get('project','')}/{origin.get('worktree_id','')})"
                    if origin else ""
                )
                _print_human(
                    f"  Decrypted owner: {signal.get('machine','?')}/{signal.get('project','?')}/"
                    f"{signal.get('worktree_id','?')}{origin_str}"
                )
            elif ev == "workflow-automation":
                run_s = f" run={signal['run']}" if signal.get("run") else ""
                _print_human(f"  Workflow automation: {signal.get('workflow','?')}{run_s}")
            elif ev == "local-git-worktree":
                by = "+".join(signal.get("matched_by") or ())
                _print_human(f"  Local git worktree: {signal.get('cell','?')} {signal.get('path','?')} [{by}]")
            elif ev == "local-git-ref":
                _print_human(f"  Local git ref: {signal.get('cell','?')} {signal.get('ref','?')}")
            else:
                _print_human(
                    f"  Signal [{ev}]: {signal.get('cell', signal.get('machine', '?'))} "
                    f"{signal.get('project','?')}/{signal.get('worktree_id','?')}"
                )
        for amb in pr.get("ambiguous_matches") or []:
            _print_human(
                f"  Ambiguous bare-codename candidate: {amb.get('cell','?')} "
                f"{amb.get('project','?')}/{amb.get('worktree_id','?')} [{amb.get('status','?')}] "
                "(unverified collision risk)."
            )
    retained = [claim for claim in result["associations"] if claim["provider_state"] != "open"]
    for claim in retained:
        label = "Retained claim" if claim["evidence"] == "unsettled-transitive-claim" else "Candidate only"
        _print_human(f"{label} {claim['url']}: {claim['cell']} "
              f"{claim['project']}/{claim['worktree_id']} [{claim['provider_state']}]")
        emit_binding(claim.get("ownership"), prefix="  ")


def _command_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate cell command key: {key}")
        result[key] = value
    return result


def _repository(value: str) -> str:
    parts = value.split("/")
    if (
        len(parts) != 2 or any(not part or part.strip() != part or part in (".", "..") for part in parts)
        or any(character in value for character in "\0\r\n?#\\")
    ):
        raise argparse.ArgumentTypeError("Use an exact owner/repository target")
    return value


def _run_pr_sweep(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-worktrees pr-sweep",
        description="Read open PRs for a registered repository and their original worktree claimants.",
    )
    parser.add_argument("repo", type=_repository)
    parser.add_argument("--fleet", action="store_true", help="Describe all configured machine/environment cells")
    parser.add_argument("--include", action="append", default=[], metavar="MACHINE/ENV")
    parser.add_argument("--exclude", action="append", default=[], metavar="MACHINE/ENV",
                        help="Exclude before any cell execution; retain visible coverage")
    parser.add_argument("--commands", type=Path,
                        help="JSON object mapping remote cells to their absolute catalog commands")
    parser.add_argument("--author", help="Filter summary/presentation, not the all-author provider census")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-remote-cell owned-process deadline, seconds")
    parser.add_argument(
        "--match-patch-id", action="store_true",
        help="Also compute squash-invariant git patch-ids for non-anchor local worktrees",
    )
    parser.add_argument("--base-ref", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--list-cells", action="store_true",
                        help="Describe configured selections and stop; no forge or cell observation")
    parser.add_argument("--collect-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    if args.collect_only and (args.fleet or args.commands or args.include or args.exclude or args.author or args.list_cells):
        parser.error("--collect-only cannot compose another sweep or provider filter")
    try:
        config = cfg.load_config()
        if args.collect_only:
            base_refs_tuple = tuple(dict.fromkeys(r for r in args.base_ref if r))
            if args.match_patch_id or base_refs_tuple:
                obs = pr_sweep.collect_local(
                    args.repo, config, match_patch_id=args.match_patch_id, base_refs=base_refs_tuple,
                )
            else:
                obs = pr_sweep.collect_local(args.repo, config)
            print(json.dumps(obs, ensure_ascii=True))
            return 0
        cells = transport.targets(config, args.fleet)
        selected = transport.select_targets(cells, args.include, args.exclude)
        commands = transport.validate_command_map(
            json.loads(args.commands.read_text(encoding="utf-8-sig"), object_pairs_hook=_command_pairs)
            if args.commands else {},
            cells,
        )
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, yaml.YAMLError) as error:
        if args.json:
            print(json.dumps({"schema": pr_sweep.SCHEMA, "version": 1, "error": str(error)}))
        else:
            _print_human(f"pr-sweep: {error}", file=sys.stderr)
        return 2
    if args.list_cells:
        if args.json:
            print(json.dumps({
                "schema": pr_sweep.SCHEMA, "version": 1, "operation": "list-cells",
                "checked_utc": pr_sweep.utc_now(), "cells": selected,
            }, ensure_ascii=True))
        else:
            for cell in selected:
                _print_human(f"{cell['cell']}: {'selected' if cell['selected'] else 'excluded'}; "
                      f"{'local' if cell['local'] else 'configured remote'}; not probed")
        return 0
    try:
        provider = pr_sweep.provider_inventory(args.repo, config)
    except (ProviderError, OSError, ValueError, RuntimeError) as error:
        provider = {
            "status": "failed", "complete": False, "checked_utc": pr_sweep.utc_now(),
            "error": str(error), "prs": None,
        }
    observed_base_refs: tuple[str, ...] = ()
    if args.match_patch_id and provider.get("complete") is True and isinstance(provider.get("prs"), list):
        observed_base_refs = tuple(dict.fromkeys(
            str(row["base_ref"]) for row in provider["prs"]
            if isinstance(row, dict) and isinstance(row.get("base_ref"), str) and row["base_ref"]
        ))
    local_cell_included = False
    observations: list[dict[str, Any] | None] = [None] * len(selected)
    remote_indices: list[int] = []
    for index, cell in enumerate(selected):
        result: dict[str, Any] = {"cell": cell["cell"], "checked_utc": pr_sweep.utc_now()}
        if not cell["selected"]:
            result.update(status="excluded", error="Not selected; no cell command executed")
            observations[index] = result
        elif not cell["available"]:
            result.update(status="unavailable", error="Configured cell has no available SSH route")
            observations[index] = result
        elif cell["local"]:
            local_cell_included = True
            try:
                if args.match_patch_id:
                    local_obs = pr_sweep.collect_local(
                        args.repo, config, match_patch_id=True, base_refs=observed_base_refs,
                    )
                else:
                    local_obs = pr_sweep.collect_local(args.repo, config)
                result.update(status="ok", observation=local_obs)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, yaml.YAMLError) as error:
                result.update(status="failed", error=str(error))
            observations[index] = result
        elif cell["cell"] not in commands:
            result.update(status="unsupported", error="No attributable cell catalog command supplied")
            observations[index] = result
        else:
            remote_indices.append(index)

    if len(remote_indices) == 1:
        idx = remote_indices[0]
        cell = selected[idx]
        remote_kwargs: dict[str, Any] = {
            "project": commands[cell["cell"]]["project"],
            "repo": args.repo,
            "timeout": args.timeout,
        }
        if args.match_patch_id:
            remote_kwargs["match_patch_id"] = True
            if observed_base_refs:
                remote_kwargs["base_refs"] = observed_base_refs
        observations[idx] = transport.observe_remote(
            cell, commands[cell["cell"]]["command"], **remote_kwargs,
        )
    elif len(remote_indices) > 1:
        def _probe(idx: int) -> tuple[int, dict[str, Any]]:
            c = selected[idx]
            rk: dict[str, Any] = {
                "project": commands[c["cell"]]["project"],
                "repo": args.repo,
                "timeout": args.timeout,
            }
            if args.match_patch_id:
                rk["match_patch_id"] = True
                if observed_base_refs:
                    rk["base_refs"] = observed_base_refs
            return idx, transport.observe_remote(c, commands[c["cell"]]["command"], **rk)

        with ThreadPoolExecutor(max_workers=min(8, len(remote_indices))) as pool:
            for idx, obs in pool.map(_probe, remote_indices):
                observations[idx] = obs

    resolved_observations = [obs for obs in observations if obs is not None]
    if (
        local_cell_included
        and provider.get("complete") is True
        and isinstance(provider.get("prs"), list)
    ):
        import subprocess
        from . import git_ops, pr_sweep_signals

        has_root_sessions = any(
            isinstance(root, dict) and (
                bool(root.get("sessions"))
                or bool((root.get("ownership") or {}).get("bound_session_id"))
                or bool((root.get("ownership") or {}).get("origin_session_id"))
            )
            for obs in resolved_observations
            for root in ((obs.get("observation") or {}).get("roots") or ())
        )
        try:
            enriched_prs = pr_sweep_signals.enrich_pr_rows_from_local_git(
                args.repo,
                provider["prs"],
                match_patch_id=args.match_patch_id,
                has_root_sessions=has_root_sessions,
                authority=provider.get("authority"),
            )
            provider = {**provider, "prs": enriched_prs}
        except (OSError, subprocess.SubprocessError, git_ops.GitError, RuntimeError, ValueError):
            pass
    result = pr_sweep.join_inventory(args.repo, provider, resolved_observations, args.author)
    if args.json:
        print(json.dumps(result, ensure_ascii=True))
    else:
        emit_human(result)
    return 0 if result["complete"] else 1


def run_pr_sweep(argv: list[str]) -> int:
    try:
        return _run_pr_sweep(argv)
    except KeyboardInterrupt:
        print("pr-sweep: cancelled", file=sys.stderr)
        return 130
