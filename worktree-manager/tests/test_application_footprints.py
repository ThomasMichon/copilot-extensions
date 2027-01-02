"""Manager orchestration uses real slot-local shell boundaries, never Worktrees."""
from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from concurrent.futures import Future, wait
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from worktree_manager import application_footprints as footprints


@pytest.fixture(autouse=True)
def isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def application_set(
    root: Path, rows: list[tuple[str, str, list[str]]],
) -> Path:
    source = root / "footprint"
    source.mkdir()
    (source / "footprint.json").write_text(json.dumps({
        "schema": "copilot-extensions.application-footprint", "version": 1,
        "apps": [
            {"name": name, "version": version, "dependencies": dependencies}
            for name, version, dependencies in rows
        ],
    }), encoding="utf-8")
    for name, version, _dependencies in rows:
        app = source / "apps" / name
        (app / "bin").mkdir(parents=True)
        variable = name.upper().replace("-", "_") + "_ROOT"
        (app / "application.json").write_text(json.dumps({
            "name": name, "commands": [name], "root_environment": variable,
            "construction": {"runtime_version": version},
        }), encoding="utf-8")
        (app / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8",
        )
        (app / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (app / "bin" / "setup.ps1").write_text(
            "$ErrorActionPreference = 'Stop'\n"
            f"$root = $env:{variable}\n"
            "$staging = $args -contains '--stage'\n"
            "$phase = if ($staging) { 'stage' } else { 'activate' }\n"
            f'Add-Content -LiteralPath $env:FOOTPRINT_TEST_LOG -Value "{name}:$phase"\n'
            "if ($staging -and (Test-Path -LiteralPath (Join-Path $root 'fail-stage'))) { exit 7 }\n"
            f"if (-not $staging) {{ Set-Content -LiteralPath (Join-Path $root 'current-version') -Value '{version}' }}\n",
            encoding="utf-8",
        )
        (app / "bin" / "setup.sh").write_text(
            "#!/bin/sh\nset -eu\n"
            f'root="${variable}"\n'
            'phase=activate\nif [ "${1:-}" = "--stage" ]; then phase=stage; fi\n'
            f'printf "%s\\n" "{name}:$phase" >> "$FOOTPRINT_TEST_LOG"\n'
            'if [ "$phase" = stage ] && [ -f "$root/fail-stage" ]; then exit 7; fi\n'
            f'if [ "$phase" = activate ]; then printf "%s\\n" "{version}" > "$root/current-version"; fi\n',
            encoding="utf-8",
        )
    return source


def runtime_version(package_version: str) -> str:
    """The slot name a promoted app of this package version claims."""
    from worktree_manager.self_install import _runtime_installer

    return str(_runtime_installer().runtime_source.runtime_version(package_version, "a" * 40, "c" * 64))


def source_identity(name: str, package_version: str) -> dict[str, object]:
    return {
        "schema": "copilot-extensions.runtime-source", "version": 1, "plugin": name,
        "package_version": package_version, "source_commit": "a" * 40, "source_tree": "b" * 40,
        "assembly_hash": "c" * 64, "runtime_version": runtime_version(package_version),
    }


def source_tree(root: Path, rows: list[tuple[str, str]]) -> Path:
    """A promoted tree's source-form apps/<app>: no application.json, uv.lock or wheels."""
    tree = root / "main"
    for name, version in rows:
        app = tree / "apps" / name
        (app / "bin").mkdir(parents=True)
        (app / "src").mkdir()
        (app / "src" / "example.py").write_text("VALUE = 1\n", encoding="utf-8")
        (app / "runtime-source.json").write_text(
            json.dumps(source_identity(name, version)), encoding="utf-8",
        )
        (app / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8",
        )
        (app / "bin" / "setup.ps1").write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "$phase = if ($args -contains '--stage') { 'stage' } else { 'activate' }\n"
            f'Add-Content -LiteralPath $env:FOOTPRINT_TEST_LOG -Value "{name}:$phase"\n',
            encoding="utf-8",
        )
        (app / "bin" / "setup.sh").write_text(
            "#!/bin/sh\nset -eu\n"
            'phase=activate\nif [ "${1:-}" = "--stage" ]; then phase=stage; fi\n'
            f'printf "%s\\n" "{name}:$phase" >> "$FOOTPRINT_TEST_LOG"\n',
            encoding="utf-8",
        )
    return tree


def opt_in(value: str | None) -> None:
    # The autouse isolate_home fixture points Path.home() into tmp_path.
    selector = Path.home() / ".copilot-extensions" / "install-footprint"
    if value is None:
        selector.unlink(missing_ok=True)
        return
    selector.parent.mkdir(parents=True, exist_ok=True)
    selector.write_bytes(value.encode("utf-8"))


def test_plan_selects_dependency_closure_without_touching_installation(tmp_path: Path) -> None:
    source = application_set(tmp_path, [
        ("consumer", "2.0", ["provider"]), ("unrelated", "1.0", []),
        ("provider", "1.0", []),
    ])
    target = tmp_path / "installed"
    planned = footprints.plan(source, target, selected=("consumer",))
    assert [app.name for app in planned] == ["provider", "consumer"]
    assert planned[1].slot == target / "consumer" / "versions" / "2.0"
    assert not target.exists()


@pytest.mark.parametrize("dependencies", [["missing"], ["consumer"]])
def test_missing_or_cyclic_dependency_refuses_before_copy(
    tmp_path: Path, dependencies: list[str],
) -> None:
    source = application_set(tmp_path, [("consumer", "1.0", dependencies)])
    target = tmp_path / "installed"
    with pytest.raises(ValueError, match="dependency"):
        footprints.plan(source, target)
    assert not target.exists()


@pytest.mark.parametrize("member", [".venv", "state"])
def test_footprint_cannot_copy_runtime_state(tmp_path: Path, member: str) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    (source / "apps" / "example" / member).mkdir()
    with pytest.raises(ValueError, match="prepared environment or runtime state"):
        footprints.plan(source, tmp_path / "installed")


def test_root_environment_conflict_refuses_before_copy(tmp_path: Path) -> None:
    source = application_set(tmp_path, [("consumer", "1.0", ["provider"]), ("provider", "1.0", [])])
    declaration = source / "apps" / "consumer" / "application.json"
    record = json.loads(declaration.read_text(encoding="utf-8"))
    record["root_environment"] = "PROVIDER_ROOT"
    declaration.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="root-environment declarations conflict"):
        footprints.plan(source, tmp_path / "installed")
    assert not (tmp_path / "installed").exists()


