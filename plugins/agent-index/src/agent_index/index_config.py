"""agent-index core configuration: environment-driven, generic defaults."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .env_resolvers import default_engine_host, default_engine_port

# -- Model profiles ----------------------------------------------------------

def _int_env(name: str, default: int) -> int:
    """Read an integer environment value, using the default when it is empty."""
    value = os.environ.get(name)
    return int(value) if value is not None and value.strip() else default

# Content types considered "code" (indexed by the code embedding model).
CODE_CONTENT_TYPES: frozenset[str] = frozenset({
    "function",
    "class",
    "module",
    "yaml-block",
    "config",
})

# Content types considered "prose". Downstream profiles may opt into these.
PROSE_CONTENT_TYPES: frozenset[str] = frozenset({
    "heading",
    "text",
    "issue",
    "work_item",
    "pull_request",
    "comment",
    "wiki",
    "announcement",
})


@dataclass(frozen=True)
class ModelProfile:
    """Configuration for a single embedding model.

    Each profile describes one model, its engine subprocess endpoint, the vector
    table where its embeddings live, and any model-specific query preprocessing.
    """

    model_id: str
    model_name: str
    dim: int = 768
    engine_port: int = 8421
    # Host of the engine subprocess. Defaults to localhost. Set
    # AGENT_INDEX_ENGINE_HOST=host.docker.internal when the service runs in a
    # container and the embedding engine stays on the host.
    engine_host: str = field(
        default_factory=default_engine_host
    )
    table_name: str = "vectors_code"
    query_prefix: str = ""
    content_types: frozenset[str] = field(default_factory=frozenset)
    batch_size: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_BATCH_SIZE", 16)
    )
    max_seq_length: int = 1024
    # Optional service unit that runs this model's engine subprocess.
    systemd_unit: str | None = None
    # How the indexer brings this model's engine up when it isn't already
    # reachable:
    #   "subprocess" -- spawn ``python -m agent_index_engine.app`` as a detached
    #                   child process (needs torch in the service venv),
    #   "systemd"    -- start a systemd unit (Linux system deployments),
    #   "external"   -- never manage it; a durable, externally-owned daemon owns
    #                   the engine, so just require it to be reachable, and
    #   "auto"       -- systemd when a unit is configured and ``systemctl`` is
    #                   available, otherwise subprocess.
    # Default is "external": the versioned service runtime is torch-free and all
    # embedding (index + query) routes through the durable engine daemon
    # (effort agent-index-engine-daemon; vision §warm-durable-engine). Set
    # AGENT_INDEX_ENGINE_MODE=subprocess|systemd|auto for a single-venv install
    # that owns its own engine.
    engine_mode: str = field(
        default_factory=lambda: os.environ.get("AGENT_INDEX_ENGINE_MODE", "external")
    )
    revision: str = field(default="", kw_only=True)

    @property
    def engine_url(self) -> str:
        """HTTP base URL for this model's engine subprocess."""
        return f"http://{self.engine_host}:{self.engine_port}"


def _default_cluster_thresholds() -> dict[str, float]:
    """Per-bucket cosine thresholds for similarity clustering.

    Buckets not listed fall back to ``cluster_threshold_default``. Overridable
    via ``AGENT_INDEX_CLUSTER_THRESHOLDS`` (a JSON object mapping bucket to
    float), which replaces these defaults.
    """
    raw = os.environ.get("AGENT_INDEX_CLUSTER_THRESHOLDS")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): float(v) for k, v in parsed.items()}
        except (ValueError, TypeError):
            pass
    return {}


def _default_model_profiles() -> dict[str, ModelProfile]:
    """Build the default model profile registry from environment variables."""
    code_model = os.environ.get(
        "AGENT_INDEX_MODEL", "jinaai/jina-embeddings-v2-base-code"
    )
    batch_size = _int_env("AGENT_INDEX_BATCH_SIZE", 16)
    engine_host = default_engine_host()

    profiles = {
        "code": ModelProfile(
            model_id="code",
            model_name=code_model,
            dim=768,
            engine_host=engine_host,
            engine_port=default_engine_port(),
            table_name="vectors_code",
            content_types=CODE_CONTENT_TYPES,
            batch_size=batch_size,
            max_seq_length=_int_env("AGENT_INDEX_MAX_SEQ_LENGTH", 1024),
            systemd_unit=os.environ.get("AGENT_INDEX_ENGINE_UNIT") or None,
        ),
    }
    prose_model = os.environ.get("AGENT_INDEX_PROSE_MODEL")
    if prose_model:
        profiles["prose"] = ModelProfile(
            model_id="prose",
            model_name=prose_model,
            dim=768,
            engine_host=engine_host,
            engine_port=_int_env("AGENT_INDEX_PROSE_ENGINE_PORT", 8422),
            engine_mode="external",
            table_name="vectors_prose",
            query_prefix=os.environ.get("AGENT_INDEX_PROSE_QUERY_PREFIX", ""),
            content_types=PROSE_CONTENT_TYPES,
            batch_size=batch_size,
            max_seq_length=_int_env("AGENT_INDEX_PROSE_MAX_SEQ_LENGTH", 512),
        )
    return profiles


