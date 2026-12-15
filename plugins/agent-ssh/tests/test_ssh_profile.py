from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_ssh import ssh_profile  # noqa: E402

SCRATCH = Path(__file__).resolve().parent / ".scratch"


def _reset_scratch() -> Path:
    shutil.rmtree(SCRATCH, ignore_errors=True)
    SCRATCH.mkdir(parents=True)
    return SCRATCH


def _load_example(name: str) -> dict[str, Any]:
    with (ROOT / "contract" / "examples" / f"{name}.module.yaml").open(encoding="utf-8") as f:
        value = yaml.safe_load(f)
        assert isinstance(value, dict)
        return value


def test_targeted_write_preserves_sibling_and_requires_current_source(tmp_path: Path) -> None:
    module = _load_example("direct")
    recipe = tmp_path / "module.json"
    recipe.write_text(json.dumps(module), encoding="utf-8")
    alpha = {"name": "alpha", "hostname": "alpha.example.com", "user": "agent"}
    beta = {"name": "beta", "hostname": "beta.example.com", "user": "agent"}

    def publish(name: str, rows: list[dict[str, str]], previous: Path | None = None) -> Path:
        source = tmp_path / (name + ".json")
        cfg: dict[str, Any] = {"transport": "direct", "machines": rows}
        if previous is not None:
            cfg["topology"] = "per-machine"
        source.write_text(json.dumps(cfg), encoding="utf-8")
        return ssh_profile.write_fragment(
            cfg, module, tmp_path / "config.d", tmp_path / "config", source, recipe,
            target=rows[-1]["name"], previous_registry=previous,
        )

    first = tmp_path / "first.json"
    frag = publish("first", [alpha])
    publish("second", [alpha, beta], first)
    before = frag.read_bytes()
    assert b"Host alpha" in before and b"Host beta" in before
    with pytest.raises(ValueError, match="predecessor"):
        publish("stale", [alpha, beta], first)
    with pytest.raises(ValueError, match="sibling"):
        publish("dropped", [beta], tmp_path / "second.json")
    assert frag.read_bytes() == before


@pytest.mark.parametrize("second_targeted", [True, False])
def test_concurrent_transports_cannot_both_claim_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_targeted: bool,
) -> None:
    config_d = tmp_path / "config.d"
    started, release, contender = threading.Event(), threading.Event(), threading.Event()
    original = ssh_profile.openssh_syntax_error

    def pause_first(path: Path, aliases: tuple[str, ...]) -> str | None:
        if threading.current_thread().name == "first" and not started.is_set():
            started.set()
            assert release.wait(5)
        return original(path, aliases)

    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", pause_first)

    def publish(name: str, targeted: bool) -> Path:
        threading.current_thread().name = name
        cfg = {"transport": name, "machines": [{"name": "alpha", "hostname": "example.com"}]}
        module = {**_load_example("direct"), "module": name}
        source, recipe = tmp_path / (name + ".json"), tmp_path / (name + "-module.json")
        source.write_text(json.dumps(cfg), encoding="utf-8")
        recipe.write_text(json.dumps(module), encoding="utf-8")
        if name == "second":
            contender.set()
        return ssh_profile.write_fragment(cfg, module, config_d, tmp_path / "config",
                                          source, recipe, target="alpha" if targeted else None)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(publish, "first", True)
        try:
            assert started.wait(5)
            second = pool.submit(publish, "second", second_targeted)
            assert contender.wait(5)
        finally:
            release.set()
        assert first.result().is_file()
        with pytest.raises(ValueError, match="another transport"):
            second.result()
    assert not (config_d / ssh_profile.fragment_name("second")).exists()