def test_shared_root_environment_apps_plan_individually_and_refuse_together(tmp_path: Path) -> None:
    source = application_set(tmp_path, [
        ("worktree-manager", "1.0", []),
        ("agent-dispatch", "1.0", []),
        ("agent-dispatch-service", "1.0", []),
    ])
    for name in ("agent-dispatch", "agent-dispatch-service"):
        declaration = source / "apps" / name / "application.json"
        record = json.loads(declaration.read_text(encoding="utf-8"))
        record["root_environment"] = "AGENT_DISPATCH_INSTALL_DIR"
        declaration.write_text(json.dumps(record), encoding="utf-8")

    assert footprints.inventory(source) == (
        "worktree-manager", "agent-dispatch", "agent-dispatch-service",
    )
    target = tmp_path / "installed"
    only_service = footprints.plan(source, target, selected=("worktree-manager", "agent-dispatch-service"))
    assert [app.name for app in only_service] == ["worktree-manager", "agent-dispatch-service"]

    only_plugin = footprints.plan(source, target, selected=("worktree-manager", "agent-dispatch"))
    assert [app.name for app in only_plugin] == ["worktree-manager", "agent-dispatch"]

    with pytest.raises(ValueError, match="root-environment declarations conflict"):
        footprints.plan(source, target, selected=("agent-dispatch", "agent-dispatch-service"))
    with pytest.raises(ValueError, match="root-environment declarations conflict"):
        footprints.plan(source, target)


def test_shared_command_apps_with_distinct_roots_plan_individually_and_refuse_together(
    tmp_path: Path,
) -> None:
    source = application_set(tmp_path, [
        ("worktree-manager", "1.0", []),
        ("alpha-cli", "1.0", []),
        ("beta-cli", "1.0", []),
    ])
    for name in ("alpha-cli", "beta-cli"):
        declaration = source / "apps" / name / "application.json"
        record = json.loads(declaration.read_text(encoding="utf-8"))
        record["commands"] = [name, "shared-cmd"]
        declaration.write_text(json.dumps(record), encoding="utf-8")

    target = tmp_path / "installed"
    only_alpha = footprints.plan(source, target, selected=("worktree-manager", "alpha-cli"))
    assert [app.name for app in only_alpha] == ["worktree-manager", "alpha-cli"]

    only_beta = footprints.plan(source, target, selected=("worktree-manager", "beta-cli"))
    assert [app.name for app in only_beta] == ["worktree-manager", "beta-cli"]

    with pytest.raises(ValueError, match="application command has multiple owners: shared-cmd"):
        footprints.plan(source, target, selected=("alpha-cli", "beta-cli"))
    with pytest.raises(ValueError, match="application command has multiple owners: shared-cmd"):
        footprints.plan(source, target)


def _pad_declaration(source: Path, name: str, size: int) -> Path:
    declaration = source / "apps" / name / "application.json"
    record = json.loads(declaration.read_text(encoding="utf-8"))
    record["construction"]["wheels"] = []
    base = len(json.dumps(record).encode("utf-8"))
    entry = "w" * 100
    # Each entry adds its quoted string plus a ", " separator, except the first.
    count = -(-(size - base + 2) // (len(entry) + 4)) if size > base else 0
    record["construction"]["wheels"] = [entry] * count
    declaration.write_bytes(json.dumps(record).encode("utf-8"))
    assert declaration.stat().st_size >= size
    return declaration


def test_declaration_bound_accepts_large_wheel_bindings(tmp_path: Path) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    # A frozen engine declaration binding 52 wheels is about 100 KiB.
    _pad_declaration(source, "example", 100 * 1024)
    assert [app.name for app in footprints.plan(source, tmp_path / "installed")] == ["example"]
    declaration = source / "apps" / "example" / "application.json"
    declaration.write_bytes(b" " * (footprints._DECLARATION_LIMIT + 1))
    with pytest.raises(
        ValueError, match=f"application declaration exceeds its {footprints._DECLARATION_LIMIT}-byte bound",
    ):
        footprints.plan(source, tmp_path / "installed")
    declaration.unlink()
    declaration.mkdir()
    with pytest.raises(ValueError, match="application declaration must be a regular file"):
        footprints.plan(source, tmp_path / "installed")


def test_footprint_record_keeps_its_own_bound(tmp_path: Path) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    (source / "footprint.json").write_bytes(b" " * (footprints._FOOTPRINT_LIMIT + 1))
    with pytest.raises(
        ValueError, match=f"application footprint exceeds its {footprints._FOOTPRINT_LIMIT}-byte bound",
    ):
        footprints.plan(source, tmp_path / "installed")


def test_read_bound_holds_when_a_file_grows_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = tmp_path / "application.json"
    record.write_bytes(b" " * 17)
    real_stat = Path.stat

    def stale_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        info = real_stat(self, follow_symlinks=follow_symlinks)
        if self != record or not follow_symlinks:
            return info
        fields = list(info)
        fields[6] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "stat", stale_stat)
    with pytest.raises(
        ValueError, match=r"application declaration exceeds its 16-byte bound \(more than 16 bytes read\)",
    ):
        footprints._read(record, limit=16, label="application declaration")


def test_read_rejects_an_opened_handle_that_is_not_a_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = tmp_path / "application.json"
    record.write_bytes(b"{}")
    real_fstat = os.fstat

    def directory_fstat(fd: int) -> os.stat_result:
        fields = list(real_fstat(fd))
        fields[0] = stat.S_IFDIR | 0o755
        return os.stat_result(fields)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", directory_fstat)
        with pytest.raises(ValueError, match="application declaration must be a regular file"):
            footprints._read(record, limit=16, label="application declaration")


def test_retained_declarations_share_one_footprint_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [("first", "1.0", []), ("second", "1.0", [])])
    size = _pad_declaration(source, "first", 4096).stat().st_size
    _pad_declaration(source, "second", 4096)
    monkeypatch.setattr(footprints, "_FOOTPRINT_DECLARATION_LIMIT", size + 1)
    with pytest.raises(ValueError, match=r"footprint budget \(\d+ bytes retained through second\)"):
        footprints.plan(source, tmp_path / "installed")
    assert not (tmp_path / "installed").exists()


