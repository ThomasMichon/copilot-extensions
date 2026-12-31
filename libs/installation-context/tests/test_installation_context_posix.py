"""Python and dependency-light POSIX installation-context parity tests."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeAlias, TypedDict, cast

import pytest
from powershell_test_host import PowerShellTestHost

if TYPE_CHECKING:
    import installation_context as context


class _Clock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float, /) -> None: ...


class _InstallationAPI(Protocol):
    InstallationContextError: type[context.InstallationContextError]
    _DirectoryLock: type[context._DirectoryLock]

    def main(self, argv: Sequence[str] | None = None) -> int: ...

    def _path_is_fully_qualified(
        self, value: str | os.PathLike[str], *, platform: str | None = None,
    ) -> bool: ...

    def _pid_is_live(self, pid: int) -> bool: ...

    def _openprocess_denied_means_live(self, last_error: int) -> bool: ...

    def normalize_source(
        self, descriptor: Mapping[str, object],
        base_directory: str | os.PathLike[str] | None = None, *,
        from_receipt: bool = False,
    ) -> context.NormalizedSource: ...

    def source_identity(
        self, source: context.NormalizedSource, readable_name: str,
    ) -> dict[str, object]: ...


# The production module's standard-library import is not a typed re-export.
class _InstallationModule(_InstallationAPI, Protocol):
    @property
    def time(self) -> _Clock: ...


class _NormalizedVector(TypedDict):
    kind: str
    canonical: str
    ref: str


class _SourceVector(TypedDict):
    name: str
    descriptor: dict[str, str | None]
    marketplaceKey: str
    normalized: _NormalizedVector
    record: str
    sha256: str
    marketplaceId: str


if TYPE_CHECKING:
    _module_contract: _InstallationAPI = context
    _clock_contract: _Clock = time


LIB = Path(__file__).resolve().parents[1]
PYTHON_SCRIPT = LIB / "installation_context.py"
POSIX_SCRIPT = LIB / "installation-context.sh"
FIXTURES = LIB / "fixtures" / "source-identities.json"
POWERSHELL_TEST_HOST = Path(__file__).with_name("powershell-test-host.ps1")
POWERSHELL_HOSTS = tuple(
    dict.fromkeys(
        host
        for host in (shutil.which("pwsh"), shutil.which("powershell"))
        if host is not None
    )
)
POWERSHELL = POWERSHELL_HOSTS[0] if POWERSHELL_HOSTS else None
POWERSHELL_COMMAND = (
    (
        str(POWERSHELL),
        "-NoProfile",
        "-NoLogo",
        "-NonInteractive",
        "-File",
        str(LIB / "installation-context.ps1"),
    )
    if POWERSHELL is not None
    else None
)


def _find_supported_bash() -> str | None:
    if os.name == "nt":
        return None
    command = shutil.which("bash")
    if command is None:
        return None
    version = subprocess.run(
        [
            command,
            "--noprofile",
            "--norc",
            "-c",
            'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"',
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=5,
    )
    if version.returncode != 0:
        return None
    try:
        major, minor = (int(part) for part in version.stdout.split(".", 1))
    except ValueError:
        return None
    return command if (major, minor) >= (4, 4) else None


BASH = _find_supported_bash()
RUNNERS = (
    ("python", (sys.executable, str(PYTHON_SCRIPT))),
    *((("posix", (BASH, str(POSIX_SCRIPT))),) if BASH else ()),
)
PYTHON_COMMAND = RUNNERS[0][1]
LOCK_HOST = socket.gethostname().split(".", 1)[0].casefold()
_POWERSHELL_HOST: PowerShellTestHost | None = None
_PYTHON_RUNNER_MODULE: _InstallationModule | None = None


@pytest.fixture(scope="module", autouse=True)
def _bounded_powershell_host() -> Iterator[None]:
    yield
    global _POWERSHELL_HOST
    if _POWERSHELL_HOST is not None:
        _POWERSHELL_HOST.close()
        _POWERSHELL_HOST = None


EXHAUSTIVE_ADAPTERS = (
    os.environ.get("INSTALLATION_CONTEXT_EXHAUSTIVE_ADAPTERS") == "1"
)
POWERSHELL_VECTOR_HOSTS = (
    POWERSHELL_HOSTS if EXHAUSTIVE_ADAPTERS else POWERSHELL_HOSTS[:1]
)
ADAPTER_VECTOR_NAMES = {
    "github",
    "git-url-with-username",
    "percent-encoded-git-url",
    "git-zero-padded-default-port",
    "opaque-escapes",
    "git-expanded-ipv6",
    "git-backslash",
    "git-dot-segments",
    "git-fragment-host-injection",
    "null-ref",
}


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        (r"C:\absolute\install.json", True),
        (r"\\server\share\install.json", True),
        (r"C:relative\install.json", False),
        (r"\relative\install.json", False),
        (r"relative\install.json", False),
    ),
)
def test_python_windows_path_qualification(value: str, expected: bool) -> None:
    module = _load_python_module()
    assert module._path_is_fully_qualified(value, platform="nt") is expected


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics are required")
@pytest.mark.parametrize(
    "context",
    (r"C:relative\install.json", r"\relative\install.json"),
)
def test_python_validate_rejects_rooted_but_not_fully_qualified_context(
    tmp_path: Path,
    context: str,
) -> None:
    result = _run(
        PYTHON_COMMAND,
        "validate",
        "--context",
        context,
        "--durable-home",
        tmp_path,
        check=False,
    )
    assert result.returncode != 0
    assert "receipt pointer must be absolute" in result.stderr.lower()


def _load_python_module() -> _InstallationModule:
    spec = importlib.util.spec_from_file_location("installation_context", PYTHON_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    assert module.time is time
    return cast(_InstallationModule, module)


def _run_python_in_process(
    arguments: tuple[str, ...],
    environment: dict[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    global _PYTHON_RUNNER_MODULE
    if _PYTHON_RUNNER_MODULE is None:
        _PYTHON_RUNNER_MODULE = _load_python_module()
    tracked_names = {
        "COPILOT_EXTENSIONS_CONTEXT",
        "COPILOT_PLUGIN_ROOT",
        *(environment or {}),
    }
    original_environment = {name: os.environ.get(name) for name in tracked_names}
    for name in tracked_names:
        os.environ.pop(name, None)
    if environment:
        os.environ.update(environment)
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                returncode = int(_PYTHON_RUNNER_MODULE.main(arguments))
            except SystemExit as error:
                returncode = int(error.code or 0)
            except Exception:
                traceback.print_exc()
                returncode = 1
    finally:
        for name, value in original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    return subprocess.CompletedProcess(
        [*PYTHON_COMMAND, *arguments],
        returncode,
        stdout.getvalue(),
        stderr.getvalue(),
    )


def _is_powershell_installation_context_command(command: tuple[str, ...]) -> bool:
    if POWERSHELL is None or "-File" not in command:
        return False
    script_index = command.index("-File") + 1
    return (
        script_index < len(command)
        and Path(command[0]).resolve() == Path(POWERSHELL).resolve()
        and Path(command[script_index]).resolve()
        == (LIB / "installation-context.ps1").resolve()
    )


def _vectors() -> list[_SourceVector]:
    return cast(list[_SourceVector], json.loads(FIXTURES.read_text(encoding="utf-8"))["vectors"])


def _adapter_vectors() -> list[_SourceVector]:
    if EXHAUSTIVE_ADAPTERS:
        return _vectors()
    return [
        vector
        for vector in _vectors()
        if str(vector["name"]) in ADAPTER_VECTOR_NAMES
    ]


def _run(
    command: tuple[str, ...],
    *arguments: object,
    env: dict[str, str] | None = None,
    check: bool = True,
    direct: bool = False,
) -> subprocess.CompletedProcess[str]:
    process_env = os.environ.copy()
    process_env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    process_env.pop("COPILOT_PLUGIN_ROOT", None)
    if env:
        process_env.update(env)
    string_arguments = tuple(str(argument) for argument in arguments)
    if not direct and command == PYTHON_COMMAND:
        result = _run_python_in_process(string_arguments, env)
    elif not direct and _is_powershell_installation_context_command(command):
        global _POWERSHELL_HOST
        if _POWERSHELL_HOST is None:
            assert POWERSHELL is not None
            _POWERSHELL_HOST = PowerShellTestHost(
                str(POWERSHELL),
                POWERSHELL_TEST_HOST,
                LIB / "installation-context.ps1",
            )
        result = _POWERSHELL_HOST.run(string_arguments, env)
    else:
        result = subprocess.run(
            [*command, *string_arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=process_env,
            check=False,
            timeout=30,
        )
    if check and result.returncode:
        raise AssertionError(
            f"{command[0]} failed ({result.returncode}):\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _settings(path: Path, key: str, descriptor: dict[str, str]) -> None:
    _write_json(path, {"extraKnownMarketplaces": {key: {"source": descriptor}}})


def _installed_layout(
    tmp_path: Path,
    descriptor: dict[str, str] | None = None,
) -> tuple[Path, Path, Path]:
    copilot_home = tmp_path / "copilot"
    payload = copilot_home / "installed-plugins" / "example" / "agent-example"
    payload.mkdir(parents=True)
    durable = tmp_path / "durable"
    if descriptor is not None:
        _settings(copilot_home / "settings.json", "example", descriptor)
    return copilot_home, payload, durable


def _receipt_layout(tmp_path: Path) -> dict[str, Path | str]:
    vector = _vectors()[0]
    normalized = vector["normalized"]
    assert isinstance(normalized, dict)
    marketplace_id = str(vector["marketplaceId"])
    plugin_id = "agent-example"
    durable = tmp_path / "durable"
    cell = durable / "marketplaces" / marketplace_id
    plugin_root = cell / "plugins" / plugin_id
    payload = tmp_path / "payload"
    payload.mkdir()
    plugin_root.mkdir(parents=True)
    namespace = cell / "namespace.json"
    install = plugin_root / "install.json"
    _write_json(
        namespace,
        {
            "schema": "copilot-extensions.marketplace-namespace",
            "version": 1,
            "marketplaceId": marketplace_id,
            "source": {
                "kind": normalized["kind"],
                "canonical": normalized["canonical"],
                "ref": normalized["ref"],
                "fingerprint": f"sha256:{vector['sha256']}",
            },
            "locators": [],
            "generation": 1,
            "state": "active",
        },
    )
    _write_json(
        install,
        {
            "schema": "copilot-extensions.plugin-installation",
            "version": 1,
            "marketplaceId": marketplace_id,
            "pluginId": plugin_id,
            "pluginRoot": str(plugin_root.resolve()),
            "namespaceReceipt": str(namespace.resolve()),
            "payload": {
                "root": str(payload.resolve()),
                "version": "1.0.0",
                "origin": "explicit",
            },
            "roots": {
                "versions": "versions",
                "snapshots": "snapshots",
                "state": "state",
                "run": "run",
                "logs": "logs",
                "cache": "cache",
                "launchers": "launchers",
            },
            "generation": 2,
            "state": "active",
        },
    )
    return {
        "marketplace_id": marketplace_id,
        "plugin_id": plugin_id,
        "durable": durable,
        "cell": cell,
        "plugin_root": plugin_root,
        "payload": payload,
        "namespace": namespace,
        "install": install,
    }


def _stamp_arguments(
    tmp_path: Path,
    *,
    expected_namespace_generation: int = 0,
    expected_install_generation: int = 0,
) -> tuple[list[object], dict[str, Path | str]]:
    vector = _vectors()[0]
    payload = tmp_path / "payload"
    payload.mkdir(parents=True, exist_ok=True)
    durable = tmp_path / "durable"
    values: dict[str, Path | str] = {
        "payload": payload,
        "durable": durable,
        "marketplace_id": str(vector["marketplaceId"]),
        "plugin_id": "agent-example",
    }
    return (
        [
            "stamp",
            "--payload-root",
            payload,
            "--durable-home",
            durable,
            "--plugin-id",
            values["plugin_id"],
            "--marketplace-key",
            vector["marketplaceKey"],
            "--source-json",
            json.dumps(vector["descriptor"], separators=(",", ":")),
            "--payload-version",
            "1.0.0",
            "--payload-origin",
            "explicit",
            "--expected-namespace-generation",
            expected_namespace_generation,
            "--expected-install-generation",
            expected_install_generation,
        ],
        values,
    )


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.parametrize(
    ("component", "label"),
    (
        ("marketplaces", "marketplaces root"),
        ("cell", "marketplace cell root"),
    ),
)
def test_stamp_rejects_linked_namespace_ownership_chain(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
    component: str,
    label: str,
) -> None:
    runner_root = tmp_path / runner_name
    runner_root.mkdir()
    layout = _receipt_layout(runner_root)
    paths = {
        "marketplaces": Path(layout["durable"]) / "marketplaces",
        "cell": Path(layout["cell"]),
    }
    linked_path = paths[component]
    outside = runner_root / f"outside-{component}"
    shutil.move(linked_path, outside)
    try:
        linked_path.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"directory symlinks are unavailable: {error}")
    arguments, _ = _stamp_arguments(
        runner_root,
        expected_namespace_generation=1,
        expected_install_generation=2,
    )
    result = _run(command, *arguments, check=False)
    assert result.returncode != 0
    assert label in result.stderr.lower()


def test_python_stamp_creates_and_idempotently_validates_receipts(tmp_path: Path) -> None:
    arguments, values = _stamp_arguments(tmp_path)
    first = json.loads(_run(PYTHON_COMMAND, *arguments).stdout)
    assert first["action"] == "stamp"
    assert first["namespaceChanged"] is True
    assert first["installChanged"] is True
    assert first["namespaceGeneration"] == 1
    assert first["generation"] == 1
    assert first["operative"] is False

    namespace = Path(first["namespaceReceipt"])
    install = Path(first["installReceipt"])
    assert namespace.read_bytes().endswith(b"\n")
    assert install.read_bytes().endswith(b"\n")
    assert not namespace.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not install.read_bytes().startswith(b"\xef\xbb\xbf")
    assert json.loads(namespace.read_text(encoding="utf-8"))["marketplaceId"] == values[
        "marketplace_id"
    ]

    repeat_arguments, _ = _stamp_arguments(
        tmp_path,
        expected_namespace_generation=1,
        expected_install_generation=1,
    )
    second = json.loads(_run(PYTHON_COMMAND, *repeat_arguments).stdout)
    assert second["namespaceChanged"] is False
    assert second["installChanged"] is False
    assert second["namespaceGeneration"] == 1
    assert second["generation"] == 1
    assert not list(Path(values["durable"]).rglob("*.tmp-*"))


def test_python_stamp_updates_receipt_with_generation_compare_and_swap(
    tmp_path: Path,
) -> None:
    arguments, _ = _stamp_arguments(tmp_path)
    first = json.loads(_run(PYTHON_COMMAND, *arguments).stdout)
    update_arguments, _ = _stamp_arguments(
        tmp_path,
        expected_namespace_generation=1,
        expected_install_generation=1,
    )
    update_arguments.extend(["--install-state", "inactive"])
    updated = json.loads(_run(PYTHON_COMMAND, *update_arguments).stdout)
    assert updated["namespaceGeneration"] == 1
    assert updated["generation"] == 2
    assert updated["state"] == "inactive"

    stale = _run(PYTHON_COMMAND, *update_arguments, check=False)
    assert stale.returncode != 0
    assert "generation changed" in stale.stderr
    receipt = json.loads(Path(first["installReceipt"]).read_text(encoding="utf-8"))
    assert receipt["generation"] == 2
    assert receipt["state"] == "inactive"


def test_python_lock_release_does_not_mask_mutation_failure(tmp_path: Path) -> None:
    module = _load_python_module()

    if TYPE_CHECKING:
        lock_type: TypeAlias = context._DirectoryLock
    else:
        lock_type = module._DirectoryLock

    class BrokenReleaseLock(lock_type):
        def acquire(self) -> None:
            self.acquired = True

        def release(self) -> None:
            raise module.InstallationContextError("secondary release failure")

    lock = BrokenReleaseLock(
        tmp_path / "lock",
        kind="genesis",
        marketplace_id="example--0123456789abcdef",
    )
    with pytest.warns(RuntimeWarning, match="secondary release failure"):
        with pytest.raises(RuntimeError, match="primary mutation failure"):
            with lock:
                raise RuntimeError("primary mutation failure")


def test_python_lock_release_gives_each_windows_operation_a_retry_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_python_module()
    lock = module._DirectoryLock(
        tmp_path / "lock",
        kind="genesis",
        marketplace_id="example--0123456789abcdef",
    )
    lock.acquire()
    original_unlink = Path.unlink
    original_rmdir = Path.rmdir
    attempts = {"unlink": 0, "rmdir": 0}
    moments = iter((0.0, 0.0, 0.6, 0.9, 1.0, 1.5))

    def flaky_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == lock.owner_path:
            attempts["unlink"] += 1
            if attempts["unlink"] < 3:
                raise PermissionError("owner receipt is temporarily busy")
        original_unlink(path, missing_ok=missing_ok)

    def flaky_rmdir(path: Path) -> None:
        if path == lock.path:
            attempts["rmdir"] += 1
            if attempts["rmdir"] < 2:
                raise PermissionError("lock directory is temporarily busy")
        original_rmdir(path)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr(Path, "rmdir", flaky_rmdir)
    monkeypatch.setattr(module.time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)

    lock.release()

    assert attempts == {"unlink": 3, "rmdir": 2}
    assert not lock.path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows process semantics are required")
def test_windows_pid_liveness_probe_does_not_signal_the_process() -> None:
    module = _load_python_module()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=creationflags,
    )
    try:
        assert module._pid_is_live(process.pid) is True
        assert process.poll() is None
        process.terminate()
        process.wait(timeout=5)
        assert module._pid_is_live(process.pid) is False
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows process semantics are required")
def test_windows_pid_liveness_does_not_confuse_exit_code_259() -> None:
    module = _load_python_module()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        [sys.executable, "-c", "import os; os._exit(259)"],
        creationflags=creationflags,
    )
    process.wait(timeout=5)
    assert process.returncode == 259
    assert module._pid_is_live(process.pid) is False


def test_windows_access_denied_pid_probe_remains_conservative() -> None:
    module = _load_python_module()
    assert module._openprocess_denied_means_live(5) is True
    assert module._openprocess_denied_means_live(87) is False


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_stamp_blocks_a_live_install_owner(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    arguments, values = _stamp_arguments(tmp_path / runner_name)
    lock = (
        Path(values["durable"])
        / "marketplaces"
        / str(values["marketplace_id"])
        / ".locks"
        / f"{values['plugin_id']}.install.lock"
    )
    lock.mkdir(parents=True)
    _write_json(
        lock / "owner.json",
        {
            "schema": "copilot-extensions.installation-lock",
            "version": 1,
            "kind": "install",
            "marketplaceId": values["marketplace_id"],
            "pluginId": values["plugin_id"],
            "token": "live-owner",
            "host": LOCK_HOST,
            "pid": os.getpid(),
            "acquiredAt": "2026-01-01T00:00:00Z",
        },
    )
    started = time.monotonic()
    result = _run(command, *arguments, check=False)
    elapsed = time.monotonic() - started
    assert result.returncode != 0
    assert "busy" in result.stderr
    assert elapsed < 10
    assert not (
        Path(values["durable"])
        / "marketplaces"
        / str(values["marketplace_id"])
        / "plugins"
        / str(values["plugin_id"])
        / "install.json"
    ).exists()


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_stamp_fails_closed_on_a_dead_install_owner(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    arguments, values = _stamp_arguments(tmp_path / runner_name)
    lock = (
        Path(values["durable"])
        / "marketplaces"
        / str(values["marketplace_id"])
        / ".locks"
        / f"{values['plugin_id']}.install.lock"
    )
    lock.mkdir(parents=True)
    _write_json(
        lock / "owner.json",
        {
            "schema": "copilot-extensions.installation-lock",
            "version": 1,
            "kind": "install",
            "marketplaceId": values["marketplace_id"],
            "pluginId": values["plugin_id"],
            "token": "dead-owner",
            "host": LOCK_HOST,
            "pid": 2147483647,
            "acquiredAt": "2026-01-01T00:00:00Z",
        },
    )
    result = _run(command, *arguments, check=False)
    assert result.returncode != 0
    assert "stale owner" in result.stderr
    assert lock.exists()


@pytest.mark.parametrize(("runner_name", "runner_command"), RUNNERS)
def test_concurrent_first_stamp_leaves_one_untorn_receipt(
    tmp_path: Path,
    runner_name: str,
    runner_command: tuple[str, ...],
) -> None:
    arguments, values = _stamp_arguments(tmp_path / runner_name)
    command = [*runner_command, *(str(argument) for argument in arguments)]
    environment = os.environ.copy()
    environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    environment.pop("COPILOT_PLUGIN_ROOT", None)
    processes = [
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
        )
        for _ in range(2)
    ]
    results = [process.communicate(timeout=30) for process in processes]
    return_codes = [process.returncode for process in processes]
    assert sorted(return_codes) == [0, 1], results
    failure = results[return_codes.index(1)][1]
    assert "generation changed" in failure

    install = (
        Path(values["durable"])
        / "marketplaces"
        / str(values["marketplace_id"])
        / "plugins"
        / str(values["plugin_id"])
        / "install.json"
    )
    validated = _run(
        runner_command,
        "validate",
        "--context",
        install,
        "--durable-home",
        values["durable"],
        "--expected-marketplace-id",
        values["marketplace_id"],
        "--expected-plugin-id",
        values["plugin_id"],
    )
    assert json.loads(validated.stdout)["generation"] == 1


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.installation_context_smoke
def test_stamp_creation_and_idempotence_match_across_runners(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    arguments, _ = _stamp_arguments(tmp_path / runner_name)
    first = json.loads(_run(command, *arguments).stdout)
    assert first["namespaceChanged"] is True
    assert first["installChanged"] is True
    assert first["namespaceGeneration"] == 1
    assert first["generation"] == 1
    repeat_arguments, _ = _stamp_arguments(
        tmp_path / runner_name,
        expected_namespace_generation=1,
        expected_install_generation=1,
    )
    second = json.loads(_run(command, *repeat_arguments).stdout)
    assert second["namespaceChanged"] is False
    assert second["installChanged"] is False
    assert second["namespaceGeneration"] == 1
    assert second["generation"] == 1


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_stamp_generation_conflict_matches_across_runners(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    arguments, _ = _stamp_arguments(tmp_path / runner_name)
    _run(command, *arguments)
    stale = _run(command, *arguments, check=False)
    assert stale.returncode != 0
    assert "generation changed" in stale.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_stamp_ignores_inherited_context_pointer(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    arguments, _ = _stamp_arguments(tmp_path / runner_name)
    result = _run(
        command,
        *arguments,
        env={"COPILOT_EXTENSIONS_CONTEXT": str(tmp_path / "wrong-install.json")},
    )
    assert json.loads(result.stdout)["generation"] == 1


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_stamp_refuses_generation_overflow_before_replacing_receipt(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    runner_root = tmp_path / runner_name
    runner_root.mkdir()
    layout = _receipt_layout(runner_root)
    maximum = 9223372036854775807
    for key in ("namespace", "install"):
        path = Path(layout[key])
        receipt = json.loads(path.read_text(encoding="utf-8"))
        receipt["generation"] = maximum
        _write_json(path, receipt)
    vector = _vectors()[0]
    result = _run(
        command,
        "stamp",
        "--payload-root",
        layout["payload"],
        "--durable-home",
        layout["durable"],
        "--plugin-id",
        layout["plugin_id"],
        "--marketplace-key",
        vector["marketplaceKey"],
        "--source-json",
        json.dumps(vector["descriptor"], separators=(",", ":")),
        "--payload-version",
        "1.0.0",
        "--payload-origin",
        "explicit",
        "--expected-namespace-generation",
        maximum,
        "--expected-install-generation",
        maximum,
        "--install-state",
        "inactive",
        check=False,
    )
    assert result.returncode != 0
    assert "cannot be incremented" in result.stderr
    install = json.loads(Path(layout["install"]).read_text(encoding="utf-8"))
    assert install["generation"] == maximum
    assert install["state"] == "active"


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.parametrize(
    "generation",
    (9223372036854775808, 10000000000000000000),
)
def test_validate_rejects_generation_above_portable_maximum(
    tmp_path: Path,
    runner_name: str,
    command: tuple[str, ...],
    generation: int,
) -> None:
    runner_root = tmp_path / runner_name
    runner_root.mkdir()
    layout = _receipt_layout(runner_root)
    namespace = Path(layout["namespace"])
    receipt = json.loads(namespace.read_text(encoding="utf-8"))
    receipt["generation"] = generation
    _write_json(namespace, receipt)
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert result.returncode != 0
    assert "exceeds the portable signed 64-bit maximum" in result.stderr


def _assert_source_identity(actual: dict[str, object], vector: _SourceVector) -> None:
    normalized = vector["normalized"]
    assert isinstance(normalized, dict)
    digest = str(vector["sha256"])
    assert actual == {
        "kind": normalized["kind"],
        "canonical": normalized["canonical"],
        "ref": normalized["ref"],
        "record": vector["record"],
        "sha256": digest,
        "fingerprint": f"sha256:{digest}",
        "marketplaceId": vector["marketplaceId"],
    }


def test_python_source_identity_matches_portable_vectors() -> None:
    module = _load_python_module()
    for vector in _vectors():
        descriptor = vector["descriptor"]
        assert isinstance(descriptor, dict)
        actual = module.source_identity(
            module.normalize_source(descriptor),
            str(vector["marketplaceKey"]),
        )
        _assert_source_identity(actual, vector)


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_source_identity_rejects_unused_case_colliding_properties(
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    del runner_name
    result = _run(
        command,
        "source-id",
        "--source-json",
        '{"source":"opaque","id":"example","unused":1,"UNUSED":2}',
        "--marketplace-key",
        "example",
        check=False,
    )
    assert result.returncode != 0


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_python_and_posix_match_adapter_source_vectors(
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    del runner_name
    vectors = _adapter_vectors()
    if not EXHAUSTIVE_ADAPTERS:
        assert {str(vector["name"]) for vector in vectors} == ADAPTER_VECTOR_NAMES
    for vector in vectors:
        result = _run(
            command,
            "source-id",
            "--source-json",
            json.dumps(vector["descriptor"], separators=(",", ":")),
            "--marketplace-key",
            vector["marketplaceKey"],
            direct=True,
        )
        _assert_source_identity(json.loads(result.stdout), vector)


@pytest.mark.parametrize("powershell_host", POWERSHELL_VECTOR_HOSTS or [None])
def test_powershell_matches_adapter_source_vectors(
    powershell_host: str | None,
) -> None:
    if powershell_host is None:
        pytest.skip("PowerShell is not installed")
    command = (
        powershell_host,
        "-NoProfile",
        "-NoLogo",
        "-NonInteractive",
        "-File",
        str(LIB / "installation-context.ps1"),
    )
    for vector in _adapter_vectors():
        result = _run(
            command,
            "source-id",
            "-SourceJson",
            json.dumps(vector["descriptor"], separators=(",", ":")),
            "-MarketplaceKey",
            vector["marketplaceKey"],
        )
        _assert_source_identity(json.loads(result.stdout), vector)


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_unicode_json_input_and_output_are_utf8(
    runner_name: str,
    command: tuple[str, ...],
) -> None:
    del runner_name
    result = _run(
        command,
        "source-id",
        "--source-json",
        json.dumps({"source": "opaque", "id": "urn:example:caf\u00e9"}),
        "--marketplace-key",
        "Unicode",
    )
    assert json.loads(result.stdout)["canonical"] == "opaque:urn:example:caf\u00e9"


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "descriptor",
    [
        {
            "source": "git",
            "url": "https://build@example.com/Org/A%2fB%20C.git?ignored=1#fragment",
        },
        {"source": "git", "url": "git@Example.com:Org/Repo.git"},
        {"source": "github", "url": "HTTPS://GITHUB.COM/Example/Repo.git"},
        {"source": "directory", "stableId": "portable-marketplace"},
        {"source": "opaque", "id": "urn:example:caf\u00e9"},
        {"source": "git", "url": "https://example.com/a$b&c/repo.git"},
    ],
)
def test_python_and_posix_source_normalization_matches_powershell(
    descriptor: dict[str, str],
) -> None:
    source_json = json.dumps(descriptor, separators=(",", ":"))
    powershell = _run(
        (
            str(POWERSHELL),
            "-NoProfile",
            "-File",
            str(LIB / "installation-context.ps1"),
        ),
        "source-id",
        "-SourceJson",
        source_json,
        "-MarketplaceKey",
        "Parity",
    )
    expected = json.loads(powershell.stdout)
    for _, command in RUNNERS:
        actual = json.loads(
            _run(
                command,
                "source-id",
                "--source-json",
                source_json,
                "--marketplace-key",
                "Parity",
            ).stdout
        )
        assert actual == expected


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
def test_non_string_source_fields_fail_closed_on_all_platforms() -> None:
    descriptor = {"source": "github", "repo": "example/example", "ref": True}
    source_json = json.dumps(descriptor, separators=(",", ":"))
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "source-id",
                "-SourceJson",
                source_json,
                "-MarketplaceKey",
                "Types",
            ),
        ),
        *[
            (
                command,
                (
                    "source-id",
                    "--source-json",
                    source_json,
                    "--marketplace-key",
                    "Types",
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        assert command is not None
        result = _run(command, *arguments, check=False)
        assert result.returncode != 0
        assert "must be a string" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "descriptor",
    [
        {"source": "opaque", "id": "x", "Ref": "r"},
        {
            "source": "github",
            "repo": "example/example",
            "Canonical": "github:other/other",
        },
        {"Source": "github", "Repo": "example/example"},
        {"source": "directory", "StableId": "portable"},
    ],
)
def test_case_variant_source_properties_fail_closed_everywhere(
    descriptor: dict[str, str],
) -> None:
    assert POWERSHELL_COMMAND is not None
    source_json = json.dumps(descriptor, separators=(",", ":"))
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_json,
            key_flag,
            "Case",
            check=False,
        )
        assert result.returncode != 0
        assert "exact case" in result.stderr


def test_literal_dollar_in_directory_path_is_not_environment_expansion(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "lit$ICBASE"
    directory.mkdir()
    descriptor = {"source": "directory", "path": str(directory)}
    outputs = []
    for _, command in RUNNERS:
        result = _run(
            command,
            "source-id",
            "--source-json",
            json.dumps(descriptor),
            "--marketplace-key",
            "Literal",
            env={"ICBASE": ""},
        )
        outputs.append(json.loads(result.stdout))
    assert outputs and all(output == outputs[0] for output in outputs[1:])
    assert outputs[0]["canonical"] == f"directory:{directory.resolve()}"


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "url",
    [
        "https://ho\tst.example/a",
        "https://host.example/a\nb",
        "https://bad host.example/a",
    ],
)
def test_invalid_git_hosts_and_control_characters_fail_closed_everywhere(
    url: str,
) -> None:
    assert POWERSHELL_COMMAND is not None
    descriptor = json.dumps({"source": "git", "url": url}, separators=(",", ":"))
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            descriptor,
            key_flag,
            "Invalid",
            check=False,
        )
        assert result.returncode != 0


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a%zz%41b",
        "https://example.com/a%2",
        "https://example.com/100%",
        "https://example.com/a%%41",
    ],
)
def test_malformed_percent_escapes_fail_closed_everywhere(url: str) -> None:
    assert POWERSHELL_COMMAND is not None
    source_json = json.dumps({"source": "git", "url": url}, separators=(",", ":"))
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_json,
            key_flag,
            "Malformed",
            check=False,
        )
        assert result.returncode != 0
        assert "malformed percent-escape" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_source_files_with_utf8_bom_fail_closed_everywhere(tmp_path: Path) -> None:
    assert POWERSHELL_COMMAND is not None
    source_file = tmp_path / "source.json"
    source_file.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"source": "opaque", "id": "bom"}).encode()
    )
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceFile", "-MarketplaceKey"),
        *[
            (command, "--source-file", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_file,
            key_flag,
            "BOM",
            check=False,
        )
        assert result.returncode != 0


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "content",
    [
        b'{"source":"opaque","id":"first","id":"second"}',
        b'{"source":"opaque","id":"raw\nnewline"}',
        b'{"source":"opaque","id":"raw\x01control"}',
        b'{"source":"opaque","id":"invalid-\xff"}',
    ],
)
def test_strict_json_language_is_shared_by_all_implementations(
    content: bytes,
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    source_file = tmp_path / "source.json"
    source_file.write_bytes(content)
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceFile", "-MarketplaceKey"),
        *[
            (command, "--source-file", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_file,
            key_flag,
            "Strict",
            check=False,
        )
        assert result.returncode != 0


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_unexpected_settings_json_type_fails_with_controlled_error(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(tmp_path)
    (copilot / "settings.json").write_text("[]\n", encoding="utf-8")
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        check=False,
    )
    assert result.returncode != 0
    assert "Traceback" not in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_nul_source_values_fail_closed_everywhere() -> None:
    assert POWERSHELL_COMMAND is not None
    source_json = json.dumps({"source": "opaque", "id": "a\0b"})
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_json,
            key_flag,
            "NUL",
            check=False,
        )
        assert result.returncode != 0


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_readable_slug_is_ascii_and_locale_independent() -> None:
    assert POWERSHELL_COMMAND is not None
    source_json = json.dumps({"source": "opaque", "id": "slug"})
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    outputs = []
    for command, source_flag, key_flag in commands_and_flags:
        outputs.append(
            json.loads(
                _run(
                    command,
                    "source-id",
                    source_flag,
                    source_json,
                    key_flag,
                    "\u0130stanbul",
                ).stdout
            )
        )
    assert outputs and all(output == outputs[0] for output in outputs[1:])
    assert outputs[0]["marketplaceId"].startswith("stanbul--")


def test_python_and_posix_installed_resolution_match(tmp_path: Path) -> None:
    copilot, payload, durable = _installed_layout(
        tmp_path,
        {"source": "github", "repo": "example-org/example-marketplace.git"},
    )
    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    outputs = []
    for _, command in RUNNERS:
        result = _run(
            command,
            "resolve",
            "--copilot-home",
            copilot,
            "--payload-root",
            payload,
            "--durable-home",
            durable,
        )
        outputs.append(json.loads(result.stdout))
    assert outputs and all(output == outputs[0] for output in outputs[1:])
    assert outputs[0]["marketplaceId"] == _vectors()[0]["marketplaceId"]
    assert outputs[0]["operative"] is False
    after = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    assert before == after
    assert not durable.exists()


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_inherited_isolated_copilot_home(
    runner_name: str, command: tuple[str, ...], tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(
        tmp_path, {"source": "github", "repo": "example-org/example-marketplace.git"},
    )
    result = _run(
        command, "resolve", "--payload-root", payload, "--durable-home", durable,
        env={"COPILOT_HOME": str(copilot)},
    )
    assert json.loads(result.stdout)["locator"]["copilotHome"] == str(copilot.resolve())
    assert not durable.exists()


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_conflicting_same_key_declarations_fail_closed(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(
        tmp_path,
        {"source": "github", "repo": "example-org/one"},
    )
    project = tmp_path / "project"
    project.mkdir()
    _settings(
        project / ".github" / "copilot" / "settings.json",
        "example",
        {"source": "github", "repo": "example-org/two"},
    )
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert result.returncode != 0
    assert "Conflicting declarations" in result.stderr
    assert not durable.exists()


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_verified_promoted_overlay_reconciles_across_python_and_posix(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    key = "copilot-extensions"
    copilot = tmp_path / "copilot"
    durable = tmp_path / "durable"
    payload = copilot / "installed-plugins" / key / "agent-worktrees"
    payload.mkdir(parents=True)
    authoritative = {"source": "github", "repo": "Example/copilot-extensions"}
    _write_json(
        copilot / "settings.json",
        {"extraKnownMarketplaces": {key: {"source": authoritative}}},
    )
    project = tmp_path / "project"
    _write_json(
        project / ".github" / "copilot" / "settings.json",
        {"extraKnownMarketplaces": {key: {"source": authoritative}}},
    )
    footprint = durable / "local-promoted-footprint"
    persistent_mp = footprint / "marketplace"
    persistent_mp.mkdir(parents=True)
    _write_json(
        persistent_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": key,
            "plugins": [{"name": "agent-worktrees", "source": "plugins/agent-worktrees"}],
        },
    )
    _write_json(
        persistent_mp / "plugins" / "agent-worktrees" / "plugin.json",
        {"name": "agent-worktrees"},
    )
    _write_json(
        footprint / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "marketplace_dir": "marketplace",
            "persistent_marketplace_dir": "marketplace",
        },
    )
    _write_json(
        durable / "promoted-footprint-override.json",
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(footprint),
        },
    )
    _write_json(
        project / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                key: {"source": {"source": "directory", "path": persistent_mp.as_posix()}},
            }
        },
    )
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
    )
    resolved = json.loads(result.stdout)
    assert resolved["source"]["canonical"] == "github:example/copilot-extensions"

    # Symlink alias pointing to the valid promoted marketplace must still fail closed.
    alias = tmp_path / "marketplace-alias"
    alias_created = False
    try:
        alias.symlink_to(persistent_mp, target_is_directory=True)
        alias_created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias), str(persistent_mp)],
                capture_output=True,
                text=True,
                check=False,
            )
            alias_created = proc.returncode == 0
    if alias_created:
        _write_json(
            project / ".github" / "copilot" / "settings.local.json",
            {
                "extraKnownMarketplaces": {
                    key: {"source": {"source": "directory", "path": alias.as_posix()}},
                }
            },
        )
        alias_failed = _run(
            command,
            "resolve",
            "--copilot-home",
            copilot,
            "--payload-root",
            payload,
            "--durable-home",
            durable,
            "--project-root",
            project,
            check=False,
        )
        assert alias_failed.returncode != 0
        assert "Conflicting declarations" in alias_failed.stderr

    # Ledger-owned prior-generation overlay under <footprint>/generations/ reconciles.
    prior_mp = footprint / "generations" / "gen-prior" / "marketplace"
    prior_mp.mkdir(parents=True)
    _write_json(
        prior_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": key,
            "plugins": [{"name": "agent-worktrees", "source": "plugins/agent-worktrees"}],
        },
    )
    _write_json(
        prior_mp / "plugins" / "agent-worktrees" / "plugin.json",
        {"name": "agent-worktrees"},
    )
    settings_local = (project / ".github" / "copilot" / "settings.local.json").resolve()
    _write_json(
        settings_local,
        {
            "extraKnownMarketplaces": {
                key: {"source": {"source": "directory", "path": prior_mp.as_posix()}},
            }
        },
    )
    unowned_prior = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert unowned_prior.returncode != 0
    assert "Conflicting declarations" in unowned_prior.stderr
    _write_json(
        durable / "agent-worktrees" / "promoted-footprint-overlays.json",
        {
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                str(settings_local): {
                    "marketplace": key,
                    "value": {
                        "source": {"source": "directory", "path": prior_mp.as_posix()},
                    },
                }
            },
        },
    )
    ledger_resolved = json.loads(
        _run(
            command,
            "resolve",
            "--copilot-home",
            copilot,
            "--payload-root",
            payload,
            "--durable-home",
            durable,
            "--project-root",
            project,
        ).stdout
    )
    assert ledger_resolved["source"]["canonical"] == "github:example/copilot-extensions"

    # Deleting the active marketplace's marketplace.json rejects the ledger prior gen too.
    (persistent_mp / ".github" / "plugin" / "marketplace.json").unlink()
    ledger_without_active = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert ledger_without_active.returncode != 0
    assert "Conflicting declarations" in ledger_without_active.stderr

    # Removing marketplace.json (empty directory) fails closed across both runners.
    _write_json(
        settings_local,
        {
            "extraKnownMarketplaces": {
                key: {"source": {"source": "directory", "path": persistent_mp.as_posix()}},
            }
        },
    )
    empty_failed = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert empty_failed.returncode != 0
    assert "Conflicting declarations" in empty_failed.stderr

    # A valid first plugin followed by a later escaping plugin source fails closed.
    _write_json(
        persistent_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": key,
            "plugins": [
                {"name": "agent-worktrees", "source": "plugins/agent-worktrees"},
                {"name": "bad-plugin", "source": "../../outside"},
            ],
        },
    )
    bad_later_failed = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert bad_later_failed.returncode != 0
    assert "Conflicting declarations" in bad_later_failed.stderr

    # Embedded newline in a plugin source fails closed across both runners.
    _write_json(
        persistent_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": key,
            "plugins": [
                {
                    "name": "agent-worktrees",
                    "source": "plugins/agent-worktrees\n/../../outside",
                }
            ],
        },
    )
    newline_failed = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert newline_failed.returncode != 0
    assert "Conflicting declarations" in newline_failed.stderr

    # Removing the override causes the exact same settings.local.json to fail closed.
    _write_json(
        persistent_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": key,
            "plugins": [{"name": "agent-worktrees", "source": "plugins/agent-worktrees"}],
        },
    )
    (durable / "promoted-footprint-override.json").unlink()
    failed = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert failed.returncode != 0
    assert "Conflicting declarations" in failed.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_unparseable_conflicting_declaration_cannot_be_skipped(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(
        tmp_path,
        {"source": "github", "repo": "example-org/one"},
    )
    project = tmp_path / "project"
    settings = project / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        '{"extraKnownMarketplaces":{"example":{"source":'
        '{"source":"github","repo":"example-org/two"},'
        '"source":{"source":"github","repo":"example-org/three"}}}}',
        encoding="utf-8",
    )
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
        check=False,
    )
    assert result.returncode != 0
    assert not durable.exists()


@pytest.mark.parametrize("suffix", ["", "\n", "\n\n"])
def test_python_and_posix_directory_resolution_match(tmp_path: Path, suffix: str) -> None:
    if suffix and os.name == "nt":
        pytest.skip("Windows paths cannot contain newlines")
    marketplace = tmp_path / f"marketplace{suffix}"
    payload = marketplace / "payloads" / "plugins" / f"agent-example{suffix}"
    payload.mkdir(parents=True)
    _write_json(
        marketplace / ".plugin" / "marketplace.json",
        {
            "name": "Example Directory",
            "metadata": {"pluginRoot": "payloads"},
            "plugins": [{"name": "agent-example", "source": f"plugins/agent-example{suffix}"}],
        },
    )
    outputs = []
    for _, command in RUNNERS:
        result = _run(
            command,
            "resolve",
            "--copilot-home",
            tmp_path / "copilot",
            "--payload-root",
            payload,
            "--durable-home",
            tmp_path / "durable",
            "--plugin-id",
            "agent-example",
        )
        outputs.append(json.loads(result.stdout))
    assert outputs and all(output == outputs[0] for output in outputs[1:])
    assert outputs[0]["source"]["canonical"] == f"directory:{marketplace.resolve()}"
    assert outputs[0]["locator"]["marketplaceRoot"] == str(marketplace.resolve())
    assert outputs[0]["payloadRoot"] == str(payload.resolve())


@pytest.mark.skipif(os.name == "nt", reason="Windows paths cannot contain newlines")
@pytest.mark.parametrize("suffix", ["\n", "\n\n"])
def test_trailing_path_bytes_survive_receipt_validation(tmp_path: Path, suffix: str) -> None:
    layout = _receipt_layout(tmp_path)
    payload = Path(layout["payload"])
    renamed_payload = payload.with_name(payload.name + suffix)
    payload.rename(renamed_payload)
    install = Path(layout["install"])
    receipt = json.loads(install.read_text(encoding="utf-8"))
    receipt["payload"]["root"] = str(renamed_payload)
    receipt["roots"] = {name: name + suffix for name in receipt["roots"]}
    _write_json(install, receipt)
    outputs = [
        json.loads(
            _run(
                command, "validate", "--context", install,
                "--durable-home", layout["durable"],
            ).stdout
        )
        for _, command in RUNNERS
    ]
    assert outputs and all(value == outputs[0] for value in outputs[1:])
    assert outputs[0]["payloadRoot"] == str(renamed_payload.resolve())
    for name, relative in receipt["roots"].items():
        assert outputs[0][f"{name}Root"] == str(
            (Path(layout["plugin_root"]) / relative).resolve()
        )


@pytest.mark.skipif(os.name == "nt", reason="Windows paths cannot contain newlines")
def test_posix_helper_bootstraps_from_a_trailing_newline_directory(tmp_path: Path) -> None:
    if BASH is None:
        pytest.skip("Bash runner is unavailable")
    helper = tmp_path / "helper\n\n"
    shutil.copytree(LIB, helper, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    source = tmp_path / "source\n\n"
    source.mkdir()
    arguments = (
        "source-id", "--source-json",
        json.dumps({"source": "directory", "path": str(source)}),
        "--marketplace-key", "trailing-path",
    )
    expected = json.loads(_run(PYTHON_COMMAND, *arguments).stdout)
    actual = json.loads(
        _run((BASH, str(helper / POSIX_SCRIPT.name)), *arguments).stdout
    )
    assert actual == expected
    assert actual["canonical"] == f"directory:{source.resolve()}"


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_directory_marketplace_symlink_escape_fails_closed_everywhere(
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    marketplace = tmp_path / "marketplace"
    outside = tmp_path / "outside" / "agent-example"
    outside.mkdir(parents=True)
    plugin_link = marketplace / "plugins" / "agent-example"
    plugin_link.parent.mkdir(parents=True)
    try:
        plugin_link.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"cannot create symlink: {error}")
    _write_json(
        marketplace / "marketplace.json",
        {
            "name": "Escaping",
            "plugins": [{"name": "agent-example", "source": "plugins/agent-example"}],
        },
    )
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "resolve",
                "-CopilotHome",
                tmp_path / "copilot",
                "-PayloadRoot",
                plugin_link,
                "-DurableHome",
                tmp_path / "durable",
                "-PluginId",
                "agent-example",
            ),
        ),
        *[
            (
                command,
                (
                    "resolve",
                    "--copilot-home",
                    tmp_path / "copilot",
                    "--payload-root",
                    plugin_link,
                    "--durable-home",
                    tmp_path / "durable",
                    "--plugin-id",
                    "agent-example",
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        result = _run(command, *arguments, check=False)
        assert result.returncode != 0
        assert "Cannot establish marketplace provenance" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    "url",
    [
        "https://[:::]/a",
        "https://[dead:beef]/a",
        "https://example.com:9223372036854775808/a",
        "https://example.com:18446744073709551616/a",
    ],
)
def test_invalid_ipv6_and_overflow_ports_fail_closed_everywhere(url: str) -> None:
    assert POWERSHELL_COMMAND is not None
    source_json = json.dumps({"source": "git", "url": url})
    commands_and_flags = [
        (POWERSHELL_COMMAND, "-SourceJson", "-MarketplaceKey"),
        *[
            (command, "--source-json", "--marketplace-key")
            for _, command in RUNNERS
        ],
    ]
    for command, source_flag, key_flag in commands_and_flags:
        result = _run(
            command,
            "source-id",
            source_flag,
            source_json,
            key_flag,
            "Invalid",
            check=False,
        )
        assert result.returncode != 0


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_unrecognized_payload_has_actionable_provenance_error(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    payload = tmp_path / "payload"
    payload.mkdir()
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        tmp_path / "copilot",
        "--durable-home",
        tmp_path / "durable",
        "--payload-root",
        payload,
        "--plugin-id",
        "agent-example",
        check=False,
    )
    assert result.returncode != 0
    assert "Cannot establish marketplace provenance" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_project_directory_declaration_and_local_alias(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(tmp_path)
    project = tmp_path / "project"
    marketplace = project / ".ai"
    marketplace.mkdir(parents=True)
    _settings(
        project / ".claude" / "settings.local.json",
        "example",
        {"source": "local", "path": "./.ai"},
    )
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--project-root",
        project,
    )
    actual = json.loads(result.stdout)
    assert actual["source"]["kind"] == "directory"
    assert actual["source"]["canonical"] == f"directory:{marketplace.resolve()}"


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_missing_or_invalid_source_evidence_fails_closed(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    copilot, payload, durable = _installed_layout(tmp_path)
    missing = _run(
        command,
        "resolve",
        "--copilot-home",
        copilot,
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        check=False,
    )
    assert missing.returncode != 0
    assert "No user or explicit project" in missing.stderr

    payload_file = tmp_path / "payload.txt"
    payload_file.write_text("not a directory", encoding="utf-8")
    invalid_payload = _run(
        command,
        "resolve",
        "--payload-root",
        payload_file,
        "--plugin-id",
        "agent-example",
        "--source-json",
        json.dumps({"source": "opaque", "id": "file-payload"}),
        check=False,
    )
    assert invalid_payload.returncode != 0
    assert "must be an existing directory" in invalid_payload.stderr

    for descriptor in (
        {"source": "directory"},
        {"source": "directory", "stableId": "   "},
        {"source": "directory", "canonical": "directory-id:"},
    ):
        invalid_directory = _run(
            command,
            "source-id",
            "--source-json",
            json.dumps(descriptor),
            "--marketplace-key",
            "directory",
            check=False,
        )
        assert invalid_directory.returncode != 0
        assert "requires a non-empty" in invalid_directory.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.parametrize(
    ("plugin_root", "plugin_source"),
    [
        ("../marketplace/payloads", "agent-example"),
        ("payloads", "../payloads/agent-example"),
    ],
)
def test_directory_marketplace_rejects_manifest_path_escape(
    runner_name: str,
    command: tuple[str, ...],
    plugin_root: str,
    plugin_source: str,
    tmp_path: Path,
) -> None:
    del runner_name
    marketplace = tmp_path / "marketplace"
    payload = marketplace / "payloads" / "agent-example"
    payload.mkdir(parents=True)
    _write_json(
        marketplace / "marketplace.json",
        {
            "name": "Escaping Directory",
            "metadata": {"pluginRoot": plugin_root},
            "plugins": [{"name": "agent-example", "source": plugin_source}],
        },
    )
    result = _run(
        command,
        "resolve",
        "--copilot-home",
        tmp_path / "copilot",
        "--payload-root",
        payload,
        "--durable-home",
        tmp_path / "durable",
        "--plugin-id",
        "agent-example",
        check=False,
    )
    assert result.returncode != 0
    assert "may not escape" in result.stderr or "must be relative" in result.stderr


def test_python_and_posix_receipt_validation_match(tmp_path: Path) -> None:
    layout = _receipt_layout(tmp_path)
    outputs = []
    for _, command in RUNNERS:
        result = _run(
            command,
            "validate",
            "--context",
            layout["install"],
            "--durable-home",
            layout["durable"],
            "--expected-marketplace-id",
            layout["marketplace_id"],
            "--expected-plugin-id",
            layout["plugin_id"],
            "--expected-payload-root",
            layout["payload"],
            "--expected-cell-root",
            layout["cell"],
        )
        outputs.append(json.loads(result.stdout))
    assert outputs and all(output == outputs[0] for output in outputs[1:])
    assert outputs[0]["pluginRoot"] == str(Path(layout["plugin_root"]).resolve())
    assert outputs[0]["generation"] == 2


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_namespace_receipt_requires_canonical_source_projection(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    namespace = json.loads(Path(layout["namespace"]).read_text(encoding="utf-8"))
    namespace["source"].pop("canonical")
    namespace["source"]["repo"] = "example-org/example-marketplace"
    _write_json(Path(layout["namespace"]), namespace)
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert result.returncode != 0
    assert "canonical identity" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_powershell_namespace_receipt_requires_canonical_source_projection(
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    layout = _receipt_layout(tmp_path)
    namespace = json.loads(Path(layout["namespace"]).read_text(encoding="utf-8"))
    namespace["source"].pop("canonical")
    namespace["source"]["repo"] = "example-org/example-marketplace"
    _write_json(Path(layout["namespace"]), namespace)
    result = _run(
        POWERSHELL_COMMAND,
        "validate",
        "-Context",
        layout["install"],
        "-DurableHome",
        layout["durable"],
        check=False,
    )
    assert result.returncode != 0
    assert "canonical identity" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pluginId", "agent-example\n"),
        ("payloadVersion", True),
        ("stateRoot", True),
    ],
)
def test_receipt_string_fields_are_lossless_and_typed_everywhere(
    field: str,
    value: object,
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    layout = _receipt_layout(tmp_path)
    receipt = json.loads(Path(layout["install"]).read_text(encoding="utf-8"))
    if field == "pluginId":
        receipt["pluginId"] = value
    elif field == "payloadVersion":
        receipt["payload"]["version"] = value
    else:
        receipt["roots"]["state"] = value
    _write_json(Path(layout["install"]), receipt)
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "validate",
                "-Context",
                layout["install"],
                "-DurableHome",
                layout["durable"],
            ),
        ),
        *[
            (
                command,
                (
                    "validate",
                    "--context",
                    layout["install"],
                    "--durable-home",
                    layout["durable"],
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        result = _run(command, *arguments, check=False)
        assert result.returncode != 0


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
@pytest.mark.parametrize("plugin_id", ["CON", "NUL.txt", "aux", "COM1", "lpt9.log"])
def test_windows_device_names_are_not_portable_plugin_ids(
    plugin_id: str,
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    payload = tmp_path / "payload"
    payload.mkdir()
    source_json = json.dumps({"source": "opaque", "id": "portable"})
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "resolve",
                "-PayloadRoot",
                payload,
                "-PluginId",
                plugin_id,
                "-SourceJson",
                source_json,
            ),
        ),
        *[
            (
                command,
                (
                    "resolve",
                    "--payload-root",
                    payload,
                    "--plugin-id",
                    plugin_id,
                    "--source-json",
                    source_json,
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        result = _run(command, *arguments, check=False)
        assert result.returncode != 0
        assert "Invalid filesystem-safe plugin id" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_explicit_context_requires_bound_identity_and_honors_expectations(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    unbound = _run(
        command,
        "resolve",
        "--durable-home",
        layout["durable"],
        env={"COPILOT_EXTENSIONS_CONTEXT": str(layout["install"])},
        check=False,
    )
    assert unbound.returncode != 0
    assert "requires an expected plugin id" in unbound.stderr

    wrong_payload = tmp_path / "wrong-payload"
    wrong_payload.mkdir()
    mismatch = _run(
        command,
        "resolve",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        "--expected-plugin-id",
        layout["plugin_id"],
        "--expected-payload-root",
        wrong_payload,
        check=False,
    )
    assert mismatch.returncode != 0
    assert "Expected payload" in mismatch.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_inherited_payload_root_binds_explicit_context(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    result = _run(
        command,
        "resolve",
        "--durable-home",
        layout["durable"],
        "--plugin-id",
        layout["plugin_id"],
        env={
            "COPILOT_EXTENSIONS_CONTEXT": str(layout["install"]),
            "COPILOT_PLUGIN_ROOT": str(layout["payload"]),
        },
    )
    assert json.loads(result.stdout)["action"] == "resolve"


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.parametrize(
    ("argument", "value_name", "message"),
    [
        ("--expected-payload-root", "wrong_payload", "Expected payload"),
        ("--expected-plugin-id", "wrong_plugin", "Expected plugin"),
        ("--expected-cell-root", "wrong_cell", "Expected cell"),
    ],
)
def test_expected_identity_mismatches_are_rejected(
    runner_name: str,
    command: tuple[str, ...],
    argument: str,
    value_name: str,
    message: str,
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    values: dict[str, Path | str] = {
        "wrong_payload": tmp_path / "other-payload",
        "wrong_plugin": "other-plugin",
        "wrong_cell": tmp_path / "other-cell",
    }
    value = values[value_name]
    if isinstance(value, Path):
        value.mkdir()
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        argument,
        value,
        check=False,
    )
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_conflicting_inherited_payload_root_is_rejected(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    other_payload = tmp_path / "other-payload"
    other_payload.mkdir()
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        env={"COPILOT_PLUGIN_ROOT": str(other_payload)},
        check=False,
    )
    assert result.returncode != 0
    assert "COPILOT_PLUGIN_ROOT conflicts" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_relative_inherited_payload_root_is_rejected_everywhere(
    tmp_path: Path,
) -> None:
    assert POWERSHELL_COMMAND is not None
    layout = _receipt_layout(tmp_path)
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "validate",
                "-Context",
                layout["install"],
                "-DurableHome",
                layout["durable"],
            ),
        ),
        *[
            (
                command,
                (
                    "validate",
                    "--context",
                    layout["install"],
                    "--durable-home",
                    layout["durable"],
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        result = _run(
            command,
            *arguments,
            env={"COPILOT_PLUGIN_ROOT": "relative-payload"},
            check=False,
        )
        assert result.returncode != 0
        assert "COPILOT_PLUGIN_ROOT must be absolute" in result.stderr


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_validate_payload_root_alias_is_honored_everywhere(tmp_path: Path) -> None:
    assert POWERSHELL_COMMAND is not None
    layout = _receipt_layout(tmp_path)
    wrong_payload = tmp_path / "wrong-payload"
    wrong_payload.mkdir()
    commands_and_arguments = [
        (
            POWERSHELL_COMMAND,
            (
                "validate",
                "-Context",
                layout["install"],
                "-DurableHome",
                layout["durable"],
                "-PayloadRoot",
                wrong_payload,
            ),
        ),
        *[
            (
                command,
                (
                    "validate",
                    "--context",
                    layout["install"],
                    "--durable-home",
                    layout["durable"],
                    "--payload-root",
                    wrong_payload,
                ),
            )
            for _, command in RUNNERS
        ],
    ]
    for command, arguments in commands_and_arguments:
        result = _run(command, *arguments, check=False)
        assert result.returncode != 0
        assert "Expected payload" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_home_arguments_must_be_absolute(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    payload = tmp_path / "payload"
    payload.mkdir()
    result = _run(
        command,
        "resolve",
        "--payload-root",
        payload,
        "--plugin-id",
        "agent-example",
        "--source-json",
        json.dumps({"source": "opaque", "id": "example"}),
        "--copilot-home",
        "relative-copilot",
        check=False,
    )
    assert result.returncode != 0
    assert "must be absolute" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_receipt_integer_fields_reject_json_strings(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    receipt = json.loads(Path(layout["install"]).read_text(encoding="utf-8"))
    receipt["generation"] = "2"
    _write_json(Path(layout["install"]), receipt)
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert result.returncode != 0
    assert "generation" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", 1.0),
        ("root", "..\\evil"),
    ],
)
def test_receipt_numeric_and_cross_platform_path_types_are_strict(
    runner_name: str,
    command: tuple[str, ...],
    field: str,
    value: object,
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    receipt = json.loads(Path(layout["install"]).read_text(encoding="utf-8"))
    if field == "version":
        receipt["version"] = value
    else:
        receipt["roots"]["versions"] = value
    _write_json(Path(layout["install"]), receipt)
    result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert result.returncode != 0
    assert "version" in result.stderr or "roots.versions" in result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_copied_receipt_and_escaping_root_are_rejected(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    layout = _receipt_layout(tmp_path)
    copied = tmp_path / "copied" / "install.json"
    copied.parent.mkdir()
    shutil.copyfile(layout["install"], copied)
    copied_result = _run(
        command,
        "validate",
        "--context",
        copied,
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert copied_result.returncode != 0
    assert "exact canonical receipt location" in copied_result.stderr

    receipt = json.loads(Path(layout["install"]).read_text(encoding="utf-8"))
    receipt["roots"]["state"] = "../shared"
    _write_json(Path(layout["install"]), receipt)
    escaping_result = _run(
        command,
        "validate",
        "--context",
        layout["install"],
        "--durable-home",
        layout["durable"],
        check=False,
    )
    assert escaping_result.returncode != 0
    assert "roots.state" in escaping_result.stderr


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_existing_source_requires_explicit_rebind(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    vector = _vectors()[0]
    payload = tmp_path / "payload"
    payload.mkdir()
    durable = tmp_path / "durable"
    old_id = f"former-key--{str(vector['sha256'])[:16]}"
    _write_json(
        durable / "marketplaces" / old_id / "namespace.json",
        {
            "schema": "copilot-extensions.marketplace-namespace",
            "version": 1,
            "marketplaceId": old_id,
            "source": {
                **vector["normalized"],
                "fingerprint": f"sha256:{vector['sha256']}",
            },
            "locators": [],
            "generation": 1,
            "state": "active",
        },
    )
    result = _run(
        command,
        "resolve",
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--plugin-id",
        "agent-example",
        "--marketplace-key",
        "new-key",
        "--source-json",
        json.dumps(vector["descriptor"], separators=(",", ":")),
        check=False,
    )
    assert result.returncode != 0
    assert "explicit rebind or new-cell intent is required" in result.stderr
    assert not (durable / "marketplaces" / f"new-key--{str(vector['sha256'])[:16]}").exists()


@pytest.mark.parametrize(("runner_name", "command"), RUNNERS)
def test_existing_source_scan_rejects_forged_fingerprint(
    runner_name: str,
    command: tuple[str, ...],
    tmp_path: Path,
) -> None:
    del runner_name
    vector = _vectors()[0]
    payload = tmp_path / "payload"
    payload.mkdir()
    durable = tmp_path / "durable"
    forged_id = f"forged--{str(vector['sha256'])[:16]}"
    _write_json(
        durable / "marketplaces" / forged_id / "namespace.json",
        {
            "schema": "copilot-extensions.marketplace-namespace",
            "version": 1,
            "marketplaceId": forged_id,
            "source": {
                "kind": "opaque",
                "canonical": "opaque:not-the-requested-source",
                "ref": "",
                "fingerprint": f"sha256:{vector['sha256']}",
            },
            "locators": [],
            "generation": 1,
            "state": "active",
        },
    )
    result = _run(
        command,
        "resolve",
        "--payload-root",
        payload,
        "--durable-home",
        durable,
        "--plugin-id",
        "agent-example",
        "--marketplace-key",
        "new-key",
        "--source-json",
        json.dumps(vector["descriptor"], separators=(",", ":")),
        check=False,
    )
    assert result.returncode != 0
    assert (
        "fingerprint does not match" in result.stderr
        or "id does not match its normalized source" in result.stderr
    )


@pytest.mark.parametrize(
    "awk_command",
    [
        pytest.param(shutil.which("mawk"), id="mawk"),
        pytest.param(shutil.which("gawk"), id="gawk"),
        pytest.param(shutil.which("awk"), id="default-awk"),
    ],
)
def test_posix_source_resolution_does_not_require_python_or_jq(
    awk_command: str | None,
    tmp_path: Path,
) -> None:
    if BASH is None:
        pytest.skip("Bash runner is unavailable")
    if awk_command is None:
        pytest.skip("requested awk implementation is unavailable")
    tool_dir = tmp_path / "bin"
    tool_dir.mkdir()
    (tool_dir / "awk").symlink_to(awk_command)
    required = (
        "basename",
        "dirname",
        "mktemp",
        "realpath",
        "rm",
        "sed",
        "sha256sum",
        "tr",
        "wc",
    )
    for name in required:
        source = shutil.which(name)
        if source is None:
            pytest.skip(f"required POSIX test tool is unavailable: {name}")
        (tool_dir / name).symlink_to(source)
    result = _run(
        (BASH, str(POSIX_SCRIPT)),
        "source-id",
        "--source-json",
        json.dumps(_vectors()[0]["descriptor"], separators=(",", ":")),
        "--marketplace-key",
        _vectors()[0]["marketplaceKey"],
        env={"PATH": str(tool_dir)},
    )
    assert json.loads(result.stdout)["marketplaceId"] == _vectors()[0]["marketplaceId"]
    unicode_result = _run(
        (BASH, str(POSIX_SCRIPT)),
        "source-id",
        "--source-json",
        json.dumps({"source": "opaque", "id": "urn:example:caf\u00e9"}),
        "--marketplace-key",
        "Unicode",
        env={"PATH": str(tool_dir), "LC_ALL": "C"},
    )
    assert json.loads(unicode_result.stdout)["canonical"] == "opaque:urn:example:caf\u00e9"


def test_posix_json_query_separator_cannot_forge_nested_paths(tmp_path: Path) -> None:
    if BASH is None:
        pytest.skip("Bash runner is unavailable")
    payload = tmp_path / "marketplace" / "payloads" / "agent-example"
    payload.mkdir(parents=True)
    manifest = tmp_path / "marketplace" / "marketplace.json"
    manifest.write_text(
        '{"name":"forged","metadata\\u001cpluginRoot":"payloads",'
        '"plugins":[{"name":"agent-example","source":"payloads/agent-example"}]}',
        encoding="utf-8",
    )
    result = _run(
        (BASH, str(POSIX_SCRIPT)),
        "resolve",
        "--copilot-home",
        tmp_path / "copilot",
        "--durable-home",
        tmp_path / "durable",
        "--payload-root",
        payload,
        "--plugin-id",
        "agent-example",
        check=False,
    )
    assert result.returncode != 0
    assert "reserved query separator" in result.stderr


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")
def test_newline_bearing_source_values_match_powershell() -> None:
    descriptor = {"source": "opaque", "id": "urn:example:value", "ref": "line\n"}
    source_json = json.dumps(descriptor, separators=(",", ":"))
    expected = json.loads(
        _run(
            (
                str(POWERSHELL),
                "-NoProfile",
                "-File",
                str(LIB / "installation-context.ps1"),
            ),
            "source-id",
            "-SourceJson",
            source_json,
            "-MarketplaceKey",
            "Newline",
            direct=True,
        ).stdout
    )
    for _, command in RUNNERS:
        assert json.loads(
            _run(
                command,
                "source-id",
                "--source-json",
                source_json,
                "--marketplace-key",
                "Newline",
                direct=True,
            ).stdout
        ) == expected


@pytest.mark.skipif(POWERSHELL_COMMAND is None, reason="PowerShell is not installed")
def test_direct_entrypoints_preserve_controlled_cli_failure() -> None:
    assert POWERSHELL_COMMAND is not None
    for command in (PYTHON_COMMAND, POWERSHELL_COMMAND):
        result = _run(command, "source-id", direct=True, check=False)
        assert result.returncode == 1
        assert "requires" in result.stderr