def _default_device() -> str:
    """Resolve the engine device: ``AGENT_INDEX_DEVICE`` env, then the machine-local
    config's recorded ``device`` (adoption's capability match), else ``cuda`` (the
    engine downgrades a wrong ``cuda`` to ``cpu`` at load; see capability.effective_device)."""
    env = os.environ.get("AGENT_INDEX_DEVICE")
    if env and env.strip():
        return env.strip()
    try:
        from agent_index.config import machine_device

        recorded = machine_device()
        if recorded:
            return recorded
    except Exception:
        pass
    return "cuda"


def _default_indexer_nice() -> int:
    """POSIX nice increment for the background index worker (host good citizen).

    ``AGENT_INDEX_INDEXER_NICE`` (default 10) is the amount by which the dedicated
    ``index-worker`` subprocess lowers its own scheduling priority so background/
    webhook-driven reindexing yields to foreground work under contention. 0 (or a
    negative value) disables the throttle for an explicit full-priority run. Read
    per ``IndexConfig()`` so a fresh worker subprocess picks up the current env.
    """
    try:
        return int(os.environ.get("AGENT_INDEX_INDEXER_NICE", "10"))
    except ValueError:
        return 10


def _default_engine_nice() -> int:
    """POSIX nice increment for the embedding engine daemon (host good citizen).

    The index-worker's own ``indexer_nice`` throttle (above) does not touch the
    separate, durable embedding-engine process: on a CPU-only host, that engine
    is the actual CPU-bound consumer during a large reindex (continuous model
    inference), and an un-niced engine can starve unrelated lightweight host
    activity even though the worker that triggered the work is already niced
    down (observed in production: a plain CLI status check took 50+ seconds,
    and once, 30+ minutes, under a concurrent full reindex on a CPU device).

    ``AGENT_INDEX_ENGINE_NICE`` (default 5 -- gentler than the worker's 10,
    since this process ALSO serves live interactive search embeddings, not
    only background reindexing) is the POSIX nice increment the engine applies
    to itself at startup, before loading any model. 0 (or a negative value)
    disables the throttle. Like ``indexer_nice``, this only bites under actual
    CPU contention -- an idle box runs the engine at full speed regardless.
    """
    try:
        return int(os.environ.get("AGENT_INDEX_ENGINE_NICE", "5"))
    except ValueError:
        return 5



def _default_stream_batch_size() -> int:
    """Chunks per embed+store batch, capability-aware (#115).

    An explicit ``AGENT_INDEX_STREAM_BATCH_SIZE`` always wins. Otherwise the
    default keys off the **resolved** indexing device (``_default_device()``): a
    GPU host embeds a large batch in well under the read timeout, so it keeps the
    high-throughput 500; a CPU host uses a small batch so each ``/embed/batch``
    completes within the embed read timeout instead of tripping it and emptying
    the index. Only the *less-capable* (CPU) path is downgraded; GPU hosts keep
    full throughput.

    Resolving the device the same way the engine does (env → recorded
    ``machine_device()`` → ``cuda``) is essential: keying off the bare
    ``AGENT_INDEX_DEVICE`` env with a ``cuda`` default made a CPU host whose
    ``AGENT_INDEX_DEVICE`` is unset pick the 500 batch, so its CPU
    ``/embed/batch`` calls exceeded the read timeout and whole sources failed
    (#1452). ``_default_device()`` is the single source of truth.
    """
    explicit = os.environ.get("AGENT_INDEX_STREAM_BATCH_SIZE")
    if explicit:
        return max(1, int(explicit))
    device = _default_device().strip().lower()
    return 500 if device.startswith("cuda") else 64