@pytest.mark.parametrize("relative", ["src/example/state/link", "src/example/.venv/link", "state"])
def test_copy_verifies_entries_before_pruning_only_installed_runtime_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str,
) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    application = footprints.plan(source, tmp_path / "installed")[0]
    copied = application.source
    if relative == "state":
        shutil.copytree(application.source, application.slot)
        copied = application.slot
    target = copied / relative
    target.mkdir(parents=True)
    original = Path.lstat
    def indirect(path: Path, *args: object, **kwargs: object) -> object:
        info = original(path)
        if path == target:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=getattr(info, "st_file_attributes", 0) | 0x400,
            )
        return info
    monkeypatch.setattr(Path, "lstat", indirect)
    with pytest.raises(ValueError, match="must not be indirect"):
        footprints._verify_copy(copied, application)


def test_real_setup_stages_entire_closure_before_dependency_ordered_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [
        ("consumer", "2.0", ["provider"]), ("provider", "1.0", []),
    ])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    # Ambient selectors cannot redirect setup into an incumbent installation.
    incumbent = tmp_path / "legacy"
    incumbent.mkdir()
    (incumbent / "current-version").write_text("old\n", encoding="utf-8")
    monkeypatch.setenv("CONSUMER_ROOT", str(incumbent))
    monkeypatch.setenv("PROVIDER_ROOT", str(incumbent))
    planned = footprints.plan(source, tmp_path / "installed")
    consumer = planned[1].source / "bin"
    with (consumer / "setup.ps1").open("a", encoding="utf-8") as script:
        script.write(
            "if (-not $staging) { Set-Content -LiteralPath (Join-Path $root 'provider-root') "
            "-Value $env:PROVIDER_ROOT }\n",
        )
    with (consumer / "setup.sh").open("a", encoding="utf-8") as script:
        script.write(
            'if [ "$phase" = activate ]; then printf "%s\\n" "$PROVIDER_ROOT" > "$root/provider-root"; fi\n',
        )
    footprints.install(planned, stage=False, deadline=time.monotonic() + 60)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "provider:stage", "consumer:stage", "provider:activate", "consumer:activate",
    ]
    assert (planned[1].root / "current-version").read_text(encoding="utf-8").strip() == "2.0"
    assert (incumbent / "current-version").read_text(encoding="utf-8") == "old\n"
    assert (planned[1].root / "provider-root").read_text(encoding="utf-8").strip() == str(planned[0].root)
    assert not (planned[0].root / "state").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_new_application_root_is_private_at_stage_and_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
                 "TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    source = application_set(tmp_path, [("agent-codespaces", "1.0", [])])
    applications = footprints.plan(source, tmp_path / "installed")
    prepared = footprints._preflight(applications)
    installer, _shell = prepared
    observed: list[tuple[bool, int]] = []

    def setup(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        root = options["runtime_root"]
        assert isinstance(root, Path)
        observed.append(("--stage" in command, stat.S_IMODE(root.stat().st_mode)))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(installer.engine, "run_owned", setup)
    before = os.umask(0o002)
    try:
        footprints.install(applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared)
    finally:
        os.umask(before)
    assert observed == [(True, 0o700), (False, 0o700)]


def test_stage_failure_never_activates_any_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [
        ("consumer", "2.0", ["provider"]), ("provider", "1.0", []),
    ])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    planned = footprints.plan(source, tmp_path / "installed")
    planned[1].root.mkdir(parents=True)
    (planned[1].root / "fail-stage").touch()
    with pytest.raises(subprocess.CalledProcessError) as error:
        footprints.install(planned, stage=False, deadline=time.monotonic() + 60)
    assert error.value.returncode == 7
    assert log.read_text(encoding="utf-8").splitlines() == ["provider:stage", "consumer:stage"]
    assert all(not (app.root / "current-version").exists() for app in planned)


def test_real_independent_activation_finishes_after_peer_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    source = application_set(tmp_path, [
        ("bad", "1.0", []), ("good", "1.0", []), ("dependent", "1.0", ["bad"]),
        ("good-child", "1.0", ["good"]),
    ])
    target = tmp_path / "installed"
    planned = footprints.plan(source, target)
    for app in planned:
        entry = app.source / "bin"
        peer = {"good": "BAD_ROOT", "bad": "GOOD_ROOT"}.get(app.name)
        sh, ps = ["set -eu", 'if [ "${1:-}" = --stage ]; then exit 0; fi'], [
            "$ErrorActionPreference = 'Stop'", "if ($args -contains '--stage') { exit 0 }",
        ]
        sh += [f'root="${app.environment}"', 'echo started > "$root/attempted"']
        ps += [f"$root = $env:{app.environment}", "Set-Content (Join-Path $root 'attempted') started"]
        if peer:
            sh += [f'peer="${peer}/attempted"', 'n=0; while [ ! -f "$peer" ] && [ "$n" -lt 100 ]; '
                   'do sleep 0.1; n=$((n+1)); done', 'test -f "$peer" || exit 10']
            ps += [f"$peer = Join-Path $env:{peer} 'attempted'",
                   "for ($n=0; $n -lt 100 -and !(Test-Path $peer); $n++) { Start-Sleep -Milliseconds 100 }",
                   "if (!(Test-Path $peer)) { exit 10 }"]
        if app.name == "bad":
            sh += ["exit 7"]
            ps += ["exit 7"]
        elif app.name == "good-child":
            sh += ['test -f "$GOOD_ROOT/current-version"']
            ps += ["if (!(Test-Path (Join-Path $env:GOOD_ROOT 'current-version'))) { exit 11 }"]
        (entry / "setup.sh").write_text("\n".join([*sh, 'echo 1.0 > "$root/current-version"']), encoding="utf-8")
        (entry / "setup.ps1").write_text("\n".join([*ps, "Set-Content (Join-Path $root 'current-version') '1.0'"]), encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError) as failure:
        footprints.install(planned, stage=False, deadline=time.monotonic() + 90)
    assert failure.value.returncode == 7
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    outcomes = {
        row["application"]: row["outcome"] for row in records
        if row.get("phase") == "activate" and "application" in row
    }
    assert outcomes == {
        "bad": "callback-failed", "good": "succeeded", "dependent": "blocked", "good-child": "succeeded",
    }
    assert records[-1] == {"state": "partial-failure", "phase": "activate", "applications": outcomes}
    assert not (target / "dependent/attempted").exists()
    assert (target / "good-child/current-version").read_text(encoding="utf-8").strip() == "1.0"