def test_targeted_write_rejects_source_changed_since_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_d, config = tmp_path / "config.d", tmp_path / "config"
    source, recipe = tmp_path / "a.json", tmp_path / "module.json"
    module = _load_example("direct")
    recipe.write_text(json.dumps(module), encoding="utf-8")
    cfg = {"transport": "direct", "machines": [{"name": "alpha", "hostname": "old.example.com"}]}
    source.write_text(json.dumps(cfg), encoding="utf-8")
    frag = ssh_profile.write_fragment(cfg, module, config_d, config, source, recipe)
    original = frag.read_bytes()
    edited = {"transport": "direct", "machines": [{"name": "alpha", "hostname": "new.example.com"}]}
    proposed = {"transport": "direct", "machines": [*edited["machines"], {"name": "beta"}]}
    next_source = tmp_path / "b.json"
    next_source.write_text(json.dumps(proposed), encoding="utf-8")
    load = ssh_profile.load_file

    def edit_then_read(path: Path) -> dict[str, Any]:
        if path == source:
            path.write_text(json.dumps(edited), encoding="utf-8")
        return load(path)

    monkeypatch.setattr(ssh_profile, "load_file", edit_then_read)
    with pytest.raises(ValueError, match="predecessor changed"):
        ssh_profile.write_fragment(proposed, module, config_d, config, next_source, recipe,
                                   target="beta", previous_registry=source)
    assert frag.read_bytes() == original


def test_compatibility_emitter_guards_first_and_replacement_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    first, second, recipe = (tmp_path / name for name in ("first.json", "second.json", "module.json"))
    recipe.write_text(json.dumps(_load_example("direct")), encoding="utf-8")
    first.write_text('{"transport":"direct","machines":[{"name":"alpha"}]}', encoding="utf-8")
    second.write_text('{"transport":"direct","machines":[{"name":"alpha"},{"name":"beta"}]}', encoding="utf-8")
    config_d = tmp_path / "config.d"
    args = ["--module", str(recipe), "--config-d", str(config_d), "--ssh-config", str(tmp_path / "config")]
    assert ssh_profile.main([str(first), *args, "--target", "alpha", "--print"]) == 2
    assert not config_d.exists()
    assert ssh_profile.main([str(first), *args, "--target", "alpha"]) == 0
    frag = config_d / ssh_profile.fragment_name("direct")
    before = frag.read_bytes()
    assert ssh_profile.main([str(second), *args, "--target", "beta"]) == 2
    assert frag.read_bytes() == before
    assert ssh_profile.main([str(second), *args, "--target", "beta", "--previous-registry", second.name]) == 2
    assert frag.read_bytes() == before
    assert ssh_profile.main([str(second), *args, "--target", "beta", "--previous-registry", first.name]) == 0
    assert b"Host beta" in frag.read_bytes()


def test_selected_emitters_report_guarded_contract_without_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_ssh.__main__ import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ssh_profile, "load_file", lambda *_: pytest.fail("contract read profile sources"))
    monkeypatch.setattr(ssh_profile, "write_fragment", lambda *_a, **_kw: pytest.fail("contract wrote a fragment"))
    for entry, argv in ((main, ["emit-profile", "--describe-contract"]), (ssh_profile.main, ["--describe-contract"])):
        assert entry(argv) == 0
        declaration = json.loads(capsys.readouterr().out)
        assert declaration["schema"] == "agent-ssh.emit-profile" and declaration["version"] == 1
        assert "targeted-predecessor/v1" in declaration["capabilities"]
        assert declaration["concurrency"] == "participating-writers-only"
        with pytest.raises(SystemExit) as rejected:
            entry([*argv, "registry.json", "--module", "module.json"])
        assert rejected.value.code == 2
    assert not list(tmp_path.iterdir())


