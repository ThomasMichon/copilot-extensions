"""Every resident proves protected-cache admission before opening endpoints."""

import asyncio
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import sys
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

from agent_vault import cache, config, launch, service, service_generation, serving_context


TASK_ROOT = r"C:\Program Files\Vault"
LAUNCHER = rf'-File "{TASK_ROOT}\service.ps1"'
OWNER_SID = "S-1-5-21-1-2-3-1001"


def _task_xml(actions: str, *, policy: str = "Parallel", owner: str = OWNER_SID) -> bytes:
    return (
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<Principals><Principal><LogonType>InteractiveToken</LogonType>"
        f"<UserId>{escape(owner)}</UserId><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>"
        f"<Settings><MultipleInstancesPolicy>{policy}</MultipleInstancesPolicy></Settings>"
        f"<Actions>{actions}</Actions></Task>"
    ).encode()


def _exec(command: str, arguments: str) -> str:
    return f"<Exec><Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments></Exec>"


@pytest.fixture
def paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    monkeypatch.setenv(config.HOME_ENV, str(root))
    monkeypatch.setenv(config.RUN_DIR_ENV, str(root / "run"))
    monkeypatch.setenv(cache.CACHE_DIR_ENV, str(root / "cache"))
    monkeypatch.setattr(config, "SOCKET_PATH", str(root / "vault.sock"))
    return root


def test_noninteractive_windows_never_reads_or_serves_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: True)
    monkeypatch.setattr(serving_context, "get_cache", lambda: pytest.fail("read outside cache owner"))
    monkeypatch.setattr(service, "_serve", lambda *args: pytest.fail("opened a listener"))

    with pytest.raises(serving_context.ServingContextError, match="Session 0, S4U") as caught:
        asyncio.run(service.run_server(service.VaultService()))
    assert caught.value.code == "context_mismatch"


