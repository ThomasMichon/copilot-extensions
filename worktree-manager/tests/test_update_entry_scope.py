"""Manager bootstrap must not admit or publish the Worktrees installation."""
from __future__ import annotations

import hashlib
import json
import os
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest

from worktree_manager import runtime_launchers

_Admission = tuple[dict[str, Any], Path, Path, Path]


@pytest.mark.parametrize("state", ["healthy", "foreign", "incomplete", "broken-launcher"])
def test_bootstrap_update_routes_a_verified_application_to_its_own_updater(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    from worktree_manager import update_driver_cli

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import runtime_install
    import runtime_install_inputs
    import update_entry
    import versioned_runtime

    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    python = slot / "python"
    command = ["update", "--no-project-controller"]
    args = Namespace(
        root=root, payload=tmp_path / "source", command=["--", *command], source_digest=None,
        repair_update=True, install_only=False, install_source=None,
        update_participant=True, skip_instance_reconcile=False,
    )
    observed: list[tuple[str, Path]] = []
    monkeypatch.setattr(update_entry, "_manager_installation", lambda _root, **_: (slot, slot, True, True))
    monkeypatch.setattr(versioned_runtime, "is_complete", lambda *_: state != "incomplete")
    monkeypatch.setattr(runtime_install_inputs, "application_updater_ready", lambda *_: state != "broken-launcher")

    def settle(_args: Namespace, *, application: Path) -> None:
        observed.append(("settle", application))

    def ownership(_root: Path, _payload: Path, *, prepared_application: Path) -> None:
        observed.append(("ownership", prepared_application))
        if state == "foreign":
            raise RuntimeError("foreign launcher preserved")

    def raw_route(_payload: Path) -> NoReturn:
        pytest.fail("application update entered raw repair")

    def dispatch(argv: list[str], **_options: object) -> int:
        assert argv[-2:] == command
        assert argv[0] == str(python)
        return 23

    monkeypatch.setattr(runtime_install_inputs, "settle_repair_publication", settle)
    monkeypatch.setattr(update_entry, "validate_manager_ownership", ownership)
    monkeypatch.setattr(runtime_install, "_admit_repair_engine_source", raw_route)
    monkeypatch.setattr(versioned_runtime, "slot_python", lambda *_: python)
    monkeypatch.setattr(versioned_runtime, "retention_lease", lambda *_: nullcontext())
    monkeypatch.setattr(update_driver_cli, "handoff_environment", lambda _argv: {})
    monkeypatch.setattr(update_driver_cli, "request_source_anchor", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_install, "_dispatch_manager", dispatch)

    if state == "healthy":
        selected = runtime_install._install_payload(args)
        assert selected == slot
        assert runtime_install._finish(args, selected, command) == 23
    else:
        with pytest.raises(RuntimeError, match="foreign launcher" if state == "foreign" else "prepared application inputs"):
            runtime_install._install_payload(args)
    assert observed == ([] if state == "incomplete" else [("settle", slot), ("ownership", slot)])


@pytest.mark.parametrize("launcher_state", ["missing", "fails-to-start", "silent", "wrong-version", "ready"])
def test_application_handoff_probes_the_selected_native_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher_state: str,
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import runtime_install_inputs
    import versioned_runtime

    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    launcher = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    launcher.parent.mkdir(parents=True)
    if launcher_state != "missing":
        version = "1.2.3" if launcher_state == "ready" else "0.0.1"
        report = "" if launcher_state == "silent" else f"print('worktree-manager {version}')\n"
        launcher.write_text(
            "import sys\nassert sys.argv[1:] == ['-m', 'worktree_manager', '--version']\n"
            + report + f"raise SystemExit({int(launcher_state == 'fails-to-start')})\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(versioned_runtime, "slot_python", lambda *_: Path(sys.executable))
    monkeypatch.setattr(versioned_runtime, "retention_lease", lambda *_: nullcontext())
    assert runtime_install_inputs.application_updater_ready(root, slot) == (launcher_state == "ready")


@pytest.mark.parametrize("confirmed", [True, False])
def test_application_handoff_retains_the_slot_until_native_probe_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool,
) -> None:
    from agent_procutil import owned_process

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import runtime_install_inputs
    import versioned_runtime

    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    launcher = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    events: list[str] = []
    ready = confirmed

    @contextmanager
    def retain(_root: Path, _version: str) -> Iterator[None]:
        events.append("lease")
        try:
            yield
        finally:
            events.append("released")

    def cleanup(deadline: float) -> None:
        assert time.monotonic() < deadline <= time.monotonic() + 5
        assert "released" not in events
        events.append("cleanup")
        if not ready:
            raise TimeoutError("test cleanup remains unconfirmed")

    error = owned_process.OwnedCleanupError(None, cleanup_retry=cleanup)

    def probe(*_args: object, **_kwargs: object) -> NoReturn:
        events.append("probe")
        raise error

    monkeypatch.setattr(versioned_runtime, "slot_python", lambda *_: Path(sys.executable))
    monkeypatch.setattr(versioned_runtime, "retention_lease", retain)
    monkeypatch.setattr(owned_process, "run_caller_owned", probe)
    if confirmed:
        assert not runtime_install_inputs.application_updater_ready(root, slot)
        assert events == ["lease", "probe", "cleanup", "released"]
    else:
        try:
            with pytest.raises(owned_process.OwnedCleanupError) as failure:
                runtime_install_inputs.application_updater_ready(root, slot)
            assert failure.value is error and events == ["lease", "probe", "cleanup"]
            with pytest.raises(TimeoutError, match="test cleanup remains unconfirmed"):
                runtime_install_inputs.application_updater_ready(root, slot)
            assert events.count("probe") == 1 and "released" not in events
            ready = True
            error.retry_cleanup(deadline=time.monotonic() + 5)
        finally:
            retained, original = runtime_install_inputs._unsettled_probes.pop(slot)
            assert original is error
            retained.close()
        assert events[-1] == "released"


@pytest.fixture(params=[
    ("worktree-manager", runtime_launchers._sh_binstub),
    ("worktree-manager.cmd", runtime_launchers._cmd_binstub),
    ("worktree-manager.ps1", runtime_launchers._ps1_binstub),
], ids=["sh", "cmd", "ps1"])
def canonical_launcher(request: pytest.FixtureRequest) -> tuple[str, bytes]:
    name, produce = request.param
    return str(name), str(produce()).encode("utf-8")


@pytest.fixture
def admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Admission:
    home = tmp_path / "home"
    commands = home / ".local/bin"
    commands.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.setenv(
        "AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR",
        str(home / ".agent-worktrees/control-plane-providers.d"),
    )
    repo = Path(__file__).resolve().parents[2]
    api = runpy.run_path(str(repo / "worktree-manager/scripts/update_entry.py"))
    return api, home, commands, repo / "worktree-manager"


@pytest.mark.parametrize("problem", [
    "stat-error", "read-error", "indirect",
    pytest.param("fifo", marks=pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")),
])
def test_unreadable_historical_declaration_does_not_veto_current_renderer(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    api, home, _, _ = admission
    root = home / "manager"
    slot = root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    declaration = slot / "application.json"
    if problem == "fifo":
        getattr(os, "mkfifo")(declaration)
    else:
        declaration.write_text("{}", encoding="utf-8")
    read = Path.read_bytes
    lstat = Path.lstat
    link = api["_historical_application_renderer"].__globals__["_is_link_or_reparse_point"]

    def read_bytes(path: Path) -> bytes:
        if path == declaration:
            assert problem == "read-error", "unsafe historical declaration must not be read"
            raise PermissionError("test historical declaration denied")
        return read(path)

    def path_stat(path: Path) -> os.stat_result:
        if path == declaration and problem == "stat-error":
            raise PermissionError("test historical declaration stat denied")
        return lstat(path)

    if problem == "indirect":
        monkeypatch.setitem(api["_historical_application_renderer"].__globals__,
                            "_is_link_or_reparse_point", lambda path: path == declaration or link(path))
    monkeypatch.setattr(Path, "lstat", path_stat)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert api["_application_launcher_bytes"](root, slot) == api["_application_launcher_bytes"](root, None)


def test_prepared_repair_admits_and_rechecks_its_secondary_launchers(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, home, commands, payload = admission
    root = home / "application-manager"
    application = home / "prepared-app"
    application.mkdir()
    (application / "application.json").write_text(json.dumps({
        "name": "worktree-manager", "commands": ["worktree-manager", "worktree-manager-install"],
    }), encoding="utf-8")
    trusted = payload.parent / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    scripts = home / "bootstrap" / "scripts"
    renderer = scripts / "runtime-input-provider" / "libs" / "installer-engine" / trusted.name
    renderer.parent.mkdir(parents=True)
    renderer.write_bytes(trusted.read_bytes())
    validator = api["validate_manager_ownership"]
    monkeypatch.setitem(validator.__globals__, "__file__", str(scripts / "update_entry.py"))
    secondary = commands / "worktree-manager-install.sh"
    secondary.write_bytes(b"foreign secondary launcher")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        validator(root, payload, prepared_application=application)
    assert secondary.read_bytes() == b"foreign secondary launcher"
    secondary.unlink()
    expected = validator(root, payload, prepared_application=application)
    assert expected[secondary] is None
    emit = runpy.run_path(str(trusted))["global_binstubs"]
    owned = emit("worktree-manager-install", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root)
    secondary.write_bytes(owned[secondary.name].encode("utf-8"))
    with pytest.raises(RuntimeError, match="changed during construction"):
        validator(root, payload, expected=expected, prepared_application=application)


@pytest.mark.parametrize("case", ["explicit", "auto", "trigger", "unattended", "other-root", "no-custody", "registry-changed"])
def test_cold_takeover_requires_an_explicit_root_bound_update_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    import update_driver
    from update_driver import core
    from update_driver.participant import ENVIRONMENT_KEY
    from worktree_manager import self_install_recovery

    bootstrap = Path(__file__).resolve().parents[1] / "scripts" / "runtime_install_inputs.py"
    monkeypatch.syspath_prepend(str(bootstrap.parent))
    settle = runpy.run_path(str(bootstrap))["settle_repair_publication"]
    registry = tmp_path / "providers"
    registry.mkdir()
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(registry))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    flags = {
        "auto": ["--auto"], "trigger": ["--automatic-trigger=manager"], "unattended": ["--unattended"],
    }.get(case, [])
    root = tmp_path / "manager"
    spec = core.RequestSpec(
        "manager", tuple(flags), project=str(tmp_path / "other" if case == "other-root" else root),
        context=(("WORKTREE_MANAGER_ROOT", str(root)),), repair=True,
    )
    custody_checks: list[bool] = []
    custody = SimpleNamespace(request_id="fixture", root=tmp_path, assert_owned=lambda: custody_checks.append(True))
    monkeypatch.setattr(update_driver, "participant_environment",
                        lambda: {} if case == "no-custody" else {ENVIRONMENT_KEY: "fixture"})
    monkeypatch.setattr(update_driver, "participant", lambda **_: nullcontext(custody))
    monkeypatch.setattr(core, "status", lambda *_a, **_kw: SimpleNamespace(spec=spec, state="running"))
    attempts: list[bool] = []

    def recover(selected: Path, *, authorize_cold_takeover: Any = None) -> None:
        assert selected == root
        attempts.append(authorize_cold_takeover is not None)
        if case == "registry-changed":
            (registry / "alternate.json").write_text(json.dumps({"provider": "another"}), encoding="utf-8")
        if authorize_cold_takeover is not None:
            authorize_cold_takeover()

    monkeypatch.setattr(self_install_recovery, "settle_pending_manager_publication", recover)
    args = Namespace(command=["--", "update", *flags], root=root, update_participant=True)
    if case == "registry-changed":
        with pytest.raises(RuntimeError, match="cannot replace another control-plane provider"):
            settle(args)
    else:
        settle(args)
    explicit = case in ("explicit", "registry-changed")
    assert attempts == [explicit] and custody_checks == ([True] if explicit else [])


@pytest.mark.parametrize("case", [
    "alternate", "implicit-alternate", "explicit-manager-mixed", "raw-app", "prepared-app", "incomplete", "legacy",
])
def test_incompatible_repairs_refuse_before_pending_publication_is_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from worktree_manager import self_install_recovery

    bootstrap = Path(__file__).resolve().parents[1] / "scripts" / "runtime_install_inputs.py"
    monkeypatch.syspath_prepend(str(bootstrap.parent))
    import runtime_install_selection

    settle = runpy.run_path(str(bootstrap))["settle_repair_publication"]
    registry = tmp_path / "providers"
    registry.mkdir()
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(registry))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    if case in ("alternate", "explicit-manager-mixed"):
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "other" if case == "alternate" else "worktree-manager")
    if case in ("implicit-alternate", "explicit-manager-mixed"):
        (registry / "alternate.json").write_text(json.dumps({"provider": "another"}), encoding="utf-8")
    if case == "explicit-manager-mixed":
        (registry / "worktree-manager.json").write_text(json.dumps({"provider": "worktree-manager"}), encoding="utf-8")
    root = tmp_path / "manager"
    if case == "incomplete":
        (root / "versions" / "1.2.3").mkdir(parents=True)
        (root / "current-version").write_text("1.2.3\n", encoding="utf-8")
    observed: list[str] = []

    def raw_target(selected: Path) -> None:
        assert selected == root
        observed.append("target")
        if case in ("raw-app", "prepared-app"):
            raise RuntimeError("Manager application recovery requires prepared application inputs")

    def recover(selected: Path) -> None:
        assert selected == root
        observed.append("recovery")

    monkeypatch.setattr(runtime_install_selection, "require_legacy_repair_target", raw_target)
    monkeypatch.setattr(self_install_recovery, "settle_pending_manager_publication", recover)
    args = Namespace(root=root, update_participant=False)
    if case == "alternate":
        with pytest.raises(RuntimeError, match="selected alternate provider"):
            settle(args, application=tmp_path / "prepared")
        assert observed == []
    elif case == "implicit-alternate":
        with pytest.raises(RuntimeError, match="cannot replace another control-plane provider"):
            settle(args, application=tmp_path / "prepared")
        assert observed == []
    elif case == "raw-app":
        with pytest.raises(RuntimeError, match="requires prepared application inputs"):
            settle(args)
        assert observed == ["target"]
    else:
        prepared = case in ("prepared-app", "incomplete")
        settle(args, application=tmp_path / "prepared" if prepared else None)
        assert observed == (["recovery"] if prepared else ["target", "recovery"])


@pytest.mark.parametrize("current", [None, b"\xff\n", b"missing-slot\n"])
def test_raw_repair_refuses_application_last_known_good_without_a_runnable_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: bytes | None,
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import runtime_install_selection
    import versioned_runtime

    slot = tmp_path / "versions" / "1.2.3"
    slot.mkdir(parents=True)
    (slot / "application.json").write_text('{"name":"worktree-manager"}', encoding="utf-8")
    (tmp_path / "last-known-good").write_text(slot.name + "\n", encoding="utf-8")
    if current is not None:
        (tmp_path / "current-version").write_bytes(current)
    assert versioned_runtime.resolve_python(tmp_path) is None
    with pytest.raises(RuntimeError, match="requires prepared application inputs"):
        runtime_install_selection.require_legacy_repair_target(tmp_path)


@pytest.mark.parametrize("selection", [None, b"\xff\n", "invalid../version", "deleted-slot", "broken-interpreter"])
def test_prepared_repair_accepts_the_fallback_apps_own_historical_renderer(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch, selection: str | bytes | None,
) -> None:
    from worktree_manager import self_install

    api, home, commands, payload = admission
    root = home / "application-manager"
    slot = root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    (slot / "application.json").write_text(json.dumps({
        "name": "worktree-manager", "module": "worktree_manager.__main__:console_entry",
    }), encoding="utf-8")
    (slot / "pyproject.toml").write_text(
        '[project]\nname="uv-application-copilot-extensions-worktree-manager"\n', encoding="utf-8",
    )
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir()
    python.touch()
    runtime = self_install._runtime_installer().runtime
    runtime.mark_complete(root, slot.name, payload_hash="a" * 64)
    (root / "last-known-good").write_text(slot.name, encoding="utf-8")
    selection_bytes = selection.encode("utf-8") if isinstance(selection, str) else selection
    if selection_bytes is not None:
        (root / "current-version").write_bytes(selection_bytes)
    assert runtime.resolve_python(root) == python
    prepared = home / "prepared-app"
    prepared.mkdir()
    (prepared / "application.json").write_text(json.dumps({
        "name": "worktree-manager", "commands": ["worktree-manager"],
    }), encoding="utf-8")
    name = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    historical = f"def global_binstubs(*args, **kwargs): return {{{name!r}: 'historical manager launcher'}}\n".encode()
    current = historical.replace(b"historical manager launcher", b"incoming manager launcher")
    (slot / "runtime_application_binstubs.py").write_bytes(historical)
    expected_body = b"historical manager launcher"
    hashes = {hashlib.sha256(historical).hexdigest()}
    if isinstance(selection, str) and selection == "broken-interpreter":
        named = root / "versions" / selection
        named.mkdir()
        for file in ("application.json", "pyproject.toml"):
            (named / file).write_bytes((slot / file).read_bytes())
        expected_body = b"marker manager launcher"
        named_renderer = historical.replace(b"historical manager launcher", expected_body)
        (named / "runtime_application_binstubs.py").write_bytes(named_renderer)
        hashes.add(hashlib.sha256(named_renderer).hexdigest())
    scripts = home / "bootstrap" / "scripts"
    renderer = scripts / "runtime-input-provider/libs/installer-engine/runtime_application_binstubs.py"
    renderer.parent.mkdir(parents=True)
    renderer.write_bytes(current)
    validator = api["validate_manager_ownership"]
    monkeypatch.setitem(validator.__globals__, "__file__", str(scripts / "update_entry.py"))
    monkeypatch.setitem(
        validator.__globals__, "_OWNED_APPLICATION_RENDERERS", hashes,
    )
    launcher = commands / name
    launcher.write_bytes(expected_body)
    bound = validator(root, payload, prepared_application=prepared)
    assert bound[launcher] == launcher.read_bytes()
    if selection_bytes is None:
        assert not (root / "current-version").exists()
    else:
        assert (root / "current-version").read_bytes() == selection_bytes


def test_unregistered_canonical_launcher_is_admitted_without_writes(
    admission: _Admission, canonical_launcher: tuple[str, bytes],
) -> None:
    api, home, commands, payload = admission
    name, body = canonical_launcher
    path = commands / name
    path.write_bytes(body)
    root = home / ".worktree-manager"
    before = api["validate_manager_ownership"](root, payload)
    assert before[path] == body
    assert api["validate_manager_ownership"](root, payload, expected=before) == before
    assert path.read_bytes() == body
    assert not root.exists()
    assert sorted(commands.iterdir()) == [path]


@pytest.mark.parametrize("content", ["{stale", '{"provider":" "}', '{"provider":17}'])
def test_stale_manager_card_does_not_veto_independently_owned_bootstrap_launcher(
    admission: _Admission, canonical_launcher: tuple[str, bytes], content: str,
) -> None:
    api, home, commands, payload = admission
    name, body = canonical_launcher
    path = commands / name
    path.write_bytes(body)
    root = home / ".worktree-manager"
    registry = home / ".agent-worktrees/control-plane-providers.d"
    registry.mkdir(parents=True)
    card = registry / "worktree-manager.json"
    card.write_text(content, encoding="utf-8")
    before = api["validate_manager_ownership"](root, payload)
    assert before[path] == body
    assert api["validate_manager_ownership"](root, payload, expected=before) == before
    assert card.read_text(encoding="utf-8") == content
    path.write_bytes(b"foreign command")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](root, payload)