def _default_stream_yield_ms() -> float:
    """Optional cooperative pause (ms) between flushed streaming batches."""
    raw = os.environ.get("AGENT_INDEX_STREAM_YIELD_MS")
    if not raw:
        return 0.0
    value = float(raw)
    if value < 0.0 or value != value or value == float("inf"):
        raise ValueError("AGENT_INDEX_STREAM_YIELD_MS must be a finite nonnegative number")
    return value


def _default_backup_dir() -> Path:
    override = os.environ.get("AGENT_INDEX_BACKUP_DIR")
    if override:
        return Path(override).expanduser()
    _default_home = "~/.agent-index"  # marketplace-isolation: allow legacy-compatibility
    install_root = Path(
        os.environ.get("AGENT_INDEX_HOME", _default_home)
    ).expanduser()
    return install_root / "backups"


def _default_data_dir() -> Path:
    """Durable data directory for index state and task queues.

    Precedence: ``AGENT_INDEX_DATA_DIR`` / ``AGENT_INDEX_STATE_DIR`` (explicit,
    most specific overrides) -- then ``AGENT_INDEX_HOME`` (the overall runtime
    root override, same variable every OTHER sibling default in this module
    honors: see ``_default_backup_dir`` above and ``agent_index.config``'s own
    ``data_dir()``/``install_dir()``) -- then the hardcoded default. Before this
    fix, this default_factory skipped ``AGENT_INDEX_HOME`` entirely and went
    straight to the hardcoded path, silently ignoring it where every other
    "where does agent-index keep its stuff" resolver in this package DOES
    honor it. That's not just a latent inconsistency: it means setting
    ``AGENT_INDEX_HOME`` to relocate the whole data store (a documented,
    reasonable use -- e.g. in a test, or to point at a different drive) had NO
    EFFECT on any code path using ``IndexConfig().data_dir`` (which is most of
    the indexing/task-queue code), while still correctly redirecting backups
    and the corpus-config home -- a correctness gap with real operational
    impact, confirmed to have silently pointed test-isolated task-queue writes
    at the REAL production data directory instead of a test's intended
    sandbox.
    """
    override = os.environ.get("AGENT_INDEX_DATA_DIR") or os.environ.get(
        "AGENT_INDEX_STATE_DIR"
    )
    if override:
        return Path(override).expanduser()
    _default_home = "~/.agent-index"  # marketplace-isolation: allow legacy-compatibility
    home = Path(os.environ.get("AGENT_INDEX_HOME", _default_home)).expanduser()
    return home / "data"


# -- Main config -------------------------------------------------------------


