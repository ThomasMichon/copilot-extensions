"""Strict, repository-independent configuration for local component composition."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__


class ConfigurationError(ValueError):
    """An explicit host configuration is missing or invalid."""


def _mapping(value: Any, label: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ConfigurationError(f"{label} must be a mapping with string keys")
    unknown = set(value) - allowed
    if unknown:
        raise ConfigurationError(f"{label}: unknown keys: {', '.join(sorted(unknown))}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ConfigurationError(f"{label} must be a nonempty, trimmed string")
    if any(ord(char) < 32 for char in value):
        raise ConfigurationError(f"{label} must not contain control characters")
    return value


def _integer(value: Any, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ConfigurationError(f"{label} must be an integer in [{low}, {high}]")
    return value


def _path(value: Any, label: str) -> Path:
    path = Path(_text(value, label)).expanduser()
    if not path.is_absolute():
        raise ConfigurationError(f"{label} must be an absolute path")
    return path.resolve()


@dataclass(frozen=True)
class ProseProfile:
    model: str
    port: int
    query_prefix: str
    max_seq_length: int


@dataclass(frozen=True)
class HostConfig:
    config_file: Path
    home: Path
    data: Path
    routing: Path
    sources: tuple[dict[str, Any], ...]
    port: int = 0
    engine_port: int = 8421
    model: str = "jinaai/jina-embeddings-v2-base-code"
    device: str = "cpu"
    batch_size: int = 16
    stream_batch_size: int = 64
    indexer_nice: int = 10
    store_layout: str | None = None
    fleet_policy: Path | None = None
    installation_id: str | None = None
    prose: ProseProfile | None = None
    cpu_queries: bool = False

    @property
    def requires_provider_sources(self) -> bool:
        return any(source.get("type") == "provider" for source in self.sources)

    def core_environment(self) -> dict[str, str]:
        inline = {"role": "host", "corpus": {"sources": list(self.sources)}}
        encoded = base64.urlsafe_b64encode(json.dumps(inline).encode("utf-8")).decode("ascii")
        result = {
            "AGENT_INDEX_HOME": str(self.home),
            "AGENT_INDEX_CONFIG": str(self.config_file),
            "AGENT_INDEX_CONFIG_ROOT": str(self.config_file.parent),
            "AGENT_INDEX_DATA_DIR": str(self.data),
            "AGENT_INDEX_STATE_DIR": str(self.data),
            "AGENT_INDEX_ROUTING_DIR": str(self.routing),
            "AGENT_INDEX_RUN_DIR": str(self.home / "run"),
            "AGENT_INDEX_LOG_DIR": str(self.home / "logs"),
            "AGENT_INDEX_CACHE_DIR": str(self.home / "cache"),
            "AGENT_INDEX_BACKUP_DIR": str(self.home / "backups"),
            "AGENT_INDEX_PROVIDERS_DIR": str(self.home / "providers.d"),
            "AGENT_INDEX_ROLE": "host",
            "AGENT_INDEX_SOURCE_MODE": "explicit",
            "AGENT_INDEX_CONFIG_DATA_B64": encoded,
            "AGENT_INDEX_HOST": "127.0.0.1",
            "AGENT_INDEX_PORT": str(self.port),
            "AGENT_INDEX_RUNTIME_VERSION": __version__,
            "AGENT_INDEX_ENGINE_MODE": "external",
            "AGENT_INDEX_ENGINE_HOST": "127.0.0.1",
            "AGENT_INDEX_ENGINE_PORT": str(self.engine_port),
            "AGENT_INDEX_ENGINE_URL": f"http://127.0.0.1:{self.engine_port}",
            "AGENT_INDEX_SEARCH_IN_PROCESS": "1" if self.cpu_queries else "0",
            "AGENT_INDEX_MODEL": self.model,
            "AGENT_INDEX_DEVICE": self.device,
            "AGENT_INDEX_BATCH_SIZE": str(self.batch_size),
            "AGENT_INDEX_STREAM_BATCH_SIZE": str(self.stream_batch_size),
            "AGENT_INDEX_INDEXER_NICE": str(self.indexer_nice),
        }
        if self.cpu_queries:
            result["AGENT_INDEX_QUERY_DEVICE"] = "cpu"
        if self.prose is not None:
            result.update({
                "AGENT_INDEX_PROSE_MODEL": self.prose.model,
                "AGENT_INDEX_PROSE_ENGINE_PORT": str(self.prose.port),
                "AGENT_INDEX_PROSE_QUERY_PREFIX": self.prose.query_prefix,
                "AGENT_INDEX_PROSE_MAX_SEQ_LENGTH": str(self.prose.max_seq_length),
            })
        if self.store_layout is not None:
            result["AGENT_INDEX_STORE_LAYOUT"] = self.store_layout
        if self.fleet_policy is not None:
            result["AGENT_INDEX_FLEET_POLICY"] = str(self.fleet_policy)
        if self.installation_id is not None:
            result["AGENT_INDEX_NATIVE_INSTALLATION_ID"] = self.installation_id
        return result


def _source(value: Any, index: int) -> dict[str, Any]:
    label = f"sources[{index}]"
    raw = _mapping(value, label, {"name", "type", "path", "ref", "auth", "trust_domain", "remote"})
    name = _text(raw.get("name"), f"{label}.name")
    if raw.get("type") == "provider":
        _mapping(raw, label, {"name", "type"})
        if name == "all":
            raise ConfigurationError(f"{label}.name: all is reserved for unfiltered indexing")
        return {"name": name, "type": "provider"}
    kind = _text(raw.get("type", name.split(":", 1)[0]), f"{label}.type")
    if kind not in {"git", "github"} or name.split(":", 1)[0] != kind:
        raise ConfigurationError(
            f"{label}: supported source types are git, github and explicit type: provider"
        )
    result: dict[str, Any] = {"name": name, "type": kind}
    if kind == "git":
        result["_repo_path"] = str(_path(raw.get("path"), f"{label}.path"))
        if "ref" in raw:
            result["ref"] = _text(raw["ref"], f"{label}.ref")
    else:
        parts = name.removeprefix("github:").split("/")
        if not name.startswith("github:") or len(parts) != 2 or not all(parts):
            raise ConfigurationError(f"{label}.name must be github:owner/repo")
        if any(":" in part or "\\" in part or " " in part for part in parts):
            raise ConfigurationError(f"{label}.name must be github:owner/repo")
        if "path" in raw or "ref" in raw:
            raise ConfigurationError(f"{label}: path/ref are only supported for git")
    if "auth" in raw:
        auth = _mapping(raw["auth"], f"{label}.auth", {"account", "gateway", "relay"})
        if "gateway" in auth and "relay" in auth:
            raise ConfigurationError(f"{label}.auth: gateway and relay are mutually exclusive")
        result["auth"] = {"account": _text(auth.get("account"), f"{label}.auth.account")}
        if "gateway" in auth:
            result["auth"]["gateway"] = str(_path(auth["gateway"], f"{label}.auth.gateway"))
        if "relay" in auth:
            result["auth"]["relay"] = str(_path(auth["relay"], f"{label}.auth.relay"))
    if "remote" in raw:
        if kind != "git" or not ({"gateway", "relay"} & result.get("auth", {}).keys()):
            raise ConfigurationError(f"{label}.remote requires explicit renewable Git credentials")
        from urllib.parse import urlsplit

        remote = _text(raw["remote"], f"{label}.remote")
        parsed = urlsplit(remote)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
        ):
            raise ConfigurationError(f"{label}.remote must be a credential-free HTTPS URL")
        result["remote"] = remote
    if kind == "git" and ({"gateway", "relay"} & result.get("auth", {}).keys()) and "remote" not in result:
        raise ConfigurationError(f"{label}: renewable Git credentials require remote")
    if "trust_domain" in raw:
        result["trust_domain"] = _text(raw["trust_domain"], f"{label}.trust_domain")
    return result


def parse_config(value: Any, config_file: Path) -> HostConfig:
    raw = _mapping(
        value, "config",
        {"schema_version", "home", "data", "routing", "listener", "sources", "engine",
         "limits", "store", "fleet", "installation_id", "query"},
    )
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ConfigurationError("schema_version must be 1")
    home = _path(raw.get("home"), "home")
    listener = _mapping(raw.get("listener", {}), "listener", {"host", "port"})
    if listener.get("host", "127.0.0.1") != "127.0.0.1":
        raise ConfigurationError(
            "listener.host must be 127.0.0.1; remote transport is future scope"
        )
    listener_port = _integer(listener.get("port", 0), "listener.port", 0, 65535)
    engine = _mapping(
        raw.get("engine", {}), "engine", {"host", "port", "mode", "model", "device", "prose"},
    )
    if engine.get("host", "127.0.0.1") != "127.0.0.1":
        raise ConfigurationError("engine.host must be 127.0.0.1; remote adapters are future scope")
    if engine.get("mode", "external") != "external":
        raise ConfigurationError(
            "engine.mode must be external; this program never starts an engine"
        )
    device = engine.get("device", "cpu")
    if device not in ("cpu", "cuda"):
        raise ConfigurationError("engine.device must be cpu or cuda")
    engine_port = _integer(engine.get("port", 8421), "engine.port", 1, 65535)
    prose = None
    if "prose" in engine:
        profile = _mapping(
            engine["prose"], "engine.prose", {"model", "port", "query_prefix", "max_seq_length"},
        )
        port = _integer(profile.get("port", 8422), "engine.prose.port", 1, 65535)
        if port == engine_port:
            raise ConfigurationError("code and prose engine ports must differ")
        if port == listener_port:
            raise ConfigurationError("prose engine and listener ports must differ")
        prefix = profile.get("query_prefix", "")
        if not isinstance(prefix, str) or len(prefix) > 1024 or any(ord(char) < 32 for char in prefix):
            raise ConfigurationError("engine.prose.query_prefix must be bounded single-line text")
        prose = ProseProfile(
            _text(profile.get("model"), "engine.prose.model"), port, prefix,
            _integer(profile.get("max_seq_length", 512), "engine.prose.max_seq_length", 1, 65536),
        )
    query = _mapping(raw.get("query", {}), "query", {"mode"})
    query_mode = query.get("mode", "external")
    if query_mode not in ("external", "cpu-in-process"):
        raise ConfigurationError("query.mode must be external or cpu-in-process")
    values = raw.get("sources")
    if not isinstance(values, list) or not values:
        raise ConfigurationError("sources must be a nonempty list (no implicit repository source)")
    sources = tuple(_source(source, i) for i, source in enumerate(values))
    names = [source["name"].casefold() for source in sources]
    if len(set(names)) != len(names):
        raise ConfigurationError("source names must be unique, case-insensitively")
    limits = _mapping(raw.get("limits", {}), "limits", {
        "batch_size", "stream_batch_size", "indexer_nice",
    })
    layout = None
    if "store" in raw:
        store = _mapping(raw["store"], "store", {"layout"})
        if store.get("layout") != "source-aware-v1":
            raise ConfigurationError("store.layout must be source-aware-v1")
        layout = "source-aware-v1"
    if "fleet" in raw and layout is None:
        raise ConfigurationError("fleet requires explicit store.layout source-aware-v1")
    installation_id = None
    if "installation_id" in raw:
        installation_id = _text(raw["installation_id"], "installation_id")
        if len(installation_id) > 256 or any(
            not 32 < ord(char) < 127 for char in installation_id
        ):
            raise ConfigurationError("installation_id must be bounded visible ASCII")
    return HostConfig(
        config_file=config_file.resolve(),
        home=home,
        data=_path(raw["data"], "data") if "data" in raw else home / "data",
        routing=_path(raw["routing"], "routing") if "routing" in raw else home,
        sources=sources,
        port=listener_port,
        engine_port=engine_port,
        model=_text(engine.get("model", "jinaai/jina-embeddings-v2-base-code"), "engine.model"),
        device=device,
        batch_size=_integer(limits.get("batch_size", 16), "limits.batch_size", 1, 65536),
        stream_batch_size=_integer(
            limits.get("stream_batch_size", 64), "limits.stream_batch_size", 1, 65536,
        ),
        indexer_nice=_integer(limits.get("indexer_nice", 10), "limits.indexer_nice", 0, 19),
        store_layout=layout,
        installation_id=installation_id,
        prose=prose,
        cpu_queries=query_mode == "cpu-in-process",
        fleet_policy=(
            _path(_mapping(raw["fleet"], "fleet", {"policy"}).get("policy"), "fleet.policy")
            if "fleet" in raw else None
        ),
    )


def load_config(path: Path) -> HostConfig:
    import yaml

    class StrictLoader(yaml.SafeLoader):
        pass

    def mapping(loader: Any, node: Any) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node)
            if not isinstance(key, str) or key in result:
                raise ConfigurationError("config keys must be unique strings")
            result[key] = loader.construct_object(value_node)
        return result

    StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=StrictLoader)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot read host configuration {path}: {exc}") from exc
    return parse_config(value, path)
