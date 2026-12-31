from __future__ import annotations

from pathlib import Path

import pytest

from agent_index.index_config import (
    IndexConfig, _default_data_dir, _default_stream_batch_size,
)


def test_data_dir_explicit_override_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_INDEX_DATA_DIR", str(tmp_path / "explicit"))
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    assert _default_data_dir() == tmp_path / "explicit"


def test_data_dir_state_dir_override_wins_over_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AGENT_INDEX_DATA_DIR", raising=False)
    monkeypatch.setenv("AGENT_INDEX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    assert _default_data_dir() == tmp_path / "state"


def test_data_dir_falls_back_to_agent_index_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression test for a real production bug: ``IndexConfig.data_dir``'s
    default used to skip ``AGENT_INDEX_HOME`` entirely and go straight to the
    hardcoded ``~/.agent-index/data``, unlike every OTHER "where does
    agent-index keep its stuff" resolver in this package (``_default_backup_dir``
    in this same module, and ``agent_index.config``'s own ``data_dir()``/
    ``install_dir()``), all of which DO honor it. This silently broke test
    isolation (a test setting AGENT_INDEX_HOME to a tmp_path sandbox, expecting
    IndexConfig().data_dir to follow, actually kept writing to the REAL
    production data directory) and would equally silently ignore an operator's
    AGENT_INDEX_HOME override meant to relocate the whole data store."""
    monkeypatch.delenv("AGENT_INDEX_DATA_DIR", raising=False)
    monkeypatch.delenv("AGENT_INDEX_STATE_DIR", raising=False)
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    assert _default_data_dir() == tmp_path / "home" / "data"


def test_config_data_dir_follows_agent_index_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AGENT_INDEX_DATA_DIR", raising=False)
    monkeypatch.delenv("AGENT_INDEX_STATE_DIR", raising=False)
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    assert IndexConfig().data_dir == tmp_path / "home" / "data"


def test_data_dir_hardcoded_default_when_nothing_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_INDEX_DATA_DIR", raising=False)
    monkeypatch.delenv("AGENT_INDEX_STATE_DIR", raising=False)
    monkeypatch.delenv("AGENT_INDEX_HOME", raising=False)
    assert _default_data_dir() == Path("~/.agent-index/data").expanduser()


def test_stream_batch_size_gpu_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # #115: GPU hosts keep the high-throughput 500 batch.
    monkeypatch.delenv("AGENT_INDEX_STREAM_BATCH_SIZE", raising=False)
    monkeypatch.setenv("AGENT_INDEX_DEVICE", "cuda")
    assert _default_stream_batch_size() == 500


def test_stream_batch_size_cpu_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # #115: only the less-capable CPU path is downgraded to a small batch so a
    # /embed/batch completes within the read timeout instead of emptying the index.
    monkeypatch.delenv("AGENT_INDEX_STREAM_BATCH_SIZE", raising=False)
    monkeypatch.setenv("AGENT_INDEX_DEVICE", "cpu")
    assert _default_stream_batch_size() == 64


def test_stream_batch_size_explicit_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_INDEX_STREAM_BATCH_SIZE", "128")
    monkeypatch.setenv("AGENT_INDEX_DEVICE", "cpu")
    assert _default_stream_batch_size() == 128


def test_stream_batch_size_unset_env_follows_recorded_cpu_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression (#1452): with AGENT_INDEX_DEVICE unset, the batch size must
    # follow the RESOLVED device (env -> recorded machine_device() -> cuda), not
    # a bare "cuda" env default. A CPU host whose device env is unset previously
    # got the 500 GPU batch, so its CPU /embed/batch calls exceeded the read
    # timeout and whole sources failed. It must resolve to the small CPU batch.
    monkeypatch.delenv("AGENT_INDEX_STREAM_BATCH_SIZE", raising=False)
    monkeypatch.delenv("AGENT_INDEX_DEVICE", raising=False)
    monkeypatch.setattr("agent_index.config.machine_device", lambda: "cpu")
    assert _default_stream_batch_size() == 64


def test_stream_batch_size_unset_env_follows_recorded_cuda_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The mirror of the regression: a GPU host with the env unset keeps 500.
    monkeypatch.delenv("AGENT_INDEX_STREAM_BATCH_SIZE", raising=False)
    monkeypatch.delenv("AGENT_INDEX_DEVICE", raising=False)
    monkeypatch.setattr("agent_index.config.machine_device", lambda: "cuda")
    assert _default_stream_batch_size() == 500


def test_config_stream_batch_size_is_device_aware(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_INDEX_STREAM_BATCH_SIZE", raising=False)
    monkeypatch.setenv("AGENT_INDEX_DEVICE", "cpu")
    assert IndexConfig().stream_batch_size == 64
    monkeypatch.setenv("AGENT_INDEX_DEVICE", "cuda")
    assert IndexConfig().stream_batch_size == 500


def test_empty_integer_environment_values_use_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "AGENT_INDEX_BATCH_SIZE",
        "AGENT_INDEX_CLUSTER_MIN_SIZE",
        "AGENT_INDEX_ENGINE_PORT",
        "AGENT_INDEX_MAX_SEQ_LENGTH",
        "AGENT_INDEX_PORT",
        "AGENT_INDEX_SEARCH_EMBED_CONCURRENCY",
        "AGENT_INDEX_SEARCH_MAX_QUEUE",
    ):
        monkeypatch.setenv(name, "")

    config = IndexConfig()
    profile = config.model_profiles["code"]

    assert config.batch_size == 16
    assert config.cluster_min_size == 2
    assert config.port == 8421
    assert config.search_embed_concurrency == 0
    assert config.search_max_queue == 8
    assert profile.batch_size == 16
    assert profile.engine_port == 8421
    assert profile.max_seq_length == 1024


def test_engine_port_environment_wins_over_legacy_service_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "19421")
    monkeypatch.setenv("AGENT_INDEX_PORT", "8420")

    config = IndexConfig()
    profile = config.model_profiles["code"]

    assert config.port == 19421
    assert profile.engine_port == 19421


@pytest.mark.parametrize(
    ("engine_port", "legacy_port", "expected"),
    [("  ", "19422", 19422), (None, "19422", 19422),
     ("19421", "19422", 19421), ("19421", "not-an-integer", 19421),
     ("not-an-integer", "19422", 8421), ("0", "19422", 8421),
     ("65536", "19422", 8421), ("  ", "not-an-integer", 8421),
     (None, "not-an-integer", 8421), ("  ", "-1", 8421),
     ("  ", "0", 8421), ("  ", "65536", 8421)],
)
def test_engine_profile_uses_legacy_port_when_current_port_is_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch, engine_port: str | None, legacy_port: str, expected: int,
) -> None:
    if engine_port is None:
        monkeypatch.delenv("AGENT_INDEX_ENGINE_PORT", raising=False)
    else:
        monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", engine_port)
    monkeypatch.setenv("AGENT_INDEX_PORT", legacy_port)

    config = IndexConfig()
    assert config.port == expected
    assert config.model_profiles["code"].engine_port == expected


@pytest.mark.parametrize("engine_host", [None, "", "  "])
def test_config_engine_host_keeps_legacy_setting_as_fallback(
    monkeypatch: pytest.MonkeyPatch, engine_host: str | None,
) -> None:
    if engine_host is None:
        monkeypatch.delenv("AGENT_INDEX_ENGINE_HOST", raising=False)
    else:
        monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", engine_host)
    monkeypatch.setenv("AGENT_INDEX_HOST", "127.0.0.7")
    config = IndexConfig()
    assert config.host == "127.0.0.7"
    assert config.model_profiles["code"].engine_host == "127.0.0.7"


def test_config_engine_host_prefers_engine_specific_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_HOST", "127.0.0.7")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", " 127.0.0.8 ")
    config = IndexConfig()
    assert config.host == "127.0.0.8"
    assert config.model_profiles["code"].engine_host == "127.0.0.8"