def test_unconfirmed_child_stops_new_admissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import application_install_phase as phase

    planned = footprints.plan(application_set(tmp_path, [
        ("first", "1.0", []), ("other", "1.0", []),
    ]), tmp_path / "installed")
    monkeypatch.setattr(phase, "_MAX_IN_FLIGHT", 1)
    caller = threading.current_thread()
    attempts: list[str] = []
    lost = RuntimeError("child settlement unconfirmed")

    def prepare(app: footprints.Application) -> Callable[[], subprocess.CompletedProcess[str]]:
        assert threading.current_thread() is caller
        attempts.append(app.name)

        def invoke() -> subprocess.CompletedProcess[str]:
            raise lost

        return invoke

    with pytest.raises(RuntimeError) as failure:
        phase.run_phase(planned, "activate", prepare)
    assert failure.value is lost and attempts == ["first"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "state": "interrupted", "phase": "activate",
        "applications": {"first": "unconfirmed", "other": "not-attempted"},
    }


def test_unconfirmed_peer_after_wait_snapshot_closes_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import application_install_phase as phase

    apps = footprints.plan(application_set(tmp_path, [
        ("ready", "1.0", []), ("lost", "1.0", []), ("later", "1.0", ["ready"]),
    ]), tmp_path / "installed")
    monkeypatch.setattr(phase, "_MAX_IN_FLIGHT", 2)
    release = threading.Event()
    prepared: list[str] = []
    lost = RuntimeError("unconfirmed")

    def prepare(app: footprints.Application) -> Callable[[], subprocess.CompletedProcess[str]]:
        prepared.append(app.name)

        def callback() -> subprocess.CompletedProcess[str]:
            if app.name == "lost":
                assert release.wait(5)
                raise lost
            return subprocess.CompletedProcess(app.name, 0, stdout="", stderr="")

        return callback

    def snapshot(
        running: dict[Future[subprocess.CompletedProcess[str]], footprints.Application], *, return_when: str,
    ) -> tuple[set[Future[subprocess.CompletedProcess[str]]], set[Future[subprocess.CompletedProcess[str]]]]:
        done, pending = wait(running, return_when=return_when, timeout=5)
        if not release.is_set():
            assert {running[job].name for job in done} == {"ready"}
            release.set()
            assert next(iter(pending)).exception(timeout=5) is lost
        return done, pending

    monkeypatch.setattr(phase, "wait", snapshot)
    with pytest.raises(RuntimeError) as failure:
        phase.run_phase(apps, "activate", prepare)
    assert failure.value is lost and prepared == ["ready", "lost"]


def test_unterminated_child_output_does_not_consume_failure_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import application_install_phase as phase

    apps = footprints.plan(application_set(tmp_path, [("bad", "1.0", [])]), tmp_path / "installed")
    def fail() -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(7, "setup", output="progress", stderr="detail")

    with pytest.raises(subprocess.CalledProcessError):
        phase.run_phase(apps, "activate", lambda _: fail)
    output = capsys.readouterr()
    lines = output.out.splitlines()
    assert lines[-2] == "progress" and json.loads(lines[-1])["state"] == "partial-failure"
    assert output.err == "detail\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell -File path handling")
def test_extended_install_root_runs_slot_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [("example", "2.0", [])])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    root = Path("\\\\?\\" + str(tmp_path.resolve()).removeprefix("\\\\?\\")) / "installed"
    planned = footprints.plan(source, root)
    assert str(planned[0].slot).startswith("\\\\?\\")
    footprints.install(planned, stage=False, deadline=time.monotonic() + 30)
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage", "example:activate"]


def test_repeated_staging_preserves_active_selection_and_disposable_slot_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [("example", "2.0", [])])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    planned = footprints.plan(source, tmp_path / "installed")
    planned[0].root.mkdir(parents=True)
    marker = planned[0].root / "current-version"
    marker.write_text("1.0\n", encoding="utf-8")
    footprints.install(planned, stage=True, deadline=time.monotonic() + 30)
    state = planned[0].slot / "state"
    state.mkdir()
    (state / "temporary.db").write_bytes(b"discardable")
    footprints.install(planned, stage=True, deadline=time.monotonic() + 30)
    assert marker.read_text(encoding="utf-8") == "1.0\n"
    assert (state / "temporary.db").read_bytes() == b"discardable"
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage", "example:stage"]