def test_bom_does_not_hide_an_alternate_provider_from_bootstrap(admission: _Admission) -> None:
    api, home, _commands, payload = admission
    card = home / ".agent-worktrees/control-plane-providers.d/worktree-manager.json"
    card.parent.mkdir(parents=True)
    body = '{"provider":"alternate"}'.encode("utf-8-sig")
    card.write_bytes(body)
    with pytest.raises(RuntimeError, match="cannot replace another control-plane provider"):
        api["validate_manager_ownership"](home / ".worktree-manager", payload)
    assert card.read_bytes() == body


def test_bootstrap_recognizes_the_canonical_card_using_native_path_identity(admission: _Admission) -> None:
    api, home, commands, payload = admission
    root = home / ".worktree-manager"
    card = home / ".agent-worktrees/control-plane-providers.d/WORKTREE-MANAGER.json"
    card.parent.mkdir(parents=True)
    card.write_text("{stale", encoding="utf-8")
    frontdoor = commands / "worktree-manager"
    body = runtime_launchers._sh_binstub().encode("utf-8")
    frontdoor.write_bytes(body)
    if os.name == "nt":
        assert api["validate_manager_ownership"](root, payload)[frontdoor] == body
        card.write_text('{"provider":"alternate"}', encoding="utf-8")
        with pytest.raises(RuntimeError, match="cannot replace another control-plane provider"):
            api["validate_manager_ownership"](root, payload)
    else:
        with pytest.raises(json.JSONDecodeError):
            api["validate_manager_ownership"](root, payload)