@dataclass(frozen=True)
class IndexConfig:
    """Immutable configuration for the agent-index core."""

    # Paths
    data_dir: Path = field(default_factory=_default_data_dir)

    # Primary embedding model (single-model compatibility; use model_profiles
    # for multi-model indexing).
    model_name: str = os.environ.get(
        "AGENT_INDEX_MODEL", "jinaai/jina-embeddings-v2-base-code"
    )
    batch_size: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_BATCH_SIZE", 16)
    )
    device: str = field(default_factory=lambda: _default_device())
    max_seq_length: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_MAX_SEQ_LENGTH", 1024)
    )

    # Streaming embed batch size (chunks per embed+store batch) -- caps peak RAM
    # and bounds per-batch embed time. Capability-aware default (#115): 500 on
    # GPU, 64 on CPU; override with AGENT_INDEX_STREAM_BATCH_SIZE.
    stream_batch_size: int = field(default_factory=_default_stream_batch_size)
    stream_yield_ms: float = field(default_factory=_default_stream_yield_ms, kw_only=True)
    chunker_revision: str = field(default="1", kw_only=True)

    # Query-time embedding. All embedding routes through the durable engine
    # daemon by default (the service venv is torch-free), so query embedding is
    # OFF-process by default (effort agent-index-engine-daemon;
    # vision §warm-durable-engine). Set AGENT_INDEX_SEARCH_IN_PROCESS=1 to embed
    # queries in-process on CPU instead -- only valid on a single-venv install
    # whose service venv carries the torch stack.
    search_in_process: bool = field(
        default_factory=lambda: os.environ.get(
            "AGENT_INDEX_SEARCH_IN_PROCESS", "0"
        ).lower()
        not in ("0", "false", "no")
    )
    query_device: str = field(
        default_factory=lambda: os.environ.get("AGENT_INDEX_QUERY_DEVICE", "cpu")
    )

    # BM25/full-text indexing. Set AGENT_INDEX_FTS_ENABLED=0 for vector-only
    # operation when full-text indexing is unavailable.
    fts_enabled: bool = os.environ.get("AGENT_INDEX_FTS_ENABLED", "1").lower() not in (
        "0",
        "false",
        "no",
    )

    # Search-path concurrency control.
    search_embed_concurrency: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_SEARCH_EMBED_CONCURRENCY", 0)
    )
    search_max_queue: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_SEARCH_MAX_QUEUE", 8)
    )
    search_timeout_s: float = float(os.environ.get("AGENT_INDEX_SEARCH_TIMEOUT_S", "25"))

    # Model profiles for multi-model support.
    model_profiles: dict[str, ModelProfile] = field(default_factory=_default_model_profiles)

    # Content table name (stores text + metadata, shared across all models).
    content_table: str = "chunks"

    # Similarity clustering.
    cluster_enabled: bool = os.environ.get(
        "AGENT_INDEX_CLUSTER_ENABLED", "1"
    ).lower() not in ("0", "false", "no")
    cluster_threshold_default: float = float(
        os.environ.get("AGENT_INDEX_CLUSTER_THRESHOLD", "0.92")
    )
    cluster_thresholds: dict[str, float] = field(default_factory=_default_cluster_thresholds)
    cluster_min_size: int = field(
        default_factory=lambda: _int_env("AGENT_INDEX_CLUSTER_MIN_SIZE", 2)
    )
    # Python-only opt-in; each changed bucket must fit this canonical-row budget.
    cluster_slice_row_budget: int | None = None

    # Background-indexer host politeness (host-resource good citizen). The index
    # worker runs as a dedicated subprocess, so it lowers its OWN CPU/IO priority
    # at startup: background/webhook-driven reindexing yields to foreground work
    # instead of driving the host to critical CPU load, while still running at
    # full speed on an idle box (nice only bites under contention). The value is
    # the POSIX nice INCREMENT applied to the worker (and, best-effort, a lowest
    # best-effort IO priority / a below-normal Windows priority class); 0 (or a
    # negative value) disables the throttle for a run that wants full priority.
    # default_factory so AGENT_INDEX_INDEXER_NICE is read per IndexConfig() (the
    # fresh worker subprocess), not bound once at import.
    indexer_nice: int = field(default_factory=_default_indexer_nice)

    # Same host politeness, for the separate embedding-ENGINE daemon (see
    # _default_engine_nice docstring) -- the actual CPU-bound consumer on a
    # CPU-only device during a large reindex, not covered by indexer_nice.
    engine_nice: int = field(default_factory=_default_engine_nice)

    # Engine subprocess defaults.
    host: str = field(default_factory=default_engine_host)
    port: int = field(default_factory=default_engine_port)

    # Optional backup target for fast recovery snapshots.
    backup_dir: Path = field(
        default_factory=_default_backup_dir
    )


    @property
    def lance_dir(self) -> Path:
        """Vector storage directory."""
        return self.data_dir / "lance"

    @property
    def state_file(self) -> Path:
        """Index state file (last-indexed commits, timestamps)."""
        return self.data_dir / "state.json"

    @property
    def clusters_db(self) -> Path:
        """SQLite file holding the similarity-cluster artifact."""
        return self.data_dir / "clusters.db"

    def cluster_threshold_for(self, bucket: str) -> float:
        """Cosine threshold for a source bucket, with the default fallback."""
        return self.cluster_thresholds.get(bucket, self.cluster_threshold_default)

    @property
    def backup_snapshots_dir(self) -> Path:
        """Snapshot directory for backups."""
        return self.backup_dir / "snapshots"

    @property
    def backup_mount_root(self) -> Path:
        """Mount point or root directory the backup target lives under."""
        override = os.environ.get("AGENT_INDEX_BACKUP_MOUNT_ROOT")
        return Path(override).expanduser() if override else self.backup_dir.parent

    @property
    def backup_state_dir(self) -> Path:
        """Backup metadata directory."""
        return self.backup_dir / "state"

    def get_profile(self, model_id: str) -> ModelProfile:
        """Look up a model profile by ID, raising KeyError if missing."""
        return self.model_profiles[model_id]

    def ensure_dirs(self) -> None:
        """Create local data directories if they do not exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lance_dir.mkdir(parents=True, exist_ok=True)
