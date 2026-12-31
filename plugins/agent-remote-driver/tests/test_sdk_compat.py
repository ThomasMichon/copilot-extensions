"""Exercise the shared extension adapter without a live CLI session."""

from importlib.resources import files
import json
from pathlib import Path
import shutil
import subprocess
import sys

from agent_procutil import no_window_kwargs
from agent_remote_driver.headed.staging import stage_extension
import pytest


def test_extension_sdk_compatibility() -> None:
    node = shutil.which("node")
    assert node, "extension SDK compatibility controls require Node"
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("sdk-compat.test.mjs"))],
        capture_output=True, text=True, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_headed_payload_retains_and_verifies_the_shared_sdk_helper(tmp_path: Path) -> None:
    attempt = tmp_path / "attempt"
    selected = stage_extension(attempt)
    helper = selected / "extensions" / "copilot-driver-headed" / "sdk-compat.mjs"
    assert helper.read_bytes() == files("agent_remote_driver.bridge_extension").joinpath(
        "sdk-compat.mjs"
    ).read_bytes()
    helper.write_text("changed retained helper", encoding="utf-8")
    with pytest.raises(ValueError, match="assets changed"):
        stage_extension(attempt)
    assert helper.read_text() == "changed retained helper"


def test_selected_connector_stages_one_entrypoint_with_a_complete_immutable_core(tmp_path: Path) -> None:
    from agent_remote_driver.bridge_extension import extension_sources

    attempt = tmp_path / "attempt"
    legacy = stage_extension(attempt)
    selected = stage_extension(attempt, native_connector=True)
    assert selected != legacy
    assert stage_extension(attempt) == legacy
    assert stage_extension(attempt, native_connector=True) == selected
    root = selected / "extensions" / "copilot-driver-headed"
    assert (root / "extension.mjs").read_bytes() == files("agent_remote_driver.headed").joinpath(
        "connector-extension.mjs",
    ).read_bytes()
    assert {(path.relative_to(root / "core").as_posix(), path.read_bytes())
            for path in (root / "core").iterdir()} == set(extension_sources())
    implementation = root / "core" / "native-connector.mjs"
    implementation.write_text("changed selected core", encoding="utf-8")
    with pytest.raises(ValueError, match="assets changed"):
        stage_extension(attempt, native_connector=True)
    assert implementation.read_text() == "changed selected core"


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_stage_extension_retries_transient_windows_rename_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int,
) -> None:
    import os
    import time

    attempt = tmp_path / "attempt"
    sleeps: list[float] = []
    calls = 0
    real_replace = os.replace

    def flaky_replace(src: Path | str, dst: Path | str) -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError(13, "Access is denied", str(src), winerror, str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    selected = stage_extension(attempt)
    assert calls == 3
    assert len(sleeps) == 2
    assert (selected / "plugin.json").is_file()
    assert not list(attempt.glob(".headed-stage-*"))


def test_stage_extension_fails_closed_after_exhausted_windows_rename_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time
    import agent_remote_driver.headed.staging as staging_mod

    attempt = tmp_path / "attempt"
    sleeps: list[float] = []

    def always_denied(src: Path | str, dst: Path | str) -> None:
        raise PermissionError(13, "Access is denied", str(src), 5, str(dst))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", always_denied)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        stage_extension(attempt)
    assert sleeps == list(staging_mod._WINDOWS_RENAME_RETRY_DELAYS)
    assert not list(attempt.glob("headed-extension-*"))


def test_stage_extension_short_circuits_on_concurrent_winner_without_sleeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    attempt = tmp_path / "attempt"
    sleeps: list[float] = []

    def concurrent_winner(src: Path | str, dst: Path | str) -> None:
        # Simulate another process publishing dst right before our os.replace() hits WinError 5.
        shutil.copytree(src, dst)
        raise PermissionError(13, "Access is denied", str(src), 5, str(dst))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", concurrent_winner)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    selected = stage_extension(attempt)
    assert sleeps == []
    assert (selected / "plugin.json").is_file()
    assert not list(attempt.glob(".headed-stage-*"))


def test_stage_extension_does_not_retry_non_retryable_or_posix_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    def posix_denied(src: Path | str, dst: Path | str) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "replace", posix_denied)
    with pytest.raises(PermissionError):
        stage_extension(tmp_path / "posix")
    assert sleeps == []

    def win_not_found(src: Path | str, dst: Path | str) -> None:
        raise FileNotFoundError(2, "No such file", str(src), 2, str(dst))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", win_not_found)
    with pytest.raises(FileNotFoundError):
        stage_extension(tmp_path / "win-enoent")
    assert sleeps == []