@pytest.mark.parametrize("fail_setup", [False, True])
def test_candidates_remain_retained_through_setup_and_release_on_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_setup: bool,
) -> None:
    import update_driver

    monkeypatch.setenv("UPDATE_DRIVER_WITNESS", "ambient-control")
    monkeypatch.setattr(
        update_driver, "participant_environment", lambda: {"UPDATE_DRIVER_WITNESS": "scoped-control"},
    )
    source = application_set(tmp_path, [
        ("consumer", "2.0", ["provider"]), ("provider", "1.0", []),
    ])
    applications = footprints.plan(source, tmp_path / "installed")
    prepared = footprints._preflight(applications)
    installer, _shell = prepared
    calls = []
    def setup(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        for application in applications:
            with installer.runtime._cleanup_lease(application.root, application.version) as removable:
                assert not removable
        current = next(app for app in applications if app.root == options["runtime_root"])
        assert options["cwd"] == (Path(current.slot.anchor) if os.name == "nt" else current.slot)
        if os.name == "nt":
            assert command[3] == str(current.slot / "bin" / "setup.ps1")
        assert options["runtime_root"] == current.root
        assert options["runtime_version"] == current.version
        assert options["runtime_path"] == Path(installer.runtime.__file__)
        environment = options["env"]
        assert isinstance(environment, dict)
        assert environment["UPDATE_DRIVER_WITNESS"] == "scoped-control"
        if os.name != "nt":
            descriptor = options["construction_fd"]
            assert isinstance(descriptor, int)
            os.fstat(descriptor)
        calls.append(command)
        if fail_setup:
            raise subprocess.CalledProcessError(7, command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
    monkeypatch.setattr(installer.engine, "run_owned", setup)
    if fail_setup:
        with pytest.raises(subprocess.CalledProcessError):
            footprints.install(applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared)
    else:
        footprints.install(applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared)
    assert len(calls) == (1 if fail_setup else 4)
    for application in applications:
        with installer.runtime._cleanup_lease(application.root, application.version) as removable:
            assert removable


def test_activation_environment_reaches_only_its_own_applications_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FOOTPRINT_TEST_KNOB", raising=False)
    source = application_set(tmp_path, [
        ("consumer", "2.0", ["provider"]), ("provider", "1.0", []),
    ])
    applications = footprints.plan(source, tmp_path / "installed")
    prepared = footprints._preflight(applications)
    installer, _shell = prepared
    seen: dict[tuple[str, bool], str | None] = {}

    def setup(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        current = next(app for app in applications if app.root == options["runtime_root"])
        environment = options["env"]
        assert isinstance(environment, dict)
        seen[(current.name, "--stage" in command)] = environment.get("FOOTPRINT_TEST_KNOB")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(installer.engine, "run_owned", setup)
    footprints.install(
        applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared,
        activation={"provider": {"FOOTPRINT_TEST_KNOB": "1"}},
    )

    assert seen == {
        ("consumer", True): None, ("provider", True): None,
        ("consumer", False): None, ("provider", False): "1",
    }
    assert "FOOTPRINT_TEST_KNOB" not in os.environ


def test_installed_root_bindings_reach_every_setup_over_the_ambient_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROVIDER_ROOT", str(tmp_path / "legacy"))
    source = application_set(tmp_path, [("consumer", "2.0", [])])
    applications = footprints.plan(source, tmp_path / "installed")
    prepared = footprints._preflight(applications)
    installer, _shell = prepared
    seen: dict[bool, object] = {}

    def setup(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        environment = options["env"]
        assert isinstance(environment, dict)
        seen["--stage" in command] = environment.get("PROVIDER_ROOT")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(installer.engine, "run_owned", setup)
    provider = tmp_path / "installed" / "provider"
    footprints.install(
        applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared,
        installed_roots={"PROVIDER_ROOT": provider},
    )
    assert seen == {True: str(provider), False: str(provider)}
    with pytest.raises(ValueError, match="overlaps"):
        footprints.install(
            applications, stage=False, deadline=time.monotonic() + 30, prepared=prepared,
            installed_roots={"CONSUMER_ROOT": provider},
        )


@pytest.mark.parametrize("binding", ["lower_ROOT=x", "PROVIDER_ROOT=", "PROVIDER_ROOT=elsewhere/provider"])
def test_cli_root_binding_must_name_an_installed_application_root(tmp_path: Path, binding: str) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    with pytest.raises(SystemExit) as raised:
        footprints.main([str(source), "--apps-root", str(tmp_path / "installed"), "--root-binding", binding])
    assert raised.value.code == 2


def test_cli_plan_never_submits_or_loads_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import update_driver
    from worktree_manager import engine_client

    source = application_set(tmp_path, [("example", "1.0", [])])
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("planning reached an effectful or Worktrees boundary")
    monkeypatch.setattr(update_driver, "run_explicit", forbidden)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", forbidden)
    assert footprints.main([str(source), "--apps-root", str(tmp_path / "installed")]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "planned"
    assert not (tmp_path / "installed").exists()


def test_apply_uses_existing_finite_driver_not_a_worktrees_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver
    from worktree_manager import engine_client

    source = application_set(tmp_path, [("example", "1.0", [])])
    seen: list[tuple[update_driver.RequestSpec, update_driver.TrustedRunner]] = []
    def explicit(
        spec: update_driver.RequestSpec, *, runner: update_driver.TrustedRunner,
    ) -> SimpleNamespace:
        seen.append((spec, runner))
        return SimpleNamespace(id="fixture-request")
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Manager reached the Worktrees installer")
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "run_explicit", explicit)
    monkeypatch.setattr(update_driver, "wait", lambda *_args, **_kwargs: SimpleNamespace(
        state="completed", exit_code=7,
    ))
    monkeypatch.setattr(engine_client, "run_engine_passthrough", forbidden)
    assert footprints.main([
        str(source), "--apps-root", str(tmp_path / "installed"), "--apply",
    ]) == 7
    spec, _runner = seen[0]
    assert spec.backend == "manager-application-footprints"
    assert spec.source.startswith("footprint:")
    assert "--apply" in spec.argv
    assert not (tmp_path / "installed").exists()


@pytest.mark.parametrize("rejected_input", ["source", "versions", "slot", "trailing-dot", "unreadable"])
def test_rejected_input_does_not_fence_a_corrected_request_on_the_same_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected_input: str,
) -> None:
    import update_driver

    source = application_set(tmp_path, [("example", "1.0", [])])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    if rejected_input in {"source", "unreadable"}:
        rejected = source / "apps" / "example" / "src" / "example" / "state" / "linked"
        rejected.mkdir(parents=True)
    elif rejected_input == "versions":
        rejected = target / "example" / "versions"
        rejected.mkdir(parents=True)
    elif rejected_input == "slot":
        rejected = target / "example" / "versions" / "1.0"
        shutil.copytree(source / "apps" / "example", rejected)
    else:
        rejected = None
    declarations = [source / "footprint.json", source / "apps" / "example" / "application.json"]
    originals = [path.read_bytes() for path in declarations]
    if rejected_input == "trailing-dot":
        for path in declarations:
            path.write_bytes(path.read_bytes().replace(b'"1.0"', b'"1.0."'))
    before = sorted(path.relative_to(target) for path in target.rglob("*")) if target.exists() else None
    original = Path.lstat
    def indirect(path: Path, *args: object, **kwargs: object) -> object:
        info = original(path)
        if path == rejected and rejected_input != "unreadable":
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=getattr(info, "st_file_attributes", 0) | 0x400,
            )
        return info
    arguments = [str(source), "--apps-root", str(target), "--apply", "--stage"]
    scandir = os.scandir
    def readable(path: str | os.PathLike[str]) -> object:
        if Path(path) == rejected:
            raise PermissionError("fixture source directory is unreadable")
        return scandir(path)
    with monkeypatch.context() as rejection:
        rejection.setattr(Path, "lstat", indirect)
        if rejected_input == "unreadable":
            rejection.setattr(os, "scandir", readable)
        assert footprints.main(arguments) == 1
    after = sorted(path.relative_to(target) for path in target.rglob("*")) if target.exists() else None
    assert after == before
    assert not (update_driver.default_root() / "queue.sqlite3").exists()
    assert not log.exists()
    for path, content in zip(declarations, originals):
        path.write_bytes(content)
    assert footprints.main(arguments) == 0
    requests = update_driver.status()
    assert isinstance(requests, tuple)
    assert len(requests) == 1
    assert requests[0].state == "completed" and requests[0].exit_code == 0
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]


def test_main_reports_non_ascii_output_on_a_legacy_codepage_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A redirected Windows stream defaults to the ANSI codepage; relayed setup
    # output such as a check mark must not escape as UnicodeEncodeError.
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    def relayed(*_args: object, **_kwargs: object) -> None:
        raise ValueError("\u2713 core install complete.")

    monkeypatch.setattr(footprints, "plan", relayed)
    assert footprints.main([str(tmp_path / "footprint"), "--apps-root", str(tmp_path / "apps")]) == 1
    stderr.flush()
    assert "\u2713 core install complete.".encode() in stderr.buffer.getvalue()


@pytest.mark.parametrize("entry,fail_stage", [("console", False), ("console", True), ("module", False)])
def test_real_cli_driver_and_slot_setup_complete_without_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, fail_stage: bool,
) -> None:
    import update_driver
    from agent_procutil.owned_process import run_installation_owned

    source = application_set(tmp_path, [("example", "1.0", [])])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    if fail_stage:
        (target / "example").mkdir(parents=True)
        (target / "example" / "fail-stage").touch()
    command = Path(sys.executable).parent / (
        "worktree-manager-install.exe" if os.name == "nt" else "worktree-manager-install"
    )
    invocation = [str(command)] if entry == "console" else [
        sys.executable, "-I", "-B", "-m", "worktree_manager.application_footprints",
    ]
    result = run_installation_owned([
        *invocation, str(source), "--apps-root", str(target),
        "--apply", "--stage", "--timeout", "45",
    ], timeout=50, max_stdout_bytes=65536, max_stderr_bytes=65536)
    expected = 7 if fail_stage else 0
    assert result.returncode == expected, (result.stdout, result.stderr)
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    assert not (target / "example" / "current-version").exists()
    requests = update_driver.status()
    assert isinstance(requests, tuple)
    assert requests[-1].spec.backend == "manager-application-footprints"
    assert requests[-1].state == "completed" and requests[-1].exit_code == expected


