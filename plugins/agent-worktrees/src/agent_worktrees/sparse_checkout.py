"""Sparse-checkout validation, anchor inspection, and worktree materialization."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
import re

SparseMode = Literal["cone", "no-cone"]
VALID_SPARSE_MODES: tuple[SparseMode, ...] = ("cone", "no-cone")

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_NO_CONE_META_RE = re.compile(r"([\\*?\[\]])")


def _escape_no_cone_literal(path: str) -> str:
    """Escape gitignore/sparse-checkout metacharacters in a literal relative path."""
    return _NO_CONE_META_RE.sub(r"\\\1", path)


@dataclass(frozen=True)
class SparseCheckoutSpec:
    """Normalized sparse-checkout selection applied to a worktree."""

    mode: SparseMode
    paths: tuple[str, ...]
    raw_patterns: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {"mode": self.mode, "paths": list(self.persisted_paths())}

    def persisted_paths(self) -> tuple[str, ...]:
        return self.raw_patterns if self.raw_patterns else self.paths

    def effective_patterns(self) -> tuple[str, ...]:
        return tuple(self.non_cone_patterns()) if self.mode == "no-cone" else self.paths

    def non_cone_patterns(self) -> list[str]:
        if self.raw_patterns:
            return list(self.raw_patterns)
        return [f"/{_escape_no_cone_literal(path)}/" for path in self.paths]


def normalize_sparse_mode(raw: str | None) -> SparseMode | None:
    if raw is None:
        return None
    value = raw.strip().lower()
    if value == "cone":
        return "cone"
    if value == "no-cone":
        return "no-cone"
    raise ValueError(f"invalid sparse mode {raw!r}: expected 'cone' or 'no-cone'")


def normalize_sparse_path(raw: str) -> str:
    """Validate and normalize a repository-relative sparse path."""
    if not isinstance(raw, str):
        raise ValueError("sparse path must be a string")
    if _CONTROL_RE.search(raw):
        raise ValueError(f"sparse path contains control characters: {raw!r}")
    value = raw.strip()
    if not value:
        raise ValueError("sparse path cannot be empty")
    if _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(f"sparse path must be repository-relative, not drive-qualified: {raw!r}")
    if value.startswith("/") or value.startswith("\\"):
        raise ValueError(f"sparse path must be repository-relative, not rooted: {raw!r}")
    normalized = value.replace("\\", "/").rstrip("/")
    if not normalized:
        raise ValueError(f"sparse path must name a subdirectory, not the repository root: {raw!r}")
    segments = [segment for segment in normalized.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(f"sparse path cannot contain '.' or '..' traversal: {raw!r}")
    return "/".join(segments)


def normalize_sparse_paths(raw_paths: Sequence[str] | None) -> tuple[str, ...]:
    if not raw_paths:
        return ()
    seen: list[str] = []
    for item in raw_paths:
        normalized = normalize_sparse_path(item)
        if normalized not in seen:
            seen.append(normalized)
    return tuple(seen)


def parse_sparse_record(data: object) -> SparseCheckoutSpec | None:
    """Parse persisted sparse metadata from a worktree YAML mapping."""
    if not isinstance(data, dict):
        return None
    raw_mode = data.get("sparse_mode")
    raw_paths = data.get("sparse_paths")
    if raw_mode is None and not raw_paths:
        return None
    mode = normalize_sparse_mode(str(raw_mode)) if raw_mode is not None else "cone"
    assert mode is not None
    if not isinstance(raw_paths, list) or not all(isinstance(p, str) for p in raw_paths):
        return None
    try:
        paths = normalize_sparse_paths(raw_paths)
    except ValueError:
        return None
    return SparseCheckoutSpec(mode=mode, paths=paths) if paths else None


def inspect_anchor_sparse(anchor: str | Path) -> SparseCheckoutSpec | None:
    """Inspect whether an anchor checkout uses sparse-checkout and read its selection."""
    from . import git_ops

    anchor_path = Path(anchor)
    enabled = git_ops.git(
        "config", "--bool", "core.sparseCheckout", cwd=anchor_path, check=False,
    )
    if enabled.returncode != 0 or enabled.stdout.strip().lower() != "true":
        return None
    cone_cfg = git_ops.git(
        "config", "--bool", "core.sparseCheckoutCone", cwd=anchor_path, check=False,
    )
    mode: SparseMode = (
        "cone"
        if cone_cfg.returncode == 0 and cone_cfg.stdout.strip().lower() == "true"
        else "no-cone"
    )
    listed = git_ops.git("sparse-checkout", "list", cwd=anchor_path, check=False)
    if listed.returncode != 0:
        return None
    raw_lines = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    if mode == "no-cone":
        return SparseCheckoutSpec(mode="no-cone", paths=(), raw_patterns=tuple(raw_lines))
    paths: list[str] = []
    for line in raw_lines:
        if line in ("/*", "!/", "!/*/"):
            continue
        candidate = line.strip("/")
        if not candidate:
            continue
        try:
            normalized = normalize_sparse_path(candidate)
        except ValueError:
            continue
        if normalized not in paths:
            paths.append(normalized)
    return SparseCheckoutSpec(mode="cone", paths=tuple(paths))


def resolve_sparse_spec(
    anchor: str | Path,
    *,
    sparse_paths: Sequence[str] | None = None,
    sparse_mode: str | None = None,
) -> SparseCheckoutSpec | None:
    """Resolve effective sparse checkout settings from explicit args and anchor state."""
    explicit_mode = normalize_sparse_mode(sparse_mode)
    explicit_paths = normalize_sparse_paths(sparse_paths)
    anchor_spec = inspect_anchor_sparse(anchor)
    if explicit_paths:
        mode = explicit_mode or (anchor_spec.mode if anchor_spec is not None else "cone")
        return SparseCheckoutSpec(mode=mode, paths=explicit_paths)
    if explicit_mode is not None:
        if anchor_spec is None:
            raise ValueError(
                "--sparse-mode requires at least one --sparse-path on a non-sparse repository"
            )
        if explicit_mode == anchor_spec.mode:
            return anchor_spec
        if explicit_mode == "cone" and anchor_spec.raw_patterns:
            raise ValueError(
                "cannot switch inherited no-cone patterns to --sparse-mode cone without explicit --sparse-path"
            )
        return SparseCheckoutSpec(mode=explicit_mode, paths=anchor_spec.paths)
    return anchor_spec


def add_sparse_args(parser: Any) -> None:
    """Register --sparse-path and --sparse-mode flags on a `create` subparser."""
    parser.add_argument(
        "--sparse-path",
        action="append",
        default=None,
        dest="sparse_paths",
        metavar="RELPATH",
        help="Materialize only the given repository-relative path(s) in the new worktree "
        "(repeatable). Uses `git worktree add --no-checkout` and `git sparse-checkout set` "
        "so the full repository is never checked out.",
    )
    parser.add_argument(
        "--sparse-mode",
        choices=("cone", "no-cone"),
        default=None,
        dest="sparse_mode",
        help="Sparse-checkout matching mode for --sparse-path or a sparse anchor "
        "('cone' includes root files; 'no-cone' materializes only the selected subtrees).",
    )


def record_fields_from_mapping(data: dict[str, Any]) -> tuple[str | None, list[str]]:
    raw_mode = data.get("sparse_mode")
    mode = str(raw_mode) if raw_mode and str(raw_mode).strip() else None
    raw_paths = data.get("sparse_paths")
    paths = (
        [str(p) for p in raw_paths if isinstance(p, str) and p.strip()]
        if isinstance(raw_paths, list) else []
    )
    return mode, paths


def record_kwargs(spec: SparseCheckoutSpec | None) -> dict[str, Any]:
    if spec is None:
        return {}
    return {"sparse_mode": spec.mode, "sparse_paths": list(spec.persisted_paths())}


def serialize_record_fields(record: Any, yaml_scalar: Any) -> str:
    import yaml

    out = ""
    if getattr(record, "sparse_mode", None):
        out += f"sparse_mode: {yaml_scalar(record.sparse_mode)}\n"
    if getattr(record, "sparse_paths", None):
        out += yaml.safe_dump({"sparse_paths": list(record.sparse_paths)}, sort_keys=False)
    return out


def create_sparse_worktree(
    anchor: str | Path,
    worktree_path: str,
    branch: str,
    start_point: str,
    spec: SparseCheckoutSpec,
) -> None:
    """Create a linked worktree with --no-checkout and materialize only *spec*."""
    from . import git_longpaths, git_ops

    git_ops.git(
        *git_longpaths.invocation_args(),
        "worktree", "add", "--no-checkout", worktree_path, "-b", branch, start_point, "--quiet",
        cwd=anchor,
    )
    try:
        apply_sparse_checkout(worktree_path, spec)
    except Exception:
        git_ops.git("worktree", "remove", worktree_path, "--force", cwd=anchor, check=False)
        git_ops.git("branch", "-D", branch, cwd=anchor, check=False)
        raise


def apply_sparse_checkout(worktree_path: str | Path, spec: SparseCheckoutSpec) -> None:
    """Configure sparse-checkout on a newly added --no-checkout worktree and materialize it."""
    from . import git_longpaths, git_ops

    target = Path(worktree_path)
    long_args = git_longpaths.invocation_args()
    if spec.mode == "cone":
        if spec.paths:
            git_ops.git(*long_args, "sparse-checkout", "set", "--cone", "--", *spec.paths, cwd=target)
        else:
            git_ops.git(*long_args, "sparse-checkout", "set", "--cone", cwd=target)
    else:
        patterns = ("\n".join(spec.non_cone_patterns()) + "\n").encode("utf-8")
        git_ops.git(
            *long_args, "sparse-checkout", "set", "--no-cone", "--stdin",
            cwd=target,
            input_data=patterns,
        )
    git_ops.git(*long_args, "checkout", "--quiet", "HEAD", cwd=target)