def test_retained_compact_export_stages_both_connectors_without_its_construction_tree(tmp_path: Path) -> None:
    from agent_procutil.owned_process import run_caller_owned
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    construction = tmp_path / "construction"
    archive, _identity = build_session_host_bundle(construction)
    retained = tmp_path / "retained.pyz"
    shutil.copyfile(archive, retained)
    shutil.rmtree(construction)
    program = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from agent_remote_driver.headed.staging import stage_extension
attempt=Path(sys.argv[2])
legacy=stage_extension(attempt)
selected=stage_extension(attempt,native_connector=True)
assert legacy!=selected
assert stage_extension(attempt)==legacy
assert stage_extension(attempt,native_connector=True)==selected
print(json.dumps({"legacy":str(legacy),"selected":str(selected)}))
"""
    result = run_caller_owned([
        sys.executable, "-I", "-S", "-B", "-c", program, str(retained), str(tmp_path / "attempt"),
    ], timeout=15, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024)
    assert result.returncode == 0, result.stdout + result.stderr
    staged = json.loads(result.stdout)
    assert (Path(staged["legacy"]) / "extensions/copilot-driver-headed/connection.mjs").is_file()
    assert (Path(staged["selected"]) / "extensions/copilot-driver-headed/core/native-connector.mjs").is_file()


@pytest.mark.parametrize("owner,mode", [
    ("staged", "selected"), ("staged", "wrong-loadout"),
    ("global", "selected"), ("global", "wrong-loadout"), ("global", "competing-staged"),
])
def test_staged_connector_and_actual_support_facades_join_once_without_suite_services(
    tmp_path: Path, owner: str, mode: str,
) -> None:
    from agent_procutil.owned_process import run_caller_owned
    from agent_remote_driver.bridge_extension import extension_sources

    root = Path(__file__).resolve().parents[3]
    selected = stage_extension(tmp_path / "attempt", native_connector=True)
    roots = {}
    for name in ("agent-bridge", "agent-remote-driver"):
        plugin = tmp_path / "plugins" / name
        extension = plugin / "extensions" / name
        extension.mkdir(parents=True)
        shutil.copyfile(root / "plugins" / name / "extensions" / name / "extension.mjs",
                        extension / "extension.mjs")
        resources = extension / "core" if name == "agent-bridge" else extension
        resources.mkdir(exist_ok=True)
        for asset, body in extension_sources():
            if name == "agent-bridge" or asset in {"sdk-compat.mjs", "native-connector.mjs"}:
                (resources / asset).write_bytes(body)
        if name == "agent-remote-driver" and owner == "global":
            (extension / "core").mkdir()
            for asset, body in extension_sources():
                (extension / "core" / asset).write_bytes(body)
            (extension / "headed").mkdir()
            for asset in ("connection.mjs", "acp-adapter.mjs"):
                (extension / "headed" / asset).write_bytes(
                    files("agent_remote_driver.headed").joinpath(asset).read_bytes(),
                )
        roots[name] = plugin
    sdk = tmp_path / "node_modules" / "@microsoft" / "copilot-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(json.dumps({
        "type": "module", "exports": {".": "./index.mjs", "./extension": "./extension.mjs"},
    }), encoding="utf-8")
    (sdk / "index.mjs").write_text("export const approveAll = () => { throw Error('forbidden'); };",
                                  encoding="utf-8")
    (sdk / "extension.mjs").write_text("export const joinSession = (...args) => globalThis.__joinSession(...args);",
                                      encoding="utf-8")
    config = tmp_path / "config"
    config.mkdir()
    node = shutil.which("node")
    assert node, "staged connector controls require Node"
    result = run_caller_owned([
        node, str(Path(__file__).parent / "fixtures" / "native-connector-entry.mjs"),
        str(roots["agent-remote-driver"] if owner == "global" else selected),
        str(roots["agent-bridge"]), str(roots["agent-remote-driver"]), str(config), mode, owner,
    ], cwd=tmp_path, timeout=15, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = f"one {owner} Driver join" if mode == "selected" else (
        mode.replace("-", " ") + " refused before native input"
    )
    assert expected in result.stdout
