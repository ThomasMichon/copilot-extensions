"""Tests for SSH config sources."""

from __future__ import annotations

import locale
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
from agent_procutil.owned_process import OwnedCleanupError

import ssh_manager
import ssh_manager.config_sources as config_sources
from ssh_manager.config_sources import (
    ConfigSource,
    SSHConfig,
    SSHProfileResolutionError,
    SSHProfileSource,
)


class TestSSHConfig:
    """SSHConfig dataclass tests."""

    def test_ssh_target_with_user(self) -> None:
        config = SSHConfig(host_alias="server", user="alice")
        assert config.ssh_target == "alice@server"

    def test_ssh_target_without_user(self) -> None:
        config = SSHConfig(host_alias="server")
        assert config.ssh_target == "server"

    def test_connection_identity_basic(self) -> None:
        config = SSHConfig(host_alias="server", user="alice", port=22)
        identity = config.connection_identity
        assert len(identity) == 64
        assert identity.isascii()

    def test_connection_identity_with_proxy(self) -> None:
        c1 = SSHConfig(host_alias="server", proxy_command="proxy1")
        c2 = SSHConfig(host_alias="server", proxy_command="proxy2")
        assert c1.connection_identity != c2.connection_identity

    def test_connection_identity_hostname_overrides_alias(self) -> None:
        c1 = SSHConfig(host_alias="alias", hostname="real.host")
        c2 = SSHConfig(host_alias="alias", hostname="other.host")
        assert c1.connection_identity != c2.connection_identity

    def test_connection_identity_stable(self) -> None:
        config = SSHConfig(host_alias="server", user="alice", port=22)
        assert config.connection_identity == config.connection_identity

    def test_connection_identity_normalizes_host_and_option_order(self) -> None:
        c1 = SSHConfig(
            host_alias="SERVER",
            extra_options={"ProxyJump": "jump", "Compression": "yes"},
        )
        c2 = SSHConfig(
            host_alias="server",
            extra_options={"compression": "yes", "proxyjump": "jump"},
        )
        assert c1.connection_identity == c2.connection_identity

    def test_connection_identity_includes_all_routing_inputs(self) -> None:
        base = SSHConfig(host_alias="server")
        variants = [
            SSHConfig(host_alias="server", identity_file="key"),
            SSHConfig(host_alias="server", config_file="config"),
            SSHConfig(host_alias="server", extra_options={"ProxyJump": "jump"}),
        ]
        assert all(
            variant.connection_identity != base.connection_identity
            for variant in variants
        )


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX supervisor locale")
@pytest.mark.parametrize("environment", [{}, {"LC_CTYPE": "C"}])
def test_configuration_helper_receives_the_requested_locale(
    tmp_path: Path, environment: dict[str, str],
) -> None:
    executable = tmp_path / "fixture-ssh"
    executable.write_text(
        '#!/bin/sh\n'
        'test "$1" = -G && test "$2" = fixture || exit 3\n'
        'printf "user %s\\n" "${LC_CTYPE-unset}"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    source = SSHProfileSource(
        "fixture", ssh_executable=str(executable), resolve_cwd=str(tmp_path),
        process_env=environment, resolve_timeout=5,
    )
    expected = environment.get("LC_CTYPE", "unset")
    assert source.get_ssh_config().effective_config == (("user", expected),)


