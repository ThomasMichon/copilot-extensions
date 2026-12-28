"""Build filtered, topology-preserving local marketplace subsets."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from .conventions import LOCAL_MARKETPLACE_SOURCE_KINDS
from .execution import execution_environment
from .marketplace import Marketplace, load_marketplace, plugin_dir
from .payload import dependencies, plugin_manifest, publication_metadata, report_diagnostic
from .settings import (
    RepoPluginSettings, local_marketplace_path, marketplace_manifest_name,
    read_committed_repo_settings, read_repo_settings, split_source,
)
from .target import common_identity, owned_relative, repository_info

_EXCLUDED = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".test-venvs"}
_RELATIVE = re.compile(r"(?:\.\./)+[A-Za-z0-9_./-]+")
_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def selection_spec(value: object) -> dict[str, Any]:
    """Retain explicit booleans without imposing plugin identity syntax."""
    source: object
    enable: object
    if isinstance(value, str):
        source, enable = value, True
    elif isinstance(value, Mapping):
        source, enable = value.get("source"), value.get("enable", True)
    else:
        raise ValueError("Plugin selection must be a source string or mapping")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Plugin selection source must be a non-empty string")
    if not isinstance(enable, bool):
        raise ValueError("Plugin selection enable must be a boolean")
    allow_missing = value.get("allow_missing", False) if isinstance(value, Mapping) else False
    if not isinstance(allow_missing, bool):
        raise ValueError("Plugin selection allow_missing must be a boolean")
    return {"source": source, "enable": enable, **({"allow_missing": True} if allow_missing else {})}


def selection_cli_args(value: object) -> list[str]:
    """Encode install-only selections without overloading source strings."""
    spec = selection_spec(value)
    if spec.get("allow_missing"):
        return ["--stage-plugin-spec", json.dumps(spec, separators=(",", ":"))]
    return ["--stage-plugin" if spec["enable"] else "--stage-plugin-disabled", spec["source"]]


def selection_json(value: str) -> dict[str, Any]:
    """Decode an explicit structured CLI selection, without source-string overloading."""
    return selection_spec(json.loads(value))


def _validate_absence(root: Path, manifest: Marketplace | None, name: str) -> None:
    """An opt-out covers an absent entry, never an invalid catalog or payload."""
    from .marketplace import marketplace_manifest_path

    path = marketplace_manifest_path(root)
    if manifest is None or path is None:
        raise ValueError("Cannot allow a missing plugin from an invalid marketplace")
    for member in (root, path, *path.relative_to(root).parents):
        member = member if member.is_absolute() else root / member
        if member.is_symlink() or getattr(member.lstat(), "st_reparse_tag", False):
            raise ValueError("Linked marketplace evidence cannot authorize omission")
    raw = json.loads(path.read_text(encoding="utf-8"))
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict) or (
        "pluginRoot" in metadata and (
            not isinstance(metadata["pluginRoot"], str) or Path(metadata["pluginRoot"]).is_absolute()
        )
    ):
        raise ValueError("Cannot allow a missing plugin from malformed marketplace metadata")
    entries = raw.get("plugins")
    if (
        not isinstance(entries, list) or manifest.duplicates
        or any(not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
               or not entry["name"].strip() or not isinstance(entry.get("source"), (str, dict))
               for entry in entries)
    ):
        raise ValueError("Cannot allow a missing plugin from a malformed marketplace")
    if manifest.plugin_root:
        (root / manifest.plugin_root).resolve(strict=True).relative_to(root)
    if name in manifest.plugins:
        raise ValueError(f"Declared local plugin is invalid or unavailable: {name}")


def identity(source: str) -> tuple[str, str]:
    name, marketplace = split_source(source)
    if not _IDENTITY.fullmatch(name) or not _IDENTITY.fullmatch(marketplace):
        raise ValueError(f"Expected qualified plugin identity: {source}")
    return name, marketplace


def _allowed(path: Path) -> bool:
    name = path.name.lower()
    return not any(part in _EXCLUDED for part in path.parts) and not (
        name == ".env" or name.startswith(".env.")
        and not name.endswith((".example", ".sample", ".template"))
    )


def subset(
    root: Path, payload: Path, *, referenced_paths: set[Path] | None = None,
) -> bytes:
    """Preserve existing sibling references without flattening plugin trees.

    Required skill/reference and runtime paths extend the closure. Top-level
    documentation is copied as payload, never crawled for contribution links.
    References never authorize leaving the declaring marketplace.
    """
    root = root.resolve(strict=True)
    pending = [payload]
    files: dict[str, Path] = {}
    visited: set[Path] = set()
    while pending:
        path = pending.pop()
        if not _allowed(path.relative_to(root)) or path in visited:
            continue
        visited.add(path)
        if path.is_symlink() or getattr(path.lstat(), "st_reparse_tag", False):
            raise ValueError(f"Linked payload paths cannot be reflected: {path.name}")
        path.resolve(strict=True).relative_to(root)
        if path.is_dir():
            pending.extend(sorted(path.iterdir()))
            continue
        if not path.is_file():
            raise ValueError(f"Non-file payload member: {path.name}")
        files[path.relative_to(root).as_posix()] = path
        relative = path.relative_to(root)
        if path.name.lower() in {"readme.md", "contributing.md", "license"}:
            continue
        if path.name != "plugin.json" and not set(relative.parts).intersection(
            {"skills", "runbooks", "agents", "instructions", "references", "scripts", "hooks", "extensions"}
        ):
            continue
        if path.stat().st_size > 2_000_000:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeError:
            continue
        for match in _RELATIVE.finditer(text):
            for base in (path.parent, payload):
                candidate = Path(os.path.normpath(base / match.group().rstrip(".")))
                if candidate.exists():
                    resolved = candidate.resolve(strict=True)
                    # Script root expressions are context, not requests to
                    # recursively reflect the enclosing control checkout.
                    if candidate.is_dir() and payload.resolve().is_relative_to(resolved):
                        continue
                    resolved.relative_to(root)
                    if referenced_paths is not None:
                        referenced_paths.add(candidate)
                    pending.append(candidate)
                elif referenced_paths is not None and candidate.is_relative_to(root):
                    referenced_paths.add(candidate)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, path in sorted(files.items()):
            info = archive.gettarinfo(str(path), arcname=name)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            with path.open("rb") as stream:
                archive.addfile(info, stream)
    return gzip.compress(buffer.getvalue(), mtime=0)


def _plan_item(
    spec: object, owner: tuple[Path, RepoPluginSettings] | None,
    declarations: dict[str, dict[str, Any]], *, allow_external: bool = False,
    existing_root: Path | None = None, required: bool = True, local_mode: str = "copy",
    target_repository: str | None = None, target_source_roots: Sequence[Path] = (),
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Plan against supplied authority, without re-reading a generated overlay."""
    item = selection_spec(spec)
    source = item["source"]
    name, marketplace = identity(source)
    local = local_marketplace_path(marketplace, owner[1], repo_dir=owner[0]) if owner else None
    if local is not None:
        owner = cast(tuple[Path, RepoPluginSettings], owner)
        authored_local = local
        local = local.resolve(strict=True)
        base = owner[0].resolve()
        external = not local.is_relative_to(base)
        if external and allow_external:
            base = local
        manifest = load_marketplace(local)
        if manifest is not None and manifest.name != marketplace_manifest_name(marketplace, owner[1]):
            raise ValueError(f"Required local marketplace identity mismatch: {marketplace}")
        payload = plugin_dir(manifest, name) if manifest else None
        if payload is None:
            if manifest is not None and name in manifest.plugins and isinstance(manifest.plugins[name].source, dict):
                raise ValueError(f"Acquisition of a remote-source entry in a local catalog is not supported: {source}")
            if item.get("allow_missing"):
                if authored_local.is_symlink() or getattr(authored_local.lstat(), "st_reparse_tag", False):
                    raise ValueError("Linked marketplace evidence cannot authorize omission")
                if external and not allow_external:
                    raise ValueError(f"Local marketplace escapes declaring checkout: {marketplace}")
                _validate_absence(local, manifest, name)
            if not required:
                return None
            raise ValueError(f"Required local plugin is absent: {source}")
        declared = plugin_manifest(payload)
        item["catalog"], item["entry"] = publication_metadata(local, source)
        item["requirements"] = dependencies(declared, marketplace)
        definition = owner[1].marketplaces[marketplace]
        item["local_source"] = {
            "definition": definition, "authored_absolute": Path(definition["source"]["path"]).is_absolute(),
            "marketplace_root": str(local),
        }
        if item["local_source"]["authored_absolute"] and target_repository:
            descriptor = owned_relative(local, payload, target_repository, target_source_roots, environment)
            if descriptor is not None:
                item["target_relative"] = descriptor
                return item
        if external and not allow_external:
            raise ValueError(f"Local marketplace escapes declaring checkout: {marketplace}")
        if local_mode == "reference":
            item["reference"] = {
                "marketplace_root": str(local), "payload": str(payload),
                "definition": {
                    **owner[1].marketplaces[marketplace],
                    "source": {**owner[1].marketplaces[marketplace]["source"], "path": str(local)},
                },
            }
        elif existing_root is not None and payload.is_relative_to(existing_root):
            item["local_path"] = str(payload)
        else:
            content = subset(base, payload)
            item.update(
                archive=base64.b64encode(content).decode("ascii"),
                digest=hashlib.sha256(content).hexdigest(),
                relative=payload.relative_to(base).as_posix(),
            )
    else:
        remote_definition = declarations.get(marketplace)
        if not remote_definition:
            item["resolve_on_target"] = True
            return item
        kind = remote_definition.get("source", {}).get("source")
        if kind in {"directory", "local"}:
            raise ValueError(f"Local marketplace has no declaring checkout: {marketplace}")
        item["marketplace"] = remote_definition
    return item


