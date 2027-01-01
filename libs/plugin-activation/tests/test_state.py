from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import EllipsisType
from typing import Any, NoReturn, cast

import pytest

from plugin_activation import (
    PluginStateError,
    capture,
    inspect_plugin_state,
    installed_plugin_identities,
    read_json_object,
    remove_user_activation,
    restore,
    run_install_preserving_activation,
    write_json_object_atomic,
)
from plugin_activation import state


IDENTITY = "optional-plugin@example-marketplace"


class _StagedStateError(OSError):
    winerror: int
    staged_state_path: Path


@pytest.mark.parametrize("name", [
    "state.json", f"state-{chr(0x1F680)}.json",
] + ([f"state-{chr(0xD800)}.json"] if os.name == "nt" else []))
def test_atomic_state_replace_preserves_an_open_reader_snapshot(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    write_json_object_atomic(path, {"generation": "old"})
    with state._open_state_text(path) as stream:
        write_json_object_atomic(path, {"generation": "new"})
        assert json.loads(stream.read()) == {"generation": "old"}
    assert read_json_object(path) == ("", {"generation": "new"})


def test_bounded_settings_read_rejects_pipe_substituted_at_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX named pipes")
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    fifo = tmp_path / "replacement"
    os.mkfifo(fifo)
    original_open = os.open
    nonblocking = os.O_NONBLOCK

    def replace_before_open(name: str, flags: int) -> int:
        assert flags & nonblocking, "bounded read must not block opening a substituted pipe"
        os.replace(fifo, path)
        return original_open(name, flags)

    monkeypatch.setattr(os, "open", replace_before_open)
    with pytest.raises(PluginStateError, match="requires a regular file"):
        read_json_object(path, max_bytes=1024)


def test_bom_opt_in_does_not_change_byte_budget_or_strict_default(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8-sig")
    assert read_json_object(path, max_bytes=5, allow_utf8_bom=True) == ("", {})
    with pytest.raises(PluginStateError, match="exceed the byte limit"):
        read_json_object(path, max_bytes=4, allow_utf8_bom=True)
    with pytest.raises(PluginStateError, match="Unexpected UTF-8 BOM"):
        read_json_object(path)


@pytest.mark.skipif(os.name != "nt", reason="native Windows partial replacement errors")
@pytest.mark.parametrize("code", [1175, 1176, 1177])
def test_native_partial_replacement_error_retains_staged_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    import ctypes
    from types import SimpleNamespace

    path = tmp_path / "state.json"
    write_json_object_atomic(path, {"generation": "old"})
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    calls = []

    def legacy_replace(
        destination: object, source: object, backup: object, *args: object,
    ) -> bool:
        calls.append("legacy")
        assert backup is None
        if code == 1176:
            path.unlink()
        elif code == 1177:
            path.rename(tmp_path / "legacy-old.json")
        getattr(ctypes, "set_last_error")(code)
        return False

    def atomic_rename(*args: object) -> bool:
        calls.append("atomic")
        getattr(ctypes, "set_last_error")(code)
        return False

    injected = SimpleNamespace(
        ReplaceFileW=legacy_replace, SetFileInformationByHandle=atomic_rename,
        CreateFileW=kernel.CreateFileW, CloseHandle=kernel.CloseHandle,
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: injected)
    with pytest.raises(OSError) as caught:
        write_json_object_atomic(path, {"generation": "new"})
    raised = cast(pytest.ExceptionInfo[_StagedStateError], caught)
    assert raised.value.winerror == code
    staged = list(tmp_path.glob("*.tmp"))
    assert len(staged) == 1
    assert raised.value.staged_state_path == staged[0]
    assert json.loads(staged[0].read_text(encoding="utf-8")) == {"generation": "new"}
    assert read_json_object(path) == ("", {"generation": "old"})
    assert calls == ["atomic"]


@pytest.mark.parametrize("source_kind", ["canonical", "shipped"])
def test_state_source_first_touch_needs_only_isolated_stdlib(
    tmp_path: Path, source_kind: str,
) -> None:
    from pathlib import Path

    source = Path(state.__file__)
    if source_kind == "shipped":
        source = (
            Path(__file__).resolve().parents[3]
            / "plugins/customizing-copilot/libs/plugin-activation/src/plugin_activation/state.py"
        )
    script = (
        "import importlib.util,pathlib,sys;"
        "s=importlib.util.spec_from_file_location('standalone_state',sys.argv[1]);"
        "m=importlib.util.module_from_spec(s);sys.modules[s.name]=m;s.loader.exec_module(m);"
        "p=pathlib.Path(sys.argv[2]);m.write_json_object_atomic(p,{'generation':'fresh'});"
        "assert m.read_json_object(p)==('',{'generation':'fresh'});print('standalone-ok')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(source), str(tmp_path / "state.json")],
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "standalone-ok"


def _write_state(
    tmp_path: Path, user_value: bool | EllipsisType = ...,
    inventory_enabled: bool | None = None,
) -> Path:
    home = tmp_path / ".copilot"
    home.mkdir()
    settings: dict[str, Any] = {"unrelated": {"keep": True}}
    if user_value is not ...:
        settings["enabledPlugins"] = {IDENTITY: user_value, "other@m": True}
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    config = {
        "trustedFolders": [],
        "installedPlugins": [
            {
                "name": "optional-plugin",
                "marketplace": "example-marketplace",
                "enabled": inventory_enabled,
                "version": "1.0.0",
            }
        ],
    }
    (home / "config.json").write_text(
        "// managed\n" + json.dumps(config),
        encoding="utf-8",
    )
    return home


def test_inspect_and_remove_preserve_inventory_and_unrelated_state(tmp_path: Path) -> None:
    home = _write_state(tmp_path, True, inventory_enabled=True)

    state = inspect_plugin_state(IDENTITY, home)
    assert state["installed"] is True
    assert state["userActivation"] == "true"
    assert state["installedButNotUserEnabled"] is False

    preview = remove_user_activation(IDENTITY, home)
    assert preview["changed"] is True
    assert inspect_plugin_state(IDENTITY, home)["userActivation"] == "true"

    applied = remove_user_activation(IDENTITY, home, apply=True)
    assert applied["changed"] is True
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert settings == {
        "enabledPlugins": {"other@m": True},
        "unrelated": {"keep": True},
    }
    header, config = read_json_object(home / "config.json", jsonc_header=True)
    assert header == "// managed\n"
    assert config["installedPlugins"][0]["enabled"] is False
    assert installed_plugin_identities(home) == [IDENTITY]
    assert remove_user_activation(IDENTITY, home, apply=True)["changed"] is False


def test_remove_does_not_rewrite_already_disabled_inventory(tmp_path: Path) -> None:
    home = _write_state(tmp_path, True, inventory_enabled=False)
    _, config = read_json_object(home / "config.json", jsonc_header=True)
    raw_config = "// managed\n" + json.dumps(config, indent=4) + "\n"
    (home / "config.json").write_text(raw_config, encoding="utf-8")

    result = remove_user_activation(IDENTITY, home, apply=True)

    assert result["changes"] == [f"remove enabledPlugins.{IDENTITY}"]
    assert (home / "config.json").read_text(encoding="utf-8") == raw_config


@pytest.mark.parametrize("before", [..., False, True])
def test_snapshot_restore_preserves_user_activation_tristate(
    tmp_path: Path, before: bool | EllipsisType,
) -> None:
    inventory_enabled = None if before is ... else before
    home = _write_state(tmp_path, before, inventory_enabled=inventory_enabled)
    snapshot = capture(IDENTITY, home)
    _, settings = read_json_object(home / "settings.json")
    settings.setdefault("enabledPlugins", {})[IDENTITY] = True
    write_json_object_atomic(home / "settings.json", settings)

    restore(snapshot, home)

    state = inspect_plugin_state(IDENTITY, home)
    expected = "absent" if before is ... else str(before).lower()
    assert state["userActivation"] == expected


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_restore_skips_rewrite_when_nothing_changed(tmp_path: Path, encoding: str) -> None:
    # restore() previously rewrote the shared, user-global settings.json/
    # config.json on every call regardless of whether anything actually
    # changed, generating a distinct file-change event per plugin per update
    # sweep. Confirm it now leaves both files untouched (same mtime) when the
    # install left activation exactly as captured.
    home = _write_state(tmp_path, True, inventory_enabled=True)
    settings_path = home / "settings.json"
    config_path = home / "config.json"
    settings_path.write_text(settings_path.read_text(encoding="utf-8"), encoding=encoding)
    content_before = settings_path.read_bytes()
    settings_before = settings_path.stat().st_mtime_ns
    config_before = config_path.stat().st_mtime_ns

    snapshot = capture(IDENTITY, home)
    restore(snapshot, home)

    assert settings_path.stat().st_mtime_ns == settings_before
    assert settings_path.read_bytes() == content_before
    assert config_path.stat().st_mtime_ns == config_before


def test_restore_still_writes_when_activation_actually_changed(tmp_path: Path) -> None:
    home = _write_state(tmp_path, True, inventory_enabled=True)
    snapshot = capture(IDENTITY, home)
    _, settings = read_json_object(home / "settings.json")
    settings["enabledPlugins"][IDENTITY] = False
    write_json_object_atomic(home / "settings.json", settings)

    restore(snapshot, home)

    state = inspect_plugin_state(IDENTITY, home)
    assert state["userActivation"] == "true"


def test_installing_missing_inventory_preserves_absent_user_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / ".copilot"

    def install(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        write_json_object_atomic(
            home / "settings.json",
            {"enabledPlugins": {IDENTITY: True}},
        )
        write_json_object_atomic(
            home / "config.json",
            {
                "installedPlugins": [
                    {
                        "name": IDENTITY,
                        "enabled": True,
                        "version": "1.0.0",
                    }
                ]
            },
            "// managed\n",
        )
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", install)
    result = run_install_preserving_activation(["copilot"], IDENTITY, home=home)

    assert result.returncode == 0
    state = inspect_plugin_state(IDENTITY, home)
    assert state["installed"] is True
    assert state["userActivation"] == "absent"
    assert state["inventoryEnabled"] is False


def test_install_restores_activation_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _write_state(tmp_path, False, inventory_enabled=False)

    def fail(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        _, settings = read_json_object(home / "settings.json")
        settings["enabledPlugins"][IDENTITY] = True
        write_json_object_atomic(home / "settings.json", settings)
        return subprocess.CompletedProcess(argv, 7)

    monkeypatch.setattr(subprocess, "run", fail)
    result = run_install_preserving_activation(["copilot"], IDENTITY, home=home)
    assert result.returncode == 7
    assert inspect_plugin_state(IDENTITY, home)["userActivation"] == "false"


@pytest.mark.parametrize("before", [..., False, True])
@pytest.mark.parametrize("blocked_file", ["settings.json", "config.json"])
@pytest.mark.parametrize("command_timeout", [False, True])
def test_transient_restoration_reuses_original_snapshot_without_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: bool | EllipsisType,
    blocked_file: str, command_timeout: bool,
) -> None:
    home = _write_state(tmp_path, before, inventory_enabled=False)
    commands: list[list[str]] = []
    writes: list[Path] = []
    waits: list[float] = []
    monkeypatch.setattr(state, "sleep", waits.append)

    def install(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(argv))
        settings = {"enabledPlugins": {IDENTITY: True, "added@m": True}}
        (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        _, config = read_json_object(home / "config.json", jsonc_header=True)
        config["installedPlugins"][0].update(enabled=True, version="2.0.0")
        (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        if command_timeout:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0)

    replace = state._replace_state

    def locked_once(source: str, destination: Path) -> None:
        if destination == home / blocked_file:
            writes.append(destination)
            if len(writes) == 1:
                error = OSError("localized sharing violation")
                setattr(error, "winerror", 32)
                raise error
        return replace(source, destination)

    monkeypatch.setattr(subprocess, "run", install)
    monkeypatch.setattr(state, "_replace_state", locked_once)
    if command_timeout:
        with pytest.raises(subprocess.TimeoutExpired):
            run_install_preserving_activation(["copilot"], IDENTITY, home=home)
    else:
        assert run_install_preserving_activation(["copilot"], IDENTITY, home=home).returncode == 0

    observed = inspect_plugin_state(IDENTITY, home)
    assert observed["userActivation"] == ("absent" if before is ... else str(before).lower())
    assert observed["inventoryEnabled"] is False
    _, config = read_json_object(home / "config.json", jsonc_header=True)
    assert config["installedPlugins"][0]["version"] == "2.0.0"
    assert read_json_object(home / "settings.json")[1]["enabledPlugins"]["added@m"] is True
    assert commands == [["copilot"]]
    unchanged = before is True and blocked_file == "settings.json"
    assert len(writes) == (0 if unchanged else 2)
    assert waits == ([] if unchanged else [1.0])


def test_jsonc_header_preserves_unicode_line_separators_inside_comment_banner(
    tmp_path: Path,
) -> None:
    home = _write_state(tmp_path, True, inventory_enabled=True)
    settings_path = home / "settings.json"
    banner = "// operator \u2028 header \u2029 banner\n"
    settings_path.write_text(
        banner + json.dumps({"enabledPlugins": {IDENTITY: True}}) + "\n",
        encoding="utf-8",
    )

    header, doc = read_json_object(settings_path, jsonc_header=True)
    assert header == banner
    assert doc["enabledPlugins"][IDENTITY] is True

    snap = capture(IDENTITY, home)
    remove_user_activation(IDENTITY, home, apply=True)
    assert settings_path.read_text(encoding="utf-8").startswith(banner)
    restore(snap, home)
    assert settings_path.read_text(encoding="utf-8").startswith(banner)
    assert inspect_plugin_state(IDENTITY, home)["userActivation"] == "true"



@pytest.mark.parametrize("code,attempts", [(32, 2), (33, 2), (5, 1), (13, 1)])
def test_restoration_contention_is_bounded_and_permission_is_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, attempts: int,
) -> None:
    home = _write_state(tmp_path, False, inventory_enabled=False)
    snapshot = capture(IDENTITY, home)
    (home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {IDENTITY: True}}), encoding="utf-8",
    )
    writes: list[Path] = []
    waits: list[float] = []
    monkeypatch.setattr(state, "sleep", waits.append)

    def locked(source: str, destination: Path) -> NoReturn:
        writes.append(destination)
        error = OSError("localized error")
        setattr(error, "winerror", code)
        raise error

    monkeypatch.setattr(state, "_replace_state", locked)
    with pytest.raises(OSError, match="localized error"):
        restore(snapshot, home)
    assert len(writes) == attempts
    assert waits == ([1.0] if attempts == 2 else [])
    assert not list(home.glob("*.tmp"))


def test_restoration_malformed_state_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _write_state(tmp_path, False, inventory_enabled=False)
    snapshot = capture(IDENTITY, home)
    (home / "settings.json").write_text('{"enabledPlugins":[]}', encoding="utf-8")
    waits: list[float] = []
    monkeypatch.setattr(state, "sleep", waits.append)
    with pytest.raises(PluginStateError, match="must be an object"):
        restore(snapshot, home)
    assert waits == []


def test_restoration_retries_wrapped_read_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    home = _write_state(tmp_path, False, inventory_enabled=False)
    snapshot = capture(IDENTITY, home)
    settings = home / "settings.json"
    settings.write_text(json.dumps({"enabledPlugins": {IDENTITY: True}}), encoding="utf-8")
    read = state.read_json_object
    attempts = []
    monkeypatch.setattr(state, "sleep", lambda seconds: None)

    def locked_once(
        path: Path, *, jsonc_header: bool = False, allow_utf8_bom: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        if path == settings:
            attempts.append(path)
            if len(attempts) == 1:
                error = OSError("localized lock violation")
                setattr(error, "winerror", 33)
                raise PluginStateError(f"cannot read {path}") from error
        return read(path, jsonc_header=jsonc_header, allow_utf8_bom=allow_utf8_bom)

    monkeypatch.setattr(state, "read_json_object", locked_once)
    restore(snapshot, home)
    assert inspect_plugin_state(IDENTITY, home)["userActivation"] == "false"
    assert "retrying the original snapshot once" in caplog.text
    assert "Windows lock error 33" in caplog.text


@pytest.mark.parametrize("fresh", [False, True])
def test_native_install_restores_after_a_transient_lock_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh: bool,
) -> None:
    if fresh:
        home = tmp_path / ".copilot"
        home.mkdir()
    else:
        home = _write_state(tmp_path, False, inventory_enabled=False)
    blocked = home / ("config.json" if fresh else "settings.json")
    attempts = tmp_path / "commands"
    program = (
        "import json,pathlib,sys;"
        "home=pathlib.Path(sys.argv[1]);"
        "open(sys.argv[2], 'a').write('ran\\n');"
        "(home/'settings.json').write_text(json.dumps("
        "{'enabledPlugins':{sys.argv[3]:True}}));"
        "(home/'config.json').write_text(json.dumps({'installedPlugins':["
        "{'name':sys.argv[3],'version':'2.0.0','enabled':True}]}))"
    )
    replace, writes = state._replace_state, []
    monkeypatch.setattr(state, "sleep", lambda seconds: None)

    def locked_once(source: str, destination: Path) -> None:
        if destination == blocked:
            writes.append(destination)
            if len(writes) == 1:
                error = OSError("sharing violation")
                setattr(error, "winerror", 32)
                raise error
        return replace(source, destination)

    monkeypatch.setattr(state, "_replace_state", locked_once)
    result = run_install_preserving_activation(
        [sys.executable, "-c", program, str(home), str(attempts), IDENTITY],
        IDENTITY, home=home, capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stderr
    assert attempts.read_text() == "ran\n"
    assert len(writes) == 2
    observed = inspect_plugin_state(IDENTITY, home)
    assert observed["userActivation"] == ("absent" if fresh else "false")
    assert observed["inventoryEnabled"] is False
    assert observed["installed"] is True
    assert (home / "settings.json").exists() is (not fresh)


def test_restore_acquires_settings_lock_for_any_write_and_leaves_noops_lock_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    home = _write_state(tmp_path, True, inventory_enabled=True)
    config_path = home / "config.json"
    header, config_doc = read_json_object(config_path, jsonc_header=True)
    config_doc["installedPlugins"].append({"name": "other@m", "version": "1.0.0", "enabled": True})
    write_json_object_atomic(config_path, config_doc, header)
    snap = capture(IDENTITY, home)

    held = [False]
    lock_calls = [0]
    config_saw_lock: list[bool] = []
    orig_lock = state.settings_mutation_lock
    orig_restore_config = state._restore_config

    @contextmanager
    def tracking_lock(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        lock_calls[0] += 1
        with orig_lock(sp, timeout=timeout):
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

    def tracking_restore_config(s: Any, h: Path) -> None:
        config_saw_lock.append(held[0])
        orig_restore_config(s, h)

    monkeypatch.setattr(state, "settings_mutation_lock", tracking_lock)
    monkeypatch.setattr(state, "_restore_config", tracking_restore_config)

    # 1. When settings.json needs a write, _restore_config runs under settings_mutation_lock.
    (home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {IDENTITY: False}}), encoding="utf-8",
    )
    restore(snap, home)
    assert lock_calls[0] == 1
    assert config_saw_lock == [True]

    # 2. When settings.json already matches but config.json needs a write, restore STILL acquires
    #    settings_mutation_lock and re-reads config.json inside the lock so a concurrent removal
    #    of another plugin is preserved.
    lock_calls[0] = 0
    config_saw_lock.clear()
    cfg_hdr, cfg = read_json_object(config_path, jsonc_header=True)
    cfg["installedPlugins"][0]["enabled"] = False
    write_json_object_atomic(config_path, cfg, cfg_hdr)

    @contextmanager
    def concurrent_remove_before_lock(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        lock_calls[0] += 1
        # Simulate another plugin's removal landing right before restore enters the lock.
        doc_hdr, doc = read_json_object(config_path, jsonc_header=True)
        doc["installedPlugins"][1]["enabled"] = False
        write_json_object_atomic(config_path, doc, doc_hdr)
        with orig_lock(sp, timeout=timeout):
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

    monkeypatch.setattr(state, "settings_mutation_lock", concurrent_remove_before_lock)
    restore(snap, home)
    assert lock_calls[0] == 1
    assert config_saw_lock == [True]
    _, final_doc = read_json_object(config_path, jsonc_header=True)
    final_cfg = final_doc["installedPlugins"]
    assert final_cfg[0]["enabled"] is True
    assert final_cfg[1]["enabled"] is False

    # 3. True no-op (neither settings.json nor config.json needs a write) stays lock-free.
    monkeypatch.setattr(state, "settings_mutation_lock", tracking_lock)
    (home / "settings.json.lock").unlink(missing_ok=True)
    lock_calls[0] = 0
    config_saw_lock.clear()
    restore(snap, home)
    assert lock_calls[0] == 0
    assert config_saw_lock == []
    assert not (home / "settings.json.lock").exists()

    # 4. If a failed native update modified settings.json AND left config.json unreadable,
    #    restore() restores settings.json first before failing on config.json.
    (home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {IDENTITY: False}}), encoding="utf-8",
    )
    config_path.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(PluginStateError):
        restore(snap, home)
    restored_settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert restored_settings["enabledPlugins"][IDENTITY] is True


def test_remove_user_activation_locks_for_config_write_and_leaves_noops_lock_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    home = _write_state(tmp_path, ..., inventory_enabled=True)
    lock_calls = [0]
    orig_lock = state.settings_mutation_lock

    @contextmanager
    def counting_lock(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        lock_calls[0] += 1
        with orig_lock(sp, timeout=timeout):
            yield

    monkeypatch.setattr(state, "settings_mutation_lock", counting_lock)
    # Config-only write (enabled=false) acquires settings_mutation_lock to serialize with restore().
    res = remove_user_activation(IDENTITY, home, apply=True)
    assert res["changed"] is True
    assert lock_calls[0] == 1
    # Second call is a complete no-op -> lock-free and never creates settings.json.lock.
    (home / "settings.json.lock").unlink(missing_ok=True)
    lock_calls[0] = 0
    res2 = remove_user_activation(IDENTITY, home, apply=True)
    assert res2["changed"] is False
    assert res2["mode"] == "apply"
    assert lock_calls[0] == 0
    assert not (home / "settings.json.lock").exists()


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("settings.json", '{"enabledPlugins":[]}', "must be an object"),
        (
            "settings.json",
            '{"enabledPlugins":{"a@m":true,"a@m":false}}',
            "duplicate JSON key",
        ),
        ("config.json", '{"installedPlugins":{}}', "must be an array"),
    ],
)
def test_malformed_state_fails_closed(
    tmp_path: Path, name: str, content: str, message: str,
) -> None:
    home = _write_state(tmp_path)
    (home / name).write_text(content, encoding="utf-8")
    with pytest.raises(PluginStateError, match=message):
        inspect_plugin_state(IDENTITY, home)


