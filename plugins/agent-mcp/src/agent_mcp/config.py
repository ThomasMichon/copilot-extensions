"""Per-MCP bridge configuration: load + validate a JSON/YAML config file.

A bridge config has two parts:

* ``server`` -- the *original upstream MCP launch info*, intentionally the same
  shape as a Copilot CLI ``.mcp.json`` / VS Code ``mcpServers`` entry, so an
  existing server definition can be pasted in unchanged. ``server.type``
  (``http`` | ``stdio``) selects the transport.
* overrides -- everything the bridge layers on top: ``auth``, extra ``headers``,
  ``tools`` filtering, ``timeout``, ``retries``.

Named bridges resolve to ``~/.agent-mcp/bridges/<name>.{yaml,yml,json}``; an
explicit path (``--config <file>``) is loaded directly.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from ._predicate import validate_predicate
from .config_routing import RoutingSpec as RoutingSpec, _deep_merge, _parse_routing
from .home import default_home_dir

# Transport kinds (mirror MCP server-launch ``type`` values, plus ``cli`` --
# the local CLI->MCP responder that has no upstream MCP at all).
TRANSPORTS = ("http", "stdio", "cli")

# ``server.reap`` -- how a stdio upstream's process tree is torn down when the
# bridge closes (or dies). A stdio upstream is often a *launcher* (npx/npx.cmd, a
# ``.cmd`` shim, uv) whose REAL server runs as a GRANDCHILD; terminating only the
# direct child leaks those grandchildren (the npx-MCP accumulation). But some
# upstreams (e.g. an ``agency mcp <tool>`` client) deliberately front a SINGLETON
# background daemon that must outlive the session -- there, killing the tree would
# wrongly reap a shared daemon. So the mode is per-bridge:
#   ``child`` -- terminate only the direct child (DEFAULT; the historical
#                behavior, safe when the server IS the direct process);
#   ``tree``  -- kill the ENTIRE spawned tree (Windows kill-on-close Job Object /
#                POSIX process group) -- for launchers whose grandchildren would
#                otherwise leak;
#   ``none``  -- don't terminate anything -- the upstream owns its own lifecycle
#                (a singleton daemon managed upstream, e.g. by Agency).
REAP_MODES = ("child", "tree", "none")

# Protocol-era selectors for ``server.protocol``. ``auto`` probes + falls back;
# ``modern``/``legacy`` force an era; an explicit ``YYYY-MM-DD`` revision forces
# exactly that version. Validated in :func:`validate_config`.
PROTOCOL_KEYWORDS = ("auto", "modern", "legacy")

# Auth injector kinds. ``az`` is an alias for ``entra``; ``static`` for ``env``.
AUTH_KINDS = (
    "entra", "az", "gh", "git-credential", "command", "env", "static", "none",
)

# Where token credentials are injected.
INJECT_MODES = ("header", "env")

# How a ``command`` source's stdout is interpreted.
#   ``keyvalue`` -- git-credential ``key=value`` text; extract ``field``.
#   ``raw``      -- the whole trimmed stdout is the secret verbatim.
PARSE_MODES = ("keyvalue", "raw")

# Decorator types in the ``decorators:`` stack. Kept in sync with the registry in
# ``agent_mcp.decorators`` (a test asserts they match) to avoid a circular import.
DECORATOR_TYPES = ("filter", "rename", "defer", "code-mode", "storage", "transform",
                    "gate", "input_gate")

BRIDGES_DIR = default_home_dir() / "bridges"

# In-repo bridge declarations live with the plugin's other repository-owned
# configuration. ``.github/agents`` is a deprecated location kept as a fallback.
REPO_BRIDGES_DIR = Path(".copilot-extensions") / "agent-mcp" / "agents"
LEGACY_REPO_BRIDGES_DIR = Path(".github") / "agents"
_REPORTED_NOTICES: set[str] = set()


def _marketplace_roots() -> list[Path]:
    """Return explicit same-marketplace payload roots, when provided."""
    raw = os.environ.get("AGENT_MCP_MARKETPLACE_ROOT")
    if not raw:
        return []
    return [Path(p.strip()).expanduser() for p in raw.split(os.pathsep) if p.strip()]

# Plugin-shipped bridge configs. A Copilot CLI plugin may ship its bridge config
# *inside the plugin* (``<plugin>/agents/<name>.mcp.yaml``) instead of requiring a
# copy under ``~/.agent-mcp/bridges/``. Copied plugins resolve from
# ``<copilot-home>/installed-plugins/<marketplace>/<plugin>/``. Directory
# marketplaces declared by the nearest workspace are searched first because
# Copilot loads those plugins live and never copies them into installed-plugins.
# This lets a plugin-shipped sub-agent run ``agent-mcp bridge <name>`` with **no**
# user-space install step (the spawned MCP's cwd is the session repo, not the
# plugin, so a plugin-relative ``--config`` path can't work). The user-space
# ``bridges/`` dir still wins first, so a local file remains an explicit override.
#
# Roots are the ``;``/``:``-separated ``AGENT_MCP_PLUGIN_ROOTS`` if set, else the
# well-known ``<copilot-home>/installed-plugins`` (``$COPILOT_HOME`` or ``~/.copilot``).
def _plugin_roots() -> list[Path]:
    raw = os.environ.get("AGENT_MCP_PLUGIN_ROOTS")
    if raw:
        # Split on the platform path separator (``;`` on Windows, ``:`` on POSIX)
        # so a Windows drive-letter colon (``C:\...``) is not mistaken for one.
        return [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    home = Path(os.environ.get("COPILOT_HOME", Path.home() / ".copilot"))
    return [home / "installed-plugins"]


def _live_marketplace_roots(repository_root: Path | None = None) -> list[Path]:
    """Return directory marketplace roots declared by the nearest workspace."""
    workspace = repository_root if repository_root is not None else Path.cwd()
    for root in (workspace, *workspace.parents):
        settings = root / ".github" / "copilot" / "settings.json"
        if not settings.is_file():
            continue
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        marketplaces = data.get("extraKnownMarketplaces")
        if not isinstance(marketplaces, dict):
            return []
        found: list[Path] = []
        for entry in marketplaces.values():
            source = entry.get("source") if isinstance(entry, dict) else None
            if not isinstance(source, dict) or source.get("source") != "directory":
                continue
            raw_path = source.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            path = Path(raw_path).expanduser()
            found.append((root / path).resolve() if not path.is_absolute() else path)
        return found
    return []

# Machine-local overlays use <home>/overrides/<id>.{yaml,yml,json}.
# The key is the explicit id or filename stem without its trailing ".mcp".
# Loading deep-merges mappings; overlay scalars and lists replace the base.
# This varies local endpoints, auth and headers without editing shared configs.
OVERRIDES_DIR = default_home_dir() / "overrides"


class ConfigError(ValueError):
    """Raised when a bridge config is missing, unparsable, or invalid."""


@dataclass
class ServerSpec:
    """Upstream MCP launch info (the ``server`` block)."""

    type: str = "http"
    # Protocol era to speak with the upstream (http/stdio) or to expose (cli).
    #   ``auto``   -- probe with ``server/discover`` and fall back to the legacy
    #                 ``initialize`` handshake on any non-modern error (default);
    #   ``modern`` -- force the modern, per-request-metadata revision;
    #   ``legacy`` -- force the legacy ``initialize`` handshake;
    #   an explicit ``YYYY-MM-DD`` revision -- speak exactly that (modern if
    #                 ``>= 2026-07-28``, else legacy). See :mod:`agent_mcp.protocol`.
    protocol: str = "auto"
    # http
    url: str | None = None
    # http: secret placeholders in ``url``. A ``${name}`` token in the URL is
    # resolved at spawn time from the matching source here (an AuthSpec reusing
    # the auth-injector kinds -- e.g. ``command`` + ``parse: raw`` for
    # ``vault get "<entry>" password``). This lets a committed config carry a
    # secret *inside the URL* (e.g. an add-on's secret URL path) by reference,
    # resolved like any other injected secret -- never committed, never in the
    # session env -- instead of forcing a machine-local override to hardcode the
    # full secret URL. See :mod:`agent_mcp.auth.url_secrets`.
    url_secrets: dict[str, AuthSpec] = field(default_factory=dict)
    # stdio
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # stdio via an npm package: name the package and let agent-mcp pick the
    # fastest available runner (bunx -> npx) at spawn time. ``npm_args`` holds
    # any extra args to pass after the package. ``command`` takes precedence if
    # both are set. See :mod:`agent_mcp.runner`.
    npm: str | None = None
    npm_args: list[str] = field(default_factory=list)
    # stdio process-control: how to tear down the spawned upstream tree on close
    # (see REAP_MODES). Default ``child`` preserves the historical
    # direct-terminate; ``tree`` reaps launcher grandchildren; ``none`` leaves a
    # self-managed upstream daemon alone.
    reap: str = "child"
    # cli (CLI->MCP responder): a set of tool sidecar files to expose as MCP
    # tools, and an optional list of execution scopes this host is allowed to
    # run. A sidecar whose ``mcp.scope`` is set and not in ``scopes`` is neither
    # advertised nor runnable (the generic form of the multi-machine system execution
    # policy). ``scopes`` empty => no scope gating.
    tools_from: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)

    @property
    def launch_desc(self) -> str:
        """A short human description of the upstream launch (for logs/status)."""
        if self.type == "cli":
            return f"cli:{len(self.tools_from)} sidecar(s)"
        if self.url:
            return self.url
        if self.command:
            return " ".join(self.command)
        if self.npm:
            return " ".join(["npm:" + self.npm, *self.npm_args])
        return "(unconfigured)"

    @property
    def protocol_is_auto(self) -> bool:
        """Whether the era should be auto-detected (probe + legacy fallback)."""
        return (self.protocol or "auto").lower() == "auto"

    def forced_version(self) -> str | None:
        """The concrete protocol version to speak, or ``None`` when ``auto``.

        Collapses the ``server.protocol`` selector to a wire version:
        ``modern`` -> :data:`agent_mcp.protocol.MODERN`, ``legacy`` ->
        :data:`agent_mcp.protocol.LEGACY`, an explicit ``YYYY-MM-DD`` revision
        verbatim; ``auto`` returns ``None`` so the caller negotiates.
        """
        from . import protocol as _proto

        value = (self.protocol or "auto").lower()
        if value == "auto":
            return None
        if value == "modern":
            return _proto.MODERN
        if value == "legacy":
            return _proto.LEGACY
        return self.protocol


@dataclass
class CacheSpec:
    """Optional token-cache policy for an :class:`AuthSpec` (opt-in).

    ``scope`` selects where a minted token is cached: ``memory`` (in-process only,
    the historical default), ``shared`` (on-disk, reused across processes and
    sessions), or ``none`` (never cache). ``ttl`` is ``auto`` (derive expiry from
    the token's JWT ``exp``) or a fixed number of seconds; ``skew`` refreshes that
    many seconds early; ``key`` overrides the derived cache key.
    """

    scope: str = "memory"
    ttl: str = "auto"
    key: str | None = None
    skew: int = 60


@dataclass
class AuthSpec:
    """How to acquire and inject credentials (the ``auth`` block)."""

    kind: str = "none"
    # entra/az
    resource: str | None = None
    scope: str | None = None
    tenant: str | None = None
    # env/static
    source_env: str | None = None
    value: str | None = None
    # command (run an external git-credential-fill-shaped command)
    command: list[str] = field(default_factory=list)
    request: dict[str, str] = field(default_factory=dict)
    parse: str = "keyvalue"
    field_name: str | None = None  # which output key to extract (keyvalue mode)
    # optional self-heal: a command run ONCE when `command` hard-fails (timeout /
    # missing binary / non-zero exit), before a single retry -- e.g. reinstall or
    # refresh broken mint tooling. Opt-in; empty = disabled (no behavior change).
    repair: list[str] = field(default_factory=list)
    # injection
    inject: str | None = None  # defaults per transport in resolve_inject()
    header: str = "Authorization"
    format: str = "Bearer {token}"
    target_env: str | None = None
    # optional shared/on-disk token caching (see auth.token_cache)
    cache: CacheSpec = field(default_factory=CacheSpec)
    # Internal, verified acquisition identity for a routed request.
    identity_context: dict[str, str] | None = None

    @property
    def normalized_kind(self) -> str:
        """Collapse aliases (``az`` -> ``entra``, ``static`` -> ``env``)."""
        if self.kind == "az":
            return "entra"
        if self.kind == "static":
            return "env"
        return self.kind

    def resolve_inject(self, transport_type: str) -> str:
        """Injection mode, defaulting to ``header`` for http and ``env`` for stdio."""
        if self.inject:
            return self.inject
        return "header" if transport_type == "http" else "env"


@dataclass
class ToolFilter:
    """Optional allow/deny filtering applied to the upstream ``tools/list``."""

    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.allow or self.deny)


@dataclass
class DecoratorSpec:
    """One entry in the ``decorators:`` stack: a ``type`` plus free-form options."""

    type: str
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class BridgeConfig:
    """A fully-resolved bridge definition."""

    server: ServerSpec
    auth: AuthSpec
    headers: dict[str, str] = field(default_factory=dict)
    tools: ToolFilter = field(default_factory=ToolFilter)
    timeout: float = 30.0
    retries: int = 1
    idle_timeout: float = 300.0  # idle self-reap seconds (#3876); <=0 disables
    name: str | None = None
    source_path: Path | None = None
    # Decorator stack (client->upstream order). See ``agent_mcp.decorators``.
    decorators: list[DecoratorSpec] = field(default_factory=list)
    # Additional auth injectors beyond ``auth`` (the first). Populated when the
    # config's ``auth`` is a *list* -- e.g. a bridge that must inject two
    # vault-sourced secrets into two env vars. Empty for the single-auth form.
    extra_auths: list[AuthSpec] = field(default_factory=list)
    routing: RoutingSpec | None = None
    # Internal execution marker, never accepted from config input.
    routed_target: bool = False

    @property
    def auths(self) -> list[AuthSpec]:
        """All auth injectors for this bridge, in order (``auth`` first)."""
        return [self.auth, *self.extra_auths]


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _read_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"failed to parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top-level config must be a mapping")
    return data


def _find_plugin_bridge(name: str, *, repository_root: Path | None = None) -> Path | None:
    """Find a plugin-shipped bridge config named ``name``.

    Searches live directory marketplaces from the nearest workspace first, then
    every copied plugin root (see ``_plugin_roots``). Returns the single match,
    or ``None`` if there is none. Raises ``ConfigError`` if two or more
    **distinct** files match within the selected source tier.
    """
    live_matches: list[Path] = []
    for root in _live_marketplace_roots(repository_root):
        if not root.is_dir():
            continue
        for sub in ("agents", "mcp"):
            for ext in (".yaml", ".yml", ".json"):
                live_matches.extend(sorted(root.glob(f"*/{sub}/{name}{ext}")))
                live_matches.extend(sorted(root.glob(f"*/{sub}/{name}.mcp{ext}")))

    live_unique = _unique_paths(live_matches)
    if live_unique:
        return _single_plugin_bridge(name, live_unique)

    marketplace_matches: list[Path] = []
    marketplace_roots = _marketplace_roots()
    for root in marketplace_roots:
        if not root.is_dir():
            continue
        for sub in ("agents", "mcp"):
            for ext in (".yaml", ".yml", ".json"):
                marketplace_matches.extend(sorted(root.glob(f"*/{sub}/{name}{ext}")))
                marketplace_matches.extend(
                    sorted(root.glob(f"*/{sub}/{name}.mcp{ext}"))
                )
    marketplace_unique = _unique_paths(marketplace_matches)
    if marketplace_roots:
        return _single_plugin_bridge(name, marketplace_unique)

    matches: list[Path] = []
    for root in _plugin_roots():
        if not root.is_dir():
            continue
        for sub in ("agents", "mcp"):
            for ext in (".yaml", ".yml", ".json"):
                # Match both ``<name>.<ext>`` and the ``.mcp`` infix convention
                # ``<name>.mcp.<ext>`` (e.g. a plugin ships ``ado.mcp.yaml`` for
                # bridge name ``ado``).
                matches.extend(sorted(root.glob(f"*/*/{sub}/{name}{ext}")))
                matches.extend(sorted(root.glob(f"*/*/{sub}/{name}.mcp{ext}")))
    return _single_plugin_bridge(name, _unique_paths(matches))


def _unique_paths(paths: list[Path]) -> list[Path]:
    """De-duplicate paths while preserving discovery order."""
    seen: dict[Path, Path] = {}
    for p in paths:
        seen.setdefault(p.resolve(), p)
    return list(seen.values())


def _single_plugin_bridge(name: str, matches: list[Path]) -> Path | None:
    """Return one bridge match or surface an ambiguous live/plugin catalog."""
    uniq = _unique_paths(matches)
    if not uniq:
        return None
    if len(uniq) > 1:
        listing = ", ".join(str(p) for p in uniq)
        raise ConfigError(
            f"ambiguous bridge name '{name}': found in multiple plugins ({listing}). "
            f"Rename one, or pass an explicit --config path."
        )
    return uniq[0]


def normalize_bridge_name(
    filename: str,
    *,
    case_insensitive: bool | None = None,
) -> str:
    """Normalize a bridge filename using platform lookup semantics."""
    stem = filename
    lowered = stem.casefold()
    for extension in (".yaml", ".yml", ".json"):
        if lowered.endswith(extension):
            stem = stem[: -len(extension)]
            break
    if stem.casefold().endswith(".mcp"):
        stem = stem[: -len(".mcp")]
    if case_insensitive is None:
        case_insensitive = os.name == "nt"
    return stem.casefold() if case_insensitive else stem


def discover_plugin_bridge_candidates(
    *, include: Callable[[Path], bool] | None = None,
) -> list[tuple[str, Path]]:
    """Return every normalized plugin-shipped bridge candidate.

    Unlike :func:`discover_plugin_bridges`, this lossless inventory preserves
    duplicate names so diagnostics and readiness checks can reject ambiguity.
    """
    from .provider_selection import discover_candidates

    return discover_candidates(include=include)


def discover_plugin_bridges() -> dict[str, Path]:
    """Map every plugin-shipped bridge name to its config path (for ``status``).

    Later matches do not override earlier ones, so a name appearing in two plugins
    keeps the first found; ``resolve_config_path`` is where an actual ambiguous
    *lookup* raises. Returns ``{}`` when no plugin roots exist.
    """
    found: dict[str, Path] = {}
    for stem, path in discover_plugin_bridge_candidates():
        found.setdefault(stem, path)
    return found


def _report_notice(notice: str) -> None:
    """Write a configuration notice to stderr once per process.

    Stdout may carry the MCP protocol, so notices never go there.
    """
    if notice in _REPORTED_NOTICES:
        return
    _REPORTED_NOTICES.add(notice)
    print(f"[agent-mcp] {notice}", file=sys.stderr)


def _repository_bridge_locations(path: Path) -> tuple[Path, Path, bool] | None:
    """Return ``(canonical, legacy, named_legacy)`` for an in-repo bridge path."""
    if path.suffix.casefold() not in {".yaml", ".yml", ".json"}:
        return None
    parent = path.parent
    if parent.name != "agents":
        return None
    if parent.parent.name == LEGACY_REPO_BRIDGES_DIR.parts[0]:
        root, named_legacy = parent.parent.parent, True
    elif (parent.parent.name == REPO_BRIDGES_DIR.parts[1]
          and parent.parent.parent.name == REPO_BRIDGES_DIR.parts[0]):
        root, named_legacy = parent.parent.parent.parent, False
    else:
        return None
    return root / REPO_BRIDGES_DIR / path.name, root / LEGACY_REPO_BRIDGES_DIR / path.name, named_legacy


def _select_repository_bridge(path: Path) -> Path:
    """Prefer the canonical in-repo bridge location over the legacy one."""
    locations = _repository_bridge_locations(path)
    if locations is None:
        return path
    canonical, legacy, named_legacy = locations
    canonical_name = (REPO_BRIDGES_DIR / path.name).as_posix()
    legacy_name = (LEGACY_REPO_BRIDGES_DIR / path.name).as_posix()
    if os.path.lexists(canonical):
        if named_legacy:
            _report_notice(f"deprecated --config {legacy_name}; using {canonical_name}")
        return canonical
    if os.path.lexists(legacy):
        _report_notice(f"deprecated {legacy_name}; move it to {canonical_name}")
        return legacy
    return path


def resolve_config_path(name_or_path: str, *, repository_root: Path | None = None) -> Path:
    """Resolve a ``--config`` value or a bare bridge name to a file path.

    A value containing a path separator or an explicit extension is treated as a
    path. An in-repo path under ``.copilot-extensions/agent-mcp/agents/`` or the
    deprecated ``.github/agents/`` selects the canonical file first, then the
    legacy file with a deprecation notice. A bare name resolves in order:

    1. ``~/.agent-mcp/bridges/<name>.{yaml,yml,json}`` (user-space; explicit
       override wins first);
    2. a **plugin-shipped** config
       ``<copilot-home>/installed-plugins/*/*/{agents,mcp}/<name>.{yaml,yml,json}``
       (so a plugin can ship its bridge in-tree with no user-space install).
    """
    candidate = Path(name_or_path).expanduser()
    if candidate.suffix or os.sep in name_or_path or "/" in name_or_path:
        path = candidate if repository_root is None else repository_root / candidate
        return _select_repository_bridge(path)
    for ext in (".yaml", ".yml", ".json"):
        p = BRIDGES_DIR / f"{name_or_path}{ext}"
        if p.exists():
            return p
    plugin_hit = _find_plugin_bridge(name_or_path, repository_root=repository_root)
    if plugin_hit is not None:
        return plugin_hit
    roots = ", ".join(str(r) for r in _plugin_roots())
    raise ConfigError(
        f"no bridge named '{name_or_path}' under {BRIDGES_DIR} "
        f"or any plugin ({roots}) "
        f"(looked for {name_or_path}.yaml/.yml/.json)"
    )


def _as_command(value: Any) -> list[str]:
    """Accept either a string command or an argv list for ``server.command``."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    raise ConfigError("server.command must be a string or a list")


def _resolve_python() -> str:
    """Resolve ``${python}`` to agent-mcp's own absolute interpreter.

    Config-local helpers are part of the trusted bridge declaration. They must
    not select an unrelated interpreter from a long-lived daemon's inherited
    ``PATH``; the provisioned runtime already owns a working cross-platform
    Python executable.

    **Never resolves to a windowless (``pythonw``) launcher.** The resident
    ``serve`` daemon deliberately runs under ``pythonw.exe`` on Windows (see
    :func:`agent_procutil.windowless_python`) so it never flashes a console --
    but that makes ``sys.executable`` inside the daemon ``pythonw.exe`` too. A
    ``pythonw.exe`` parent's stdout is not a usable pipe: a *grandchild*
    process this interpreter spawns (e.g. a credential-mint helper invoked via
    ``${python} <script> ...`` in a bridge's ``auth.command``) that inherits
    stdout rather than having it explicitly captured writes into a dangling
    handle -- the process still exits 0, but every byte it wrote is silently
    lost. That surfaced as a real, reproducible bug: a bridge's vault-backed
    auth command returned an empty (but "successful") token under the serve
    daemon, so the bridge sent no ``Authorization`` header and every request
    got HTTP 401 -- while the identical command run directly under
    ``python.exe`` (any non-daemon invocation) worked every time. Substituting
    the sibling console interpreter here fixes it at the one place every
    ``${python}``-templated command shares, rather than requiring each
    config-local helper script to re-implement explicit-pipe subprocess I/O.
    """
    if not sys.executable:
        raise ConfigError("agent-mcp runtime interpreter is unavailable")
    executable = Path(os.path.abspath(sys.executable))
    if executable.name.lower() == "pythonw.exe":
        console_sibling = executable.with_name("python.exe")
        if console_sibling.is_file():
            executable = console_sibling
    if not executable.is_file():
        raise ConfigError(f"agent-mcp runtime interpreter is not a file: {executable}")
    return str(executable)


def _expand_command_vars(argv: list[str], base_dir: str | None) -> list[str]:
    """Expand the supported ``${...}`` tokens in a command argv.

    Two tokens are recognized in each ``server.command`` / ``auth.command`` arg:

    * ``${config_dir}`` -> the **directory of the bridge config file**, so a
      plugin-shipped bridge can run a plugin-shipped sibling script (an auth minter
      or a stdio launcher) with no PATH deploy and no install. Only expanded when
      the config was loaded from a file (``base_dir`` known); a bare-dict parse
      leaves it intact.
    * ``${python}`` -> the absolute interpreter running agent-mcp (see
      :func:`_resolve_python`), so the same YAML uses the provisioned runtime on
      every platform without consulting the daemon's inherited ``PATH``. It is
      expanded regardless of ``base_dir``.

    Invoke a sibling via such an interpreter (``${python}``/``node``/``pwsh``)
    rather than as ``argv[0]`` directly (a bare ``.py``/``.ps1`` is not itself
    executable).
    """
    if not argv:
        return argv
    py: str | None = None
    out: list[str] = []
    for a in argv:
        if base_dir is not None:
            a = a.replace("${config_dir}", base_dir)
        if "${python}" in a:
            if py is None:
                py = _resolve_python()
            a = a.replace("${python}", py)
        out.append(a)
    return out


# Secret placeholders in a ``server.url`` -- ``${name}`` tokens resolved at spawn
# from ``server.url_secrets``. The name charset is deliberately narrow (word
# chars, dash, dot) so an accidental ``${`` in a real URL is unlikely to match,
# and a shell-looking ``${VAR}`` is still recognized.
URL_SECRET_RE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")


def url_placeholder_names(url: str | None) -> list[str]:
    """The ``${name}`` placeholder names referenced in ``url`` (order-preserving,
    de-duplicated). Empty when ``url`` is None or carries no placeholders."""
    if not url:
        return []
    seen: dict[str, None] = {}
    for m in URL_SECRET_RE.finditer(url):
        seen.setdefault(m.group(1), None)
    return list(seen)


def _parse_cache_spec(raw: Any) -> CacheSpec:
    """Parse an ``auth.cache`` policy (mapping, or a bare ``scope`` string)."""
    if raw is None:
        return CacheSpec()
    if isinstance(raw, str):
        raw = {"scope": raw}
    if not isinstance(raw, dict):
        raise ConfigError("'auth.cache' must be a mapping or a scope string")
    scope = str(raw.get("scope", "memory"))
    if scope not in ("memory", "shared", "none"):
        raise ConfigError(f"auth.cache.scope must be memory|shared|none, got {scope!r}")
    ttl = str(raw.get("ttl", "auto")).strip()
    if ttl.lower() != "auto":
        try:
            secs = float(ttl)
        except ValueError:
            raise ConfigError(
                f"auth.cache.ttl must be 'auto' or a positive number of seconds, got {ttl!r}"
            ) from None
        if not math.isfinite(secs) or secs <= 0:
            raise ConfigError("auth.cache.ttl must be a positive, finite number of seconds")
    try:
        skew = int(raw.get("skew", 60))
    except (TypeError, ValueError):
        raise ConfigError("auth.cache.skew must be an integer") from None
    if skew < 0:
        raise ConfigError("auth.cache.skew must be >= 0")
    key = raw.get("key")
    return CacheSpec(scope=scope, ttl=ttl, key=None if key is None else str(key), skew=skew)


def _parse_auth_spec(raw_auth: dict[str, Any]) -> AuthSpec:
    """Build one :class:`AuthSpec` from a parsed ``auth`` mapping."""
    if not isinstance(raw_auth, dict):
        raise ConfigError("each 'auth' entry must be a mapping")
    return AuthSpec(
        kind=str(raw_auth.get("kind", "none")),
        resource=raw_auth.get("resource"),
        scope=raw_auth.get("scope"),
        tenant=raw_auth.get("tenant"),
        source_env=raw_auth.get("source_env"),
        value=raw_auth.get("value"),
        command=_as_command(raw_auth.get("command")) + [
            str(a) for a in raw_auth.get("args", [])
        ],
        request={str(k): str(v) for k, v in (raw_auth.get("request") or {}).items()},
        parse=str(raw_auth.get("parse", "keyvalue")),
        field_name=raw_auth.get("field"),
        repair=_as_command(raw_auth.get("repair")),
        inject=raw_auth.get("inject"),
        header=str(raw_auth.get("header", "Authorization")),
        format=str(raw_auth.get("format", "Bearer {token}")),
        target_env=raw_auth.get("target_env"),
        cache=_parse_cache_spec(raw_auth.get("cache")),
    )


def _parse_decorators(raw: Any) -> list[DecoratorSpec]:
    """Parse the ``decorators:`` list into :class:`DecoratorSpec` entries."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("'decorators' must be a list of mappings")
    specs: list[DecoratorSpec] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"decorators[{i}] must be a mapping")
        dtype = entry.get("type")
        if not dtype:
            raise ConfigError(f"decorators[{i}] requires a 'type'")
        options = {k: v for k, v in entry.items() if k != "type"}
        specs.append(DecoratorSpec(type=str(dtype), options=options))
    return specs


def parse_config(data: dict[str, Any], *, name: str | None = None,
                 source_path: Path | None = None) -> BridgeConfig:
    """Build a :class:`BridgeConfig` from a parsed mapping (no I/O)."""
    if "routing" in data:
        return _parse_routing(data, name=name, source_path=source_path)
    raw_server = data.get("server")
    if not isinstance(raw_server, dict):
        raise ConfigError("config must have a 'server' mapping")

    raw_command = _as_command(raw_server.get("command"))
    raw_args = [str(a) for a in raw_server.get("args", [])]
    raw_npm = raw_server.get("npm")
    npm = str(raw_npm) if raw_npm else None

    # An explicit ``command`` wins and folds ``args`` in (existing behavior). In
    # ``npm`` mode the command stays empty and ``args`` ride with the package,
    # resolved to a concrete runner at spawn time (see agent_mcp.runner).
    if raw_command:
        command = raw_command + raw_args
        npm_args: list[str] = []
        npm = None
    elif npm:
        command = []
        npm_args = raw_args
    else:
        command = raw_args  # empty -> stdio validation flags the missing launcher
        npm_args = []

    raw_url_secrets = raw_server.get("url_secrets") or {}
    if not isinstance(raw_url_secrets, dict):
        raise ConfigError("server.url_secrets must be a mapping of name -> source")
    url_secrets = {
        str(k): _parse_auth_spec(v) for k, v in raw_url_secrets.items()
    }

    server = ServerSpec(
        type=str(raw_server.get("type", "http")),
        protocol=str(raw_server.get("protocol", "auto")),
        url=raw_server.get("url"),
        url_secrets=url_secrets,
        command=command,
        env={str(k): str(v) for k, v in (raw_server.get("env") or {}).items()},
        npm=npm,
        npm_args=npm_args,
        reap=str(raw_server.get("reap", "child")),
        tools_from=[str(p) for p in (raw_server.get("tools_from") or [])],
        scopes=[str(s) for s in (raw_server.get("scopes") or [])],
    )

    # ``auth`` may be a single mapping (one injector) or a list of mappings
    # (several secrets injected into the same bridge child, e.g. a password and
    # an API key into two env vars). An absent ``auth`` means no injection.
    raw_auth = data.get("auth")
    if raw_auth is None:
        auth_specs = [AuthSpec(kind="none")]
    elif isinstance(raw_auth, list):
        if not raw_auth:
            auth_specs = [AuthSpec(kind="none")]
        else:
            auth_specs = [_parse_auth_spec(a) for a in raw_auth]
    elif isinstance(raw_auth, dict):
        auth_specs = [_parse_auth_spec(raw_auth)]
    else:
        raise ConfigError("'auth' must be a mapping or a list of mappings")
    auth = auth_specs[0]
    extra_auths = auth_specs[1:]

    # Expand ${config_dir} and ${python} in every command argv. ${config_dir} is
    # the bridge config's own directory (so a plugin-shipped bridge can run a
    # plugin-shipped sibling command with no PATH deploy) -- only when loaded from
    # a file (source_path known). ${python} resolves a per-OS interpreter and is
    # path-independent, so it expands even for a bare-dict parse.
    base_dir = str(source_path.parent) if source_path is not None else None
    server.command = _expand_command_vars(server.command, base_dir)
    for spec in (*auth_specs, *url_secrets.values()):
        spec.command = _expand_command_vars(spec.command, base_dir)

    raw_tools = data.get("tools") or {}
    tools = ToolFilter(
        allow=[str(t) for t in raw_tools.get("allow", [])],
        deny=[str(t) for t in raw_tools.get("deny", [])],
    )

    decorators = _parse_decorators(data.get("decorators"))

    cfg = BridgeConfig(
        server=server,
        auth=auth,
        headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
        tools=tools,
        timeout=float(data.get("timeout", 30.0)),
        retries=int(data.get("retries", 1)),
        idle_timeout=float(
            data.get("idle_timeout", os.environ.get("AGENT_MCP_BRIDGE_IDLE_TIMEOUT", 300.0))),
        name=name,
        source_path=source_path,
        decorators=decorators,
        extra_auths=extra_auths,
    )
    errors = validate_config(cfg)
    if errors:
        bullet = "\n  - ".join(errors)
        raise ConfigError(f"invalid bridge config:\n  - {bullet}")
    return cfg


def _overlay_id(data: dict[str, Any], path: Path) -> str:
    """The overlay key for a config: an explicit top-level ``id``, else the file
    stem with a trailing ``.mcp`` stripped (``vei.mcp.yaml`` -> ``vei``)."""
    explicit = data.get("id")
    if explicit:
        return str(explicit)
    stem = path.stem
    if stem.endswith(".mcp"):
        stem = stem[: -len(".mcp")]
    return stem


def _machine_overlay(data: dict[str, Any], path: Path) -> dict[str, Any]:
    """Select the native override independently of portable preference composition."""
    oid = _overlay_id(data, path)
    if not oid:
        return {}
    for ext in (".yaml", ".yml", ".json"):
        opath = OVERRIDES_DIR / f"{oid}{ext}"
        if opath.exists():
            return _read_file(opath)
    return {}


def _apply_overlay(data: dict[str, Any], path: Path) -> dict[str, Any]:
    """Deep-merge a machine-local overlay onto ``data`` if one exists.

    Looks for ``~/.agent-mcp/overrides/<id>.{yaml,yml,json}`` (see
    ``OVERRIDES_DIR``); when found, its contents are merged over the committed
    config so a single host can vary any field without editing the shared file
    or exporting an environment variable. No overlay file -> ``data`` unchanged.
    """
    return _deep_merge(data, _machine_overlay(data, path))


def load_config(name_or_path: str, *, repository_root: Path | None = None) -> BridgeConfig:
    """Resolve, read, apply any machine-local overlay, parse, and validate."""
    from .configuration import load_native_config

    return load_native_config(name_or_path, repository_root=repository_root)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _looks_like_revision(value: str | None) -> bool:
    """Whether ``value`` is a ``YYYY-MM-DD`` protocol revision string."""
    if not value or len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    digits = value[:4] + value[5:7] + value[8:]
    return digits.isdigit()


def validate_config(cfg: BridgeConfig) -> list[str]:
    """Return a list of human-readable validation errors (empty == valid)."""
    errors: list[str] = []
    s = cfg.server

    if s.type not in TRANSPORTS:
        errors.append(f"server.type '{s.type}' must be one of {TRANSPORTS}")
    if s.type == "http" and not s.url:
        errors.append("server.url is required for transport 'http'")
    if s.type == "stdio" and not s.command and not s.npm:
        errors.append("server.command or server.npm is required for transport 'stdio'")
    if s.type == "cli" and not s.tools_from:
        errors.append("server.tools_from is required for transport 'cli'")

    # ``server.reap`` process-control mode (stdio tree teardown). Guard the value
    # and reject a non-default mode on a transport that spawns no child process.
    if s.reap not in REAP_MODES:
        errors.append(f"server.reap '{s.reap}' must be one of {REAP_MODES}")
    if s.reap != "child" and s.type != "stdio":
        errors.append(
            f"server.reap is only meaningful for transport 'stdio' (got '{s.type}')"
        )

    # ``server.url_secrets`` -- ``${name}`` placeholders in the URL resolved at
    # spawn from these sources. Only meaningful for http, and the placeholders
    # and sources must correspond exactly so a typo surfaces at load, not at
    # connect. (Validation is static -- it never resolves a secret / touches the
    # vault; that happens lazily at spawn.)
    if s.url_secrets and s.type != "http":
        errors.append("server.url_secrets is only valid for transport 'http'")
    placeholders = set(url_placeholder_names(s.url))
    sources = set(s.url_secrets)
    for missing in sorted(placeholders - sources):
        errors.append(
            f"server.url references ${{{missing}}} but server.url_secrets has no "
            f"'{missing}' source"
        )
    for unused in sorted(sources - placeholders):
        errors.append(
            f"server.url_secrets defines '{unused}' but server.url has no "
            f"${{{unused}}} placeholder"
        )
    for name, spec in s.url_secrets.items():
        if spec.kind not in AUTH_KINDS:
            errors.append(
                f"server.url_secrets['{name}'].kind '{spec.kind}' must be one of "
                f"{AUTH_KINDS}"
            )

    # ``server.protocol`` selects the era: a keyword (auto/modern/legacy) or an
    # explicit ``YYYY-MM-DD`` revision. Reject anything else so a typo surfaces
    # instead of being silently treated as auto.
    proto = (s.protocol or "auto").lower()
    if proto not in PROTOCOL_KEYWORDS and not _looks_like_revision(s.protocol):
        errors.append(
            f"server.protocol '{s.protocol}' must be one of {PROTOCOL_KEYWORDS} "
            f"or an explicit YYYY-MM-DD revision"
        )

    # The bridge injects via the transport's native mechanism: header for http,
    # env for stdio. ``inject`` is parsed but the transport ultimately decides, so
    # reject an explicit value that contradicts the transport rather than silently
    # ignoring it.
    native_inject = "header" if cfg.server.type == "http" else "env"

    for idx, a in enumerate(cfg.auths):
        label = "auth" if len(cfg.auths) == 1 else f"auth[{idx}]"
        if a.kind not in AUTH_KINDS:
            errors.append(f"{label}.kind '{a.kind}' must be one of {AUTH_KINDS}")
        if a.inject and a.inject not in INJECT_MODES:
            errors.append(f"{label}.inject '{a.inject}' must be one of {INJECT_MODES}")
        elif a.inject and a.inject != native_inject:
            errors.append(
                f"{label}.inject '{a.inject}' is not supported for "
                f"'{cfg.server.type}' transport (it injects via '{native_inject}')"
            )

        kind = a.normalized_kind
        if kind == "entra" and not (a.resource or a.scope):
            errors.append(f"{label}: entra/az requires 'resource' or 'scope'")
        if kind == "env" and not (a.source_env or a.value):
            errors.append(f"{label}: env/static requires 'source_env' or 'value'")
        if kind == "command":
            if not a.command:
                errors.append(f"{label}: command requires 'command'")
            if a.parse not in PARSE_MODES:
                errors.append(f"{label}.parse '{a.parse}' must be one of {PARSE_MODES}")

    # Multiple auths compose only cleanly over stdio, where each targets a
    # distinct env var. Over http they would all write the same header (default
    # Authorization) and silently clobber, so restrict the list form to stdio and
    # require a distinct target_env per injector.
    if len(cfg.auths) > 1:
        if cfg.server.type != "stdio":
            errors.append(
                "auth: a list of injectors is supported for 'stdio' transport "
                "only (each must inject a distinct env var); use a single auth "
                f"for '{cfg.server.type}'"
            )
        targets: list[str] = []
        for idx, a in enumerate(cfg.auths):
            if a.normalized_kind == "none":
                continue
            if not a.target_env:
                errors.append(
                    f"auth[{idx}]: 'target_env' is required when 'auth' is a list "
                    "(multiple injectors must each target a distinct env var)"
                )
            else:
                targets.append(a.target_env)
        dupes = sorted({t for t in targets if targets.count(t) > 1})
        if dupes:
            errors.append(f"auth: duplicate target_env across injectors: {dupes}")

    if cfg.tools.allow and cfg.tools.deny:
        errors.append("tools: set either 'allow' or 'deny', not both")
    if cfg.retries < 0:
        errors.append("retries must be >= 0")
    if cfg.timeout <= 0:
        errors.append("timeout must be > 0")

    errors.extend(_validate_decorators(cfg.decorators))
    return errors


def _validate_decorators(decorators: list[DecoratorSpec]) -> list[str]:
    """Validate the decorator stack (types + a few per-type requirements)."""
    errors: list[str] = []
    for i, d in enumerate(decorators):
        label = f"decorators[{i}]"
        if d.type not in DECORATOR_TYPES:
            errors.append(f"{label}.type '{d.type}' must be one of {DECORATOR_TYPES}")
            continue
        opts = d.options
        if d.type == "filter" and opts.get("allow") and opts.get("deny"):
            errors.append(f"{label}: set either 'allow' or 'deny', not both")
        if d.type == "defer":
            mode = opts.get("mode", "lazy")
            if mode not in ("lazy", "eager", "meta_only"):
                errors.append(
                    f"{label}.mode '{mode}' must be lazy|eager|meta_only")
        if d.type == "code-mode":
            if float(opts.get("timeout", 30.0)) <= 0:
                errors.append(f"{label}.timeout must be > 0")
        if d.type == "storage":
            backend = opts.get("backend", "file")
            if backend not in ("file", "http"):
                errors.append(f"{label}.backend '{backend}' must be file|http")
            if backend == "http" and not opts.get("url"):
                errors.append(f"{label}: storage backend 'http' requires 'url'")
            if int(opts.get("threshold", 8192)) < 0:
                errors.append(f"{label}.threshold must be >= 0")
            errors.extend(_validate_storage_rules(opts.get("rules"), label))
        if d.type == "transform":
            errors.extend(_validate_transform_rules(opts, label))
        if d.type == "gate":
            errors.extend(_validate_gate(opts, label))
        if d.type == "input_gate":
            errors.extend(_validate_input_gate(opts, label))
    errors.extend(_validate_input_gate_position(decorators))
    return errors


# Decorator types whose synthesized/rewritten/rehydrated sub-requests can
# bypass an `input_gate` positioned before (client-side / outer of) them --
# see input_gate.py's module docstring for the full rationale.
_UNSAFE_BEFORE_INPUT_GATE = ("code-mode", "defer", "storage", "rename")


def _validate_input_gate_position(decorators: list[DecoratorSpec]) -> list[str]:
    """Reject a decorator stack where an ``input_gate`` sits BEFORE
    ``code-mode``/``defer`` (whose synthesized sub-requests only reach
    decorators below their own position, never back through ``input_gate``
    above them), ``storage`` (which may rehydrate a ``$stream`` argument
    handle into its real value on the way to upstream -- an ``input_gate``
    above it would evaluate ``deny_when`` against the handle, not the real
    value), or ``rename`` (which rewrites the client-visible tool name back to
    the real upstream name on the way down -- an ``input_gate`` above it would
    see the RENAMED name in ``match_tools``, e.g. a caller-facing
    `partner__update_incident` instead of the real `update_incident`, so a
    `match_tools: [update_incident]` gate would silently never trigger). This
    is a documented ordering requirement (README, module docstrings); this
    function makes it a HARD, enforced requirement instead of a config author
    simply having to remember it correctly."""
    errors: list[str] = []
    input_gate_indices = [i for i, d in enumerate(decorators) if d.type == "input_gate"]
    if not input_gate_indices:
        return errors
    last_unsafe_index = max(
        (i for i, d in enumerate(decorators) if d.type in _UNSAFE_BEFORE_INPUT_GATE),
        default=-1,
    )
    for i in input_gate_indices:
        if i < last_unsafe_index:
            errors.append(
                f"decorators[{i}] (input_gate) must be positioned AFTER every "
                f"{'/'.join(_UNSAFE_BEFORE_INPUT_GATE)} decorator (found one at "
                f"decorators[{last_unsafe_index}]) -- a synthesized sub-request "
                "or a rehydrated $stream value would otherwise bypass its "
                "deny_when check. Move input_gate to be the LAST decorator in "
                "the stack.")
    return errors


def _validate_gate(opts: dict, label: str) -> list[str]:
    """Validate a gate decorator (match_tools + preflight + allow_when + actions)."""
    errors: list[str] = []
    match_tools = opts.get("match_tools")
    if not match_tools or not isinstance(match_tools, list):
        errors.append(f"{label}: gate requires a non-empty 'match_tools' list")
    preflight = opts.get("preflight")
    if not isinstance(preflight, dict) or not preflight.get("tool"):
        errors.append(f"{label}: gate requires 'preflight' with a 'tool'")
    else:
        args_from = preflight.get("args_from")
        if args_from is not None and not isinstance(args_from, dict):
            errors.append(f"{label}.preflight.args_from must be a mapping")
        cache = preflight.get("cache")
        if cache is not None and cache not in ("per-key", "none"):
            errors.append(f"{label}.preflight.cache '{cache}' must be per-key|none")
    if not isinstance(opts.get("allow_when"), dict):
        errors.append(f"{label}: gate requires an 'allow_when' predicate mapping")
    else:
        errors.extend(validate_predicate(opts["allow_when"], f"{label}.allow_when"))
    on_deny = opts.get("on_deny", "stub")
    if on_deny not in ("stub", "drop", "error"):
        errors.append(f"{label}.on_deny '{on_deny}' must be stub|drop|error")
    on_error = opts.get("on_error", "deny")
    if on_error not in ("deny", "allow"):
        errors.append(f"{label}.on_error '{on_error}' must be deny|allow")
    return errors


def _validate_input_gate(opts: dict, label: str) -> list[str]:
    """Validate an input_gate decorator (match_tools + deny_when + on_deny)."""
    errors: list[str] = []
    match_tools = opts.get("match_tools")
    if not match_tools or not isinstance(match_tools, list):
        errors.append(f"{label}: input_gate requires a non-empty 'match_tools' list")
    if not isinstance(opts.get("deny_when"), dict):
        errors.append(f"{label}: input_gate requires a 'deny_when' predicate mapping")
    else:
        errors.extend(validate_predicate(opts["deny_when"], f"{label}.deny_when"))
    on_deny = opts.get("on_deny", "error")
    if on_deny not in ("stub", "drop", "error"):
        errors.append(f"{label}.on_deny '{on_deny}' must be stub|drop|error")
    return errors


def _validate_transform_rules(opts: dict, label: str) -> list[str]:
    """Validate a transform decorator's rules (a ``rules`` list or inline rule)."""
    raw = opts.get("rules")
    if raw is None:
        if any(k in opts for k in ("tool", "extract", "pick", "drop", "command")):
            raw = [opts]
        else:
            return [f"{label}: transform needs 'rules' or an inline rule "
                    f"(extract/pick/drop/command)"]
    if not isinstance(raw, list):
        return [f"{label}.rules must be a list"]
    errors: list[str] = []
    for j, rule in enumerate(raw):
        rlabel = f"{label}.rules[{j}]"
        if not isinstance(rule, dict):
            errors.append(f"{rlabel} must be a mapping")
            continue
        if not any(rule.get(k) for k in ("extract", "pick", "drop", "command")):
            errors.append(f"{rlabel} needs one of extract/pick/drop/command")
        for list_field in ("pick", "drop", "command"):
            val = rule.get(list_field)
            if val is not None and not isinstance(val, list):
                errors.append(f"{rlabel}.{list_field} must be a list")
    return errors


def _validate_storage_rules(raw: Any, label: str) -> list[str]:
    """Validate a storage decorator's optional ``rules`` list."""
    if raw is None:
        return []
    errors: list[str] = []
    if not isinstance(raw, list):
        return [f"{label}.rules must be a list"]
    for j, rule in enumerate(raw):
        rlabel = f"{label}.rules[{j}]"
        if not isinstance(rule, dict):
            errors.append(f"{rlabel} must be a mapping")
            continue
        for field_name in ("outputs", "inputs"):
            entries = rule.get(field_name)
            if entries is None:
                continue
            if not isinstance(entries, list):
                errors.append(f"{rlabel}.{field_name} must be a list")
                continue
            for k, entry in enumerate(entries):
                if not isinstance(entry, dict) or not entry.get("path"):
                    errors.append(f"{rlabel}.{field_name}[{k}] requires a 'path'")
        if not rule.get("outputs") and not rule.get("inputs"):
            errors.append(f"{rlabel} needs at least one of 'outputs' or 'inputs'")
    return errors