def build_plan(
    specs: list[dict[str, Any]], repo_roots: list[Path],
    *, marketplaces: dict[str, dict[str, Any]] | None = None,
    allow_external: bool = False, existing_root: Path | None = None,
    local_mode: str = "copy",
    target_checkout: Path | None = None, target_repository: str | None = None,
    target_source_roots: Sequence[Path] = (), environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve local sources first-wins; remote sources remain install requests."""
    if local_mode not in {"copy", "reference"}:
        raise ValueError("Unknown local payload preparation mode")
    declarations = dict(marketplaces or {})
    owners = {}
    bound_roots = list(target_source_roots)
    if target_checkout is not None:
        environment = execution_environment(
            os.environ if environment is None else environment, target_checkout,
        )
        target_info = repository_info(Path(target_checkout), environment)
        if target_info is None:
            raise ValueError("Target checkout has no Git repository identity")
        target_repository = target_repository or common_identity(target_info)
        bound_roots.append(target_checkout)
    if bound_roots and not target_repository:
        raise ValueError("Registered target source roots require an exact target repository identity")
    for root in repo_roots:
        settings = read_repo_settings(root)
        for key, definition in settings.marketplaces.items():
            if key not in owners:
                owners[key] = (root, settings)
                declarations[key] = definition
    if local_mode == "reference" and any(
        identity(selection_spec(spec)["source"])[1] == "copilot-extensions"
        for spec in specs
    ):
        from .promoted_override import (
            MARKETPLACE_NAME as _PROMOTED_MP,
            PromotedOverrideError,
            configured_promoted_footprint_root,
            resolve_promoted_marketplace_override,
        )

        configured_root = configured_promoted_footprint_root(env=environment)
        external_owner = False
        existing_owner = owners.get(_PROMOTED_MP)
        if existing_owner is not None and configured_root is not None:
            owner_root, owner_settings = existing_owner
            existing_local = local_marketplace_path(_PROMOTED_MP, owner_settings, repo_dir=owner_root)
            if existing_local is not None:
                try:
                    external_owner = not existing_local.resolve(strict=False).is_relative_to(
                        configured_root.resolve(strict=False),
                    )
                except OSError:
                    external_owner = False
        if not external_owner and target_checkout is not None and configured_root is not None:
            from .registration import _operator_settings, strict_json
            from .target import _repository_lines

            target_path = Path(target_checkout)
            lines = _repository_lines(
                target_path, ["--show-toplevel", "--absolute-git-dir"], environment,
            )
            if lines is not None and len(lines) == 2:
                target_root = Path(lines[0]).resolve(strict=True)
                target_git_dir = Path(lines[1]).resolve(strict=True)
                target_receipt = strict_json(
                    target_git_dir / "copilot-venue-plugins" / "ownership.json"
                )
                target_settings = _operator_settings(target_root, target_receipt)
            else:
                target_root = target_path.resolve(strict=True)
                target_settings = read_repo_settings(target_root)
            target_local = local_marketplace_path(_PROMOTED_MP, target_settings, repo_dir=target_root)
            if target_local is not None:
                try:
                    external_owner = not target_local.resolve(strict=False).is_relative_to(
                        configured_root.resolve(strict=False),
                    )
                except OSError:
                    external_owner = False
            if external_owner:
                owners[_PROMOTED_MP] = (target_root, target_settings)
                if _PROMOTED_MP in target_settings.marketplaces:
                    declarations[_PROMOTED_MP] = target_settings.marketplaces[_PROMOTED_MP]
        if not external_owner:
            override = resolve_promoted_marketplace_override(env=environment)
            if override is not None:
                catalog = load_marketplace(override.marketplace_dir)
                if catalog is None or catalog.name != _PROMOTED_MP:
                    raise PromotedOverrideError(
                        f"Promoted marketplace at {override.marketplace_dir} does not declare "
                        f"marketplace name {_PROMOTED_MP!r}"
                    )
                definition = override.marketplace_definition()
                declarations[_PROMOTED_MP] = definition
                owners[_PROMOTED_MP] = (
                    override.marketplace_dir,
                    RepoPluginSettings(marketplaces={_PROMOTED_MP: definition}),
                )
    elif local_mode == "copy" and any(
        identity(selection_spec(spec)["source"])[1] == "copilot-extensions"
        for spec in specs
    ):
        from .promoted_override import (
            MARKETPLACE_NAME as _PROMOTED_MP,
            is_host_promoted_overlay,
        )

        existing_owner = owners.get(_PROMOTED_MP)
        if existing_owner is not None:
            owner_root, owner_settings = existing_owner
            if is_host_promoted_overlay(
                _PROMOTED_MP, owner_root, owner_settings, env=environment,
            ):
                overlay_def = owner_settings.marketplaces.get(_PROMOTED_MP)
                replacement: tuple[Path, RepoPluginSettings, dict[str, Any]] | None = None
                for candidate_root in repo_roots:
                    effective = owner_settings if candidate_root == owner_root else read_repo_settings(candidate_root)
                    if _PROMOTED_MP not in effective.marketplaces:
                        continue
                    if is_host_promoted_overlay(_PROMOTED_MP, candidate_root, effective, env=environment):
                        committed = read_committed_repo_settings(candidate_root)
                        if _PROMOTED_MP not in committed.marketplaces:
                            continue
                        candidate_def = committed.marketplaces[_PROMOTED_MP]
                        candidate_settings = RepoPluginSettings(
                            enabled=effective.enabled,
                            marketplaces={**effective.marketplaces, _PROMOTED_MP: candidate_def},
                        )
                    else:
                        candidate_def = effective.marketplaces[_PROMOTED_MP]
                        candidate_settings = effective
                    replacement = (candidate_root, candidate_settings, candidate_def)
                    break
                if replacement is not None:
                    rep_root, rep_settings, rep_def = replacement
                    owners[_PROMOTED_MP] = (rep_root, rep_settings)
                    declarations[_PROMOTED_MP] = rep_def
                else:
                    owners.pop(_PROMOTED_MP, None)
                    caller_def = (marketplaces or {}).get(_PROMOTED_MP)
                    caller_kind = (
                        caller_def.get("source", {}).get("source")
                        if isinstance(caller_def, dict) and isinstance(caller_def.get("source"), dict)
                        else None
                    )
                    if (
                        caller_def is not None
                        and caller_def != overlay_def
                        and caller_kind not in LOCAL_MARKETPLACE_SOURCE_KINDS
                    ):
                        declarations[_PROMOTED_MP] = caller_def
                    elif declarations.get(_PROMOTED_MP) == overlay_def:
                        declarations.pop(_PROMOTED_MP, None)
    plugins = []
    visited = set()
    for spec in specs:
        normalized = selection_spec(spec)
        source = normalized["source"]
        if source in visited:
            continue
        visited.add(source)
        _name, marketplace = identity(source)
        planned = _plan_item(
            normalized, owners.get(marketplace), declarations,
            allow_external=allow_external, existing_root=existing_root,
            required=not normalized.get("allow_missing", False),
            local_mode=local_mode,
            target_repository=target_repository, target_source_roots=bound_roots, environment=environment,
        )
        plugins.append(planned if planned is not None else {**normalized, "resolve_on_target": True})
    return {
        "plugins": plugins, "marketplaces": declarations,
        **({"target_repository": target_repository} if target_repository else {}),
    }


def plan_digest(plan: dict[str, Any]) -> str:
    """Identify producer inputs without persisting their contents in a receipt."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build_prepare_python(
    plan: dict[str, Any], repo: str, *, include_prepared_context: bool = False,
) -> str:
    """Build the stdlib-only engine for streaming to the receiver's Python."""
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("Plugin preparation requires the execution checkout")
    package = Path(__file__).parent
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path in sorted(package.glob("*.py")):
            archive.add(path, arcname=f"plugin_resolve/{path.name}")
    encoded = base64.b64encode(gzip.compress(buffer.getvalue(), mtime=0)).decode("ascii")
    request = base64.b64encode(json.dumps({
        **plan, "repo": repo,
    }).encode()).decode("ascii")
    return (
        "import base64,io,tarfile,pathlib,hashlib,sys,json,uuid,os\n"
        f"content=base64.b64decode({encoded!r})\n"
        "root=pathlib.Path.home()/'.acp-staged-plugins'/'helpers'/hashlib.sha256(content).hexdigest()\n"
        "root.mkdir(parents=True,exist_ok=True)\n"
        "with tarfile.open(fileobj=io.BytesIO(content)) as archive:\n"
        "    for member in archive.getmembers():\n"
        "        destination=root/member.name\n"
        "        content=archive.extractfile(member).read()\n"
        "        if not destination.exists() or destination.read_bytes()!=content:\n"
        "            destination.parent.mkdir(parents=True,exist_ok=True)\n"
        "            pending=destination.with_name(destination.name+'.'+uuid.uuid4().hex)\n"
        "            pending.write_bytes(content)\n"
        "            os.replace(pending,destination)\n"
        "sys.path.insert(0,str(root))\n"
        "from plugin_resolve.preparation import prepare\n"
        f"request=json.loads(base64.b64decode({request!r}))\n"
        "diagnostics=[]\n"
        "context={}\n"
        "prepared=prepare(request,diagnostics=diagnostics,prepared_context=context)\n"
        "if diagnostics: print('__VENUE_REQUIREMENTS__'+json.dumps(diagnostics))\n"
        "print('__VENUE_PLUGINS__'+json.dumps(prepared))\n"
        + ("print('__VENUE_PLUGIN_CONTEXT__'+json.dumps({'version':1,**context}))\n"
           if include_prepared_context else "")
    )