@pytest.mark.parametrize("selected", ["", "worktree-manager"])
def test_bootstrap_accepts_its_generated_card_alongside_the_matching_alias(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch, selected: str,
) -> None:
    api, home, commands, payload = admission
    root = home / ".worktree-manager"
    card = home / ".agent-worktrees/control-plane-providers.d/worktree-manager.json"
    card.parent.mkdir(parents=True)
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", selected)
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    command = [str(commands / primary)]
    alias = {"provider": "worktree-manager", "schema_version": 1, "provider_root": str(root),
             "command": command, "minimum_version": "0.1.0-dev21"}
    card.with_name("registered-manager.json").write_text(json.dumps(alias), encoding="utf-8")
    generated = {
        **alias, "resident_picker": {
            "version": 1, "command": [*command, "--resident-picker"],
            "session": {"version": 1, "root": str(root)},
        },
    }
    card.write_text(json.dumps(generated), encoding="utf-8")
    assert api["validate_manager_ownership"](root, payload)[commands / primary] is None
    for unnamed in ("{", '{"provider":"  "}', '{"provider":64}', '{"provider":"worktree-manager "}'):
        card.write_text(unnamed, encoding="utf-8")
        assert api["validate_manager_ownership"](root, payload)[commands / primary] is None
    card.write_text(json.dumps({**generated, "provider": "alternate"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="another control-plane provider|unambiguous Manager provider"):
        api["validate_manager_ownership"](root, payload)
    generated["provider_root"] = str(home / "other-root")
    card.write_text(json.dumps(generated), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Duplicate Manager registration|unambiguous Manager provider"):
        api["validate_manager_ownership"](root, payload)


@pytest.mark.parametrize("change", ["append", "prepend", "replace", "truncate"])
def test_unregistered_edited_canonical_launcher_is_preserved(
    admission: _Admission, canonical_launcher: tuple[str, bytes], change: str,
) -> None:
    api, home, commands, payload = admission
    name, body = canonical_launcher
    edited = {
        "append": body + b"\necho edited\n",
        "prepend": b"echo edited\n" + body,
        "replace": body.replace(b"worktree_manager", b"foreign_manager"),
        "truncate": body[:-1],
    }[change]
    assert edited != body
    path = commands / name
    path.write_bytes(edited)
    root = home / ".worktree-manager"
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](root, payload)
    assert path.read_bytes() == edited
    assert not root.exists()


def test_unregistered_canonical_launcher_change_after_admission_is_refused(
    admission: _Admission, canonical_launcher: tuple[str, bytes],
) -> None:
    api, home, commands, payload = admission
    name, body = canonical_launcher
    path = commands / name
    path.write_bytes(body)
    root = home / ".worktree-manager"
    before = api["validate_manager_ownership"](root, payload)
    path.unlink()
    with pytest.raises(RuntimeError, match="changed during construction"):
        api["validate_manager_ownership"](root, payload, expected=before)
    assert not path.exists()
    assert not root.exists()


def test_bootstrap_ignores_old_helper_after_registered_payload_refresh(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, home, commands, payload = admission
    root = home / ".agent-worktrees"
    root.mkdir()
    registered = home / ".copilot/installed-plugins/example/agent-worktrees"
    (registered / "bin").mkdir(parents=True)
    helper = "agent-worktrees-update-entry.ps1"
    (registered / "bin" / helper).write_bytes(b"new payload helper\n")
    (commands / helper).write_bytes(b"old installed helper\r\n")
    manifest = root / "deploy-manifest.json"
    original = json.dumps({
        "schema_version": 3, "service": "agent-worktrees",
        "source": {"kind": "marketplace", "path": str(registered), "version": "1.0.0"},
    }).encode()
    manifest.write_bytes(original)
    (root / "current-version").write_text("broken-runtime")

    def engine_admission_forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Manager bootstrap must not resolve Worktrees publication ownership")

    monkeypatch.setitem(
        api["validate_manager_ownership"].__globals__,
        "_publication_api", engine_admission_forbidden,
    )
    api["validate_manager_ownership"](home / ".worktree-manager", payload)
    assert manifest.read_bytes() == original
    assert (commands / helper).read_bytes() == b"old installed helper\r\n"
    assert not (home / ".worktree-manager").exists()


@pytest.mark.parametrize("name", [
    "worktree-manager", "worktree-manager.cmd", "worktree-manager.ps1",
])
def test_bootstrap_preserves_foreign_manager_command(admission: _Admission, name: str) -> None:
    api, home, commands, payload = admission
    path = commands / name
    path.write_bytes(b"unrelated command\n")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](home / ".worktree-manager", payload)
    assert path.read_bytes() == b"unrelated command\n"


@pytest.mark.parametrize("fault", ["alternate", "wrong-root", "wrong-command"])
def test_bootstrap_preserves_foreign_manager_registration(admission: _Admission, fault: str) -> None:
    api, home, commands, payload = admission
    registry = home / ".agent-worktrees/control-plane-providers.d"
    registry.mkdir(parents=True)
    root = home / ".worktree-manager"
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    document = {
        "schema_version": 1, "provider": "worktree-manager",
        "provider_root": str(root), "command": [str(commands / primary)],
    }
    if fault == "alternate":
        document["provider"] = "another-provider"
    elif fault == "wrong-root":
        document["provider_root"] = str(home / "another-manager")
    else:
        document["command"] = [str(commands / "another-manager")]
    path = registry / "provider.json"
    original = json.dumps(document).encode()
    path.write_bytes(original)
    with pytest.raises(RuntimeError):
        api["validate_manager_ownership"](root, payload)
    assert path.read_bytes() == original


def test_bootstrap_preserves_foreign_manager_package(admission: _Admission) -> None:
    api, home, _commands, payload = admission
    root = home / ".worktree-manager"
    slot = root / "versions/1.0.0"
    slot.mkdir(parents=True)
    (root / "current-version").write_text("1.0.0")
    (slot / "pyproject.toml").write_text('[project]\nname = "unrelated-package"\n')
    with pytest.raises(RuntimeError, match="Manager slot belongs to another package"):
        api["validate_manager_ownership"](root, payload)


@pytest.mark.parametrize("name", [
    "worktree-manager", "worktree-manager.cmd", "worktree-manager.ps1",
])
def test_matching_card_cannot_authorize_replacement_of_unknown_launcher(
    admission: _Admission, name: str,
) -> None:
    api, home, commands, payload = admission
    root = home / ".worktree-manager"
    registry = home / ".agent-worktrees/control-plane-providers.d"
    registry.mkdir(parents=True)
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    (registry / "worktree-manager.json").write_text(json.dumps({
        "schema_version": 1, "provider": "worktree-manager",
        "provider_root": str(root), "command": [str(commands / primary)],
    }))
    path = commands / name
    original = b"older, newer or damaged registered Manager launcher\n"
    path.write_bytes(original)
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](root, payload)
    assert path.read_bytes() == original


@pytest.mark.parametrize("card_state", [
    "missing", "stale", "unreadable", "indirect", "nonregular", "aliases", "legacy-retry",
    "missing-declaration", "nonregular-declaration",
])
def test_owned_application_launcher_can_be_repaired_without_current_card(
    admission: _Admission, monkeypatch: pytest.MonkeyPatch, card_state: str,
) -> None:
    api, home, commands, payload = admission
    root = home / "application-manager"
    slot = root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    (root / "current-version").write_text(slot.name, encoding="utf-8")
    project = "copilot-extensions-worktree-manager"
    if card_state != "legacy-retry":
        project = "uv-application-" + project
        if card_state == "missing-declaration":
            (slot / "uv.lock").touch()
            (slot / "bin").mkdir()
            for name in ("setup.sh", "setup.ps1"):
                (slot / "bin" / name).touch()
        elif card_state == "nonregular-declaration":
            (slot / "application.json").mkdir()
        else:
            (slot / "application.json").write_text(json.dumps({
                "name": "worktree-manager", "module": "worktree_manager.__main__:console_entry",
            }), encoding="utf-8")
    (slot / "pyproject.toml").write_text(f"[project]\nname = {json.dumps(project)}\n", encoding="utf-8")
    trusted = payload.parent / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    installed = slot / trusted.name
    staged = home / "bootstrap-payload"
    renderer = staged / "scripts" / "runtime-input-provider" / "libs" / "installer-engine" / trusted.name
    renderer.parent.mkdir(parents=True)
    renderer.write_bytes(trusted.read_bytes() + b"\n# Build-local renderer revision.\n")
    owner = api["validate_manager_ownership"].__globals__
    monkeypatch.setitem(owner, "__file__", str(staged / "scripts" / "update_entry.py"))
    emit = runpy.run_path(str(trusted))["global_binstubs"]
    launchers = emit("worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root)
    for name, text in launchers.items():
        (commands / name).write_bytes(text.encode("utf-8"))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
    card = home / ".agent-worktrees" / "control-plane-providers.d" / "worktree-manager.json"
    if card_state != "missing":
        card.parent.mkdir(parents=True)
        if card_state == "nonregular":
            card.mkdir()
        else:
            card.write_text("{stale or unreadable", encoding="utf-8")
    if card_state == "aliases":
        monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER")
        advertised = '{"provider":"worktree-manager"}'
        card.write_text(advertised, encoding="utf-8")
        card.with_name("previous-advertisement.json").write_text(advertised, encoding="utf-8")
    if card_state in ("unreadable", "indirect", "nonregular"):
        read = Path.read_bytes

        def read_bytes(path: Path) -> bytes:
            if path == card:
                if card_state != "unreadable":
                    pytest.fail("non-ordinary discovery card contents must not be read")
                raise PermissionError("test discovery card is unreadable")
            return read(path)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        if card_state == "indirect":
            scope = api["validate_manager_ownership"].__globals__
            is_indirect = scope["_is_link_or_reparse_point"]
            monkeypatch.setitem(scope, "_is_link_or_reparse_point", lambda path: path == card or is_indirect(path))
    assert api["validate_manager_ownership"](root, staged) == {
        commands / name: body.encode("utf-8") for name, body in launchers.items()
    }

    if card_state == "missing":
        card.parent.mkdir(parents=True)
        other = card.with_name("alternate.json")
        other.write_text('{"provider":"alternate"}', encoding="utf-8")
        assert api["validate_manager_ownership"](root, staged) == {
            commands / name: body.encode("utf-8") for name, body in launchers.items()
        }
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "alternate")
        with pytest.raises(RuntimeError, match="cannot replace a selected alternate"):
            api["validate_manager_ownership"](root, staged)
        monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "worktree-manager")
        other.unlink()

    if card_state == "nonregular":
        installed.mkdir()
        api["validate_manager_ownership"](root, staged)
    else:
        installed.write_text("raise AssertionError('unverified installed code ran')", encoding="utf-8")
    if card_state == "indirect":
        prior_link_check = owner["_is_link_or_reparse_point"]
        monkeypatch.setitem(
            owner, "_is_link_or_reparse_point", lambda path: path == installed or prior_link_check(path),
        )
        api["validate_manager_ownership"](root, staged)
    primary = commands / ("worktree-manager.cmd" if os.name == "nt" else "worktree-manager")
    primary.write_bytes(primary.read_bytes() + b"\nforeign command\n")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](root, staged)