def test_real_cli_source_stage_gates_the_parent_and_child_reruns_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver
    from agent_procutil.owned_process import run_installation_owned

    tree = source_tree(tmp_path, [("example", "1.0.0")])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    command = [
        sys.executable, "-I", "-B", "-m", "worktree_manager.application_footprints",
        str(tree), "--source", "--apps-root", str(target), "--apply", "--stage", "--timeout", "45",
    ]
    opt_in("legacy")
    refused = run_installation_owned(command, timeout=50, max_stdout_bytes=65536, max_stderr_bytes=65536)
    assert refused.returncode == 1 and "footprint" in refused.stderr
    assert not target.exists() and not log.exists()
    opt_in("new")
    result = run_installation_owned(command, timeout=50, max_stdout_bytes=65536, max_stderr_bytes=65536)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    requests = update_driver.status()
    assert isinstance(requests, tuple)
    assert requests[-1].spec.backend == "manager-application-footprints"
    assert requests[-1].state == "completed" and requests[-1].exit_code == 0


def test_source_plan_reads_each_published_app_and_never_orders_dependencies(tmp_path: Path) -> None:
    tree = source_tree(tmp_path, [("beta", "2.0.0+local"), ("alpha", "1.0.0")])
    target = tmp_path / "installed"
    planned = footprints.plan_source(tree, target)
    assert [(app.name, app.version, app.prepared) for app in planned] == [
        ("alpha", runtime_version("1.0.0"), False), ("beta", runtime_version("2.0.0+local"), False),
    ]
    assert planned[1].slot == target / "beta" / "versions" / runtime_version("2.0.0+local")
    assert [app.name for app in footprints.plan_source(tree, target, selected=("beta",))] == ["beta"]
    with pytest.raises(ValueError, match="absent"):
        footprints.plan_source(tree, target, selected=("gamma",))
    assert not target.exists()


@pytest.mark.parametrize("fault", [
    {"plugin": "other"}, {"schema": "other"}, {"version": 2}, {"runtime_version": "1.0.0."},
    {"runtime_version": "1.0.0+source.other"}, {"package_version": "9.9.9"},
    {"source_commit": "d" * 40}, {"assembly_hash": "d" * 64}, {"source_tree": "b"},
    {"source_commit": None}, {"extra": True},
    "setup", "state", "missing-field", "project-version", "stray-file",
])
def test_source_plan_refuses_an_unqualified_app_before_copy(
    tmp_path: Path, fault: dict[str, object] | str,
) -> None:
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    app = tree / "apps" / "example"
    declaration = app / "runtime-source.json"
    record = json.loads(declaration.read_text(encoding="utf-8"))
    if fault == "setup":
        (app / "bin" / "setup.sh").unlink()
    elif fault == "state":
        (app / ".venv").mkdir()
    elif fault == "missing-field":
        del record["assembly_hash"]
        declaration.write_text(json.dumps(record), encoding="utf-8")
    elif fault == "stray-file":
        (tree / "apps" / "README.md").write_text("not an application\n", encoding="utf-8")
    elif fault == "project-version":
        (app / "pyproject.toml").write_text('[project]\nname = "example"\nversion = "1.0.1"\n', encoding="utf-8")
    else:
        assert isinstance(fault, dict)
        declaration.write_text(json.dumps({**record, **fault}), encoding="utf-8")
    target = tmp_path / "installed"
    with pytest.raises(ValueError):
        footprints.plan_source(tree, target)
    assert not target.exists()


def test_source_plan_names_the_runtime_source_declaration_when_it_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    declaration = tree / "apps" / "example" / "runtime-source.json"
    monkeypatch.setattr(footprints, "_DECLARATION_LIMIT", declaration.stat().st_size - 1)
    with pytest.raises(ValueError, match="runtime source declaration exceeds its"):
        footprints.plan_source(tree, tmp_path / "installed")