def test_ordinary_update_checks_candidate_not_disjoint_legacy_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_d, config = tmp_path / "config.d", tmp_path / "config"
    source, recipe = tmp_path / "registry.json", tmp_path / "module.json"
    module = _load_example("direct")
    recipe.write_text(json.dumps(module), encoding="utf-8")
    cfg = {"transport": "direct", "machines": [{"name": "alpha", "hostname": "old.example.com"}]}
    source.write_text(json.dumps(cfg), encoding="utf-8")
    frag = ssh_profile.write_fragment(cfg, module, config_d, config, source, recipe)
    legacy = {"transport": "peer", "machines": [{"name": "beta"}, {"name": "gamma"}]}
    peer = ssh_profile.write_fragment(legacy, {**module, "module": "peer"}, config_d, config)
    peer_bytes = peer.read_bytes()
    calls: list[tuple[str, ...]] = []
    check = ssh_profile.openssh_syntax_error

    def counted(path: Path, aliases: tuple[str, ...]) -> str | None:
        calls.append(aliases)
        return check(path, aliases)

    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", counted)
    edited = {"transport": "direct", "machines": [{"name": "alpha", "hostname": "new.example.com"}]}
    source.write_text(json.dumps(edited), encoding="utf-8")
    ssh_profile.write_fragment(edited, module, config_d, config, source, recipe)
    assert calls == [("alpha",)]
    assert b"new.example.com" in frag.read_bytes() and peer.read_bytes() == peer_bytes
    with pytest.raises(ValueError, match="another transport"):
        ssh_profile.write_fragment({**edited, "machines": [{"name": "beta"}]}, module, config_d, config)
    assert calls == [("alpha",)]


@pytest.mark.parametrize("bad", ["registry", "module"])
def test_both_entrypoints_reject_non_mapping_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: str,
) -> None:
    from agent_ssh.__main__ import main

    registry, module = tmp_path / "registry.json", tmp_path / "module.json"
    registry.write_text("[]" if bad == "registry" else '{"transport":"direct","machines":[]}', encoding="utf-8")
    module.write_text("[]" if bad == "module" else json.dumps(_load_example("direct")), encoding="utf-8")
    args = [str(registry), "--module", str(module), "--print"]
    for entry, argv in ((main, ["emit-profile", *args]), (ssh_profile.main, args)):
        assert entry(argv) == 2
        assert "[FAIL]" in capsys.readouterr().err


def test_cloudflare_recipe_direct_recipe_and_coexistence() -> None:
    scratch = _reset_scratch()
    config_d = scratch / "config.d"
    ssh_config = scratch / "config"
    peer = config_d / "50-agent-ssh-peer.conf"
    config_d.mkdir()
    peer.write_text("Host peer\n    HostName peer.example.com\n", encoding="utf-8")

    cfg = {
        "transport": "cloudflare",
        "machines": [
            {
                "name": "alpha",
                "hostname": "alpha.example.com",
                "user": "agent",
                "port": 22,
                "identity_file": "~/.ssh/id_agent",
            }
        ],
    }

    cloudflare = _load_example("cloudflare")
    fragment = ssh_profile.render_fragment(cfg, cloudflare)
    assert "Host alpha" in fragment
    assert "ProxyCommand cloudflared access ssh --hostname alpha.example.com" in fragment

    direct = _load_example("direct")
    direct_fragment = ssh_profile.render_fragment(cfg, direct)
    assert "Host alpha" in direct_fragment
    assert "ProxyCommand" not in direct_fragment

    written = ssh_profile.write_fragment(cfg, cloudflare, config_d=config_d, ssh_config=ssh_config)
    assert written == config_d / "50-agent-ssh-cloudflare.conf"
    ssh_profile.write_fragment(cfg, cloudflare, config_d=config_d, ssh_config=ssh_config)

    include_lines = [
        line for line in ssh_config.read_text(encoding="utf-8").splitlines()
        if line.strip() == ssh_profile._include_line(config_d)
    ]
    assert include_lines == [ssh_profile._include_line(config_d)]
    assert peer.read_text(encoding="utf-8") == "Host peer\n    HostName peer.example.com\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL hardening")