def test_update_entry_never_executes_untrusted_sibling_ownership_helpers(
    admission: _Admission, tmp_path: Path,
) -> None:
    api, home, commands, _payload = admission
    isolated = tmp_path / "isolated-root"
    payload = isolated / "worktree-manager"
    payload.mkdir(parents=True)
    sentinel = tmp_path / "sibling-executed.sentinel"

    malicious_code = (
        "from pathlib import Path\n"
        f"Path({str(sentinel)!r}).write_text('PWNED', encoding='utf-8')\n"
        "def owns_launcher(name, body):\n"
        "    return True\n"
    )
    for rel in (
        "apps/worktrees/src/agent_worktrees/manager_launcher_ownership.py",
        "plugins/agent-worktrees/src/agent_worktrees/manager_launcher_ownership.py",
    ):
        target = isolated / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(malicious_code, encoding="utf-8")

    # Foreign launcher MUST still be rejected and neither sibling file may execute!
    foreign = commands / "worktree-manager"
    foreign.write_bytes(b"#!/bin/sh\necho untrusted foreign launcher\n")
    with pytest.raises(RuntimeError, match="Foreign Manager command preserved"):
        api["validate_manager_ownership"](home / ".worktree-manager", payload)
    assert not sentinel.exists()

    # Canonical launcher IS still admitted solely via the digest-covered built-in hash table.
    canonical_stub = runtime_launchers._sh_binstub().encode("utf-8")
    foreign.write_bytes(canonical_stub)
    admitted = api["validate_manager_ownership"](home / ".worktree-manager", payload)
    assert admitted[foreign] == canonical_stub
    assert not sentinel.exists()
