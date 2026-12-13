"""Self-update source configuration CLI for Worktree Manager."""

from __future__ import annotations

from . import source_config as sc


def _flag_value(rest: list[str], flag: str) -> str | None:
    if flag in rest:
        idx = rest.index(flag)
        if idx + 1 < len(rest) and not rest[idx + 1].startswith("--"):
            return rest[idx + 1]
    return None


def cmd_source(rest: list[str], *, banner: str = "copilot-extensions Worktree Manager") -> int:
    """Show or manage the self-update source (git repo + ref/branch)."""
    action = rest[0] if rest else "show"

    if action == "set":
        repo = _flag_value(rest, "--repo")
        ref = _flag_value(rest, "--ref")
        if repo is None and ref is None:
            print("usage: worktree-manager source set [--repo URL] [--ref BRANCH]")
            print("  (provide at least one of --repo / --ref)")
            return 2
        sc.set_source(repo=repo, ref=ref)
    elif action == "reset":
        sc.reset_source(repo="--repo" in rest, ref="--ref" in rest)
    elif action in ("show", "--help", "-h"):
        pass
    else:
        print(f"unknown source subcommand: {action!r}")
        print("usage: worktree-manager source [show | set [--repo URL] [--ref BRANCH] | reset [--repo] [--ref]]")
        return 2

    cfg_repo, cfg_ref = sc.configured_source()
    print()
    print(f"  {banner} — source")
    print()
    print(f"    repo:  {sc.resolved_repo()}{'' if cfg_repo else '  (default)'}")
    print(f"    ref:   {sc.resolved_ref()}{'' if cfg_ref else '  (default)'}")
    print(f"    config: {sc.config_path()}{'' if (cfg_repo or cfg_ref) else '  (none — using defaults)'}")
    print()
    if not (cfg_repo or cfg_ref):
        print("  Track a fork / canary branch for future self-updates, e.g.:")
        print("    worktree-manager source set --repo <fork-url> --ref canary")
        print("  Clear with `worktree-manager source reset`.")
        print()
    return 0