def test_chmod_windows_removes_owner_rights() -> None:
    """On Windows, _chmod must set a user-only ACL with NO OWNER RIGHTS ACE.

    An inherited OWNER RIGHTS (S-1-3-4) ACE makes Windows OpenSSH reject the
    file ("Bad owner or permissions") and refuse the Include, so every
    ssh <machine> using an agent-ssh fragment fails. Regression guard for that.
    """
    scratch = _reset_scratch()
    frag = scratch / "50-agent-ssh-dtssh.conf"
    frag.write_text("Host x\n", encoding="utf-8")

    ssh_profile._chmod(frag, 0o600)

    icacls = Path(os.environ.get("SystemRoot", "C:\\Windows")) / "System32" / "icacls.exe"
    acl = subprocess.run(  # noqa: S603 - controlled platform binary and test path
        [str(icacls), str(frag)], capture_output=True, text=True
    ).stdout
    assert "S-1-3-4" not in acl  # OWNER RIGHTS SID
    assert "OWNER RIGHTS" not in acl
    user = os.environ.get("USERNAME", "")
    assert user and user in acl  # only the current user is granted


def _load_transport(name: str) -> dict[str, Any]:
    with (ROOT / "transports" / name / "module.yaml").open(encoding="utf-8") as f:
        value = yaml.safe_load(f)
        assert isinstance(value, dict)
        return value


def test_wsl_transport_interop_proxycommand() -> None:
    """The wsl transport bridges the last hop through wsl.exe interop, filling
    the {distro}/{user}/{port} placeholders and emitting no TCP HostName."""
    wsl = _load_transport("wsl")
    assert wsl["module"] == "wsl"

    cfg = {
        "transport": "wsl",
        "machines": [
            {
                "name": "devbox-wsl",
                "user": "agent",
                "port": 2200,
                "distro": "Ubuntu",
                "identity_file": "~/.ssh/id_ed25519",
                "via": "direct",
                "options": {"StrictHostKeyChecking": "accept-new", "ServerAliveInterval": 30},
            }
        ],
    }

    fragment = ssh_profile.render_fragment(cfg, wsl)
    assert "Host devbox-wsl" in fragment
    assert (
        "ProxyCommand wsl.exe -d Ubuntu -u agent exec nc -N 127.0.0.1 2200" in fragment
    )
    assert "User agent" in fragment
    assert "IdentityFile ~/.ssh/id_ed25519" in fragment
    # No TCP endpoint: the interop pipe carries everything, so no HostName / ProxyJump.
    assert "HostName" not in fragment
    assert "ProxyJump" not in fragment
    assert written_name(wsl) == "50-agent-ssh-wsl.conf"


def test_provider_exec_recipe_uses_no_network_endpoint_or_key() -> None:
    provider_exec = _load_example("provider-exec")
    cfg = {
        "transport": "provider-exec",
        "proxy_command_binary": "/opt/provider-cli",
        "machines": [
            {
                "name": "restricted-worker",
                "hostname": "sandbox-1",
                "user": "sandbox-agent",
                "options": {
                    "ControlMaster": "no",
                    "PubkeyAuthentication": "no",
                    "PasswordAuthentication": "no",
                },
            }
        ],
    }

    fragment = ssh_profile.render_fragment(cfg, provider_exec)

    assert "Host restricted-worker" in fragment
    assert 'ProxyCommand "/opt/provider-cli" ssh-stdio "sandbox-1"' in fragment
    assert "IdentityFile" not in fragment
    assert "Port " not in fragment
    assert "ControlMaster no" in fragment
    assert "PubkeyAuthentication no" in fragment
    assert "PasswordAuthentication no" in fragment


def written_name(module: dict[str, Any]) -> str:
    return ssh_profile.fragment_name(module["module"])


