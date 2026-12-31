"""Sub-directory targeting and explicit plugin-inheritance policy for sub-tree agents."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Mapping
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
    if _CONTROL_RE.search(raw):
        raise ValueError(f"subdir contains control characters: {raw!r}")
    value = raw.strip()
    if not value:
        raise ValueError("subdir cannot be empty")
    if _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(f"subdir must be relative, not drive-qualified: {raw!r}")
    if value.startswith("/") or value.startswith("\\"):
        raise ValueError(f"subdir must be relative, not rooted: {raw!r}")
    normalized = value.replace("\\", "/").rstrip("/")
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


_SHELL_WORD = r"""(?:[^'"\\\s;&|<>()]|'[^']*'|"[^"\\]*(?:\\.[^"\\]*)*"|\\.)+"""
_EMBEDDED_CD_RE = re.compile(
    rf"(^|[;\n]\s*|&&\s*)cd\s+(?:--\s+)?{_SHELL_WORD}(\s*(?:&&|;)\s*)",
)


def remote_subdir_guard_prelude(workspace_root: str, target_cwd: str) -> str:
    """Return a POSIX shell guard ensuring canonical *target_cwd* stays within *workspace_root*."""
    root_q = shlex.quote(workspace_root)
    sub_q = shlex.quote(target_cwd)
    return (
        f"(_ab_root=$(cd -P -- {root_q} && pwd -P) && "
        f"_ab_sub=$(cd -P -- {sub_q} && pwd -P) && "
        'case "$_ab_sub" in "$_ab_root"/*) ;; *) echo "subdir escapes workspace root" >&2; exit 1 ;; esac) '
        '|| { echo "subdir resolution failed" >&2; exit 1; } && '
    )


def retarget_acp_command_cwd(
    command: str,
    target_cwd: str | None,
    *,
    workspace_root: str | None = None,
) -> str:
    """Ensure a shell *command* enters *target_cwd* (with optional containment guard) before its ACP child."""
    if not target_cwd:
        return command
    quoted = shlex.quote(target_cwd)
    guard = (
        remote_subdir_guard_prelude(workspace_root, target_cwd)
        if workspace_root and workspace_root != target_cwd
        else ""
    )
    replacement_core = f"{guard}cd {quoted} && "
    matches = list(_EMBEDDED_CD_RE.finditer(command))
    if matches:
        last = matches[-1]
        return command[:last.start()] + last.group(1) + replacement_core + command[last.end():]
    return f"{replacement_core}{command}"


def retarget_container_inputs(
    container_target: dict[str, Any],
    prepared: dict[str, Any],
    remote_cwd: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Retarget the prepared or target container ACP command to *remote_cwd*."""
    ws_root = prepared.get("workspace_folder") or container_target.get("workspace_folder")
    root_str = str(ws_root) if isinstance(ws_root, str) and ws_root.strip() else None
    if prepared.get("acp_command"):
        prepared = {
            **prepared,
            "acp_command": retarget_acp_command_cwd(
                str(prepared["acp_command"]), remote_cwd, workspace_root=root_str,
            ),
        }
    elif container_target.get("acp_command"):
        container_target = {
            **container_target,
            "acp_command": retarget_acp_command_cwd(
                str(container_target["acp_command"]), remote_cwd, workspace_root=root_str,
            ),
        }
    return container_target, prepared


def resolve_guest_workspace_folder(target_or_mapping: Any) -> str | None:
    """Return the first non-empty guest ``workspace_folder`` without mutating metadata."""
    for key in ("venue", "container", "codespace"):
        block = (
            target_or_mapping.get(key)
            if isinstance(target_or_mapping, Mapping)
            else getattr(target_or_mapping, key, None)
        )
        if isinstance(block, Mapping):
            ws = block.get("workspace_folder")
            if isinstance(ws, str) and ws.strip():
                return ws.strip()
    return None


def effective_session_cwd(target: Any, base_cwd: str | None) -> str | None:
    """Apply ``target.subdir`` to *base_cwd* for ACP RPCs without mutating *target*."""
    subdir = getattr(target, "subdir", None)
    if not subdir or not base_cwd:
        return base_cwd
    if getattr(target, "type", None) == "local":
        return resolve_local_subdir(base_cwd, subdir)
    return resolve_remote_subdir(base_cwd, subdir) or base_cwd


def _is_driver_exec_venue(target: Any) -> bool:
    venue = getattr(target, "venue", None)
    return isinstance(venue, Mapping) and venue.get("transport") == "driver-exec"


def driver_exec_supports_subdir(target: Any) -> bool:
    """Whether a driver-exec venue explicitly advertises ``driver_exec_subdir`` support."""
    venue = getattr(target, "venue", None)
    if not isinstance(venue, Mapping) or venue.get("transport") != "driver-exec":
        return False
    caps = venue.get("capabilities")
    return isinstance(caps, Mapping) and bool(caps.get("driver_exec_subdir"))


def apply_container_exec_subdir_env(target: Any, env: dict[str, str]) -> None:
    """Populate ``AGENT_CONTAINERS_EXEC_SUBDIR`` for container command targets, failing closed."""
    subdir = getattr(target, "subdir", None)
    if not subdir:
        return
    if _is_driver_exec_venue(target) and not driver_exec_supports_subdir(target):
        raise RuntimeError(
            "subdir requires a driver-exec container provider declaring "
            "capabilities.driver_exec_subdir"
        )
    ws = resolve_guest_workspace_folder(target)
    if not ws:
        raise RuntimeError("subdir requires workspace_folder on container targets")
    resolve_remote_subdir(ws, subdir)
    env["AGENT_CONTAINERS_EXEC_SUBDIR"] = subdir


def session_isolation_readback(target: Any) -> dict[str, Any]:
    """Return normalized ``(subdir, effective_cwd, plugin_policy)`` readback for a session target."""
    subdir = getattr(target, "subdir", None)
    raw_policy = getattr(target, "plugin_policy", None)
    policy: PluginPolicy = "isolated" if raw_policy == "isolated" else "inherit"
    target_type = getattr(target, "type", None)
    raw_cwd = getattr(target, "cwd", None)
    if target_type == "local":
        base_cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else None
    else:
        base_cwd = resolve_guest_workspace_folder(target) or (
            raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() and raw_cwd != "." else None
        )
    if base_cwd is None or (target_type == "local" and base_cwd == "." and subdir is not None):
        eff_cwd = None
    else:
        try:
            eff_cwd = effective_session_cwd(target, base_cwd)
        except (ValueError, OSError, RuntimeError):
            eff_cwd = None
    return {
        "subdir": subdir,
        "effective_cwd": eff_cwd,
        "plugin_policy": policy,
    }


def check_reusable_session_boundaries(existing: Any, req: Any) -> str | None:
    """Return a conflict message if *existing* mismatches explicitly requested subtree/policy."""
    existing_target = existing.target
    if getattr(req, "subdir", None) is not None and existing_target.subdir != req.subdir:
        return (
            f"Existing session {existing.session_id} for caller '{req.caller_id}' "
            f"uses subdir={existing_target.subdir!r}, not requested {req.subdir!r}"
        )
    if getattr(req, "plugin_policy", None) is not None:
        stored_policy = existing_target.plugin_policy or "inherit"
        if stored_policy != req.plugin_policy:
            return (
                f"Existing session {existing.session_id} for caller '{req.caller_id}' "
                f"uses plugin_policy={stored_policy!r}, not requested {req.plugin_policy!r}"
            )
    return None


def _matches_dir_token(token: str, old_resolved: Path) -> tuple[bool, str]:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        quote = token[0]
        inner = token[1:-1].replace("''", "'") if quote == "'" else token[1:-1]
    else:
        quote = ""
        inner = token
    try:
        if Path(inner).resolve() == old_resolved:
            return True, quote
    except OSError:
        pass
    return False, ""


def _requote_dir_token(new_dir: str, quote: str) -> str:
    if quote == "'":
        return "'" + new_dir.replace("'", "''") + "'"
    if quote == '"':
        return '"' + new_dir.replace('"', '\\"') + '"'
    return new_dir


_DIR_VALUE_FLAGS = frozenset({"-c", "--execution-directory", "-executiondirectory"})
_DIR_PREFIX_FLAGS = ("-C=", "--execution-directory=", "-ExecutionDirectory=", "-executiondirectory=")


def retarget_managed_launch_cmd(cmd: list[str], old_dir: str, new_dir: str) -> list[str]:
    """Retarget native ``-C`` / ``--execution-directory`` / ``-ExecutionDirectory`` bindings in *cmd*."""
    old_resolved = Path(old_dir).resolve()
    out: list[str] = []
    i = 0
    while i < len(cmd):
        tok = cmd[i]
        low = tok.lower()
        if low in _DIR_VALUE_FLAGS and i + 1 < len(cmd):
            out.append(tok)
            matched, quote = _matches_dir_token(cmd[i + 1], old_resolved)
            out.append(_requote_dir_token(new_dir, quote) if matched else cmd[i + 1])
            i += 2
            continue
        replaced_prefix = False
        for prefix in _DIR_PREFIX_FLAGS:
            if low.startswith(prefix.lower()):
                val = tok[len(prefix):]
                matched, quote = _matches_dir_token(val, old_resolved)
                if matched:
                    out.append(tok[:len(prefix)] + _requote_dir_token(new_dir, quote))
                    replaced_prefix = True
                    break
        if replaced_prefix:
            i += 1
            continue
        if tok.startswith("[") and tok.endswith("]"):
            try:
                parsed = json.loads(tok)
                if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                    retargeted_list = retarget_managed_launch_cmd(parsed, old_dir, new_dir)
                    if retargeted_list != parsed:
                        out.append(json.dumps(retargeted_list))
                        i += 1
                        continue
            except Exception:
                pass
        out.append(tok)
        i += 1
    return out


def retarget_guest_shell_argv(argv: list[str], target_cwd: str | None) -> list[str]:
    """Retarget a shell-wrapped guest argv (e.g. ``bash -lc 'cd ... && ...'``) to *target_cwd*."""
    if not target_cwd or len(argv) < 3:
        return argv
    shell_name = posixpath.basename(argv[0])
    if shell_name in {"sh", "bash", "zsh", "dash"} and argv[1] in {"-c", "-lc"}:
        return [argv[0], argv[1], retarget_acp_command_cwd(argv[2], target_cwd), *argv[3:]]
    return argv


def apply_codespace_subtree(
    cs_target: dict[str, Any],
    base_workspace: str,
    *,
    subdir: str | None = None,
    plugin_policy: str | None = None,
) -> tuple[str, str]:
    """Apply subtree targeting & plugin policy to a resolved CodeSpace target."""
    if plugin_policy is not None:
        cs_target["plugin_policy"] = plugin_policy
    effective_cwd = resolve_remote_subdir(base_workspace, subdir) or base_workspace
    if subdir:
        cs_target["subdir"] = subdir
    acp_cmd = str(cs_target.get("acp_command") or "")
    if subdir and acp_cmd:
        acp_cmd = retarget_acp_command_cwd(acp_cmd, effective_cwd, workspace_root=base_workspace)
    return effective_cwd, acp_cmd


def restore_on_refresh(refreshed: Any, persisted: Any) -> Any:
    """Re-apply session-owned subdir/plugin_policy onto a refreshed provider target."""
    if getattr(persisted, "subdir", None) is not None or getattr(persisted, "plugin_policy", None) is not None:
        return apply_to_spawn_target(
            refreshed, subdir=persisted.subdir, plugin_policy=persisted.plugin_policy,
        )
    return refreshed


def apply_to_spawn_target(
    target: Any,
    *,
    subdir: str | None = None,
    plugin_policy: str | None = None,
) -> Any:
    """Apply validated sub-tree targeting and plugin isolation to *target*."""
    norm_subdir = normalize_subdir(subdir)
    norm_policy = normalize_plugin_policy(plugin_policy)
    if target.type == "remote-acp" and (norm_subdir is not None or norm_policy is not None):
        raise ValueError("subdir and plugin_policy are not supported for remote-acp targets")
    if norm_subdir is not None or norm_policy == "isolated":
        from .privileged_plugins import relay_agent

        if getattr(target, "elevated", False) or relay_agent(target) is not None:
            raise ValueError("subdir and plugin_policy='isolated' are not supported for elevated/privileged relay targets")
    if norm_subdir is not None:
        has_container = isinstance(target.container, Mapping) and bool(target.container.get("name"))
        has_codespace = isinstance(target.codespace, Mapping) and bool(target.codespace.get("name"))
        if target.type == "ssh":
            raise ValueError("subdir is not supported for SSH targets")
        if _is_driver_exec_venue(target) and not has_container:
            if not driver_exec_supports_subdir(target):
                raise ValueError(
                    "subdir requires a driver-exec container provider declaring "
                    "capabilities.driver_exec_subdir"
                )
            ws = resolve_guest_workspace_folder(target)
            if not ws:
                raise ValueError("subdir requires workspace_folder on driver-exec container targets")
            resolve_remote_subdir(ws, norm_subdir)
        elif target.type != "local" and not has_container and not has_codespace:
            raise ValueError(f"subdir is not supported for target type '{target.type}'")
        target.subdir = norm_subdir
        if target.type == "local" and not target.uses_worktree_owner and target.cwd and target.cwd != ".":
            resolve_local_subdir(target.cwd, norm_subdir)
    if norm_policy is not None:
        if norm_policy == "isolated":
            if target.type == "local":
                target.local_plugin_preparation = True
            _strip_automatic_plugin_args(target)
            if isinstance(target.container, dict):
                target.container = {**target.container, "plugin_policy": "isolated"}
            if isinstance(target.codespace, dict):
                target.codespace = {**target.codespace, "plugin_policy": "isolated"}
        target.plugin_policy = norm_policy
    return target