def test_primary_refusal_does_not_replace_cache_or_use_replica(
    paths: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import cache_machine

    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(cache, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: True)
    directory = paths / "cache"
    directory.mkdir(parents=True)
    primary = directory / "credential-cache.enc"
    primary.write_bytes(b"malformed protected cache")
    monkeypatch.setattr(cache_machine, "read_store", lambda _: pytest.fail("used a replica"))

    with pytest.raises(serving_context.ServingContextError, match="primary protected cache") as caught:
        serving_context.verify()
    assert caught.value.code == "cache_primary_unreadable"
    assert primary.read_bytes() == b"malformed protected cache"
    assert list(directory.iterdir()) == [primary]


@pytest.mark.parametrize("predecessor_attested", [False, True])
def test_headless_updater_requests_successor_while_predecessor_is_running(
    paths: Path, monkeypatch: pytest.MonkeyPatch, predecessor_attested: bool,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(service, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(service_generation, "selected", lambda: True)
    monkeypatch.setattr(launch, "spawn_service", lambda *args: pytest.fail("spawned from updater"))
    monkeypatch.delenv(config.TASK_NAME_ENV, raising=False)
    monkeypatch.setattr(serving_context, "_task_installation_root", lambda _task: PureWindowsPath(TASK_ROOT))
    monkeypatch.setattr(serving_context, "no_window_kwargs", lambda: {"creationflags": 0x08000000})
    monkeypatch.setattr(serving_context, "_current_user_sid", lambda: OWNER_SID)
    health = {
        "ok": True, "pid": 2, "generation_protocol": service_generation.PROTOCOL,
        "accepting_work": True, "runtime_generation": service_generation.PROCESS_GENERATION,
        "serving_context": {
            "state": "verified", "context": "windows-interactive", "primary_at_start": "readable",
        },
    }
    resident = dict(health, pid=1, runtime_generation=service_generation.PROCESS_GENERATION + "-older")
    if not predecessor_attested:
        resident.pop("serving_context")
    monkeypatch.setattr(service_generation, "endpoint_health", lambda _: resident)
    invocations: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal resident
        assert kwargs == {"capture_output": True, "timeout": 10, "creationflags": 0x08000000}
        invocations.append(argv)
        if argv[1] == "/Run":
            resident = health
        return SimpleNamespace(
            returncode=0,
            stdout=_task_xml(_exec(
                "conhost.exe", f"--headless powershell.exe -NoProfile -WindowStyle Hidden {LAUNCHER}",
            )),
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert service_generation.ensure_selected(timeout=1)
    assert invocations == [
        ["schtasks.exe", "/Query", "/TN", "AgentVault", "/XML"],
        ["schtasks.exe", "/Run", "/TN", "AgentVault"],
    ]


def test_stale_s4u_task_is_never_triggered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: True)

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        assert argv[1] == "/Query"
        return SimpleNamespace(
            returncode=0, stdout=b"<Task><Principals><Principal><LogonType>S4U</LogonType>"
            b"</Principal></Principals></Task>",
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(serving_context.ServingContextError, match="no enabled, limited interactive"):
        launch.request_interactive_owner()


def test_headless_start_refuses_a_task_that_would_ignore_its_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: True)

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        assert argv[1] == "/Query"
        return SimpleNamespace(
            returncode=0, stdout=b"<Task><Principals><Principal>"
            b"<LogonType>InteractiveToken</LogonType></Principal></Principals>"
            b"<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy></Settings></Task>",
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(serving_context.ServingContextError, match="cannot start a successor"):
        launch.request_interactive_owner()


@pytest.mark.parametrize("actions", [
    _exec("not-vault.exe", LAUNCHER),
    _exec(r"C:\Other\powershell.exe", LAUNCHER),
    _exec("powershell.exe", r'-File "C:\Other\service.ps1"'),
    _exec("powershell.exe", f"{LAUNCHER} unexpected"),
    _exec("powershell.exe", LAUNCHER) * 2,
])
def test_headless_start_never_runs_foreign_or_ambiguous_tasks(
    monkeypatch: pytest.MonkeyPatch, actions: str,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_task_installation_root", lambda _task: PureWindowsPath(TASK_ROOT))
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: True)

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        assert argv[1] == "/Query"
        return SimpleNamespace(returncode=0, stdout=_task_xml(actions))

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(serving_context.ServingContextError, match="installation's managed service.ps1"):
        launch.request_interactive_owner()


@pytest.mark.parametrize(("registered", "resolved", "accepted"), [
    (r"EXAMPLE\Owner", OWNER_SID, True),
    (r"EXAMPLE\Other", "S-1-5-21-1-2-3-1002", False),
    (r"EXAMPLE\Unknown", None, False),
    ("", None, False),
])
def test_headless_start_requires_the_current_vault_user(
    monkeypatch: pytest.MonkeyPatch, registered: str, resolved: str | None, accepted: bool,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_task_installation_root", lambda _task: PureWindowsPath(TASK_ROOT))
    monkeypatch.setattr(serving_context, "_current_user_sid", lambda: OWNER_SID)
    invocations: list[str] = []

    def resolve(account: str) -> str:
        assert account == registered
        if resolved is None:
            raise OSError("account not mapped")
        return resolved

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        invocations.append(argv[1])
        return SimpleNamespace(
            returncode=0, stdout=_task_xml(_exec("powershell.exe", LAUNCHER), owner=registered),
        )

    monkeypatch.setattr(serving_context, "_task_user_sid", resolve)
    monkeypatch.setattr(subprocess, "run", run)
    failure = serving_context.ServingContextError("context_mismatch", "not interactive")
    if accepted:
        assert serving_context.use_interactive_task(failure)
        assert invocations == ["/Query", "/Run"]
    else:
        with pytest.raises(serving_context.ServingContextError, match="current Vault user's account"):
            serving_context.use_interactive_task(failure)
        assert invocations == ["/Query"]


@pytest.mark.parametrize("stable_launcher", [True, False])
def test_redirected_runtime_uses_its_default_task_at_the_stable_installation_root(
    monkeypatch: pytest.MonkeyPatch, stable_launcher: bool,
) -> None:
    profile = PureWindowsPath(r"C:\Users\Vault Owner")
    stable = profile / ".agent-vault"
    selected = profile / ".copilot-extensions" / "apps" / "agent-vault"
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv(config.TASK_NAME_ENV, raising=False)
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    monkeypatch.setattr(config, "home_dir", lambda: Path(str(selected)))
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: True)
    monkeypatch.setattr(serving_context, "_current_user_sid", lambda: OWNER_SID)
    registered_root = stable if stable_launcher else selected
    arguments = f'--headless powershell.exe -NoProfile -File "{registered_root / "service.ps1"}"'
    invocations: list[str] = []

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        invocations.append(argv[1])
        assert argv[3] == "AgentVault"
        action = _exec("conhost.exe", arguments).replace(
            "</Exec>", f"<WorkingDirectory>{registered_root}</WorkingDirectory></Exec>",
        )
        return SimpleNamespace(returncode=0, stdout=_task_xml(action))

    monkeypatch.setattr(subprocess, "run", run)
    if stable_launcher:
        assert launch.request_interactive_owner()
        assert invocations == ["/Query", "/Run"]
    else:
        with pytest.raises(serving_context.ServingContextError, match="installation's managed service.ps1"):
            launch.request_interactive_owner()
        assert invocations == ["/Query"]


@pytest.mark.skipif(sys.platform == "win32", reason="Unix filesystem and UID checks")
def test_macos_socket_parent_permits_only_system_tmp_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    system_tmp = Path("/private/tmp")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "resolve", lambda _path: system_tmp)
    monkeypatch.setattr(
        Path, "lstat",
        lambda path: SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | stat.S_ISVTX | 0o777)
        if path == system_tmp else pytest.fail("checked the symbolic link instead of its target"),
    )
    serving_context._unix_directory(Path("/tmp"), "socket parent", 1000, shared_socket_parent=True)
    with pytest.raises(serving_context.ServingContextError, match="socket parent"):
        serving_context._unix_directory(Path("/other-tmp"), "socket parent", 1000, shared_socket_parent=True)


@pytest.mark.skipif(sys.platform == "win32", reason="Unix filesystem and UID checks")
def test_unix_refuses_redirected_runtime_and_foreign_endpoint(
    paths: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: False)
    paths.mkdir(mode=0o700)
    assert serving_context.verify()["context"] == "unix-user"
    socket = Path(config.SOCKET_PATH)
    socket.touch()
    with pytest.raises(serving_context.ServingContextError, match="not a socket"):
        serving_context.verify()
    socket.unlink()
    target = paths / "other"
    target.mkdir()
    (paths / "run").symlink_to(target, target_is_directory=True)
    with pytest.raises(serving_context.ServingContextError, match="rendezvous directory"):
        serving_context.verify()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix filesystem and UID checks")
@pytest.mark.parametrize("location", ["runtime root", "rendezvous directory", "socket parent"])
def test_unix_requires_canonical_launch_paths(
    paths: Path, monkeypatch: pytest.MonkeyPatch, location: str,
) -> None:
    monkeypatch.setattr(config, "IS_WINDOWS", False)
    monkeypatch.setattr(serving_context, "cache_enabled_state", lambda: False)
    paths.mkdir(mode=0o700)
    (paths / "child").mkdir()
    assert serving_context.verify()["context"] == "unix-user"
    candidate = paths / "child" / ".."
    if location == "runtime root":
        monkeypatch.setattr(config, "home_dir", lambda: candidate)
    elif location == "rendezvous directory":
        monkeypatch.setenv(config.RUN_DIR_ENV, str(candidate / "run"))
    else:
        monkeypatch.setattr(config, "SOCKET_PATH", str(candidate / "vault.sock"))
    with pytest.raises(serving_context.ServingContextError, match=location) as caught:
        serving_context.verify()
    assert caught.value.code == "context_mismatch"
