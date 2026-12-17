from __future__ import annotations

import shutil
from pathlib import Path

import pytest


PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
CANONICAL_ENGINE = REPO / "libs" / "installer-engine"


def test_installed_binstub_templates_forward_install_dir_and_use_resilient_hosts() -> None:
    installer_ps1 = (CANONICAL_ENGINE / "installer-engine.ps1").read_text(
        encoding="utf-8"
    )
    installer_sh = (CANONICAL_ENGINE / "installer-engine.sh").read_text(
        encoding="utf-8"
    )

    assert "provision -InstallDir `$_root" in installer_ps1
    assert r'%SystemRoot%\System32\where.exe' in installer_ps1
    assert (
        r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
        in installer_ps1
    )
    assert 'set "_PSHOST="' in installer_ps1

    assert 'provision --install-dir "\\$_root"' in installer_sh
    assert '\\$_root/.provision.lock.pid' in installer_sh
    assert "exec 9>&-" in installer_sh


def test_posix_engine_bootstrap_pins_uv_release_assets() -> None:
    installer_sh = (CANONICAL_ENGINE / "installer-engine.sh").read_text(
        encoding="utf-8"
    )

    assert "bootstrap_version" in installer_sh
    assert "github.com/astral-sh/uv/releases/download" in installer_sh
    assert ".tar.gz" in installer_sh
    assert "expected_sha" in installer_sh
    assert "astral.sh/uv/install.sh" not in installer_sh


def _assert_installer_engine_wiring(plugin: Path) -> None:
    import installer_engine_ref as ier

    scripts = plugin / "scripts"
    materialized = any(
        (scripts / name).exists() or (scripts / name).is_symlink()
        for name in ier.FILES
    )
    for ext in ("ps1", "sh"):
        ref = ier.find_engine_ref(scripts / f"install.{ext}", ext)
        assert ref is not None, f"expected one engine reference in install.{ext}"
        if materialized:
            assert ier.is_local_ref(ref, plugin), f"expected local reference in install.{ext}"
        else:
            assert ier.is_canonical_ref(ref, plugin, repo_root=REPO), (
                f"expected canonical reference in install.{ext}"
            )
            assert not ref.local_path.exists(), ref.file_name
    if materialized:
        for name in (*ier.FILES, *ier.support_files(CANONICAL_ENGINE)):
            asset = scripts / name
            assert asset.is_file() and not asset.is_symlink(), f"missing local asset: {name}"
            assert asset.read_bytes() == (CANONICAL_ENGINE / name).read_bytes(), (
                f"changed local asset: {name}"
            )


def test_installers_source_the_engine_for_the_current_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    _assert_installer_engine_wiring(PLUGIN)


@pytest.fixture
def materialized_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    import materialize_installer_engine

    payload = tmp_path / "release" / "plugins" / PLUGIN.name
    originals = {
        path: path.read_bytes()
        for path in (
            PLUGIN / "scripts" / "install.ps1",
            PLUGIN / "scripts" / "install.sh",
            *CANONICAL_ENGINE.glob("installer*"),
        )
        if path.is_file()
    }
    shutil.copytree(PLUGIN / "scripts", payload / "scripts")
    log = materialize_installer_engine.materialize_ref_into(
        source_consumer_dir=PLUGIN,
        dest_consumer_dir=payload,
        canonical_root=REPO,
        dest_root=tmp_path / "release",
    )
    assert not any(line.startswith("SKIP") for line in log), "\n".join(log)
    assert {path: path.read_bytes() for path in originals} == originals
    return payload


def test_installer_engine_wiring_accepts_real_materialized_payload(
    materialized_payload: Path,
) -> None:
    _assert_installer_engine_wiring(materialized_payload)


@pytest.mark.parametrize("name", (
    "installer-engine.ps1",
    "installer-engine.sh",
    "installer_dependency_policy.py",
    "installer_dependency_config.py", "installer_retained_content.py",
))
@pytest.mark.parametrize("damage", ("missing", "modified"))
def test_installer_engine_wiring_refuses_damaged_assets(
    materialized_payload: Path, name: str, damage: str,
) -> None:
    asset = materialized_payload / "scripts" / name
    if damage == "missing":
        asset.unlink()
    else:
        asset.write_bytes(asset.read_bytes() + b"\n# changed fixture\n")
    with pytest.raises(AssertionError, match=name.replace(".", r"\.")):
        _assert_installer_engine_wiring(materialized_payload)


