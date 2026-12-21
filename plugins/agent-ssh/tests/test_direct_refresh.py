from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from agent_ssh import __main__ as cli
from agent_ssh import direct_refresh, fragment_registry, mesh_refresh, ssh_profile
from agent_ssh.file_lock import exclusive_file_lock

RECORDS: list[dict[str, Any]] = [
    {"name": "desk-native", "hostname": "desk.example.test", "port": 2222,
     "user": "native", "identity_file": "~/.ssh/origin-id"},
    {"name": "desk-guest", "hostname": "desk.example.test", "port": 22,
     "user": "guest", "identity_file": "~/.ssh/origin-id"},
]
Paths = tuple[Path, Path, Path]


def _registry(path: Path, machines: list[dict[str, Any]] | None = None, **values: Any) -> None:
    path.write_text(json.dumps({
        "transport": "direct", "machines": RECORDS if machines is None else machines, **values,
    }), encoding="utf-8")


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setattr(ssh_profile, "_ssh_dir", lambda: tmp_path / "home" / ".ssh")

    def forbid_probe(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("direct refresh must not probe or run dtssh discovery")

    monkeypatch.setattr(mesh_refresh, "probe_alias", forbid_probe)
    monkeypatch.setattr(mesh_refresh, "refresh_mesh", forbid_probe)
    source = tmp_path / "direct.json"
    _registry(source)
    config = tmp_path / "ssh" / "config"
    config_d = config.parent / "config.d"
    return source, config, config_d


def _adopt_include(config: Path, config_d: Path, remainder: str = "") -> None:
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'Include "{config_d.resolve().as_posix()}/*"\n' + remainder, encoding="utf-8")


def _args(source: Path, config: Path, config_d: Path) -> list[str]:
    return [
        "refresh-mesh", "--direct-registry", str(source), "--config-d",
        str(config_d), "--ssh-config", str(config), "--json",
    ]