def test_a_built_in_plugin_entry_is_left_alone(tmp_path: Path) -> None:
    """Copilot CLI's first-party plugins write an unqualified key (no
    ``@marketplace``) into enabledPlugins. It is not this library's: reads and
    removals work around it and never drop or rewrite it."""
    home = _write_state(tmp_path, True, inventory_enabled=True)
    settings_path = home / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["enabledPlugins"]["computer-use"] = True
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    assert inspect_plugin_state(IDENTITY, home)["userActivation"] == "true"
    snapshot = capture(IDENTITY, home)
    assert remove_user_activation(IDENTITY, home, apply=True)["changed"] is True
    after = json.loads(settings_path.read_text(encoding="utf-8"))["enabledPlugins"]
    assert after == {"other@m": True, "computer-use": True}
    restore(snapshot, home)
    after = json.loads(settings_path.read_text(encoding="utf-8"))["enabledPlugins"]
    assert after == {IDENTITY: True, "other@m": True, "computer-use": True}


@pytest.mark.parametrize("key", ["@m", "a@", "a@b@c"])
def test_a_malformed_marketplace_key_still_fails_closed(tmp_path: Path, key: str) -> None:
    home = _write_state(tmp_path)
    (home / "settings.json").write_text(json.dumps({"enabledPlugins": {key: True}}),
                                        encoding="utf-8")
    with pytest.raises(PluginStateError, match="<name>@<marketplace>"):
        inspect_plugin_state(IDENTITY, home)


def test_a_marketplace_key_still_needs_a_boolean(tmp_path: Path) -> None:
    home = _write_state(tmp_path)
    (home / "settings.json").write_text(json.dumps({"enabledPlugins": {"a@m": "yes"}}),
                                        encoding="utf-8")
    with pytest.raises(PluginStateError, match="must be boolean"):
        inspect_plugin_state(IDENTITY, home)