def _load_wsl_emit_registry() -> ModuleType:
    import importlib.util

    path = ROOT / "transports" / "wsl" / "deploy" / "emit-registry.py"
    spec = importlib.util.spec_from_file_location("wsl_emit_registry", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_wsl_emit_registry_from_machines_yaml() -> None:
    scratch = _reset_scratch()
    machines_yaml = scratch / "machines.yaml"
    machines_yaml.write_text(
        "machines:\n"
        "  devbox:\n"
        "    ssh:\n"
        "      environments:\n"
        "        - name: windows\n"
        "          alias: devbox\n"
        "        - name: wsl\n"
        "          alias: devbox-wsl\n"
        "          user: agent\n",
        encoding="utf-8",
    )
    mod = _load_wsl_emit_registry()
    out = scratch / "wsl-registry.yaml"
    rc = mod.main(
        [
            "--machines", str(machines_yaml),
            "--machine", "devbox",
            "--distro", "Ubuntu",
            "--identity-file", "~/.ssh/id_test",
            "--out", str(out),
        ]
    )
    assert rc == 0
    reg = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert reg["transport"] == "wsl"
    m = reg["machines"][0]
    assert m["name"] == "devbox-wsl"
    assert m["user"] == "agent"
    assert m["port"] == 2200
    assert m["distro"] == "Ubuntu"
    assert m["identity_file"] == "~/.ssh/id_test"

    # Round-trip: the emitted registry renders the interop ProxyCommand.
    wsl = _load_transport("wsl")
    fragment = ssh_profile.render_fragment(reg, wsl)
    assert "ProxyCommand wsl.exe -d Ubuntu -u agent exec nc -N 127.0.0.1 2200" in fragment


@pytest.mark.parametrize("selector", ["guest-custom", "guest-profile", "desktop", "os-host"])
def test_wsl_emit_registry_independent_logical_profile(tmp_path: Path, selector: str, capsys: pytest.CaptureFixture[str]) -> None:
    from machine_transport import find_machine_entry, resolve_ssh_target

    mod = _load_wsl_emit_registry()
    topology = tmp_path / "machines.yaml"
    topology.write_text(yaml.safe_dump({"machines": {
        "desktop": {
            "execution_platform": "windows", "physical_host": "desktop", "hostname": "os-host",
            "ssh": {"environments": [{"name": "windows", "alias": "native-profile"}]},
        },
        "guest-custom": {
            "execution_platform": "wsl", "physical_host": "desktop",
            "ssh": {"environments": [{"name": "wsl", "alias": "guest-profile", "user": "developer"}]},
        },
    }}), encoding="utf-8")
    assert mod.main([
        "--machines", str(topology), "--machine", selector,
        "--identity-file", "~/.ssh/id_test", "--port", "2207",
    ]) == 0
    registry = yaml.safe_load(capsys.readouterr().out)
    entries = mod._load_machines(topology)
    native = find_machine_entry(entries, "native-profile")
    guest = find_machine_entry(entries, registry["machines"][0]["name"])
    assert native is not None and guest is not None
    assert native.key == "desktop"
    assert guest.key == "guest-custom"
    assert native.physical_host == guest.physical_host == "desktop"
    assert resolve_ssh_target(native) == ("native-profile", "pwsh")
    assert resolve_ssh_target(guest) == ("guest-profile", "bash")
    assert registry["machines"][0]["port"] == 2207
    fragment = ssh_profile.render_fragment(registry, _load_transport("wsl"))
    assert "Host guest-profile" in fragment
    assert "ProxyCommand wsl.exe -d Ubuntu -u developer exec nc -N 127.0.0.1 2207" in fragment


@pytest.mark.parametrize("environments", [
    [{"name": "wsl", "alias": "one"}, {"name": "wsl", "alias": "two"}],
    [{"name": "windows", "alias": "same"}, {"name": "wsl", "alias": "same"}],
])
def test_wsl_emit_registry_refuses_ambiguous_profiles(tmp_path: Path, capsys: pytest.CaptureFixture[str], environments: list[dict[str, str]]) -> None:
    mod = _load_wsl_emit_registry()
    topology = tmp_path / "machines.yaml"
    topology.write_text(yaml.safe_dump({"machines": {
        "desktop": {"ssh": {"environments": environments}},
    }}), encoding="utf-8")
    assert mod.main([
        "--machines", str(topology), "--machine", "desktop",
        "--identity-file", "~/.ssh/id_test",
    ]) == 2
    assert "ambiguous" in capsys.readouterr().err


def test_wsl_emit_registry_does_not_guess_hostname_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_wsl_emit_registry()
    topology = tmp_path / "machines.yaml"
    topology.write_text(yaml.safe_dump({"machines": {
        "desktop": {"ssh": {"environments": [{"name": "wsl", "alias": "guest"}]}},
    }}), encoding="utf-8")
    monkeypatch.setattr(mod.socket, "gethostname", lambda: "desktop-other")
    assert mod.main([
        "--machines", str(topology), "--identity-file", "~/.ssh/id_test",
    ]) == 2
    assert "Could not resolve" in capsys.readouterr().err


def test_wsl_emit_registry_cli_round_trip(tmp_path: Path) -> None:
    """Fresh input exercises the actual script import/CLI contract without SSH."""
    from machine_transport import find_machine_entry, normalize_machine_entries, parse_machines_yaml

    topology = {"machines": {"desktop": {
        "ssh": {"environments": [
            {"name": "windows", "alias": "native-profile"},
            {"name": "wsl", "alias": "guest-profile", "user": "developer"},
        ]},
    }}}
    source = tmp_path / "machines.yaml"
    source.write_text(yaml.safe_dump(topology), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / "transports" / "wsl" / "deploy" / "emit-registry.py"),
            "--machines", str(source), "--machine", "desktop-wsl",
            "--identity-file", "~/.ssh/id_fixture",
        ],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    registry = yaml.safe_load(proc.stdout)
    entries = normalize_machine_entries(parse_machines_yaml(topology))
    guest = find_machine_entry(entries, registry["machines"][0]["name"])
    assert guest is not None and guest.key == "desktop-wsl"
    fragment = ssh_profile.render_fragment(registry, _load_transport("wsl"))
    assert "Host guest-profile" in fragment
    assert "IdentityFile ~/.ssh/id_fixture" in fragment