@pytest.mark.parametrize("selector", [None, "legacy\n", "unknown"])
def test_source_install_requires_the_new_footprint_opt_in(
    tmp_path: Path, selector: str | None, capsys: pytest.CaptureFixture[str],
) -> None:
    opt_in(selector)
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    target = tmp_path / "installed"
    assert footprints.main([str(tree), "--source", "--apps-root", str(target)]) == 1
    error = capsys.readouterr().err
    assert "footprint" in error
    if selector == "unknown":
        assert "found b'unknown'" in error
    assert not target.exists()
    opt_in("new\n")
    assert footprints.main([str(tree), "--source", "--apps-root", str(target)]) == 0
    assert json.loads(capsys.readouterr().out)["applications"] == ["example"]


@pytest.mark.parametrize(("selector", "expected"), [
    (None, "legacy"), ("legacy", "legacy"), ("legacy\r\n", "legacy"), ("new", "new"), ("new\n", "new"),
])
def test_install_footprint_reads_the_selector_with_legacy_as_the_default(
    selector: str | None, expected: str,
) -> None:
    opt_in(selector)
    assert footprints.install_footprint() == expected


@pytest.mark.parametrize("selector", ["", "NEW", "new ", "newer", "legacy extra", "0123456789"])
def test_install_footprint_refuses_a_malformed_selector(selector: str) -> None:
    opt_in(selector)
    with pytest.raises(ValueError, match="install footprint selector"):
        footprints.install_footprint()


def test_source_install_is_stage_only(tmp_path: Path) -> None:
    opt_in("new")
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    with pytest.raises(SystemExit) as refused:
        footprints.main([str(tree), "--source", "--apply", "--apps-root", str(tmp_path / "installed")])
    assert refused.value.code == 2
    planned = footprints.plan_source(tree, tmp_path / "installed")
    with pytest.raises(ValueError, match="can only be staged"):
        footprints.install(planned, stage=False, deadline=time.monotonic() + 60)
    assert not (tmp_path / "installed").exists()


def test_source_apps_stage_through_their_own_frontdoor_without_a_root_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    opt_in("new")
    tree = source_tree(tmp_path, [("alpha", "1.0.0"), ("beta", "2.0.0")])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    arguments = [str(tree), "--source", "--apps-root", str(target), "--apply", "--stage", "--app", "beta"]
    for repeat in (1, 2):
        assert footprints.main(arguments) == 0
        assert log.read_text(encoding="utf-8").splitlines() == ["beta:stage"] * repeat
    slot = target / "beta" / "versions" / runtime_version("2.0.0")
    assert (slot / "runtime-source.json").is_file() and (slot / "bin" / "setup.ps1").is_file()
    assert not (target / "alpha").exists()
    assert not (slot / "uv.lock").exists()


def test_source_restaging_refuses_a_retained_slot_missing_an_incoming_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    opt_in("new")
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    planned = footprints.plan_source(tree, target)
    footprints.install(planned, stage=True, deadline=time.monotonic() + 60)
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    retained = planned[0].slot / "src" / "example.py"
    retained.unlink()
    with pytest.raises(ValueError, match="incomplete"):
        footprints.install(planned, stage=True, deadline=time.monotonic() + 60)
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    assert not retained.exists()


def test_source_restaging_with_a_missing_retained_input_does_not_fence_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    opt_in("new")
    tree = source_tree(tmp_path, [("example", "1.0.0")])
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    arguments = [str(tree), "--source", "--apps-root", str(target), "--apply", "--stage"]
    assert footprints.main(arguments) == 0
    retained = footprints.plan_source(tree, target)[0].slot / "src" / "example.py"
    content = retained.read_bytes()
    retained.unlink()
    submitted = update_driver.status()
    assert isinstance(submitted, tuple)
    assert footprints.main(arguments) == 1
    assert update_driver.status() == submitted
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    retained.write_bytes(content)
    assert footprints.main(arguments) == 0
    requests = update_driver.status()
    assert isinstance(requests, tuple) and len(requests) == len(submitted) + 1
    assert requests[-1].state == "completed" and requests[-1].exit_code == 0
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"] * 2


def test_install_clamps_uv_cache_and_neutralizes_no_cache_and_link_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = application_set(tmp_path, [("example", "1.0", [])])
    target = tmp_path / "installed"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(tmp_path / "setup-events"))
    planned = footprints.plan(source, target)
    observed_env: list[dict[str, str]] = []
    installer, shell = footprints._preflight(planned)
    real_run_owned = installer.engine.run_owned

    def capture_run_owned(command: list[str], **kwargs: object) -> object:
        raw_env = kwargs["env"]
        assert isinstance(raw_env, dict)
        observed_env.append(dict(raw_env))
        return real_run_owned(command, **kwargs)

    monkeypatch.setattr(installer.engine, "run_owned", capture_run_owned)
    monkeypatch.setenv("UV_NO_CACHE", "1")
    monkeypatch.setenv("UV_LINK_MODE", "copy")
    if os.name == "nt":
        slot_drive = os.path.splitdrive(str(planned[0].slot.resolve()))[0].upper()
        other_drive = "Q:" if slot_drive != "Q:" else "Z:"
        monkeypatch.setenv("UV_CACHE_DIR", f"{other_drive}\\.tools\\uv-cache")
    else:
        monkeypatch.setenv("UV_CACHE_DIR", "   ")

    footprints.install(planned, stage=True, deadline=time.monotonic() + 60, prepared=(installer, shell))
    assert len(observed_env) == 1
    env = observed_env[0]
    assert env["UV_NO_CACHE"] == "0"
    assert "UV_LINK_MODE" not in env
    expected_cache = str(planned[0].root / "cache" / "uv")
    assert os.path.normcase(env["UV_CACHE_DIR"]) == os.path.normcase(expected_cache)


