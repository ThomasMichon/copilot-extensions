"""Sub-directory targeting and explicit plugin-inheritance policy for sub-tree agents."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any, Literal

PluginPolicy = Literal["inherit", "isolated"]
VALID_PLUGIN_POLICIES: tuple[PluginPolicy, ...] = ("inherit", "isolated")

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def normalize_subdir(raw: str | None) -> str | None:
    """Validate and normalize a repository-relative subdirectory path."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("subdir must be a string")
    value = raw.strip()
    if not value:
        raise ValueError("subdir cannot be empty")
    if _CONTROL_RE.search(value):
        raise ValueError(f"subdir contains control characters: {raw!r}")
    if _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(f"subdir must be relative, not drive-qualified: {raw!r}")
    if value.startswith("\\\\") or value.startswith("//"):
        raise ValueError(f"subdir must be relative, not UNC/network-prefixed: {raw!r}")
    normalized = value.replace("\\", "/").strip("/")
    if not normalized:
        raise ValueError(f"subdir must name a subdirectory, not the workspace root: {raw!r}")
    segments = [segment for segment in normalized.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(f"subdir cannot contain '.' or '..' traversal: {raw!r}")
    return "/".join(segments)


def normalize_plugin_policy(raw: str | None) -> PluginPolicy | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value == "inherit":
        return "inherit"
    if value == "isolated":
        return "isolated"
    raise ValueError(f"invalid plugin_policy {raw!r}: expected 'inherit' or 'isolated'")


def cli_kwargs(args: Any) -> dict[str, Any]:
    """Extract optional subtree/plugin-policy kwargs from parsed CLI args."""
    out: dict[str, Any] = {}
    if getattr(args, "subdir", None) is not None:
        out["subdir"] = args.subdir
    if getattr(args, "plugin_policy", None) is not None:
        out["plugin_policy"] = args.plugin_policy
    return out


def subtree_kwargs(subdir: str | None, plugin_policy: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if subdir is not None:
        out["subdir"] = subdir
    if plugin_policy is not None:
        out["plugin_policy"] = plugin_policy
    return out


def add_subtree_args(parser: Any) -> None:
    """Register --subdir and --plugin-policy flags on the `create` parser."""
    parser.add_argument(
        "--subdir",
        dest="subdir",
        default=None,
        metavar="RELPATH",
        help="Start and resume this session inside a repository-relative subdirectory "
        "(resolved against --target-dir / local worktree or container/CodeSpace workspace_folder).",
    )
    parser.add_argument(
        "--plugin-policy",
        dest="plugin_policy",
        choices=VALID_PLUGIN_POLICIES,
        default=None,
        help="Control parent-repository plugin inheritance ('inherit' default; "
        "'isolated' skips parent related.yaml and provider default plugin projection).",
    )


def resolve_local_subdir(base_dir: str | Path, subdir: str) -> str:
    """Resolve *subdir* under *base_dir* and refuse missing or symlink-escaping paths."""
    rel = normalize_subdir(subdir)
    assert rel is not None
    base = Path(base_dir).resolve()
    candidate = base / rel
    if not candidate.exists() or not candidate.is_dir():
        raise ValueError(f"subdir '{rel}' does not exist under '{base}'")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"subdir '{rel}' escapes workspace root '{base}'")
    return str(resolved)


def resolve_remote_subdir(workspace_folder: str | None, subdir: str | None) -> str | None:
    """Join a validated POSIX *subdir* beneath *workspace_folder* without escaping it."""
    if not subdir:
        return workspace_folder
    rel = normalize_subdir(subdir)
    assert rel is not None
    if not workspace_folder:
        return rel
    base = posixpath.normpath(workspace_folder)
    joined = posixpath.normpath(posixpath.join(base, rel))
    prefix = base.rstrip("/") + "/"
    if not joined.startswith(prefix):
        raise ValueError(f"subdir '{rel}' escapes remote workspace '{workspace_folder}'")
    return joined


def _strip_automatic_plugin_args(target: Any) -> None:
    """Drop bridge-injected automatic plugin args while keeping explicit caller args."""
    static_args = getattr(target, "static_plugin_args", None)
    if static_args is not None:
        base = list(static_args.get("base") or [])
        automatic = list(static_args.get("automatic") or [])
        original = [*base, *automatic]
        current = list(getattr(target, "copilot_args", None) or [])
        if current[:len(original)] == original:
            target.copilot_args = [*base, *current[len(original):]]
        target.static_plugin_args = {"base": base, "automatic": []}


def apply_to_spawn_target(
    target: Any,
    *,
    subdir: str | None = None,
    plugin_policy: str | None = None,
) -> Any:
    """Apply validated sub-tree targeting and plugin isolation to *target*."""
    norm_subdir = normalize_subdir(subdir)
    norm_policy = normalize_plugin_policy(plugin_policy)
    if norm_subdir is not None:
        target.subdir = norm_subdir
        if target.type == "local" and target.cwd and target.cwd != ".":
            target.cwd = resolve_local_subdir(target.cwd, norm_subdir)
            target.explicit_cwd = True
        elif isinstance(target.container, dict) and target.container.get("workspace_folder"):
            target.container = {
                **target.container,
                "workspace_folder": resolve_remote_subdir(target.container["workspace_folder"], norm_subdir),
            }
        elif isinstance(target.codespace, dict) and target.codespace.get("workspace_folder"):
            target.codespace = {
                **target.codespace,
                "workspace_folder": resolve_remote_subdir(target.codespace["workspace_folder"], norm_subdir),
            }
    if norm_policy is not None:
        target.plugin_policy = norm_policy
        if norm_policy == "isolated":
            target.local_plugin_preparation = False
            _strip_automatic_plugin_args(target)
            if isinstance(target.container, dict):
                target.container = {**target.container, "plugin_policy": "isolated"}
            if isinstance(target.codespace, dict):
                target.codespace = {**target.codespace, "plugin_policy": "isolated"}
    return target
