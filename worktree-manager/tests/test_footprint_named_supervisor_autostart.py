"""Isolated migration and systemd observations for a transferred named supervisor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeAlias

import pytest
from _footprint_migration_fixtures import isolate_home, run, write
from test_footprint_migration_receivers import DISPATCH, FakeFootprints, World, dispatch_profile

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_registration_backends as backends
from worktree_manager import footprint_migration_registrations as registrations
from worktree_manager import footprint_named_supervisor_autostart as named
from worktree_manager import footprint_named_supervisor_publication as publication
from worktree_manager.footprint_posix_autostart import _selected_unit

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd registration")


class Systemd:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.units = home / ".config" / "systemd" / "user"
        self.wants = self.units / "default.target.wants"
        self.calls: list[list[str]] = []
        self.dropins: dict[str, str] = {}
        self.failure: str | None = None
        self.fail_next_reload = False

    def __call__(self, argv: Sequence[str]) -> tuple[int, str]:
        self.calls.append(list(argv))
        if argv[0] == "is-active":
            return 3, "inactive\n" * (len(argv) - 1)
        if argv[0] == "daemon-reload":
            if self.fail_next_reload and self.selected("alpha").is_file():
                self.fail_next_reload = False
                return 1, "injected selected publication reload failure"
            return 0, ""
        assert argv[0] == "show", argv
        name = argv[-1]
        fragment = self.units / name
        state = "enabled" if (self.wants / name).is_symlink() else "disabled"
        loaded = "loaded" if fragment.is_file() else "not-found"
        if fragment.is_symlink():
            loaded = state = "masked"
        elif loaded == "not-found":
            state = ""
        if name == self.failure and loaded == "loaded":
            state = "disabled"
        return 0, (
            f"Id={name}\nLoadState={loaded}\nUnitFileState={state}\n"
            f"FragmentPath={fragment if loaded == 'loaded' else ''}\n"
            f"NeedDaemonReload=no\nDropInPaths={self.dropins.get(name, '')}\n"
        )

    def legacy(self, profile: str, *, enabled: bool = True) -> Path:
        root = self.home / ".agent-dispatch"
        config = write(
            root / "supervisors" / f"{profile}.env", "AGENT_DISPATCH_SUPERVISE_LABELS=work\n",
        )
        name = f"agent-dispatch-supervisor-{profile}.service"
        fragment = write(self.units / name, (
            "[Unit]\n"
            "Description=agent-dispatch -- embody spawn supervisor "
            "(labeled queued tasks -> host embody autopilots)\n"
            "After=network.target agent-dispatch.service\n"
            "StartLimitIntervalSec=120\nStartLimitBurst=5\n"
            "[Service]\nType=simple\n"
            f"Environment=PATH={self.home}/.local/bin:{self.home}/.bun/bin:"
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            f"Environment=AGENT_DISPATCH_INSTALL_DIR={root}\n"
            f"Environment=AGENT_DISPATCH_SUPERVISOR_ENV_FILE={config}\n"
            f"EnvironmentFile=-{config}\nEnvironment=PYTHONUTF8=1\n"
            f"ExecStart={root}/supervise-service.sh --systemd-unit {name}\n"
            f"Restart=on-failure\nRestartSec=10\nWorkingDirectory={root}\n"
            "[Install]\nWantedBy=default.target\n"
        ))
        if enabled:
            self.wants.mkdir(exist_ok=True)
            (self.wants / name).symlink_to(f"../{name}")
        return fragment

    def selected(self, profile: str) -> Path:
        root = self.home / ".copilot-extensions" / "apps" / "agent-dispatch"
        base = _selected_unit("agent-dispatch-supervisor", root).removesuffix(".service")
        return self.units / f"{base}-{profile}.service"


_Migration: TypeAlias = Callable[..., dict[str, Any]]
_Setup: TypeAlias = tuple[Path, Systemd, list[str], Callable[[_Migration], dict[str, Any]]]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Setup:
    home = isolate_home(tmp_path, monkeypatch)
    dispatch_profile(home)
    systemd = Systemd(home)
    world = World(home)
    world.start("agent-dispatch", "legacy")
    footprints = FakeFootprints(home, DISPATCH)
    backend = backends.SystemdBackend(systemd.units, systemctl=systemd)
    rendered: list[str] = []

    def fake_child(
        argv: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        assert argv[:-1] == [
            str(home / ".local" / "bin" / "agent-dispatch"),
            "__source-systemd-supervisor", "render", "--",
        ]
        assert env["AGENT_DISPATCH_INSTALL_DIR"] == str(cwd)
        rendered.append(argv[-1])
        if argv[-1] in {"older-payload", "disabled-older-payload"}:
            return subprocess.CompletedProcess(argv, 2, b"", b"unsupported command")
        return subprocess.CompletedProcess(argv, 0, (
            f"{named._MARKER}[Service]\nWorkingDirectory={cwd}\n"
            f"ExecStart={argv[0]} {argv[1]} run -- {argv[-1]}\n"
            "[Install]\nWantedBy=default.target\n"
        ).encode(), b"")

    monkeypatch.setattr(named, "run_caller_owned", fake_child)

    def execute(verb: _Migration) -> dict[str, Any]:
        steps = world.steps(footprints)
        steps.registrations = backend
        return run(verb, home, steps, enumerator=world.enumerate)

    return home, systemd, rendered, execute


@pytest.mark.parametrize("profile", ["alpha", "-alpha"])
def test_apply_rollback_and_reapply_transfer_exact_hold_without_native_start(
    setup: _Setup, profile: str,
) -> None:
    home, sd, rendered, execute = setup
    legacy = sd.legacy(profile)
    sd.legacy("opt-out", enabled=False)
    selected = sd.selected(profile)
    link = sd.wants / selected.name
    old_link = sd.wants / legacy.name

    reply = execute(migration.apply)
    assert reply["outcome"] == "applied", reply
    assert link.resolve(strict=True) == selected
    assert not old_link.exists()
    assert not sd.selected("opt-out").exists()
    assert rendered == [profile]
    preimage = selected.stat().st_ino

    reply = execute(migration.rollback)
    assert reply["outcome"] == "rolled-back", reply
    assert old_link.resolve(strict=True) == legacy
    assert not link.exists()
    assert selected.is_file()
    assert f"systemd-unit:{selected.name}" in registrations.read_ledger(home)

    reply = execute(migration.apply)
    assert reply["outcome"] == "applied", reply
    assert link.resolve(strict=True) == selected and selected.stat().st_ino == preimage
    assert not old_link.exists()
    assert {argv[0] for argv in sd.calls} == {"is-active", "daemon-reload", "show"}


@pytest.mark.parametrize("operator_state", ["masked", "disabled", "marked-disabled", "drop-in"])
def test_selected_operator_unit_is_never_replaced_or_enabled(
    setup: _Setup, operator_state: str,
) -> None:
    _, sd, rendered, execute = setup
    profile = "disabled-older-payload" if operator_state == "marked-disabled" else "alpha"
    sd.legacy(profile)
    selected = sd.selected(profile)
    if operator_state == "masked":
        selected.symlink_to("/dev/null")
    elif operator_state in {"disabled", "marked-disabled"}:
        marker = named._MARKER if operator_state == "marked-disabled" else ""
        write(selected, marker + "[Service]\nExecStart=/bin/false\n")
    else:
        sd.dropins[selected.name] = str(selected) + ".d/override.conf"

    reply = execute(migration.apply)
    assert reply["outcome"] == "applied", reply
    assert rendered == []
    assert not os.path.lexists(sd.wants / selected.name)
    if operator_state == "masked":
        assert os.readlink(selected) == "/dev/null"
    elif operator_state in {"disabled", "marked-disabled"}:
        assert selected.read_text() == marker + "[Service]\nExecStart=/bin/false\n"
    else:
        assert not selected.exists()


def test_unconfirmed_native_publication_restores_legacy_on_unswitch(setup: _Setup) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    selected = sd.selected("alpha")
    sd.failure = selected.name
    reply = execute(migration.apply)
    assert reply["outcome"] == "failed", reply
    assert migration.read_selector(home) == "legacy"
    assert (sd.wants / legacy.name).resolve(strict=True) == legacy
    assert not os.path.lexists(sd.wants / selected.name)
    assert {argv[0] for argv in sd.calls} == {"is-active", "daemon-reload", "show"}


def test_failed_reload_rolls_back_exact_publication_before_restoring_legacy(setup: _Setup) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    selected = sd.selected("alpha")
    record = publication.journal_path(home, selected.name)
    sd.fail_next_reload = True
    assert execute(migration.apply)["outcome"] == "failed"
    assert migration.read_selector(home) == "legacy"
    assert (sd.wants / legacy.name).resolve(strict=True) == legacy
    assert not os.path.lexists(sd.wants / selected.name)
    assert not selected.exists() and not record.exists()
    assert execute(migration.apply)["outcome"] == "applied"


@pytest.mark.parametrize("when", ["renderer", "after-enable"])
def test_changed_profile_prevents_boot_registration_commit(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    home, sd, _, execute = setup
    sd.legacy("alpha")
    selected = sd.selected("alpha")
    link = sd.wants / selected.name
    root = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    profile = root / "supervisors" / "alpha.env"
    replacement = "AGENT_DISPATCH_SUPERVISE_LABELS=operator-edit\n"
    if when == "renderer":
        render = named._render

        def change_during_render(home: Path, root: Path, name: str) -> bytes:
            body = render(home, root, name)
            profile.write_text(replacement)
            return body

        monkeypatch.setattr(named, "_render", change_during_render)
    else:
        check_effective = named._check_effective

        def change_after_enable(*args: Any, **kwargs: Any) -> None:
            check_effective(*args, **kwargs)
            assert link.is_symlink()
            profile.write_text(replacement)

        monkeypatch.setattr(named, "_check_effective", change_after_enable)
    reply = execute(migration.apply)
    assert reply["outcome"] == "failed"
    assert "held legacy profile snapshot" in str(reply)
    assert not os.path.lexists(link) and not selected.exists()
    assert not publication.journal_path(home, selected.name).exists()


@pytest.mark.parametrize("when", ["renderer", "after-enable", "resume"])
def test_legacy_reenable_during_publication_rolls_back_only_selected_registration(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    selected = sd.selected("alpha")
    old_link, new_link = sd.wants / legacy.name, sd.wants / selected.name
    descriptor: list[int] = []

    def interrupt_before_render(*args: Any) -> bytes:
        raise _Interrupted()

    with monkeypatch.context() as interrupted, pytest.raises(_Interrupted):
        interrupted.setattr(named, "_render", interrupt_before_render)
        execute(migration.apply)
    held = registrations.read_ledger(home)[f"{backends.SYSTEMD_UNIT}:{legacy.name}"]
    backend = backends.SystemdBackend(sd.units, systemctl=sd)

    def reenable() -> None:
        assert not old_link.is_symlink()
        old_link.symlink_to(f"../{legacy.name}")
        flags = getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor.append(os.open(old_link, flags))

    def interrupt_after_link(source: Path, destination: Path) -> None:
        original_move(source, destination)
        if destination == new_link:
            raise _Interrupted()

    original_move = publication.move_no_replace
    if when == "renderer":
        render = named._render

        def reenable_during_render(home: Path, root: Path, name: str) -> bytes:
            body = render(home, root, name)
            reenable()
            return body

        monkeypatch.setattr(named, "_render", reenable_during_render)
    elif when == "after-enable":
        check_effective = named._check_effective

        def reenable_after_publication(*args: Any, **kwargs: Any) -> None:
            check_effective(*args, **kwargs)
            assert new_link.is_symlink()
            reenable()

        monkeypatch.setattr(named, "_check_effective", reenable_after_publication)
    try:
        if when == "resume":
            with monkeypatch.context() as interrupted, pytest.raises(_Interrupted):
                interrupted.setattr(publication, "move_no_replace", interrupt_after_link)
                named.reconcile(home, backend=backend, migration_id=held["heldBy"])
            assert new_link.is_symlink()
            reenable()
        reply = named.reconcile(home, backend=backend, migration_id=held["heldBy"])
        assert reply["profiles"][0]["status"] == "unqualified"
        assert "held legacy boot registration changed" in str(reply["errors"])
        assert not new_link.is_symlink() and not selected.exists()
        assert not publication.journal_path(home, selected.name).exists()
        assert len(descriptor) == 1
        assert os.path.samestat(old_link.lstat(), os.fstat(descriptor[0]))
    finally:
        for fd in descriptor:
            os.close(fd)


def test_enable_link_failure_does_not_strand_the_owned_unit(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    selected = sd.selected("alpha")
    link = sd.wants / selected.name
    move = publication.move_no_replace

    def fail_selected(source: Path, target: Path) -> None:
        if target == link:
            assert selected.is_file()
            assert source.is_symlink()
            raise OSError("injected failure publishing the selected enablement link")
        move(source, target)

    with monkeypatch.context() as injected:
        injected.setattr(publication, "move_no_replace", fail_selected)
        reply = execute(migration.apply)
    assert reply["outcome"] == "failed", reply
    assert migration.read_selector(home) == "legacy"
    assert (sd.wants / legacy.name).resolve(strict=True) == legacy
    assert not selected.exists()

    reply = execute(migration.apply)
    assert reply["outcome"] == "applied", reply
    assert link.resolve(strict=True) == selected
    assert not (sd.wants / legacy.name).exists()


class _Interrupted(BaseException):
    pass


@pytest.mark.parametrize(
    "interruption", ["before-link", "after-link", "rollback", "operator-disable", "profile-change"],
)
def test_new_receiver_reconciles_only_its_durable_publication(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    home, sd, _, _ = setup
    sd.legacy("alpha")
    target = sd.selected("alpha")
    link = sd.wants / target.name
    backend = backends.SystemdBackend(sd.units, systemctl=sd)
    held = {"heldBy": "incoming", "name": "agent-dispatch-supervisor-alpha.service"}
    body = (named._MARKER + "[Service]\nExecStart=/bin/true\n").encode()
    tx = publication.Publication(home, target, link, body, held, lambda: None)
    move = publication.move_no_replace
    unlink = Path.unlink
    expected_profile = "a" * 64

    def validate_profile(witness: str | None) -> None:
        if witness != expected_profile:
            raise ValueError("profile changed since publication was staged")

    def run() -> str:
        return named._publish(
            home, backend, target.name, body, named._show(backend, target.name),
            held, lambda: None, profile_digest=expected_profile,
            validate_profile=validate_profile,
        )

    def interrupt_move(source: Path, destination: Path) -> None:
        if destination != link:
            move(source, destination)
        elif interruption == "before-link":
            raise _Interrupted()
        elif interruption == "rollback":
            raise OSError("injected link failure")
        else:
            move(source, destination)
            raise _Interrupted()

    def interrupt_rollback(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == target:
            assert tx.rolling_back()
            raise _Interrupted()
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as injected, pytest.raises(_Interrupted):
        injected.setattr(publication, "move_no_replace", interrupt_move)
        if interruption == "rollback":
            injected.setattr(Path, "unlink", interrupt_rollback)
        run()
    assert tx.pending() and target.is_file()
    if interruption == "operator-disable":
        link.unlink()
        with pytest.raises(ValueError, match="operator change"):
            run()
        assert tx.pending() and not link.is_symlink() and target.read_bytes() == body
    elif interruption == "profile-change":
        expected_profile = "b" * 64
        with pytest.raises(ValueError, match="profile changed since publication was staged"):
            run()
        assert not tx.pending() and not target.exists() and not link.is_symlink()
    else:
        assert run() == "enabled"
        assert link.resolve(strict=True) == target and not tx.pending()
    assert {call[0] for call in sd.calls} <= {"daemon-reload", "show"}


@pytest.mark.parametrize("operator_disable", [False, True])
def test_link_publication_survives_actual_rollback_and_reapply(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, operator_disable: bool,
) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    target = sd.selected("alpha")
    link = sd.wants / target.name
    record = publication.journal_path(home, target.name)
    move = publication.move_no_replace

    def interrupt_after_move(source: Path, destination: Path) -> None:
        move(source, destination)
        if destination == link:
            raise _Interrupted()

    with monkeypatch.context() as injected, pytest.raises(_Interrupted):
        injected.setattr(publication, "move_no_replace", interrupt_after_move)
        execute(migration.apply)
    assert migration.read_selector(home) == "new"
    assert record.is_file() and link.resolve(strict=True) == target
    descriptor = os.open(link, getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        original_link = os.fstat(descriptor)
        if operator_disable:
            link.unlink()
        reply = execute(migration.rollback)
        assert reply["outcome"] == "rolled-back", reply
        assert not link.is_symlink() and (sd.wants / legacy.name).is_symlink()
        ledger = registrations.read_ledger(home)
        selected_key = f"systemd-unit:{target.name}"
        assert (selected_key in ledger) is not operator_disable
        assert record.exists() is operator_disable
        reply = execute(migration.apply)
        if operator_disable:
            assert reply["outcome"] == "failed", reply
            assert not link.is_symlink() and record.is_file()
        else:
            assert reply["outcome"] == "applied", reply
            assert not os.path.samestat(original_link, link.lstat())
            assert link.resolve(strict=True) == target and not record.exists()
    finally:
        os.close(descriptor)


def test_rollback_handoff_resumes_interrupted_visible_rollback(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, sd, _, execute = setup
    legacy = sd.legacy("alpha")
    target = sd.selected("alpha")
    link = sd.wants / target.name
    record = publication.journal_path(home, target.name)
    unlink = Path.unlink
    sd.fail_next_reload = True

    def interrupt_first_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == link and record.exists():
            assert '"phase": "rolling-back"' in record.read_text()
            raise _Interrupted()
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as injected, pytest.raises(_Interrupted):
        injected.setattr(Path, "unlink", interrupt_first_unlink)
        execute(migration.apply)
    assert migration.read_selector(home) == "new"
    assert link.resolve(strict=True) == target and record.is_file()
    assert execute(migration.rollback)["outcome"] == "rolled-back"
    assert not link.is_symlink() and not target.exists() and not record.exists()
    assert (sd.wants / legacy.name).resolve(strict=True) == legacy
    assert execute(migration.apply)["outcome"] == "applied"
    assert link.resolve(strict=True) == target and not record.exists()


@pytest.mark.parametrize("handoff", [False, True])
def test_visible_witnessless_journal_is_rolled_back_before_qualification(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, handoff: bool,
) -> None:
    home, sd, rendered, execute = setup
    legacy = sd.legacy("alpha")
    target = sd.selected("alpha")
    link = sd.wants / target.name
    record = publication.journal_path(home, target.name)
    original_move = publication.move_no_replace

    def interrupt(source: Path, destination: Path) -> None:
        original_move(source, destination)
        if destination == link:
            raise _Interrupted()

    with monkeypatch.context() as injected, pytest.raises(_Interrupted):
        injected.setattr(publication, "move_no_replace", interrupt)
        execute(migration.apply)
    journal = json.loads(record.read_text())
    assert journal.pop("profileDigest")
    record.write_text(json.dumps(journal))
    for root in (home / ".agent-dispatch", home / ".copilot-extensions" / "apps" / "agent-dispatch"):
        (root / "supervisors" / "alpha.env").write_text("AGENT_DISPATCH_SUPERVISE_LABELS=edited\n")

    backend = backends.SystemdBackend(sd.units, systemctl=sd)
    with target.open("rb") as prior:
        if handoff:
            named.finalize_visible_before_registration_handoff(home, backend)
            assert not link.is_symlink() and not target.exists() and rendered == ["alpha"]
        else:
            held = registrations.read_ledger(home)[f"{backends.SYSTEMD_UNIT}:{legacy.name}"]
            report = named.reconcile(home, backend=backend, migration_id=held["heldBy"])
            assert report["errors"] == [] and report["profiles"][0]["status"] == "enabled"
            assert link.resolve(strict=True) == target and rendered == ["alpha", "alpha"]
            assert not os.path.samestat(os.fstat(prior.fileno()), target.stat())
    assert not record.exists()


def test_old_selected_dispatch_payload_cannot_claim_new_registration_support(
    setup: _Setup,
) -> None:
    home, sd, rendered, execute = setup
    legacy = sd.legacy("older-payload")
    selected = sd.selected("older-payload")
    reply = execute(migration.apply)
    assert reply["outcome"] == "failed", reply
    assert migration.read_selector(home) == "legacy"
    assert rendered == ["older-payload"]
    assert (sd.wants / legacy.name).resolve(strict=True) == legacy
    assert not selected.exists()


def test_foreign_enabled_selected_unit_does_not_invoke_old_payload_renderer(setup: _Setup) -> None:
    _, sd, rendered, execute = setup
    sd.legacy("older-payload")
    selected = sd.selected("older-payload")
    write(selected, "[Service]\nExecStart=/bin/false\n")
    link = sd.wants / selected.name
    link.symlink_to(f"../{selected.name}")
    reply = execute(migration.apply)
    assert reply["outcome"] == "applied", reply
    assert rendered == [] and link.resolve(strict=True) == selected
    assert selected.read_text() == "[Service]\nExecStart=/bin/false\n"