def test_activate_orders_agent_vault_after_agent_worktrees_without_expanding_standalone_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager.application_install_phase import run_phase

    # Prepared portfolio contains both apps with empty footprint.json dependencies:
    # selecting agent-vault alone must NOT silently pull agent-worktrees into plan().
    source = application_set(tmp_path, [
        ("agent-vault", "0.6.6", []),
        ("agent-worktrees", "1.48.2", []),
    ])
    target = tmp_path / "installed"
    vault_only = footprints.plan(source, target, selected=("agent-vault",))
    assert [app.name for app in vault_only] == ["agent-vault"]

    # When both are in the batch, activate MUST finish agent-worktrees before starting agent-vault,
    # even when agent-vault precedes agent-worktrees alphabetically.
    both = footprints.plan(source, target)
    assert [app.name for app in both] == ["agent-vault", "agent-worktrees"]
    worktrees_done = threading.Event()
    events: list[str] = []

    def prepare_activate(app: footprints.Application) -> Callable[[], subprocess.CompletedProcess[str]]:
        def _cb() -> subprocess.CompletedProcess[str]:
            if app.name == "agent-worktrees":
                time.sleep(0.05)
                events.append("agent-worktrees:activate")
                worktrees_done.set()
            else:
                assert worktrees_done.is_set(), "agent-vault started activating before agent-worktrees finished"
                events.append("agent-vault:activate")
            return subprocess.CompletedProcess([app.name], 0, "", "")
        return _cb

    run_phase(both, "activate", prepare_activate)
    assert events == ["agent-worktrees:activate", "agent-vault:activate"]

    # If agent-worktrees fails activate, agent-vault reports blocked instead of racing.
    vault_called = False

    def prepare_fail(app: footprints.Application) -> Callable[[], subprocess.CompletedProcess[str]]:
        def _cb() -> subprocess.CompletedProcess[str]:
            nonlocal vault_called
            if app.name == "agent-worktrees":
                raise subprocess.CalledProcessError(1, ["agent-worktrees"])
            vault_called = True
            return subprocess.CompletedProcess([app.name], 0, "", "")
        return _cb

    capsys.readouterr()
    with pytest.raises(subprocess.CalledProcessError):
        run_phase(both, "activate", prepare_fail)
    assert not vault_called
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    vault_report = next(item for item in lines if item.get("application") == "agent-vault")
    assert vault_report["outcome"] == "blocked"
    assert vault_report["dependencies"] == ["agent-worktrees"]

    # During stage, both apps remain unblocked and can stage concurrently.
    both_entered = threading.Barrier(2, timeout=5.0)

    def prepare_stage(app: footprints.Application) -> Callable[[], subprocess.CompletedProcess[str]]:
        def _cb() -> subprocess.CompletedProcess[str]:
            both_entered.wait()
            return subprocess.CompletedProcess([app.name], 0, "", "")
        return _cb

    run_phase(both, "stage", prepare_stage)




def test_an_admitted_setup_exiting_75_is_an_ordinary_failure_not_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import update_driver

    source = application_set(tmp_path, [("example", "1.0", [])])
    for script in ("setup.ps1", "setup.sh"):
        path = source / "apps" / "example" / "bin" / script
        path.write_text(path.read_text(encoding="utf-8").replace("exit 7", "exit 75"), encoding="utf-8")
    log = tmp_path / "setup-events"
    monkeypatch.setenv("FOOTPRINT_TEST_LOG", str(log))
    target = tmp_path / "installed"
    (target / "example").mkdir(parents=True)
    (target / "example" / "fail-stage").touch()
    assert footprints.main([str(source), "--apps-root", str(target), "--apply", "--stage"]) == 1
    assert log.read_text(encoding="utf-8").splitlines() == ["example:stage"]
    requests = update_driver.status()
    assert isinstance(requests, tuple) and requests[-1].state == "completed"


def test_install_publishes_source_snapshots_in_parallel_and_cleans_up_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from typing import Any
    from worktree_manager import application_install_phase as phase_mod

    def _make_app(name: str) -> footprints.Application:
        src = tmp_path / "src" / name
        (src / "bin").mkdir(parents=True)
        (src / "bin" / "setup.ps1").write_text("", encoding="utf-8")
        (src / "bin" / "setup.sh").write_text("", encoding="utf-8")
        decl = json.dumps({"name": name}).encode("utf-8")
        (src / "application.json").write_bytes(decl)
        return footprints.Application(
            name, "1.0.0", src, tmp_path / "apps" / name, f"{name.upper()}_ROOT", decl, (), prepared=True,
        )

    app_a, app_b = _make_app("app-a"), _make_app("app-b")
    barrier = threading.Barrier(2, timeout=5.0)
    released: list[str] = []
    lock = threading.Lock()
    fail_second = {"enabled": False}

    class _FakeConstruction:
        @staticmethod
        def publish_source_snapshot(_src: Path, _parent: Path, _ver: str, **_kw: Any) -> None:
            barrier.wait()
            if fail_second["enabled"] and _src.name == "app-b":
                raise RuntimeError("injected snapshot failure")

    class _FakeRuntime:
        __file__ = str(tmp_path / "rt.py")

        @staticmethod
        def _runtime_component(_name: str) -> Any:
            return _FakeConstruction

        @staticmethod
        @contextmanager
        def construction_lease(*_a: Any, **_kw: Any) -> Any:
            yield

        @staticmethod
        @contextmanager
        def retention_custody(root: Path, *_a: Any, **_kw: Any) -> Any:
            try:
                yield root, f"fd-{root.name}"
            finally:
                with lock:
                    released.append(root.name)

    fake_installer: Any = SimpleNamespace(runtime=_FakeRuntime(), engine=SimpleNamespace())
    monkeypatch.setattr(footprints, "_verify_copy", lambda *_a, **_kw: set())
    monkeypatch.setattr(phase_mod, "run_phase", lambda *_a, **_kw: None)

    footprints.install((app_a, app_b), stage=True, deadline=time.monotonic() + 30.0, prepared=(fake_installer, "pwsh"))
    assert sorted(released) == ["app-a", "app-b"]

    released.clear()
    barrier.reset()
    fail_second["enabled"] = True
    with pytest.raises(RuntimeError, match="injected snapshot failure"):
        footprints.install((app_a, app_b), stage=True, deadline=time.monotonic() + 30.0, prepared=(fake_installer, "pwsh"))
    assert released == ["app-a"]

    # Interrupted wait (Ctrl+C during fut.result()) must drain and close untransferred stacks.
    released.clear()
    barrier.reset()
    fail_second["enabled"] = False
    real_result = Future.result
    interrupted = {"fired": False}

    def _interrupt_first(self: Future[Any], timeout: float | None = None) -> Any:
        if timeout is None and not interrupted["fired"]:
            interrupted["fired"] = True
            raise KeyboardInterrupt("simulated ctrl-c")
        return real_result(self, timeout=timeout)

    monkeypatch.setattr(Future, "result", _interrupt_first)
    with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
        footprints.install((app_a, app_b), stage=True, deadline=time.monotonic() + 30.0, prepared=(fake_installer, "pwsh"))
    assert sorted(released) == ["app-a", "app-b"]
