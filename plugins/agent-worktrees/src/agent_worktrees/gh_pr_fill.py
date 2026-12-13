"""Commit-derived description composition for ``gh pr create --fill*`` flags."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import auto_attribution as core
from . import repos


def _git_stdout(git_dir: Path, *git_args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_dir), *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


CLI_SHORT_VALUED = frozenset({"b", "F", "t", "B", "H", "R", "l", "a", "r", "m", "p", "T"})


def split_short_cluster(
    tok: str, short_valued: frozenset[str] = CLI_SHORT_VALUED
) -> tuple[tuple[str, ...], str | None, str | None] | None:
    """Parse a single-dash ``pflag`` short-option cluster.

    Returns ``(bool_flags, valued_short_or_none, inline_value_or_none)`` or ``None`` if
    ``tok`` is not a short-option token.
    """
    if len(tok) < 2 or not tok.startswith("-") or tok.startswith("--"):
        return None
    bools: list[str] = []
    for idx in range(1, len(tok)):
        ch = tok[idx]
        if ch in short_valued:
            rest = tok[idx + 1 :]
            if not rest:
                return tuple(bools), ch, None
            inline = rest[1:] if rest.startswith("=") else rest
            return tuple(bools), ch, inline
        if ch == "=":
            break
        bools.append(ch)
    return tuple(bools), None, None


def _resolve_base_remote(git_dir: Path, target_slug: str, target_host: str) -> str:
    norm_slug = target_slug.strip().casefold()
    want_host = target_host.strip().casefold()
    raw = _git_stdout(git_dir, "remote", "-v") or ""
    matched: list[str] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2 or (len(parts) >= 3 and parts[2] != "(fetch)"):
            continue
        r_name, r_url = parts[0], parts[1]
        if core._remote_slug(r_url).casefold() != norm_slug:
            continue
        if want_host:
            u_host = str(repos.derive_https_host(r_url) or "").strip().casefold()
            if u_host and u_host != want_host:
                continue
        if r_name not in matched:
            matched.append(r_name)
    if "upstream" in matched:
        return "upstream"
    return matched[0] if matched else "origin"


def compose_pr_fill_body(
    fill_mode: str,
    target_slug: str,
    *,
    cwd: Path | None,
    base_branch: str | None,
    head_branch: str | None,
    target_host: str = "",
) -> str:
    """Compose the commit-derived description matching ``gh pr create --fill*``."""
    resolved_cwd = (cwd or Path.cwd()).resolve()
    source_rec, _, _, _, _ = core.resolve_source_and_agent_records(
        target_slug, head_branch=head_branch, target_host=target_host, cwd=resolved_cwd
    )
    candidates: list[Path] = []
    if source_rec is not None and source_rec.worktree_path:
        candidates.append(Path(source_rec.worktree_path))
    candidates.append(resolved_cwd)
    git_dir = next(
        (
            p
            for p in candidates
            if p.is_dir()
            and (_git_stdout(p, "rev-parse", "--is-inside-work-tree") or "").strip() == "true"
        ),
        None,
    )
    if git_dir is None:
        if head_branch and head_branch.split(":", 1)[-1].strip():
            raise ValueError(
                "Cannot autofill PR description: explicit --head branch cannot be resolved locally"
            )
        return ""

    clean_head = head_branch.split(":", 1)[-1].strip() if head_branch else ""
    head_cands = [clean_head, f"origin/{clean_head}"] if clean_head else ["HEAD"]
    head_ref: str | None = None
    head_sha: str | None = None
    for cand in head_cands:
        sha = _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if sha is not None:
            head_ref, head_sha = cand, sha.strip()
            break
    if head_ref is None:
        if clean_head:
            raise ValueError(
                f"Cannot autofill PR description: explicit --head {clean_head!r} "
                "is unavailable locally"
            )
        return ""

    base_remote = _resolve_base_remote(git_dir, target_slug, target_host)
    base_ref: str | None = None
    if base_branch:
        for cand in (f"{base_remote}/{base_branch}", base_branch):
            if (
                _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                is not None
            ):
                base_ref = cand
                break
    else:
        eff_branch = (
            clean_head
            or (_git_stdout(git_dir, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
        )
        if eff_branch:
            gh_mb = (
                _git_stdout(git_dir, "config", "--get", f"branch.{eff_branch}.gh-merge-base")
                or ""
            ).strip()
            if gh_mb:
                for mb_cand in (f"{base_remote}/{gh_mb}", gh_mb):
                    mb_sha = _git_stdout(
                        git_dir, "rev-parse", "--verify", "--quiet", f"{mb_cand}^{{commit}}"
                    )
                    if mb_sha is not None and mb_sha.strip() != head_sha:
                        base_ref = mb_cand
                        break
        remote_cands: list[str] = []
        if base_ref is None:
            sym = _git_stdout(
                git_dir, "symbolic-ref", "--quiet", f"refs/remotes/{base_remote}/HEAD"
            )
            if sym and sym.strip().startswith("refs/remotes/"):
                remote_cands.append(sym.strip().removeprefix("refs/remotes/"))
            remote_cands.extend(
                (f"{base_remote}/main", f"{base_remote}/master", f"{base_remote}/dev")
            )
            for cand in remote_cands:
                if (
                    _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                    is not None
                ):
                    base_ref = cand
                    break
        if base_ref is None:
            for cand in ("main", "master", "dev"):
                sha = _git_stdout(
                    git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"
                )
                if sha is not None and sha.strip() != head_sha:
                    base_ref = cand
                    break

    raw_log = (
        _git_stdout(
            git_dir, "log", "--reverse", "--format=%x1e%s%x1f%b", f"{base_ref}..{head_ref}"
        )
        if base_ref is not None
        else _git_stdout(git_dir, "log", "-1", "--format=%x1e%s%x1f%b", head_ref)
    )
    commits: list[tuple[str, str]] = []
    for rec in (raw_log or "").split("\x1e"):
        if "\x1f" not in rec:
            continue
        subj, cbody = rec.split("\x1f", 1)
        if subj.strip() or cbody.strip():
            commits.append((subj.strip(), cbody.strip()))
    if not commits:
        return ""

    def _indent(text: str) -> str:
        return "\n".join(f"  {ln}" if ln.strip() else "" for ln in text.splitlines())

    if len(commits) == 1:
        subj, cbody = commits[0]
        if fill_mode == "fill-verbose":
            return f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}"
        return cbody
    if fill_mode == "fill-first":
        return commits[0][1]
    if fill_mode == "fill":
        return "\n".join(f"- {subj}" for subj, _ in commits)
    return "\n\n".join(
        f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}" for subj, cbody in commits
    )


def adjust_fill_flags(
    tokens: Sequence[str], valued_flags: frozenset[str], *, has_title: bool
) -> list[str]:
    """Normalize ``--fill*`` flags so ``gh pr create`` accepts ``--body-file``."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            out.extend(tokens[i:])
            break
        if tok in valued_flags:
            out.append(tok)
            if i + 1 < len(tokens):
                out.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok in {"-f", "--fill", "--fill-first", "--fill-verbose"}:
            if not has_title:
                out.append("--fill" if tok == "--fill-verbose" else tok)
            i += 1
            continue
        short = split_short_cluster(tok)
        if short is not None:
            bools, v_short, inline_val = short
            if v_short is not None and inline_val is None:
                kept_b = "".join(c for c in bools if not (has_title and c == "f"))
                out.append(f"-{kept_b}{v_short}")
                if i + 1 < len(tokens):
                    out.append(tokens[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if "f" in bools and has_title:
                kept_b = "".join(c for c in bools if c != "f")
                if v_short is not None:
                    raw_tail = tok[tok.index(v_short, 1) :]
                    out.append(f"-{kept_b}{raw_tail}")
                elif kept_b:
                    out.append(f"-{kept_b}")
                i += 1
                continue
        out.append(tok)
        i += 1
    return out