def build_prepare_script(
    plan: dict[str, Any], repo: str, *, include_prepared_context: bool = False,
) -> str:
    """Ship the stdlib-only engine over an existing POSIX script transport."""
    return (
        "set -e\npython3 - <<'VENUE_PLUGIN_PREPARE'\n"
        + build_prepare_python(plan, repo, include_prepared_context=include_prepared_context)
        + "VENUE_PLUGIN_PREPARE\n"
    )


def parse_prepared_context(output: str, *, expected_repo: str | None = None) -> dict[str, Any]:
    """Read opt-in effective-selection metadata without changing dir parsing."""
    lines = output.splitlines()
    directories = next(
        ((index, json.loads(line.removeprefix("__VENUE_PLUGINS__")))
         for index, line in reversed(list(enumerate(lines))) if line.startswith("__VENUE_PLUGINS__")),
        None,
    )
    for index, line in reversed(list(enumerate(lines))):
        if line.startswith("__VENUE_PLUGIN_CONTEXT__"):
            context = json.loads(line.removeprefix("__VENUE_PLUGIN_CONTEXT__"))
            if (
                not isinstance(context, dict) or type(context.get("version")) is not int
                or context["version"] != 1
                or not isinstance(context.get("cwd"), str) or not context["cwd"].strip()
                or not isinstance(context.get("plugins"), list)
                or not isinstance(context.get("logical_payloads"), dict)
            ):
                raise ValueError("Invalid prepared plugin context")
            if directories is None or index < directories[0] or context["logical_payloads"] != directories[1]:
                raise ValueError("Prepared plugin context does not match the final directory frame")
            if expected_repo is not None:
                import ntpath
                import posixpath

                normalize: Callable[[str], str] = (
                    ntpath.normcase if ntpath.splitdrive(expected_repo)[0] else lambda value: value
                )
                path = ntpath if ntpath.splitdrive(expected_repo)[0] else posixpath
                if normalize(path.normpath(context["cwd"])) != normalize(path.normpath(expected_repo)):
                    raise ValueError("Prepared plugin context does not match the execution checkout")
            for item in context["plugins"]:
                if not isinstance(item, dict) or not isinstance(item.get("projected_source"), str):
                    raise ValueError("Invalid prepared plugin identity")
                identity(item["projected_source"])
            logical = {item.get("logical_source") or item["projected_source"] for item in context["plugins"]}
            if logical != set(context["logical_payloads"]):
                raise ValueError("Prepared plugin identities do not cover the final directory frame")
            return context
    raise ValueError("Plugin preparation returned no compiled context")


def parse_prepared(output: str) -> list[str]:
    for line in output.splitlines():
        if line.startswith("__VENUE_REQUIREMENTS__"):
            for item in json.loads(line.removeprefix("__VENUE_REQUIREMENTS__")):
                report_diagnostic(item)
    for line in reversed(output.splitlines()):
        if line.startswith("__VENUE_PLUGINS__"):
            return list(json.loads(line.removeprefix("__VENUE_PLUGINS__")).values())
    raise RuntimeError("Target preparation returned no plugin result")


def parse_execution_checkout(output: str) -> str:
    """Read the existing Worktrees `resolve --json --dry-run` launch contract."""
    data = json.loads(output)
    if not isinstance(data, dict):
        raise ValueError("Venue worktree resolver returned a non-object execution plan")
    launch = data.get("launch", data)
    if not isinstance(launch, dict):
        raise ValueError("Venue worktree resolver returned a non-object launch plan")
    path = launch.get("work_dir")
    if launch.get("action") != "exec" or not launch.get("worktree_id") or not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("Venue worktree resolver did not return a local execution checkout")
    return path