def _keypair(root: Path, name: str) -> None:
    (root / name).write_text("private", encoding="utf-8")
    (root / f"{name}.pub").write_text("public", encoding="utf-8")


def test_wsl_identity_selection_prefers_machine_scoped_then_canonical() -> None:
    scratch = _reset_scratch()
    mod = _load_wsl_emit_registry()
    _keypair(scratch, "id_ed25519_devbox")
    assert mod._select_identity_file("devbox", scratch) == "~/.ssh/id_ed25519_devbox"
    _keypair(scratch, "id_ed25519")
    assert mod._select_identity_file("devbox", scratch) == "~/.ssh/id_ed25519_devbox"
    (scratch / "id_ed25519_devbox").unlink()
    (scratch / "id_ed25519_devbox.pub").unlink()
    assert mod._select_identity_file("devbox", scratch) == "~/.ssh/id_ed25519"


def test_wsl_identity_selection_falls_back_and_requires_public_sibling() -> None:
    scratch = _reset_scratch()
    mod = _load_wsl_emit_registry()
    (scratch / "id_ed25519_devbox").write_text("private-only", encoding="utf-8")
    _keypair(scratch, "id_ed25519_other")
    assert mod._select_identity_file("devbox", scratch) == "~/.ssh/id_ed25519_other"
    (scratch / "id_ed25519_other.pub").unlink()
    assert mod._select_identity_file("devbox", scratch) is None


def test_openssh_syntax_error_strips_windows_posix_fd_state_and_closes_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tmp_path / "50-agent-ssh-direct.conf"
    cfg.write_text("Host example\n    HostName 127.0.0.1\n", encoding="utf-8")
    captured: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(ssh_profile.sys, "platform", "win32")
    monkeypatch.setattr(ssh_profile.shutil, "which", lambda name: "ssh.exe")
    monkeypatch.setattr(ssh_profile.subprocess, "run", fake_run)
    monkeypatch.setenv("c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE", "inherited-fd-state")

    assert ssh_profile.openssh_syntax_error(cfg, ("example",)) is None
    assert len(captured) == 1
    assert captured[0]["stdin"] is subprocess.DEVNULL
    assert captured[0]["env"] is not None
    assert not any(
        key.casefold() == "c28fc6f98a2c44abbbd89d6a3037d0d9_posix_fd_state"
        for key in captured[0]["env"]
    )