@pytest.mark.parametrize("explicit", [False, True])
def test_preview_is_read_only(paths: Paths, capsys: pytest.CaptureFixture[str], explicit: bool) -> None:
    source, config, config_d = paths
    _adopt_include(config, config_d)
    unchanged = config.read_bytes()
    flags = ["--dry-run"] if explicit else []
    assert cli.main([*_args(*paths), *flags]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["target"] == str(source.resolve())
    assert plan["steps"][0]["aliases"] == ["desk-native", "desk-guest"]
    assert config.read_bytes() == unchanged
    assert not config_d.exists()


@pytest.mark.skipif(not shutil.which("ssh"), reason="requires OpenSSH")
def test_direct_publish_and_reconcile_are_idempotent(paths: Paths, capsys: pytest.CaptureFixture[str]) -> None:
    source, config, config_d = paths
    config_d.mkdir(parents=True)
    _adopt_include(config, config_d, "\nHost personal\n    User owner\n")
    source.write_bytes(b"\xef\xbb\xbf" + source.read_bytes())
    trust = config.parent / "known_hosts"
    trust.write_text("unchanged\n", encoding="utf-8")
    unrelated = config_d / "40-private.conf"
    unrelated.write_text("Host personal\n    HostName home.example.test\n", encoding="utf-8")
    original_config = config.read_bytes()
    original_unrelated = unrelated.read_bytes()

    args = [*_args(*paths), "--apply"]
    assert cli.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["aliases"] == ["desk-native", "desk-guest"]
    fragment = Path(output["fragment"])
    assert fragment.name == "50-agent-ssh-direct.conf"
    original_fragment = fragment.read_bytes()
    assert b'"module":"builtin:direct"' in original_fragment
    assert fragment_registry.scan_fragment_registry(config_d).entries[str(fragment.resolve())].aliases == (
        "desk-native", "desk-guest",
    )

    for row in RECORDS:
        effective = subprocess.run(
            ["ssh", "-G", "-F", str(config), row["name"]], capture_output=True,
            text=True, timeout=5, check=True, **no_window_kwargs(),
        )
        options = dict(line.split(" ", 1) for line in effective.stdout.splitlines())
        assert options["port"] == str(row["port"])
        assert options["user"] == row["user"]
        assert options["identityfile"] == row["identity_file"]
        assert "proxyjump" not in options

    os.utime(fragment, (1_500_000_000, 1_500_000_000))
    timestamp = fragment.stat().st_mtime_ns
    assert cli.main(args) == 0
    assert fragment.stat().st_mtime_ns == timestamp
    assert fragment.read_bytes() == original_fragment

    _registry(source, [{**RECORDS[0], "port": 2200}, RECORDS[1]])
    assert cli.main(args) == 0
    assert b"Port 2200" in fragment.read_bytes()
    updated = fragment.read_bytes()
    _registry(source, [RECORDS[0]])
    assert cli.main(args) == 2
    assert "would remove managed aliases" in capsys.readouterr().err
    assert fragment.read_bytes() == updated
    assert config.read_bytes() == original_config
    assert trust.read_bytes() == b"unchanged\n"
    assert unrelated.read_bytes() == original_unrelated


@pytest.mark.parametrize("kind", ["missing", "directory", "malformed", "empty", "proxy", "wrong-transport"])
def test_invalid_registry_fails_before_publication(
    paths: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    source, config, _ = paths
    if kind == "missing":
        paths = (tmp_path / "missing.yaml", *paths[1:])
    elif kind == "directory":
        paths = (tmp_path, *paths[1:])
    elif kind == "malformed":
        source.write_text("machines: [broken", encoding="utf-8")
    elif kind == "empty":
        _registry(source, [])
    elif kind == "proxy":
        _registry(source, [{**RECORDS[0], "options": {"ProxyJump": "another-host"}}])
    else:
        _registry(source, transport="dtssh")
    assert cli.main([*_args(*paths), "--apply"]) == 2
    assert "cannot refresh direct client profiles" in capsys.readouterr().err
    assert not config.parent.exists()


@pytest.mark.parametrize("conditional_include", [False, True])
def test_existing_root_without_global_managed_include_is_not_rewritten(
    paths: Paths, capsys: pytest.CaptureFixture[str], conditional_include: bool,
) -> None:
    _, config, config_d = paths
    config.parent.mkdir()
    existing = b"Host desk-native\n    HostName explicit.example.test\n"
    if conditional_include:
        existing += f'    Include "{config_d.resolve().as_posix()}/*"\n'.encode()
    config.write_bytes(existing)
    assert cli.main([*_args(*paths), "--apply"]) == 2
    assert "Adopt the global managed Include separately" in capsys.readouterr().err
    assert config.read_bytes() == existing
    assert not config_d.exists()


def test_yaml_disguised_as_json_cannot_replace_a_fragment(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source, config, config_d = paths
    _adopt_include(config, config_d)
    config_d.mkdir()
    fragment = config_d / "50-agent-ssh-direct.conf"
    prior = ssh_profile.render_fragment(
        json.loads(source.read_text()), {"module": "direct"},
        registry_path=source.resolve(), module_path="builtin:direct",
    )
    fragment.write_text(prior, encoding="utf-8")
    source.write_text(
        "transport: direct\nmachines:\n"
        " - {name: desk-native, hostname: changed.example.test, port: 2200}\n"
        " - {name: desk-guest, hostname: desk.example.test, port: 22}\n",
        encoding="utf-8",
    )

    def forbid_syntax_check(_path: Path, _aliases: tuple[str, ...]) -> None:
        pytest.fail("invalid JSON must fail before publication")

    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", forbid_syntax_check)
    for apply in ([], ["--apply"]):
        assert cli.main([*_args(*paths), *apply]) == 2
        assert "cannot refresh direct client profiles" in capsys.readouterr().err
    assert fragment.read_text(encoding="utf-8") == prior


def test_publish_refuses_a_replaced_provider_registry(paths: Paths) -> None:
    source, config, config_d = paths
    _adopt_include(config, config_d)
    original_config = config.read_bytes()
    plan = direct_refresh.prepare(source, config_d, config)
    _registry(source, [{**RECORDS[0], "port": 2200}, RECORDS[1]])
    with pytest.raises(ValueError, match="source changed"):
        direct_refresh.publish(plan, config_d=config_d, ssh_config=config)
    assert not (config_d / "50-agent-ssh-direct.conf").exists()
    assert config.read_bytes() == original_config


def test_refresh_will_not_take_custody_of_another_registry(
    paths: Paths, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    source, config, config_d = paths
    _adopt_include(config, config_d)
    config_d.mkdir(parents=True)
    other_source = tmp_path / "another.json"
    _registry(other_source)
    existing = ssh_profile.render_fragment(
        json.loads(source.read_text()), {"module": "direct"},
        registry_path=other_source.resolve(), module_path="builtin:direct",
    )
    existing_path = config_d / "50-agent-ssh-direct.conf"
    existing_path.write_text(existing, encoding="utf-8")
    assert cli.main(_args(*paths)) == 2
    assert "owned by another source" in capsys.readouterr().err
    assert existing_path.read_text(encoding="utf-8") == existing


@pytest.mark.parametrize("built_in", [False, True])
def test_refresh_accepts_only_owned_legacy_direct_module_stamps(
    paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], built_in: bool,
) -> None:
    source, config, config_d = paths
    _adopt_include(config, config_d)
    config_d.mkdir()
    payload = tmp_path / "legacy-payload"
    module = payload / "transports" / "direct" / "module.yaml"
    module.parent.mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({
        "name": "agent-ssh" if built_in else "external-provider",
    }), encoding="utf-8")
    module.write_text("module: direct\n", encoding="utf-8")
    fragment = config_d / "50-agent-ssh-direct.conf"
    prior = ssh_profile.render_fragment(
        json.loads(source.read_text()), {"module": "direct"},
        registry_path=source.resolve(), module_path=module.resolve(), normalize_module=False,
    )
    fragment.write_text(prior, encoding="utf-8")
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", lambda _path, _aliases: None)
    assert cli.main(_args(*paths)) == (0 if built_in else 2)
    assert fragment.read_text(encoding="utf-8") == prior
    capsys.readouterr()

    assert cli.main([*_args(*paths), "--apply"]) == (0 if built_in else 2)
    if built_in:
        assert '"module":"builtin:direct"' in fragment.read_text(encoding="utf-8")
    else:
        assert "owned by another source or module" in capsys.readouterr().err
        assert fragment.read_text(encoding="utf-8") == prior


@pytest.mark.parametrize("opaque_claim", [False, True])
def test_refresh_will_not_shadow_another_managed_transport(
    paths: Paths, capsys: pytest.CaptureFixture[str], opaque_claim: bool,
) -> None:
    _, config, config_d = paths
    _adopt_include(config, config_d)
    original_config = config.read_bytes()
    config_d.mkdir(parents=True)
    plan = direct_refresh.prepare(paths[0], config_d, config)
    peer = config_d / "50-agent-ssh-dtssh.conf"
    original = "# agent-ssh :: transport=dtssh\n"
    if opaque_claim:
        original += "CanonicalizeHostname no\n"
    original += "Host desk-guest\n    User another\n"
    peer.write_text(original, encoding="utf-8")
    expected = "alias ownership is incomplete" if opaque_claim else "belongs to another transport"
    for apply in ([], ["--apply"]):
        assert cli.main([*_args(*paths), *apply]) == 2
        assert expected in capsys.readouterr().err
    with pytest.raises(ValueError, match=expected):
        direct_refresh.publish(plan, config_d=config_d, ssh_config=config)
    assert peer.read_text(encoding="utf-8") == original
    assert not (config_d / "50-agent-ssh-direct.conf").exists()
    assert config.read_bytes() == original_config


def test_explicit_dry_run_never_executes_an_apply(paths: Paths, capsys: pytest.CaptureFixture[str]) -> None:
    _, config, _ = paths
    assert cli.main([*_args(*paths), "--dry-run", "--apply"]) == 2
    assert "cannot be combined" in capsys.readouterr().err
    assert not config.parent.exists()


def test_tilde_override_cannot_hide_a_registry_inside_include(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, config, config_d = paths
    monkeypatch.setenv("HOME", str(config.parent))
    monkeypatch.setenv("USERPROFILE", str(config.parent))
    config_d.mkdir(parents=True)
    source = config_d / "direct.json"
    _registry(source)
    for apply in ([], ["--apply"]):
        assert cli.main([*_args(source, config, Path("~/config.d")), *apply]) == 2
        assert "outside the OpenSSH Include directory" in capsys.readouterr().err
    assert not config.exists()


@pytest.mark.parametrize("changed", ["registry", "type-equivalent", "registry-link", "include"])
def test_refresh_rechecks_inputs_after_syntax_validation(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], changed: str,
) -> None:
    if changed == "registry-link" and os.name == "nt":
        pytest.skip("symlink creation may require privilege on native Windows")
    source, config, config_d = paths
    _adopt_include(config, config_d)
    config_d.mkdir()
    fragment = config_d / "50-agent-ssh-direct.conf"
    prior = ssh_profile.render_fragment(
        json.loads(source.read_text()), {"module": "direct"},
        registry_path=source.resolve(), module_path="builtin:direct",
    )
    fragment.write_text(prior, encoding="utf-8")
    port = 1 if changed == "type-equivalent" else 2200
    _registry(source, [{**RECORDS[0], "port": port}, RECORDS[1]])

    def edit_during_check(_path: Path, _aliases: tuple[str, ...]) -> None:
        # A concurrent root writer need not wait for the OpenSSH parse.
        with exclusive_file_lock(config.parent / ssh_profile._LOCK_DIR_NAME / "root-config.lock", timeout=0):
            if changed == "registry":
                _registry(source, [{**RECORDS[0], "port": 2201}, RECORDS[1]])
            elif changed == "type-equivalent":
                _registry(source, [{**RECORDS[0], "port": True}, RECORDS[1]])
            elif changed == "registry-link":
                other = source.with_name("same-content.json")
                source.rename(other)
                source.symlink_to(other)
            else:
                config.write_text("Host personal\n    User owner\n", encoding="utf-8")

    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", edit_during_check)
    assert cli.main([*_args(*paths), "--apply"]) == 2
    error = {
        "registry": "source changed",
        "type-equivalent": "source changed",
        "registry-link": "regular non-reparse file",
        "include": "Adopt the global managed Include",
    }[changed]
    assert error in capsys.readouterr().err
    assert fragment.read_text(encoding="utf-8") == prior