def test_configuration_timeout_retires_the_local_helper(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX Match exec descendant")
    import fcntl

    executable = tmp_path / "fixture-ssh"
    executable.write_text(
        '#!/bin/sh\n'
        'test "$1" = -G || exit 3\n'
        '"$PYTHON" -c \'import fcntl, pathlib, time\n'
        'lock = open("held", "w")\n'
        'fcntl.flock(lock, fcntl.LOCK_EX)\n'
        'pathlib.Path("ready").touch()\n'
        'time.sleep(4)\' </dev/null >/dev/null 2>&1 &\n'
        'wait\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    with pytest.raises(subprocess.TimeoutExpired):
        config_sources.resolve_effective_config(
            [str(executable), "fixture"], cwd=str(tmp_path),
            env={"PYTHON": sys.executable}, timeout=1.5,
        )
    assert (tmp_path / "ready").exists()
    with (tmp_path / "held").open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _probe(monkeypatch: pytest.MonkeyPatch, stdout: bytes = b"hostname target.example\n") -> Mock:
    run = Mock(return_value=subprocess.CompletedProcess(["ssh"], 0, stdout, b""))
    monkeypatch.setattr(config_sources, "run_caller_owned", run)
    return run


@pytest.mark.skipif(shutil.which("ssh") is None, reason="requires an OpenSSH client")
def test_local_profile_without_a_deadline_uses_the_selected_file(tmp_path: Path) -> None:
    profile = tmp_path / "local config"
    profile.write_text("Host fixture\n  HostName fixture.invalid\n  Port 2222\n", encoding="ascii")
    source = SSHProfileSource("fixture", config_file=str(profile))
    config = source.get_ssh_config()
    assert ("hostname", "fixture.invalid") in config.effective_config
    assert ("port", "2222") in config.effective_config
    assert source.refresh() is config


class TestSSHProfileSource:
    """SSHProfileSource tests."""

    def test_unconfirmed_cleanup_cannot_publish_or_retry_a_profile(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = SSHProfileSource("fixture", ssh_executable="fixture-ssh", resolve_timeout=5)
        run = _probe(monkeypatch)
        settle = Mock()
        failure = OwnedCleanupError(None, phase="job-retire", cleanup_retry=settle)
        run.side_effect = failure
        with pytest.raises(OwnedCleanupError) as caught:
            source.get_ssh_config()
        assert caught.value is failure
        run.assert_called_once()
        settle.assert_not_called()

        # Cleanup remains with the caller. After settlement a new lookup must
        # resolve anew rather than reuse a fallback.
        caught.value.retry_cleanup(deadline=time.monotonic() + 5)
        settle.assert_called_once()
        run.side_effect = None
        config = source.refresh()
        assert config.effective_config == (("hostname", "target.example"),)
        assert run.call_count == 2

    def test_cli_snapshot_uses_complete_original_native_arguments(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = _probe(monkeypatch, b"hostname selected.example\nport 2200\n")
        arguments = ("-F", "selected.conf", "-p", "2200", "-Jgateway", "target")
        config = SSHProfileSource(
            "target", config_file="selected.conf", ssh_executable="selected-ssh",
            resolve_timeout=15, resolve_cwd="caller-work", process_env={},
            resolve_args=arguments,
        ).get_ssh_config()
        assert run.call_args.args[0] == ["selected-ssh", "-G", *arguments]
        assert run.call_args.kwargs["cwd"] == "caller-work"
        assert run.call_args.kwargs["env"] == {}
        assert run.call_args.kwargs["timeout"] == 15
        assert config.config_file == "selected.conf"
        assert ("hostname", "selected.example") in config.effective_config
        assert ("port", "2200") in config.effective_config

    @pytest.mark.parametrize("condition", ["missing-client", "invalid-config", "empty-config"])
    def test_operational_resolution_failure_has_public_compatible_type(
        self, monkeypatch: pytest.MonkeyPatch, condition: str,
    ) -> None:
        monkeypatch.setattr(
            shutil, "which",
            lambda _name: None if condition == "missing-client" else "ssh-fixture",
        )
        run = _probe(monkeypatch, b"")
        if condition == "invalid-config":
            run.return_value = subprocess.CompletedProcess(["ssh"], 255, b"", b"invalid configuration")
        assert ssh_manager.SSHProfileResolutionError is SSHProfileResolutionError
        with pytest.raises(SSHProfileResolutionError) as refused:
            SSHProfileSource("receiver", resolve_timeout=30).get_ssh_config()
        assert isinstance(refused.value, RuntimeError)

    def test_probe_preserves_locale_text_and_newlines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(locale, "getpreferredencoding", lambda _prefer: "cp1252")
        _probe(monkeypatch, b"Host peer\r\nUSER Andr\xe9\r\nport 22\r")
        assert config_sources.resolve_effective_config(
            ["ssh", "peer"], env=None, timeout=None,
        ) == (("user", "Andr\u00e9"), ("port", "22"))

    def test_implements_config_source_protocol(self) -> None:
        source = SSHProfileSource(host_alias="borealis")
        assert isinstance(source, ConfigSource)

    def test_get_ssh_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _probe(monkeypatch)
        source = SSHProfileSource(host_alias="borealis", user="contributor_user", port=2222)
        config = source.get_ssh_config()
        assert config.host_alias == "borealis"
        assert config.user == "contributor_user"
        assert config.port == 2222

    def test_refresh_returns_same_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _probe(monkeypatch)
        source = SSHProfileSource(host_alias="borealis")
        c1 = source.get_ssh_config()
        c2 = source.refresh()
        assert c1.host_alias == c2.host_alias

    def test_config_file_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            SSHProfileSource,
            "_resolve_effective_config",
            lambda _self: (("hostname", "server"),),
        )
        source = SSHProfileSource(
            host_alias="server",
            config_file="/path/to/config",
        )
        config = source.get_ssh_config()
        assert config.config_file == "/path/to/config"

    def test_aliases_share_effective_connection_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shutil, "which", lambda _name: "ssh")

        def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            alias = args[-1]
            return subprocess.CompletedProcess(
                args, 0,
                stdout=(
                    f"host {alias}\n"
                    "hostname shared.example\n"
                    "user alice\n"
                    "port 22\n"
                    "proxycommand none\n"
                ).encode(),
                stderr=b"",
            )

        monkeypatch.setattr(config_sources, "run_caller_owned", run)
        alias_a = SSHProfileSource("alias-a").get_ssh_config()
        alias_b = SSHProfileSource("alias-b").get_ssh_config()
        assert alias_a.connection_identity == alias_b.connection_identity

    def test_effective_profile_is_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = 0

        def resolve(_self: SSHProfileSource) -> tuple[tuple[str, str], ...]:
            nonlocal calls
            calls += 1
            return (("hostname", "shared.example"),)

        monkeypatch.setattr(SSHProfileSource, "_resolve_effective_config", resolve)
        source = SSHProfileSource("alias")
        first = source.get_ssh_config()
        second = source.get_ssh_config()
        refreshed = source.refresh()
        assert first is second
        assert second is refreshed
        assert calls == 1

    def test_explicit_client_is_used_with_a_bounded_configuration_query(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = _probe(monkeypatch)
        config = SSHProfileSource(
            "target", resolve_timeout=7, ssh_executable="selected-ssh", resolve_cwd="caller-work",
        ).get_ssh_config()
        assert run.call_args.args[0][:2] == ["selected-ssh", "-G"]
        assert run.call_args.kwargs["timeout"] == 7
        assert run.call_args.kwargs["cwd"] == "caller-work"
        assert config.host_alias == "target"

    def test_explicit_client_keeps_the_existing_positional_timeout(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = _probe(monkeypatch)
        monkeypatch.setattr(shutil, "which", lambda name: "ssh")
        SSHProfileSource("target", None, None, None, 6).get_ssh_config()
        assert run.call_args.kwargs["timeout"] == 6

    def test_explicit_client_configuration_drops_only_ancestor_descriptors(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        key = "c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE"
        run = _probe(monkeypatch)
        monkeypatch.setenv(key, "ancestor-descriptors")
        monkeypatch.setenv("EXAMPLE_KEEP", "keep")
        SSHProfileSource("target", ssh_executable="selected-ssh").get_ssh_config()
        captured = run.call_args.kwargs
        if sys.platform == "win32":
            assert key not in captured["env"]
            assert captured["env"]["EXAMPLE_KEEP"] == "keep"
        else:
            assert captured["env"] is None
        assert os.environ[key] == "ancestor-descriptors"

    def test_explicit_client_configuration_preserves_empty_environment(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = _probe(monkeypatch)
        config = SSHProfileSource(
            "target", ssh_executable="selected-ssh", process_env={},
        ).get_ssh_config()
        assert run.call_args.kwargs["env"] == {}
        assert config.process_env == {}
