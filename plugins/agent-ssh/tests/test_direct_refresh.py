from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

from agent_ssh import __main__ as cli
from agent_ssh import direct_refresh, mesh_refresh, ssh_profile

RECORDS = [
    {"name": "desk-native", "hostname": "desk.example.test", "port": 2222,
     "user": "native", "identity_file": "~/.ssh/origin-id"},
    {"name": "desk-guest", "hostname": "desk.example.test", "port": 22,
     "user": "guest", "identity_file": "~/.ssh/origin-id"},
]


def _registry(path: Path, machines: list | None = None, **values) -> None:
    path.write_text(json.dumps({
        "transport": "direct", "machines": RECORDS if machines is None else machines, **values,
    }), encoding="utf-8")


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setattr(ssh_profile, "_ssh_dir", lambda: tmp_path / "home" / ".ssh")

    def forbid_probe(*_args, **_kwargs):
        pytest.fail("direct refresh must not probe or run dtssh discovery")

    monkeypatch.setattr(mesh_refresh, "probe_alias", forbid_probe)
    monkeypatch.setattr(mesh_refresh, "refresh_mesh", forbid_probe)
    source = tmp_path / "direct.json"
    _registry(source)
    config = tmp_path / "ssh" / "config"
    config_d = config.parent / "config.d"
    return source, config, config_d


def _args(source: Path, config: Path, config_d: Path) -> list[str]:
    return [
        "refresh-mesh", "--direct-registry", str(source), "--config-d",
        str(config_d), "--ssh-config", str(config), "--json",
    ]


@pytest.mark.parametrize("explicit", [False, True])
def test_preview_is_read_only(paths, capsys, explicit):
    source, config, config_d = paths
    flags = ["--dry-run"] if explicit else []
    assert cli.main([*_args(*paths), *flags]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["target"] == str(source.resolve())
    assert plan["steps"][0]["aliases"] == ["desk-native", "desk-guest"]
    assert not config.parent.exists()
    assert not config_d.exists()


@pytest.mark.skipif(not shutil.which("ssh"), reason="requires OpenSSH")
def test_direct_publish_and_reconcile_are_idempotent(paths, capsys):
    source, config, config_d = paths
    config_d.mkdir(parents=True)
    include = f'Include "{config_d.resolve().as_posix()}/*"\n'
    config.write_text(include + "\nHost personal\n    User owner\n", encoding="utf-8")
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
def test_invalid_registry_fails_before_publication(paths, tmp_path, capsys, kind):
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
def test_existing_root_without_global_managed_include_is_not_rewritten(paths, capsys, conditional_include):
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


def test_publish_refuses_a_replaced_provider_registry(paths):
    source, config, config_d = paths
    plan = direct_refresh.prepare(source, config_d, config)
    _registry(source, [{**RECORDS[0], "port": 2200}, RECORDS[1]])
    with pytest.raises(ValueError, match="source changed"):
        direct_refresh.publish(plan, config_d=config_d, ssh_config=config)
    assert not (config_d / "50-agent-ssh-direct.conf").exists()
    assert not config.exists()


def test_refresh_will_not_take_custody_of_another_registry(paths, tmp_path, capsys):
    source, _, config_d = paths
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


def test_refresh_will_not_shadow_another_managed_transport(paths, capsys):
    _, config, config_d = paths
    config_d.mkdir(parents=True)
    peer = config_d / "50-agent-ssh-dtssh.conf"
    original = "# agent-ssh :: transport=dtssh\nHost desk-guest\n    User another\n"
    peer.write_text(original, encoding="utf-8")
    assert cli.main([*_args(*paths), "--apply"]) == 2
    assert "belongs to another transport" in capsys.readouterr().err
    assert peer.read_text(encoding="utf-8") == original
    assert not (config_d / "50-agent-ssh-direct.conf").exists()
    assert not config.exists()


def test_explicit_dry_run_never_executes_an_apply(paths, capsys):
    _, config, _ = paths
    assert cli.main([*_args(*paths), "--dry-run", "--apply"]) == 2
    assert "cannot be combined" in capsys.readouterr().err
    assert not config.parent.exists()