@pytest.mark.parametrize("ext", ("ps1", "sh"))
def test_installer_engine_wiring_refuses_mixed_layouts(
    materialized_payload: Path, ext: str,
) -> None:
    import installer_engine_ref as ier

    script = materialized_payload / "scripts" / f"install.{ext}"
    text = script.read_text(encoding="utf-8")
    assert ier.local_line(ext) in text
    script.write_text(
        text.replace(ier.local_line(ext), ier.canonical_line(ext)),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="expected local reference"):
        _assert_installer_engine_wiring(materialized_payload)


def test_legacy_installers_restart_only_running_watch_daemon_scoped_to_install_dir() -> None:
    install_sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    install_ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")

    assert 'watch-daemon.lock' in install_sh
    assert 'agent-pull-requests-watch.lock' in install_sh
    assert 'AGENT_PULL_REQUESTS_HOME="$INSTALL_DIR" "$LINK_PYTHON" -m agent_pull_requests restart --if-running --json' in install_sh

    assert "Join-Path $InstallDir 'watch-daemon.lock'" in install_ps1
    assert "Join-Path $InstallDir 'agent-pull-requests-watch.lock'" in install_ps1
    assert "$env:AGENT_PULL_REQUESTS_HOME = $InstallDir" in install_ps1
    assert "& $LinkPython -m agent_pull_requests restart --if-running --json" in install_ps1


def test_restart_if_running_preserves_idle_hosts_and_fails_closed_on_unreachable_live_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import json

    from agent_pull_requests import __main__ as cli
    from single_instance_lease import SingleInstance

    root = tmp_path / "pr-home"
    root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(root))
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)

    booted: list[bool] = []
    monkeypatch.setattr(cli, "_watch_boot", lambda: booted.append(True))

    # 1. Stale lock metadata with no live lease holder -> exits 0, never boots a daemon.
    (root / "watch-daemon.lock").write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    rc_idle = cli._cmd_serve_restart(argparse.Namespace(json=True, if_running=True))
    assert rc_idle == 0
    assert json.loads(capsys.readouterr().out) == {"restarted": False, "was_running": False}
    assert booted == []

    # 2. Live daemon holding the single-instance lease whose shutdown RPC fails -> fails closed (exit 1).
    holder = SingleInstance(root, service="agent-pull-requests-watch")
    holder.acquire()
    try:
        monkeypatch.setattr(
            cli,
            "_watch_request",
            lambda *_a, **_kw: {"error": "connection refused"},
        )
        rc_unreachable = cli._cmd_serve_restart(argparse.Namespace(json=True, if_running=True))
        assert rc_unreachable == 1
        assert booted == []
    finally:
        holder.release()


def test_governed_restart_if_running_does_not_start_idle_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import contextlib
    import json
    from typing import Any

    from agent_pull_requests import __main__ as cli, watch_entry

    run_root = tmp_path / "run"
    state_root = tmp_path / "state"
    plugin_root = tmp_path / "plugin"
    run_root.mkdir()
    state_root.mkdir()
    plugin_root.mkdir()

    class _FakeInstallation:
        def __init__(self) -> None:
            self.run_root = run_root
            self.state_root = state_root
            self.plugin_root = plugin_root

        @contextlib.contextmanager
        def transaction(self, **_kwargs: Any) -> Any:
            yield object()

    class _FakeInvocation:
        def __init__(self) -> None:
            self.runtime = object()

        def require_current(self) -> None:
            return None

        def fresh_installation(self) -> _FakeInstallation:
            return _FakeInstallation()

    started: list[bool] = []
    bootstrapped: list[bool] = []
    monkeypatch.setattr(watch_entry, "preflight_watch_state", lambda *_a, **_kw: "idle")
    monkeypatch.setattr(watch_entry, "incumbent", lambda *_a, **_kw: None)
    monkeypatch.setattr(watch_entry, "run_target", lambda *_a, **_kw: started.append(True))
    monkeypatch.setattr(
        "agent_pull_requests.watch_transition_fresh.bootstrap_fresh_isolated_root",
        lambda *_a, **_kw: bootstrapped.append(True),
    )
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", _FakeInvocation())

    rc = cli._cmd_serve_restart(argparse.Namespace(json=True, if_running=True))
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"restarted": False, "was_running": False}
    assert started == []
    assert bootstrapped == []



