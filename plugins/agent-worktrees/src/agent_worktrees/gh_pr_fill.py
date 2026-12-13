"""Commit-derived description composition for ``gh pr create --fill*`` flags."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import auto_attribution as core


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


def compose_pr_fill_body(
    fill_mode: str,
    target_slug: str,
    *,
    cwd: Path | None,
    base_branch: str | None,
    head_branch: str | None,
) -> str:
    """Compose the commit-derived description matching ``gh pr create --fill*``."""
    resolved_cwd = (cwd or Path.cwd()).resolve()
    source_rec, _, _, _, _ = core.resolve_source_and_agent_records(
        target_slug, head_branch=head_branch, cwd=resolved_cwd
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
        return ""

    clean_head = head_branch.split(":", 1)[-1].strip() if head_branch else ""
    head_cands = [clean_head, f"origin/{clean_head}", "HEAD"] if clean_head else ["HEAD"]
    head_ref: str | None = None
    head_sha: str | None = None
    for cand in head_cands:
        sha = _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if sha is not None:
            head_ref, head_sha = cand, sha.strip()
            break
    if head_ref is None:
        return ""

    base_ref: str | None = None
    if base_branch:
        for cand in (f"origin/{base_branch}", base_branch):
            if (
                _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                is not None
            ):
                base_ref = cand
                break
    else:
        remote_cands: list[str] = []
        sym = _git_stdout(git_dir, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if sym and sym.strip().startswith("refs/remotes/"):
            remote_cands.append(sym.strip().removeprefix("refs/remotes/"))
        remote_cands.extend(("origin/main", "origin/master", "origin/dev"))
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
        out.append(tok)
        i += 1
    return out
