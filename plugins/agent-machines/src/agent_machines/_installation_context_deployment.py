# ruff: noqa: F401,F821
# Executed into installation_context.py's shared module globals.
from __future__ import annotations

RUNTIME_DEPLOYMENT_SCHEMA = "copilot-extensions.runtime-deployment"
RUNTIME_DEPLOYMENT_FILE = "runtime-deployment.json"
RUNTIME_PROFILE_RECOVERY = (
    "Runtime profile intent requires a profile-aware construction lifecycle; "
    "ordinary plugin publication cannot ignore it."
)


def _runtime_download_origins(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 256:
        _fail("runtimeProfiles.downloadOrigins must be a bounded JSON array.")
    result = []
    for origin in value:
        if (
            not isinstance(origin, str) or not origin.isascii() or len(origin) > 2048
            or any(character.isspace() or ord(character) < 32 for character in origin)
            or "\\" in origin
        ):
            _fail("runtimeProfiles.downloadOrigins requires exact HTTPS origins.")
        try:
            parsed = urlsplit(origin)
            host, port = parsed.hostname, parsed.port
            if (
                parsed.scheme != "https" or not host
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or port == 0
            ):
                raise ValueError
            if ":" in host:
                if re.fullmatch(r"[0-9a-f:]+", host) is None:
                    raise ValueError
                ipaddress.IPv6Address(host)
                host = "[" + host + "]"
            elif not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError
            canonical = "https://" + host
            if port is not None and port != 443:
                canonical += ":" + str(port)
        except ValueError:
            _fail("runtimeProfiles.downloadOrigins requires exact HTTPS origins.")
        if canonical in result:
            _fail("runtimeProfiles.downloadOrigins contains duplicate origins.")
        result.append(canonical)
    return sorted(result)


def _runtime_profile_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= {
        "allowSourceFallback", "backend", "downloadOrigins",
    }:
        _fail("runtimeProfiles has unsupported settings.")
    result = dict(value)
    if "allowSourceFallback" in result and not isinstance(result["allowSourceFallback"], bool):
        _fail("runtimeProfiles.allowSourceFallback must be a JSON boolean.")
    if "backend" in result and (
        not isinstance(result["backend"], str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", result["backend"]) is None
    ):
        _fail("runtimeProfiles.backend must be an explicit opaque capability reference.")
    if "downloadOrigins" in result:
        result["downloadOrigins"] = _runtime_download_origins(result["downloadOrigins"])
    return result


def _runtime_profile_selection(
    settings: Mapping[str, Any], *, backend: str | None,
    retained_backend: str | None, existing_installation: bool,
) -> dict[str, Any]:
    settings = _runtime_profile_settings(settings)
    for selection in (backend, retained_backend):
        if selection is not None:
            _runtime_profile_settings({"backend": selection})
    if not isinstance(existing_installation, bool):
        _fail("existing_installation must be a boolean.")
    configured = settings.get("backend")
    if backend is not None and configured is not None and backend != configured:
        _fail("Explicit runtime backend conflicts with the installation-owned policy.")
    selected = backend or configured or retained_backend
    if selected is None:
        if existing_installation:
            _fail("An unprofiled runtime requires an explicit migration capability.")
        selected = "cpu"
    result = {
        "preferArtifact": True,
        "allowSourceFallback": settings.get("allowSourceFallback", True),
        "backend": selected,
    }
    if settings.get("downloadOrigins"):
        result["downloadOrigins"] = settings["downloadOrigins"]
    return result


def _deployment_owner(
    resolution: Mapping[str, Any], arguments: Mapping[str, Any],
) -> dict[str, Any]:
    provenance = resolve_payload_source(
        **{
            key: arguments[key]
            for key in (
                "payload_root", "plugin_id", "copilot_home", "project_root",
                "source_descriptor", "marketplace_key", "environment", "durable_home",
            )
            if key in arguments
        },
    )
    if (
        not (
            resolution["status"] == "ready"
            or (resolution["status"] == "deactivation-required"
                and resolution["actualMode"] == "namespaced")
        )
        or resolution["actualMode"] not in {"legacy", "namespaced"}
        or provenance["marketplaceId"] != resolution["marketplaceId"]
        or provenance["pluginId"] != resolution["pluginId"]
    ):
        _fail("Runtime deployment requires a resolved installation owner.")
    return {
        "sourceFingerprint": provenance["sourceFingerprint"],
        "pluginId": resolution["pluginId"],
        "mode": resolution["actualMode"],
        "runtimeRoot": resolution["runtimeRoot"],
        "environment": resolution["environment"],
    }


def _deployment_policy(
    path: Path, resolution: Mapping[str, Any], arguments: Mapping[str, Any],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "state": "missing",
        "managed": False,
        "allowPluginPublication": True,
        "reason": "deployment-default-standalone",
        "owner": None,
        "diagnostic": None,
        "recovery": None,
    }
    try:
        path.lstat()
    except FileNotFoundError:
        return result
    except OSError as error:
        result["diagnostic"] = str(error)
    result.update(
        state="invalid", managed=None, allowPluginPublication=False,
        reason="deployment-policy-invalid",
        recovery="Repair the installation-owned runtime deployment policy explicitly.",
    )
    if result["diagnostic"] is not None:
        return result
    try:
        # Do not canonicalize the leaf before inspecting it: that would turn
        # an injected policy symlink into an apparently ordinary JSON file.
        content = _read_regular_file_bytes(
            path, label="Runtime deployment policy", require_stable_identity=True,
        )
        policy = json.loads(
            content.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys,
        )
        if not isinstance(policy, Mapping):
            _fail("Runtime deployment policy must be a JSON object.")
        if _exact_property(policy, "schema") != RUNTIME_DEPLOYMENT_SCHEMA:
            _fail("Runtime deployment policy has an invalid schema.")
        version = _exact_property(policy, "version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            _fail("Runtime deployment policy version must be a positive integer.")
        if version > 1:
            result.update(
                state="unsupported", reason="deployment-policy-version-unsupported",
                diagnostic=f"Runtime deployment policy version {version} is unsupported.",
            )
            return result
        required = {"schema", "version", "owner", "managed"}
        if not required <= set(policy) or not set(policy) <= required | {"runtimeProfiles"}:
            _fail("Runtime deployment policy has missing or unsupported fields.")
        profiles = (
            _runtime_profile_settings(_exact_property(policy, "runtimeProfiles"))
            if "runtimeProfiles" in policy else None
        )
        managed = _exact_property(policy, "managed")
        if not isinstance(managed, bool):
            _fail("Runtime deployment policy managed must be a JSON boolean.")
        owner = _exact_property(policy, "owner")
        expected = _deployment_owner(resolution, arguments)
        if not isinstance(owner, Mapping) or dict(owner) != expected:
            _fail("Runtime deployment policy belongs to another installation or environment.")
        result.update(
            state="valid", managed=managed,
            allowPluginPublication=not managed and profiles is None,
            reason=(
                "deployment-managed" if managed else
                "runtime-profile-consumer-required" if profiles is not None else
                "deployment-explicit-standalone"
            ),
            owner=expected,
            recovery=(
                "Use explicit installation management to install or update this runtime; "
                "plugin bootstrap and first use may not publish it."
                if managed else RUNTIME_PROFILE_RECOVERY if profiles is not None else None
            ),
        )
        if profiles is not None:
            result["runtimeProfiles"] = profiles
    except (InstallationContextError, OSError, UnicodeError, json.JSONDecodeError) as error:
        result["diagnostic"] = str(error)
    return result


@_validation_scope
def resolve_runtime_deployment(**arguments: Any) -> dict[str, Any]:
    """Read plugin-publication policy without selecting, installing or authorizing a runtime."""
    try:
        resolution = resolve_installation_mode(**arguments)
    except OSError as error:
        _fail(f"Cannot resolve runtime deployment installation: {error}")
    runtime_root = resolution["runtimeRoot"]
    if runtime_root is None:
        # An unattributed standalone legacy bootstrap still has a governed
        # legacy root. Inspect its policy too; missing provenance must never
        # turn an existing managed/invalid policy into a standalone default.
        runtime_root = resolution["legacy"]["root"]
    policy = _deployment_policy(
        Path(runtime_root) / RUNTIME_DEPLOYMENT_FILE, resolution, arguments,
    )
    return {**resolution, "deployment": policy}


@_validation_scope
def resolve_runtime_profile_policy(
    *, backend: str | None = None, retained_backend: str | None = None,
    existing_installation: bool = False, **arguments: Any,
) -> dict[str, Any]:
    """Read owner-bound selection intent, not record approval or permission to install."""
    resolution = resolve_runtime_deployment(**arguments)
    deployment = resolution["deployment"]
    result: dict[str, Any] = {
        "status": "blocked", "reason": "runtime-profile-owner-unresolved",
        "owner": None, "selection": None, "policyId": None,
    }
    if resolution["status"] != "ready" or resolution.get("reason") == "activation-required":
        return {**resolution, "runtimeProfiles": result}
    if deployment["state"] not in {"missing", "valid"}:
        result["reason"] = deployment["reason"]
        return {**resolution, "runtimeProfiles": result}
    owner = _deployment_owner(resolution, arguments)
    selection = _runtime_profile_selection(
        deployment.get("runtimeProfiles", {}), backend=backend,
        retained_backend=retained_backend, existing_installation=existing_installation,
    )
    identity = {
        "schema": "copilot-extensions.runtime-profile-policy", "version": 1,
        "owner": owner, "selection": selection,
        "managed": deployment["managed"],
        "allowPluginPublication": deployment["allowPluginPublication"],
        "profileAwarePublicationRequired": "runtimeProfiles" in deployment,
    }
    digest = hashlib.sha256(json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")).hexdigest()
    result.update(
        status="ready", reason="runtime-profile-policy-resolved",
        owner=owner, selection=selection, policyId=f"sha256:{digest}",
    )
    return {**resolution, "runtimeProfiles": result}


_PROMOTED_OVERRIDE_ENV = "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"
_PROMOTED_OVERRIDE_FILE = "promoted-footprint-override.json"
_PROMOTED_OVERRIDE_SCHEMA = "copilot-extensions.promoted-footprint-override"
_PROMOTED_MANIFEST_FILE = "promoted-footprint.json"
_PROMOTED_MANIFEST_SCHEMA = "copilot-extensions.promoted-footprint"
_PROMOTED_PIPELINE_STATE = ".github/release-pipeline-state.json"
_PROMOTED_PIPELINE_SCHEMA = "copilot-extensions.release-pipeline-state"
_PROMOTED_OVERLAY_LEDGER = Path("agent-worktrees") / "promoted-footprint-overlays.json"
_PROMOTED_OVERLAY_LEDGER_SCHEMA = "copilot-extensions.promoted-footprint-overlays"
_PROMOTED_SHA40 = re.compile(r"[0-9a-f]{40}", flags=re.ASCII)
_PROMOTED_MARKETPLACE_MANIFESTS = (
    (".github", "plugin", "marketplace.json"),
    (".claude-plugin", "marketplace.json"),
)
_PROMOTED_PLUGIN_MANIFESTS = (
    ("plugin.json",),
    (".github", "plugin", "plugin.json"),
    (".claude-plugin", "plugin.json"),
)


def _is_ordinary_path_chain(path: Path) -> bool:
    if ".." in path.parts:
        return False
    cursor = Path(os.path.abspath(str(path)))
    while True:
        if _is_link_or_junction(cursor):
            return False
        if cursor.parent == cursor:
            return True
        cursor = cursor.parent


def _has_ordinary_plugin_json(plugin_dir: Path) -> bool:
    for rel_parts in _PROMOTED_PLUGIN_MANIFESTS:
        cursor = plugin_dir
        linked = False
        for part in rel_parts:
            cursor = cursor / part
            if _is_link_or_junction(cursor):
                linked = True
                break
        if linked:
            return False
        if os.path.lexists(cursor):
            return cursor.is_file()
    return False


def _has_valid_marketplace_manifest(mp_dir: Path) -> bool:
    if os.path.lexists(mp_dir / ".changefiles") or not mp_dir.is_dir():
        return False
    for rel_parts in _PROMOTED_MARKETPLACE_MANIFESTS:
        cursor = mp_dir
        linked = False
        for part in rel_parts:
            cursor = cursor / part
            if _is_link_or_junction(cursor):
                linked = True
                break
        if linked:
            return False
        if not os.path.lexists(cursor):
            continue
        if not cursor.is_file():
            return False
        try:
            doc = read_json(cursor)
        except (InstallationContextError, OSError, ValueError):
            return False
        if not isinstance(doc, Mapping):
            return False
        plugins = _property(doc, "plugins")
        if not isinstance(plugins, list) or not plugins:
            return False
        seen_names: set[str] = set()
        for entry in plugins:
            if not isinstance(entry, Mapping):
                return False
            name = _string_property(entry, "name").strip()
            src = _string_property(entry, "source")
            if (
                not name
                or name in seen_names
                or not src
                or src != src.strip()
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in src)
                or src.startswith(("/", "\\"))
                or "\\" in src
                or ":" in src
            ):
                return False
            seen_names.add(name)
            parts = tuple(p for p in PurePosixPath(src).parts if p != ".")
            if not parts or any(p == ".." for p in PurePosixPath(src).parts):
                return False
            pdir = mp_dir
            for part in parts:
                pdir = pdir / part
                if _is_link_or_junction(pdir):
                    return False
            if (
                not pdir.is_dir()
                or not path_is_within(pdir, mp_dir)
                or not _has_ordinary_plugin_json(pdir)
            ):
                return False
        return True
    return False


def _safe_promoted_rel_dir(
    root: Path, value: Any, *, require_marketplace: bool = True,
) -> Path | None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or value.startswith(("/", "\\"))
        or "\\" in value
        or ":" in value
    ):
        return None
    parts = PurePosixPath(value).parts
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    cursor = root
    for part in parts:
        cursor = cursor / part
        if _is_link_or_junction(cursor) or os.path.lexists(cursor / ".changefiles"):
            return None
    if not cursor.is_dir():
        return None
    if require_marketplace and not _has_valid_marketplace_manifest(cursor):
        return None
    resolved = canonical_path(cursor, must_exist=True)
    return resolved if path_is_within(resolved, root) else None


def _promoted_overlay_context(
    environment: Mapping[str, str] | None,
    durable_home: str | os.PathLike[str] | None,
) -> tuple[Path | None, Path | None, tuple[Path, ...], Path | None]:
    env = os.environ if environment is None else environment
    home_text = env.get("HOME") or (env.get("USERPROFILE") if os.name == "nt" else None)
    home = Path(home_text) if home_text else Path.home()
    try:
        resolved_durable: Path | None = canonical_path(
            _default_durable_home(durable_home, home, env)
        )
    except (InstallationContextError, OSError, ValueError):
        resolved_durable = None

    raw_text = env.get(_PROMOTED_OVERRIDE_ENV, "").strip()
    if not raw_text:
        if (
            resolved_durable is None
            or env.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") == "1"
        ):
            return None, None, (), resolved_durable
        override_file = resolved_durable / _PROMOTED_OVERRIDE_FILE
        if os.path.lexists(override_file):
            if not _is_ordinary_path_chain(override_file) or not override_file.is_file():
                return None, None, (), resolved_durable
            try:
                doc = read_json(override_file)
                if (
                    not isinstance(doc, Mapping)
                    or _property(doc, "schema") != _PROMOTED_OVERRIDE_SCHEMA
                    or type(_property(doc, "version")) is not int
                    or _property(doc, "version") != 1
                ):
                    return None, None, (), resolved_durable
                raw_text = _string_property(doc, "path").strip()
            except (InstallationContextError, OSError, ValueError):
                return None, None, (), resolved_durable
        else:
            selector = resolved_durable / "install-footprint"
            if _is_ordinary_path_chain(selector) and selector.is_file():
                try:
                    info = selector.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_size <= 32:
                        with selector.open("rb") as stream:
                            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                                val = stream.read(9)
                            else:
                                val = b""
                        if val in (b"new", b"new\n", b"new\r\n"):
                            main_mp = resolved_durable / "main-marketplace"
                            if os.path.lexists(main_mp):
                                raw_text = str(main_mp)
                except OSError:
                    pass
    if not raw_text:
        return None, None, (), resolved_durable

    raw_root = Path(raw_text).expanduser()
    if (
        not _path_is_fully_qualified(raw_root) or not _is_ordinary_path_chain(raw_root)
        or not raw_root.is_dir()
        or os.path.lexists(raw_root / ".changefiles")
        or os.path.lexists(raw_root / ".local-promotion-in-progress.json")
    ):
        return None, None, (), resolved_durable
    try:
        footprint_root = canonical_path(raw_root, must_exist=True)
    except (InstallationContextError, OSError, ValueError):
        return None, None, (), resolved_durable

    allowed: list[Path] = []
    manifest_path = footprint_root / _PROMOTED_MANIFEST_FILE
    pipeline_path = footprint_root / _PROMOTED_PIPELINE_STATE
    try:
        if os.path.lexists(manifest_path):
            if _is_link_or_junction(manifest_path):
                return None, None, (), resolved_durable
            manifest = read_json(manifest_path)
            is_map = isinstance(manifest, Mapping)
            commit = _string_property(manifest, "source_commit") if is_map else ""
            tree = _string_property(manifest, "source_tree") if is_map else ""
            if (
                is_map
                and _property(manifest, "schema") == _PROMOTED_MANIFEST_SCHEMA
                and type(_property(manifest, "version")) is int
                and _property(manifest, "version") == 1
                and _property(manifest, "kind") == "local-promotion"
                and _PROMOTED_SHA40.fullmatch(commit) is not None
                and _PROMOTED_SHA40.fullmatch(tree) is not None
            ):
                generation_rel = _property(manifest, "generation_dir")
                if generation_rel is not None:
                    gen_path = _safe_promoted_rel_dir(
                        footprint_root, generation_rel, require_marketplace=False,
                    )
                    if gen_path is None or paths_equal(gen_path, footprint_root):
                        return None, None, (), resolved_durable
                mp_path = _safe_promoted_rel_dir(
                    footprint_root, _property(manifest, "marketplace_dir"),
                )
                if mp_path is None or (
                    generation_rel is not None and paths_equal(mp_path, footprint_root)
                ):
                    return None, None, (), resolved_durable
                allowed.append(mp_path)
                persistent_rel = _property(manifest, "persistent_marketplace_dir")
                if persistent_rel is not None:
                    persistent_path = _safe_promoted_rel_dir(footprint_root, persistent_rel)
                    if persistent_path is None or paths_equal(persistent_path, footprint_root):
                        return None, None, (), resolved_durable
                    allowed.append(persistent_path)
                receipt_path = footprint_root / "marketplace-manifest.json"
                if os.path.lexists(receipt_path) and not _is_link_or_junction(receipt_path):
                    try:
                        receipt = read_json(receipt_path)
                    except (InstallationContextError, OSError, ValueError):
                        receipt = None
                    if (
                        isinstance(receipt, Mapping)
                        and _property(receipt, "source_commit") == commit
                        and _property(receipt, "source_tree") == tree
                    ):
                        constant_mp = _safe_promoted_rel_dir(footprint_root, "marketplace")
                        if constant_mp is not None:
                            allowed.append(constant_mp)
        elif os.path.lexists(pipeline_path):
            if (
                _is_link_or_junction(pipeline_path.parent)
                or _is_link_or_junction(pipeline_path)
            ):
                return None, None, (), resolved_durable
            state = read_json(pipeline_path)
            last = _property(state, "last_promotion") if isinstance(state, Mapping) else None
            dev_head = _string_property(last, "dev_head") if isinstance(last, Mapping) else ""
            if (
                isinstance(state, Mapping)
                and _property(state, "schema") == _PROMOTED_PIPELINE_SCHEMA
                and type(_property(state, "version")) is int
                and _property(state, "version") == 1
                and _PROMOTED_SHA40.fullmatch(dev_head) is not None
                and _has_valid_marketplace_manifest(footprint_root)
            ):
                allowed.append(footprint_root)
    except (InstallationContextError, OSError, ValueError):
        return None, None, (), resolved_durable

    if not allowed:
        return None, None, (), resolved_durable
    return raw_root, footprint_root, tuple(allowed), resolved_durable


def _lexical_path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _raw_path_unlinked_to_root(
    raw_path: Path, raw_footprint_root: Path, footprint_root: Path,
) -> bool:
    if ".." in raw_path.parts:
        return False
    target_keys = {
        _lexical_path_key(raw_footprint_root),
        _lexical_path_key(footprint_root),
    }
    cursor = Path(os.path.abspath(str(raw_path)))
    while True:
        if _is_link_or_junction(cursor) or os.path.lexists(cursor / ".changefiles"):
            return False
        if _lexical_path_key(cursor) in target_keys:
            return True
        if cursor.parent == cursor:
            return False
        cursor = cursor.parent


def _is_verified_promoted_overlay(
    item: Mapping[str, Any],
    raw_footprint_root: Path | None,
    footprint_root: Path | None,
    allowed_dirs: tuple[Path, ...],
    durable_root: Path | None,
) -> bool:
    if not item.get("isProjectCopilotLocal") or footprint_root is None or raw_footprint_root is None:
        return False
    source = item["source"]
    if (
        source.kind != "directory"
        or source.ref != ""
        or not source.canonical.startswith("directory:")
    ):
        return False
    raw_declared = item.get("rawDeclaredPath")
    if not isinstance(raw_declared, Path) or not _raw_path_unlinked_to_root(
        raw_declared, raw_footprint_root, footprint_root,
    ):
        return False
    declared_dir = Path(source.canonical[10:])
    if any(paths_equal(declared_dir, candidate) for candidate in allowed_dirs):
        return True
    if durable_root is None:
        return False
    generations_root = footprint_root / "generations"
    if (
        not generations_root.is_dir() or _is_link_or_junction(generations_root)
        or _is_link_or_junction(declared_dir) or not declared_dir.is_dir()
        or not path_is_within(declared_dir, generations_root)
        or not _has_valid_marketplace_manifest(declared_dir)
    ):
        return False
    ledger = durable_root / _PROMOTED_OVERLAY_LEDGER
    if not _is_ordinary_path_chain(ledger) or not ledger.is_file():
        return False
    try:
        doc = read_json(ledger)
        if (
            not isinstance(doc, Mapping)
            or _property(doc, "schema") != _PROMOTED_OVERLAY_LEDGER_SCHEMA
            or type(_property(doc, "version")) is not int
            or _property(doc, "version") != 1
        ):
            return False
        entries = _property(doc, "entries")
        if not isinstance(entries, Mapping):
            return False
        for entry_key, record in entries.items():
            if (
                isinstance(entry_key, str)
                and _path_is_fully_qualified(entry_key)
                and paths_equal(entry_key, item["settingsPath"])
                and isinstance(record, Mapping)
                and _property(record, "marketplace") == _PROMOTED_MARKETPLACE_KEY
            ):
                val = _property(record, "value")
                src = _property(val, "source") if isinstance(val, Mapping) else None
                path_text = _string_property(src, "path") if isinstance(src, Mapping) else ""
                if (
                    isinstance(src, Mapping)
                    and _string_property(src, "source").strip().lower() in {"directory", "local"}
                    and path_text
                    and _path_is_fully_qualified(path_text)
                    and paths_equal(path_text, declared_dir)
                ):
                    return True
    except (InstallationContextError, OSError, ValueError):
        return False
    return False
