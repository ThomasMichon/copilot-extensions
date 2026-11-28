"""Real filesystem and independent-consumer contracts for venue preparation."""

import json
import hashlib
import base64
import io
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

from plugin_resolve.plugin_auth import plugin_management_environment
from plugin_resolve.preparation import prepare
from plugin_resolve.reflection import build_plan
from plugin_resolve.registration import _installation_home, atomic_json, register_prepared
from plugin_resolve.resolve import resolve_repo_plugins
from plugin_resolve.conventions import SETTINGS_RELS
from plugin_resolve.reflection import selection_spec, selection_cli_args
from plugin_resolve.settings import read_repo_settings


@pytest.mark.parametrize("outcome", ["completed", "timeout", "cancelled"])
def test_credential_lookup_reaps_real_helper_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from plugin_resolve import plugin_auth

    identity, heartbeat = tmp_path / "helper-pid", tmp_path / "heartbeat"
    helper = (
        "import os,time\n"
        "from pathlib import Path\n"
        f"Path({str(identity)!r}).write_text(str(os.getpid()))\n"
        f"path=Path({str(heartbeat)!r})\n"
        "while True:\n"
        " path.write_text(str(time.monotonic_ns()))\n"
        " time.sleep(0.02)\n"
    )
    command = (
        "import subprocess,sys,time\n"
        "from pathlib import Path\n"
        f"subprocess.Popen([sys.executable,'-c',{helper!r}],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))\n"
        f"while not Path({str(heartbeat)!r}).exists(): time.sleep(0.01)\n"
        + ("print('password=fixture-value')" if outcome == "completed" else "time.sleep(60)")
    )
    if outcome == "cancelled":
        if os.name == "nt":
            popen = subprocess.Popen

            def cancelling_popen(*args: Any, **kwargs: Any) -> Any:
                process: Any = popen(*args, **kwargs)
                communicate = process.communicate

                def cancel_once(*args: Any, **kwargs: Any) -> Any:
                    process.communicate = communicate
                    try:
                        communicate(*args, **{**kwargs, "timeout": 5})
                    except subprocess.TimeoutExpired:
                        assert heartbeat.exists()
                        raise KeyboardInterrupt
                    pytest.fail("Credential fixture exited before cancellation")

                process.communicate = cancel_once
                return process

            monkeypatch.setattr("plugin_resolve.receiver.subprocess.Popen", cancelling_popen)
        else:
            def cancel_wait(*args: Any) -> Any:
                deadline = time.monotonic() + 5
                while not heartbeat.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert heartbeat.exists()
                raise KeyboardInterrupt

            monkeypatch.setattr("plugin_resolve.receiver.select.select", cancel_wait)

    def run() -> subprocess.CompletedProcess[str]:
        return plugin_auth._credential_run(
            [sys.executable, "-c", command], input="", cwd=tmp_path, env=dict(os.environ),
            timeout=5 if outcome == "timeout" else 10,
        )

    if outcome == "completed":
        result = run()
        assert result.returncode == 0
        assert result.stdout.strip() == "password=fixture-value"
    else:
        exception = KeyboardInterrupt if outcome == "cancelled" else subprocess.TimeoutExpired
        with pytest.raises(exception):
            run()

    assert heartbeat.exists(), "The descendant must really have started"
    before = heartbeat.read_bytes()
    time.sleep(0.2)
    assert heartbeat.read_bytes() == before
    pid = int(identity.read_text())
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(handle, 0) == 0
            finally:
                kernel.CloseHandle(handle)
    else:
        status = Path(f"/proc/{pid}/stat")
        if status.exists():
            assert status.read_text().rsplit(")", 1)[1].split()[0] == "Z"
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


def init_checkout(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet", str(path)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def git_status(path: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"], text=True, capture_output=True,
        check=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def local_plan(
    root: Path, name: str = "sample", marketplace: str = "local",
) -> dict[str, Any]:
    payload = root / ".ai" / name
    payload.mkdir(parents=True, exist_ok=True)
    atomic_json(payload / "plugin.json", {
        "name": name, "version": "1.2.3", "author": {"name": "Synthetic Publisher"},
    })
    atomic_json(root / ".ai" / "marketplace.json", {
        "name": marketplace, "owner": {"name": "Synthetic Publisher"},
        "description": "Synthetic native marketplace",
        "plugins": [{"name": name, "source": name, "version": "1.2.3"}],
    })
    settings = root / ".github" / "copilot"
    settings.mkdir(parents=True, exist_ok=True)
    atomic_json(settings / "settings.json", {
        "enabledPlugins": {f"{name}@{marketplace}": True},
        "extraKnownMarketplaces": {
            marketplace: {"source": {"source": "directory", "path": "./.ai"}},
        },
    })
    return build_plan([{"source": f"{name}@{marketplace}"}], [root])


@pytest.mark.parametrize("convention", [(".github", "copilot"), (".claude",)])
@pytest.mark.parametrize("mode", ["copy", "reference"])
@pytest.mark.parametrize("controller", [False, True])
def test_missing_override_is_exact_and_preserves_authored_settings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, convention: tuple[str, ...], mode: str, controller: bool,
) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    local_plan(target, name="support")
    init_checkout(target)
    settings_path = target / ".github" / "copilot" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"]["sample@local"] = True
    settings_path.unlink()
    settings_path = target.joinpath(*convention, "settings.json")
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(settings_path, settings)
    before = settings_path.read_bytes()
    specs: list[dict[str, Any]] = [{"source": "sample@local"}]
    roots = [host] if controller else []
    request = {"repo": str(target), **build_plan(specs, roots, local_mode=mode), "local_mode": mode}
    with pytest.raises(ValueError, match="Required local plugin is absent"):
        prepare(request)
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()
    specs[0]["allow_missing"] = True
    request = {"repo": str(target), **build_plan(specs, roots, local_mode=mode), "local_mode": mode}
    diagnostics: list[dict[str, Any]] = []
    expected = {"support@local": str((target / ".ai" / "support").resolve())}
    assert prepare(request, diagnostics=diagnostics) == expected
    assert prepare(request) == expected
    assert settings_path.read_bytes() == before
    overlay = read_repo_settings(target)
    assert overlay.enabled["sample@local"] is True
    assert "explicit allow_missing override" in caplog.text
    assert {"source": "sample@local", "status": "missing-local-allowed"} in diagnostics
    # A different missing source is not excused by the selected override.
    settings["enabledPlugins"]["other@local"] = True
    atomic_json(settings_path, settings)
    with pytest.raises(ValueError, match="Required local plugin is absent: other@local"):
        prepare(request)


@pytest.mark.parametrize("enabled", [True, False])
def test_present_optional_plugin_keeps_target_enablement(tmp_path: Path, enabled: bool) -> None:
    target = tmp_path / "target"
    local_plan(target)
    init_checkout(target)
    settings_path = target / ".github" / "copilot" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"]["sample@local"] = enabled
    atomic_json(settings_path, settings)
    plan = build_plan([{"source": "sample@local", "allow_missing": True}], [])
    result = prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert result == ({"sample@local": str((target / ".ai" / "sample").resolve())} if enabled else {})


@pytest.mark.parametrize("mode", ["copy", "reference"])
def test_missing_override_retires_only_stale_owned_marketplace(tmp_path: Path, mode: str) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode=mode)
    assert "sample@local" in prepare({"repo": str(target), **plan, "local_mode": mode})
    catalog = target / ".ai" / "marketplace.json"
    catalog.parent.mkdir()
    atomic_json(catalog, {"name": "local", "owner": {"name": "Synthetic"}, "plugins": []})
    settings_path = target / ".github" / "copilot" / "settings.json"
    atomic_json(settings_path, {
        "enabledPlugins": {"sample@local": True},
        "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./.ai"}}},
    })
    before = settings_path.read_bytes()
    plan = build_plan([{"source": "sample@local", "allow_missing": True}], [host], local_mode=mode)
    assert prepare({"repo": str(target), **plan, "local_mode": mode}) == {}
    assert settings_path.read_bytes() == before
    overlay = json.loads(settings_path.with_name("settings.local.json").read_text())
    assert "local" not in overlay["extraKnownMarketplaces"]


def test_missing_override_blocks_dependency_from_authored_retained_alias(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    local_plan(target, name="native")
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    prepare({"repo": str(target), **plan, "local_mode": "reference"})
    alias = next(source for source in read_repo_settings(target).enabled if source.startswith("sample@"))
    assert alias != "sample@local"
    settings_path = target / ".github" / "copilot" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"].update({alias: True, "retired@local": True})
    atomic_json(settings_path, settings)
    manifest_path = host / ".ai" / "sample" / "plugin.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dependencies"] = ["retired"]
    atomic_json(manifest_path, manifest)
    before = settings_path.read_bytes()
    plan = build_plan([{"source": "retired@local", "allow_missing": True}], [])
    with pytest.raises(ValueError, match="Required dependency was omitted"):
        prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert settings_path.read_bytes() == before


@pytest.mark.parametrize("metadata", [
    None, [], {"pluginRoot": 123}, {"pluginRoot": None}, {"pluginRoot": False}, "absolute-root",
])
def test_missing_override_rejects_malformed_empty_catalog_metadata(tmp_path: Path, metadata: object) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    catalog = target / ".ai" / "marketplace.json"
    catalog.parent.mkdir()
    if metadata == "absolute-root":
        metadata = {"pluginRoot": str(catalog.parent.resolve())}
    atomic_json(catalog, {
        "name": "local", "owner": {"name": "Synthetic"}, "plugins": [], "metadata": metadata,
    })
    settings = target / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    atomic_json(settings, {
        "enabledPlugins": {"retired@local": True},
        "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./.ai"}}},
    })
    plan = build_plan([{"source": "retired@local", "allow_missing": True}], [])
    with pytest.raises(ValueError, match="malformed marketplace metadata"):
        prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert not settings.with_name("settings.local.json").exists()


@pytest.mark.parametrize("failure", ["dependency", "broken-payload", "wrong-identity", "malformed"])
def test_missing_override_does_not_weaken_required_or_invalid_sources(tmp_path: Path, failure: str) -> None:
    target = tmp_path / "target"
    local_plan(target, name="support")
    init_checkout(target)
    settings_path = target / ".github" / "copilot" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"]["sample@local"] = True
    atomic_json(settings_path, settings)
    catalog_path = target / ".ai" / "marketplace.json"
    catalog = json.loads(catalog_path.read_text())
    if failure == "dependency":
        manifest_path = target / ".ai" / "support" / "plugin.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["dependencies"] = ["sample@local"]
        atomic_json(manifest_path, manifest)
    elif failure == "broken-payload":
        catalog["plugins"].append({"name": "sample", "source": "../outside"})
    elif failure == "wrong-identity":
        catalog["name"] = "foreign"
    else:
        catalog["plugins"] = {}
    atomic_json(catalog_path, catalog)
    plan = build_plan([{"source": "sample@local", "allow_missing": True}], [])
    with pytest.raises(ValueError):
        prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_optional_absent_producer_survives_plan_and_cli_roundtrip(tmp_path: Path) -> None:
    from plugin_resolve.reflection import selection_json

    local_plan(tmp_path)
    spec = {"source": "retired@local", "enable": False, "allow_missing": True}
    plan = build_plan([spec], [tmp_path])
    assert plan["plugins"] == [{**spec, "resolve_on_target": True}]
    args = selection_cli_args(spec)
    assert args[0] == "--stage-plugin-spec"
    assert selection_json(args[1]) == spec
    for value in ("true", 1, None):
        with pytest.raises(ValueError, match="allow_missing"):
            selection_spec({**spec, "allow_missing": value})


def test_streamed_receiver_honors_missing_override_without_controller_marketplace(tmp_path: Path) -> None:
    from plugin_resolve.reflection import build_prepare_python

    target, profile = tmp_path / "target", tmp_path / "profile"
    local_plan(target, name="support")
    init_checkout(target)
    profile.mkdir()
    settings_path = target / ".github" / "copilot" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"]["retired@local"] = True
    atomic_json(settings_path, settings)
    before = settings_path.read_bytes()
    plan = build_plan([{"source": "retired@local", "allow_missing": True}], [])
    entry = tmp_path / "receiver.py"
    entry.write_text(build_prepare_python(plan, str(target)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(entry)], capture_output=True, text=True, timeout=60,
        env={**os.environ, "HOME": str(profile), "USERPROFILE": str(profile)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert "retired@local" in result.stderr and "allow_missing" in result.stderr
    assert settings_path.read_bytes() == before
    prepared = json.loads(next(
        line.removeprefix("__VENUE_PLUGINS__") for line in result.stdout.splitlines()
        if line.startswith("__VENUE_PLUGINS__")
    ))
    assert prepared == {"support@local": str((target / ".ai" / "support").resolve())}


def test_reference_mode_is_direct_repeatable_and_never_writes_source_catalog(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    init_checkout(target)
    catalog = host / ".ai" / "marketplace.json"
    before = catalog.read_bytes()
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    item = plan["plugins"][0]
    assert "archive" not in item and "local_path" not in item
    request = {"repo": str(target), **plan, "local_mode": "reference"}
    expected = {"sample@local": str((host / ".ai" / "sample").resolve())}
    assert prepare(request) == expected
    assert prepare(request) == expected
    assert catalog.read_bytes() == before
    assert not list((target / ".git").rglob("snapshots"))
    assert not list((target / ".git").rglob("marketplace.json"))
    assert resolve_repo_plugins(target).resolved == {
        source: Path(path) for source, path in expected.items()
    }
    # Independent consumer reads the actual disk overlay, not the prepare result.
    result = subprocess.run(
        [sys.executable, "-c",
         "import json,sys; from plugin_resolve.resolve import resolve_repo_plugins; "
         "r=resolve_repo_plugins(sys.argv[1]); assert not r.unresolved; "
         "print(json.dumps({k:str(v) for k,v in r.resolved.items()}))", str(target)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        capture_output=True, text=True, check=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(result.stdout) == expected
    path = target / ".github" / "copilot" / "settings.local.json"
    value = json.loads(path.read_text())
    value["enabledPlugins"]["sample@local"] = False
    atomic_json(path, value)
    assert prepare(request) == {}


def test_reference_mode_native_authority_and_recovery(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    local_plan(target)
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    request = {"repo": str(target), **plan, "local_mode": "reference"}
    expected = {"sample@local": str((target / ".ai" / "sample").resolve())}
    assert prepare(request) == expected
    assert prepare({"repo": str(target), "plugins": [], "local_mode": "reference"}) == expected


def test_reference_requires_opt_in_and_validates_again_before_publication(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    with pytest.raises(ValueError, match="explicit reference mode"):
        prepare({"repo": str(target), **plan})
    (host / ".ai" / "marketplace.json").unlink()
    with pytest.raises(ValueError, match="reference no longer resolves"):
        prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_explicit_environment_reaches_git_and_installer_without_mutating_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plugin_resolve.plugin_auth._git_token", lambda *args, **kwargs: None)
    target = tmp_path / "target"
    init_checkout(target)
    calls = []
    run = subprocess.run

    def capture(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs["env"])
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", capture)
    environment = {**os.environ, "VENUE_EXPLICIT_ENV": "child-only", "GIT_DIR": "invalid"}
    prepare({"repo": str(target), "plugins": []}, environment=environment)
    assert calls and all(env["VENUE_EXPLICIT_ENV"] == "child-only" for env in calls)
    assert all("GIT_DIR" not in env for env in calls)
    assert "VENUE_EXPLICIT_ENV" not in os.environ

    calls.clear()
    environment["VENUE_CALL_LOG"] = str(tmp_path / "installer-calls.jsonl")
    environment["VENUE_EXPECTED_SETTINGS_SHA256"] = hashlib.sha256(
        (target / ".github" / "copilot" / "settings.local.json").read_bytes(),
    ).hexdigest()
    origin = {"source": {"source": "github", "repo": "example/synthetic"}}
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare({
        "repo": str(target), "plugins": [{"source": "sample@remote", "enable": True, "marketplace": origin}],
    }, environment=environment, copilot_command=command)
    assert "sample@remote" in result
    assert all(env["VENUE_EXPLICIT_ENV"] == "child-only" for env in calls)
    assert [json.loads(line)["argv"][:2] for line in
            Path(environment["VENUE_CALL_LOG"]).read_text().splitlines()] == [
        ["plugin", "install"],
    ]


def test_native_installer_uses_github_auth_without_changing_the_launch_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "plugin_resolve.plugin_auth._git_token", lambda *args, **kwargs: "repository-value",
    )
    target = tmp_path / "target"
    init_checkout(target)
    environment = {
        **os.environ,
        "GH_TOKEN": "repository-value",
        "COPILOT_GITHUB_TOKEN": "inference-value",
        "VENUE_EXPECTED_GITHUB_TOKEN": "repository-value",
    }
    before = dict(environment)
    origin = {"source": {"source": "github", "repo": "example/synthetic"}}
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare({
        "repo": str(target),
        "plugins": [{"source": "sample@remote", "enable": True, "marketplace": origin}],
    }, environment=environment, copilot_command=command)
    assert "sample@remote" in result
    assert environment == before
    assert "repository-value" not in (target / ".github" / "copilot" / "settings.local.json").read_text()


def test_plugin_failure_redacts_the_exact_opaque_child_credential() -> None:
    from plugin_resolve.preparation import _failure

    token = "opaque-value-without-a-recognizable-prefix"
    failure = _failure(
        "installation", "sample@remote",
        subprocess.CompletedProcess(["copilot", "plugin", "install"], 1, "", token),
        environment={"COPILOT_GITHUB_TOKEN": token},
    )
    assert token not in str(failure)
    assert "[redacted]" in str(failure)


@pytest.mark.parametrize("binary", [False, True])
def test_maintenance_timeout_redacts_both_streams_without_changing_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary: bool,
) -> None:
    token = "opaque-repository-value"
    monkeypatch.setattr("plugin_resolve.plugin_auth._git_token", lambda *args, **kwargs: token)
    target = tmp_path / "target"
    init_checkout(target)
    environment = {**os.environ, "COPILOT_GITHUB_TOKEN": "inference-value"}
    before = dict(environment)
    diagnostic = token.encode() if binary else token
    failure = subprocess.TimeoutExpired(
        ["synthetic-copilot"], 240, output=diagnostic, stderr=diagnostic,
    )
    run = subprocess.run

    def timeout(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[:2] == [sys.executable, "synthetic-copilot"]:
            assert kwargs["env"]["COPILOT_GITHUB_TOKEN"] == token
            raise failure
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        prepare({
            "repo": str(target),
            "plugins": [{
                "source": "sample@remote", "enable": True,
                "marketplace": {"source": {"source": "github", "repo": "example/synthetic"}},
            }],
        }, environment=environment, copilot_command=(sys.executable, "synthetic-copilot"))
    assert caught.value is failure
    assert failure.output == failure.stderr == (b"[redacted]" if binary else "[redacted]")
    assert environment == before


def test_reference_concurrent_registration_retains_both_selected_sets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from plugin_resolve import preparation as module

    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    init_checkout(target)
    catalog = host / ".ai" / "marketplace.json"
    value = json.loads(catalog.read_text())
    extra = host / ".ai" / "extra"
    extra.mkdir()
    atomic_json(extra / "plugin.json", {"name": "extra", "version": "1.0.0"})
    value["plugins"].append({"name": "extra", "source": "extra"})
    atomic_json(catalog, value)
    barrier = threading.Barrier(2, timeout=10)
    register = register_prepared

    def overlap(*args: Any, **kwargs: Any) -> dict[str, str]:
        barrier.wait()
        return register(*args, **kwargs)

    monkeypatch.setattr(module, "register_prepared", overlap)
    requests = [
        {"repo": str(target), **build_plan([{"source": source}], [host], local_mode="reference"),
         "local_mode": "reference"}
        for source in ("sample@local", "extra@local")
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prepare, requests))
    assert all(results)
    assert set(resolve_repo_plugins(target).resolved) == {"sample@local", "extra@local"}


def test_reference_atomic_failure_keeps_previous_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    init_checkout(target)
    path = target / ".github" / "copilot" / "settings.local.json"
    path.parent.mkdir(parents=True)
    atomic_json(path, {"unrelated": "preserved"})
    before = path.read_bytes()
    original = os.replace

    def fail(source: str | Path, destination: str | Path) -> None:
        if Path(destination) == path:
            raise OSError("synthetic interrupted publication")
        return original(source, destination)

    monkeypatch.setattr(os, "replace", fail)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    with pytest.raises(OSError, match="interrupted publication"):
        prepare({"repo": str(target), **plan, "local_mode": "reference"})
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.pending"))


@pytest.mark.parametrize("value, expected", [
    ("sample@local", {"source": "sample@local", "enable": True}),
    ("/p/one with spaces=false", {"source": "/p/one with spaces=false", "enable": True}),
    ({"source": "C:\\plugins\\one with spaces=false", "enable": False},
     {"source": "C:\\plugins\\one with spaces=false", "enable": False}),
    ({"source": "sample@local"}, {"source": "sample@local", "enable": True}),
    ({"source": "/p/one with spaces", "enable": False},
     {"source": "/p/one with spaces", "enable": False}),
])
def test_selection_specs_and_unambiguous_cli_args(value: object, expected: dict[str, Any]) -> None:
    assert selection_spec(value) == expected
    assert selection_cli_args(value) == [
        "--stage-plugin" if expected["enable"] else "--stage-plugin-disabled", expected["source"],
    ]


@pytest.mark.parametrize("value", [
    None, [], "", "  ", {}, {"source": ""}, {"source": 1},
    {"source": "sample@local", "enable": "false"},
    {"source": "sample@local", "enable": 0},
    {"source": "sample@local", "enable": None},
])
def test_selection_specs_reject_non_boolean_flags_and_empty_sources(value: object) -> None:
    with pytest.raises(ValueError):
        selection_spec(value)
    with pytest.raises(ValueError):
        selection_cli_args(value)


def _expect_installer_settings(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    local = target / ".github" / "copilot" / "settings.local.json"
    if local.exists():
        monkeypatch.setenv("VENUE_EXPECTED_SETTINGS_SHA256", hashlib.sha256(local.read_bytes()).hexdigest())
    else:
        monkeypatch.delenv("VENUE_EXPECTED_SETTINGS_SHA256", raising=False)


@pytest.mark.parametrize("layer", SETTINGS_RELS)
def test_every_native_remote_layer_overrides_overlapping_host_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: tuple[str, ...]) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    path = target.joinpath(*layer)
    path.parent.mkdir(parents=True, exist_ok=True)
    origin = {"source": {"source": "github", "repo": "example/native-marketplace"}}
    atomic_json(path, {
        "enabledPlugins": {"native@remote": True}, "extraKnownMarketplaces": {"remote": origin},
    })
    host = local_plan(tmp_path / "host", name="native", marketplace="remote")
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    _expect_installer_settings(monkeypatch, target)
    first = prepare({"repo": str(target), **host}, copilot_command=command)
    payload = Path(first["native@remote"])
    assert payload.parents[2] == _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", "native@remote", origin)
    assert json.loads((payload / "plugin.json").read_text())["version"] == "2.3.4"
    assert list((target / ".git").rglob(".installation-complete.json"))
    assert prepare({"repo": str(target), **host}, copilot_command=command) == first
    receipt = json.loads((target / ".git" / "copilot-venue-plugins" / "ownership.json").read_text())
    assert "remote" not in receipt["marketplaceOrigins"]

    # A lower, still-authored file changes in place; a generated projection is
    # not authority to retain the previous origin.
    changed = json.loads(path.read_text())
    replacement = {"source": {"source": "github", "repo": "example/replacement-marketplace"}}
    changed["extraKnownMarketplaces"]["remote"] = replacement
    atomic_json(path, changed)
    _expect_installer_settings(monkeypatch, target)
    again = prepare({"repo": str(target), **host}, copilot_command=command)
    assert again["native@remote"] != first["native@remote"]
    assert len(list((target / ".git").rglob(".installation-complete.json"))) == 2


@pytest.mark.parametrize("layer", SETTINGS_RELS)
def test_native_local_origin_reloads_payload_and_new_catalog_entries(tmp_path: Path, layer: tuple[str, ...]) -> None:
    target = tmp_path / "target"
    local_plan(target)
    base = target / ".github" / "copilot" / "settings.json"
    original = json.loads(base.read_text())
    path = target.joinpath(*layer)
    if path != base:
        base.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, original)
    init_checkout(target)
    first = prepare({"repo": str(target), "plugins": []})
    manifest = target / ".ai" / "sample" / "plugin.json"
    value = json.loads(manifest.read_text())
    value["version"] = "1.2.4"
    atomic_json(manifest, value)
    again = prepare({"repo": str(target), "plugins": []})
    assert json.loads((Path(again["sample@local"]) / "plugin.json").read_text())["version"] == "1.2.4"
    assert Path(first["sample@local"]).is_dir()
    extra = target / ".ai" / "extra"
    extra.mkdir()
    atomic_json(extra / "plugin.json", {"name": "extra", "version": "2.0.0"})
    catalog = target / ".ai" / "marketplace.json"
    value = json.loads(catalog.read_text())
    value["plugins"].append({"name": "extra", "source": "extra", "version": "2.0.0"})
    atomic_json(catalog, value)
    value = json.loads(path.read_text())
    value["enabledPlugins"]["extra@local"] = True
    atomic_json(path, value)
    result = prepare({"repo": str(target), "plugins": []})
    assert set(result) == {"sample@local", "extra@local"}
    assert json.loads((Path(result["extra@local"]) / "plugin.json").read_text())["version"] == "2.0.0"


@pytest.mark.parametrize("layer", SETTINGS_RELS)
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("repeated", [False, True])
def test_all_operator_enable_layers_win_both_directions_first_and_repeated(
    tmp_path: Path, layer: tuple[str, ...], native: bool, repeated: bool,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["enable"] = not native
    if repeated:
        prepare({"repo": str(target), **plan})
    path = target.joinpath(*layer)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = json.loads(path.read_text()) if path.exists() else {}
    value.setdefault("enabledPlugins", {})["sample@local"] = native
    atomic_json(path, value)
    for _ in range(2):
        result = prepare({"repo": str(target), **plan})
        assert read_repo_settings(target).enabled["sample@local"] is native
        assert ("sample@local" in result) is native


def test_native_layer_order_wins_behind_owned_generated_values(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    prepare({"repo": str(target), **plan})
    for layer, enabled in zip(SETTINGS_RELS[:-1], (False, True, False)):
        path = target.joinpath(*layer)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, {"enabledPlugins": {"sample@local": enabled}})
    assert prepare({"repo": str(target), **plan}) == {}
    assert read_repo_settings(target).enabled["sample@local"] is False
    path = target.joinpath(*SETTINGS_RELS[-1])
    data = json.loads(path.read_text())
    data["enabledPlugins"]["sample@local"] = True
    atomic_json(path, data)
    plan["plugins"][0]["enable"] = False
    assert "sample@local" in prepare({"repo": str(target), **plan})


def test_underlying_operator_disable_applies_even_without_another_host_selection(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    prepare({"repo": str(target), **local_plan(tmp_path / "host")})
    atomic_json(target / ".github" / "copilot" / "settings.json", {
        "enabledPlugins": {"sample@local": False},
    })
    assert prepare({"repo": str(target), "plugins": []}) == {}
    assert read_repo_settings(target).enabled["sample@local"] is False


def test_operator_enable_edit_relinquishes_ownership_even_when_returning_to_old_value(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["enable"] = False
    prepare({"repo": str(target), **plan})
    path = target / ".github" / "copilot" / "settings.local.json"
    data = json.loads(path.read_text())
    data["enabledPlugins"]["sample@local"] = True
    atomic_json(path, data)
    assert "sample@local" in prepare({"repo": str(target), **plan})
    data = json.loads(path.read_text())
    data["enabledPlugins"]["sample@local"] = False
    atomic_json(path, data)
    plan["plugins"][0]["enable"] = True
    assert prepare({"repo": str(target), **plan}) == {}
    receipt = json.loads((target / ".git" / "copilot-venue-plugins" / "ownership.json").read_text())
    assert "sample@local" not in receipt["enabledPlugins"]


def test_explicit_former_projection_path_does_not_reacquire_operation_ownership(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    first = prepare({"repo": str(target), **plan})
    path = target / ".github" / "copilot" / "settings.local.json"
    original = json.loads(path.read_text())["extraKnownMarketplaces"]["local"]
    other = tmp_path / "other"
    local_plan(other)
    data = json.loads(path.read_text())
    data["extraKnownMarketplaces"]["local"] = {
        "source": {"source": "directory", "path": str(other / ".ai")},
    }
    atomic_json(path, data)
    prepare({"repo": str(target), **plan})
    data = json.loads(path.read_text())
    data["extraKnownMarketplaces"]["local"] = original
    atomic_json(path, data)
    result = prepare({"repo": str(target), **plan})
    assert Path(result["sample@local"]).is_relative_to(Path(original["source"]["path"]))
    assert Path(first["sample@local"]).is_dir()
    assert json.loads(path.read_text())["extraKnownMarketplaces"]["local"] == original
    receipt = json.loads((target / ".git" / "copilot-venue-plugins" / "ownership.json").read_text())
    assert "local" not in receipt["extraKnownMarketplaces"]


def test_saved_authored_local_remote_origin_outweighs_new_lower_base_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    local = target / ".github" / "copilot" / "settings.local.json"
    local.parent.mkdir(parents=True)
    origin = {"source": {"source": "github", "repo": "example/local-authority"}}
    atomic_json(local, {"enabledPlugins": {"native@remote": True},
                        "extraKnownMarketplaces": {"remote": origin}})
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    _expect_installer_settings(monkeypatch, target)
    first = prepare({"repo": str(target), "plugins": []}, copilot_command=command)
    atomic_json(local.with_name("settings.json"), {
        "extraKnownMarketplaces": {"remote": {"source": {"source": "github", "repo": "example/lower"}}},
    })
    assert prepare({"repo": str(target), "plugins": []}, copilot_command=command) == first


def test_real_prepare_and_independent_consumer(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    init_checkout(target)
    plan = local_plan(host)
    result = prepare({"repo": str(target), **plan})
    assert set(result) == {"sample@local"}
    assert (Path(result["sample@local"]) / "plugin.json").is_file()
    assert prepare({"repo": str(target), **plan}) == result
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    consumer = subprocess.run(
        [sys.executable, "-c",
         "import sys,json;from plugin_resolve import resolve_repo_plugins;"
         "print(json.dumps(sorted(resolve_repo_plugins(sys.argv[1]).resolved)))", str(target)],
        env=env, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(consumer.stdout) == ["sample@local"]


def test_consecutive_complete_selections_prune_only_stale_owned_enablement(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    first = prepare({"repo": str(target), **local_plan(tmp_path / "first", name="sample")})
    second = prepare({"repo": str(target), **local_plan(tmp_path / "second", name="second")})
    assert set(second) == {"second@local"}
    assert set(resolve_repo_plugins(target).resolved) == {"second@local"}
    assert "sample@local" not in read_repo_settings(target).enabled
    assert prepare({"repo": str(target), "plugins": []}) == {}
    assert resolve_repo_plugins(target).resolved == {}
    assert all(Path(path).is_dir() for path in [*first.values(), *second.values()])


@pytest.mark.parametrize("layer", SETTINGS_RELS)
@pytest.mark.parametrize("decision", [False, True])
def test_authored_decisions_survive_empty_selection_and_owned_projection_pruning(
    tmp_path: Path, layer: tuple[str, ...], decision: bool,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    first = prepare({"repo": str(target), **local_plan(tmp_path / "host")})
    path = target.joinpath(*layer)
    value = json.loads(path.read_text()) if path.exists() else {}
    if layer == SETTINGS_RELS[-1] and decision:
        # Make the operator edit observable instead of forging receipt ownership.
        value["enabledPlugins"]["sample@local"] = False
        atomic_json(path, value)
        prepare({"repo": str(target), "plugins": []})
        value = json.loads(path.read_text())
    value.setdefault("enabledPlugins", {})["sample@local"] = decision
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, value)
    for _ in range(2):
        result = prepare({"repo": str(target), "plugins": []})
        assert read_repo_settings(target).enabled["sample@local"] is decision
        assert ("sample@local" in result) is decision
        assert set(resolve_repo_plugins(target).resolved) == set(result)
    assert Path(first["sample@local"]).is_dir()


@pytest.mark.parametrize("initial", [False, True])
def test_pruning_preserves_owned_value_changed_after_initial_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bool) -> None:
    from plugin_resolve import preparation as module

    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["enable"] = initial
    prepare({"repo": str(target), **plan})
    register = register_prepared
    interleaved: list[bool] = []

    def publish_after_snapshot(*args: Any, **kwargs: Any) -> dict[str, str]:
        if not interleaved:
            interleaved.append(True)
            changed = build_plan([{"source": "sample@local", "enable": not initial}], [tmp_path / "host"])
            prepare({"repo": str(target), **changed})
        return register(*args, **kwargs)

    monkeypatch.setattr(module, "register_prepared", publish_after_snapshot)
    result = prepare({"repo": str(target), "plugins": []})
    assert read_repo_settings(target).enabled["sample@local"] is (not initial)
    assert ("sample@local" in result) is (not initial)
    assert set(resolve_repo_plugins(target).resolved) == set(result)
    assert prepare({"repo": str(target), "plugins": []}) == {}
    assert "sample@local" not in read_repo_settings(target).enabled


def test_sibling_assets_and_explicit_disable_survive(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    init_checkout(target)
    local_plan(host)
    sibling = host / ".ai" / "support"
    sibling.mkdir()
    (sibling / "guide.md").write_text("support")
    skill = host / ".ai" / "sample" / "skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("[guide](../../../support/guide.md)")
    plan = build_plan([{"source": "sample@local"}], [host])
    result = prepare({"repo": str(target), **plan})
    assert (Path(result["sample@local"]).parent / "support" / "guide.md").read_text() == "support"
    path = target / ".github" / "copilot" / "settings.local.json"
    data = json.loads(path.read_text())
    data["enabledPlugins"]["sample@local"] = False
    data["unrelated"] = {"retained": True}
    atomic_json(path, data)
    assert prepare({"repo": str(target), **plan}) == {}
    assert json.loads(path.read_text())["unrelated"] == {"retained": True}


def test_failed_copy_never_publishes_settings(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["archive"] = "broken"
    target = tmp_path / "target"
    init_checkout(target)
    with pytest.raises(Exception):
        prepare({"repo": str(target), **plan})
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_concurrent_subprocess_registration_retains_both(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    plans = [local_plan(tmp_path / f"host-{name}", name) for name in ("first", "second")]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    ready = tmp_path / "ready"
    ready.mkdir()
    child_script = """
import contextlib,json,sys,time
from pathlib import Path
from plugin_resolve import preparation as module
original=module.checkout_lock
@contextlib.contextmanager
def overlap(directory):
    if directory.parent.name == 'marketplaces':
        (Path(sys.argv[2])/sys.argv[3]).write_text('initial snapshot read')
        deadline=time.monotonic()+15
        while len(list(Path(sys.argv[2]).iterdir())) != 2:
            assert time.monotonic()<deadline, 'other initial snapshot did not arrive'
            time.sleep(0.01)
    with original(directory):
        yield
module.checkout_lock=overlap
module.prepare(json.loads(sys.argv[1]))
"""
    # Concurrent means both complete preparations have read their initial
    # snapshot before either publishes; a later complete preparation may prune.
    children = [
        subprocess.Popen(
            [sys.executable, "-c", child_script,
             json.dumps({"repo": str(target), **plan}), str(ready), str(index)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for index, plan in enumerate(plans)
    ]
    for child in children:
        _out, err = child.communicate(timeout=30)
        assert child.returncode == 0, err
    assert set(resolve_repo_plugins(target).resolved) == {"first@local", "second@local"}
    assert set(prepare({"repo": str(target), **plans[1]})) == {"second@local"}
    assert prepare({"repo": str(target), "plugins": []}) == {}


@pytest.mark.parametrize("layer", SETTINGS_RELS)
@pytest.mark.parametrize("changed", [False, True])
def test_local_origin_change_during_install_refuses_before_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: tuple[str, ...], changed: bool) -> None:
    from plugin_resolve import preparation as module

    target = tmp_path / "target"
    local_plan(target)
    base = target / ".github" / "copilot" / "settings.json"
    operator_path = target.joinpath(*layer)
    if operator_path != base:
        data = json.loads(base.read_text())
        base.unlink()
        operator_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(operator_path, data)
    init_checkout(target)
    first = prepare({"repo": str(target), "plugins": []})
    replacement = tmp_path / "replacement"
    local_plan(replacement)
    manifest = replacement / ".ai" / "sample" / "plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = "9.8.7"
    atomic_json(manifest, data)
    state = target / ".git" / "copilot-venue-plugins"
    settings = target / ".github" / "copilot" / "settings.local.json"
    catalog = target / ".ai" / "marketplace.json"
    receipt = state / "ownership.json"
    before = settings.read_bytes(), catalog.read_bytes(), receipt.read_bytes()
    _expect_installer_settings(monkeypatch, target)
    install = module._install
    edits = []

    def interleave(*args: Any, **kwargs: Any) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        installed = install(*args, **kwargs)
        data = json.loads(operator_path.read_text())
        if changed:
            data["extraKnownMarketplaces"]["local"] = {
                "source": {"source": "directory", "path": str(replacement / ".ai")},
            }
        atomic_json(operator_path, data)
        edits.append(operator_path.read_bytes())
        return installed

    monkeypatch.setattr(module, "_install", interleave)
    request = _remote_request(target)
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    if changed:
        with pytest.raises(ValueError, match="local marketplace origin changed"):
            prepare(request, copilot_command=command)
        assert operator_path.read_bytes() == edits[0]
        assert settings.read_bytes() == (edits[0] if operator_path == settings else before[0])
        assert catalog.read_bytes() == before[1]
        assert receipt.read_bytes() == before[2]
        assert not (state / "marketplaces" / "synthetic" / "marketplace.json").exists()
    else:
        result = prepare(request, copilot_command=command)
        assert set(result) == {"sample@local", "remote@synthetic"}
        assert json.loads((Path(result["sample@local"]) / "plugin.json").read_text())["version"] == "1.2.3"
    assert Path(first["sample@local"]).is_dir()


def test_real_remote_install_and_copy_both_precede_registration(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    plan["plugins"].append({
        "source": "remote@synthetic", "enable": True,
        "marketplace": {"source": {"source": "github", "repo": "example/marketplace"}},
    })
    target = tmp_path / "target"
    init_checkout(target)
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare({"repo": str(target), **plan}, copilot_command=command)
    assert set(result) == {"sample@local", "remote@synthetic"}
    assert all((Path(path) / "plugin.json").exists() for path in result.values())


@pytest.mark.parametrize("layer", SETTINGS_RELS)
@pytest.mark.parametrize("late", ["missing-local", "remote", "resolved-local", "disabled"])
def test_operator_enable_during_install_is_validated_before_any_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: tuple[str, ...], late: str,
) -> None:
    from plugin_resolve import preparation as module

    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(target, name="late", marketplace="operator")
    base = target / ".github" / "copilot" / "settings.json"
    data = json.loads(base.read_text())
    data["enabledPlugins"] = {}
    data["extraKnownMarketplaces"]["new-remote"] = {
        "source": {"source": "github", "repo": "example/late-marketplace"},
    }
    atomic_json(base, data)
    init_checkout(target)
    local_plan(host)
    manifest_path = host / ".ai" / "sample" / "plugin.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dependencies"] = ["unselected-companion"]
    atomic_json(manifest_path, manifest)
    plan = build_plan([{"source": "sample@local"}], [host])
    baseline_diagnostics: list[dict[str, Any]] = []
    baseline = prepare({"repo": str(target), **plan}, diagnostics=baseline_diagnostics)
    assert set(baseline) == {"sample@local"}
    assert any(item["status"] == "outside-selection" for item in baseline_diagnostics)
    state = target / ".git" / "copilot-venue-plugins"
    local = target / ".github" / "copilot" / "settings.local.json"
    published_catalog = state / "marketplaces" / "local" / "marketplace.json"
    receipt = state / "ownership.json"
    previous = local.read_bytes(), published_catalog.read_bytes(), receipt.read_bytes()
    _expect_installer_settings(monkeypatch, target)
    source = {
        "remote": "late@new-remote", "resolved-local": "late@operator",
    }.get(late, "late@local")
    enabled = late != "disabled"
    operator_path = target.joinpath(*layer)
    written = []
    install = module._install

    def interleave(*args: Any, **kwargs: Any) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        result = install(*args, **kwargs)
        value = json.loads(operator_path.read_text()) if operator_path.exists() else {}
        value.setdefault("enabledPlugins", {})[source] = enabled
        operator_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(operator_path, value)
        written.append(operator_path.read_bytes())
        return result

    monkeypatch.setattr(module, "_install", interleave)
    plan["plugins"].append({
        "source": "remote@synthetic", "enable": True,
        "marketplace": {"source": {"source": "github", "repo": "example/installer-marketplace"}},
    })
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    diagnostics: list[dict[str, Any]] = []
    request = {"repo": str(target), **plan}
    if late in {"missing-local", "remote"}:
        with pytest.raises(ValueError, match=source):
            prepare(request, copilot_command=command, diagnostics=diagnostics)
        assert written
        assert local.read_bytes() == (written[0] if operator_path == local else previous[0])
        assert published_catalog.read_bytes() == previous[1]
        assert receipt.read_bytes() == previous[2]
        assert operator_path.read_bytes() == written[0]
        assert not (state / "marketplaces" / "synthetic" / "marketplace.json").exists()
        assert source in resolve_repo_plugins(target).unresolved
        assert "remote@synthetic" not in read_repo_settings(target).enabled
    else:
        result = prepare(request, copilot_command=command, diagnostics=diagnostics)
        assert written
        assert read_repo_settings(target).enabled[source] is enabled
        assert (source in result) is enabled
        resolution = resolve_repo_plugins(target)
        assert set(resolution.resolved) | set(resolution.unresolved) == set(result)
        assert resolution.unresolved == ["remote@synthetic"]
        assert any(
            item["dependency"] == "unselected-companion@local" and item["status"] == "outside-selection"
            for item in diagnostics
        )


@pytest.mark.parametrize("layer", SETTINGS_RELS[:-1])
@pytest.mark.parametrize("mode", [
    "changed-remote", "changed-local", "inactive-remote", "cached-remote", "no-origin", "direct-local",
])
def test_late_enabled_owned_projection_requires_current_origin_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: tuple[str, ...], mode: str) -> None:
    from plugin_resolve import preparation as module

    target = tmp_path / "target"
    init_checkout(target)
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["enable"] = False
    operator_path = target.joinpath(*layer)
    original_remote = {"source": {"source": "github", "repo": "example/original-catalog"}}
    if mode in {"changed-remote", "inactive-remote", "cached-remote"}:
        operator_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(operator_path, {
            "enabledPlugins": {"sample@local": False},
            "extraKnownMarketplaces": {"local": original_remote},
        })
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    assert prepare({"repo": str(target), **plan}, copilot_command=command) == {}
    state = target / ".git" / "copilot-venue-plugins"
    local = target / ".github" / "copilot" / "settings.local.json"
    catalog = state / "marketplaces" / "local" / "marketplace.json"
    if mode in {"changed-remote", "inactive-remote", "cached-remote"}:
        catalog = _installation_home(state / "marketplaces", "sample@local", original_remote) / ".installation-complete.json"
    receipt = state / "ownership.json"
    before = local.read_bytes(), catalog.read_bytes(), receipt.read_bytes()
    assert read_repo_settings(target).enabled["sample@local"] is False
    replacement = tmp_path / "replacement"
    local_plan(replacement)
    path = replacement / ".ai" / "sample" / "plugin.json"
    value = json.loads(path.read_text())
    value["version"] = "9.8.7"
    atomic_json(path, value)
    install = module._install
    edits = []
    _expect_installer_settings(monkeypatch, target)

    def interleave(*args: Any, **kwargs: Any) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        installed = install(*args, **kwargs)
        chosen = local if mode == "direct-local" else operator_path
        value = json.loads(chosen.read_text()) if chosen.exists() else {}
        value.setdefault("enabledPlugins", {})["sample@local"] = mode != "inactive-remote"
        if mode in {"changed-remote", "inactive-remote"}:
            value.setdefault("extraKnownMarketplaces", {})["local"] = {
                "source": {"source": "github", "repo": "example/new-authority"},
            }
        elif mode in {"changed-local", "direct-local"}:
            value.setdefault("extraKnownMarketplaces", {})["local"] = {
                "source": {"source": "directory", "path": str(replacement / ".ai")},
            }
        chosen.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(chosen, value)
        edits.append((chosen, chosen.read_bytes()))
        return installed

    monkeypatch.setattr(module, "_install", interleave)
    if mode in {"changed-remote", "changed-local"}:
        with pytest.raises(ValueError, match="native.*origin.*not prepared"):
            prepare(_remote_request(target), copilot_command=command)
        assert edits
        assert edits[0][0].read_bytes() == edits[0][1]
        assert (local.read_bytes(), catalog.read_bytes(), receipt.read_bytes()) == before
        assert not (state / "marketplaces" / "synthetic" / "marketplace.json").exists()
    else:
        result = prepare(_remote_request(target), copilot_command=command)
        assert edits
        assert ("sample@local" in result) is (mode != "inactive-remote")
        resolution = resolve_repo_plugins(target)
        assert set(resolution.resolved) | set(resolution.unresolved) == set(result)
        if mode == "cached-remote":
            assert Path(result["sample@local"]).parents[2] == _installation_home(state / "marketplaces", "sample@local", original_remote)
            assert json.loads((Path(result["sample@local"]) / "plugin.json").read_text())["version"] == "2.3.4"
        if mode == "direct-local":
            assert Path(result["sample@local"]) == (replacement / ".ai" / "sample").resolve()


@pytest.mark.parametrize("origin", [
    {"source": "git", "url": "https://example.invalid/catalog.git"},
    {"source": "github", "repo": "example/catalog"},
])
@pytest.mark.parametrize("omit_author", [False, True])
def test_remote_installed_catalog_and_entry_survive_without_plugin_authorship(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: dict[str, str], omit_author: bool,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    catalog: dict[str, Any] = {
        "name": "synthetic", "owner": {"name": "Catalog Steward", "email": "catalog@example.invalid"},
        "description": "Catalog description", "metadata": {"pluginRoot": "./plugins", "tag": "retained"},
        "plugins": [{
            "name": "remote", "source": "./plugins/remote", "version": "2.3.4",
            "author": {"name": "Catalog Entry Author"}, "description": "Entry description",
            "category": "testing", "keywords": ["retained"], "strict": False,
        }],
    }
    path = tmp_path / "remote-catalog.json"
    atomic_json(path, catalog)
    monkeypatch.setenv("VENUE_MARKETPLACE_CATALOG", str(path))
    if omit_author:
        monkeypatch.setenv("VENUE_OMIT_PLUGIN_AUTHOR", "1")
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    request = {"repo": str(target), "plugins": [{
        "source": "remote@synthetic", "enable": True, "marketplace": {"source": origin},
    }]}
    original_request = json.dumps(request)
    result = prepare(request, copilot_command=command)
    root = target / ".git" / "copilot-venue-plugins" / "marketplaces" / "synthetic"
    home = Path(result["remote@synthetic"]).parents[2]
    receipt_path = home / ".installation-complete.json"
    receipt = json.loads(receipt_path.read_text())
    published = {**receipt["catalog"], "plugins": [receipt["entry"]]}
    assert published["owner"] == catalog["owner"]
    assert published["description"] == catalog["description"]
    assert published["metadata"] == {"tag": "retained"}
    entry = next(item for item in published["plugins"] if item["name"] == "remote")
    assert entry == catalog["plugins"][0]
    assert home.name != "installed-plugins"
    assert not (home / "cache").exists()
    monkeypatch.setenv("VENUE_FAIL_INSTALL", "1")
    assert prepare(json.loads(original_request), copilot_command=command) == result
    assert json.loads(receipt_path.read_text()) == receipt
    assert not (root / "marketplace.json").exists()
    assert read_repo_settings(target).marketplaces["synthetic"] == {"source": origin}


def _remote_request(target: Path) -> dict[str, Any]:
    return {"repo": str(target), "plugins": [{
        "source": "remote@synthetic", "enable": True,
        "marketplace": {"source": {"source": "github", "repo": "example/catalog"}},
    }]}


def test_remote_cache_uses_native_catalog_over_distinct_legacy_and_nested_lookalikes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    catalogs = []
    for label in ("native", "legacy", "nested"):
        value = {
            "name": "synthetic", "owner": {"name": label + " publisher"},
            "description": label + " catalog",
            "plugins": [{
                "name": "remote", "source": "./remote", "version": "2.3.4",
                "description": label + " entry", "keywords": [label], "strict": label != "native",
            }, {"name": label + "-only", "source": "./other", "version": "1.0.0"}],
        }
        path = tmp_path / (label + "-catalog.json")
        atomic_json(path, value)
        catalogs.append((path, value))
    monkeypatch.setenv("VENUE_MARKETPLACE_CATALOG", str(catalogs[0][0]))
    monkeypatch.setenv("VENUE_LEGACY_CATALOG", str(catalogs[1][0]))
    monkeypatch.setenv("VENUE_NESTED_CATALOG", str(catalogs[2][0]))
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    first = prepare(_remote_request(target), copilot_command=command)
    home = Path(first["remote@synthetic"]).parents[2]
    assert catalogs[0][1] != catalogs[1][1]
    publication = json.loads((home / ".installation-complete.json").read_text())
    published = {**publication["catalog"], "plugins": [publication["entry"]]}
    assert published["owner"] == catalogs[0][1]["owner"]
    assert published["description"] == "native catalog"
    entry = next(item for item in published["plugins"] if item["name"] == "remote")
    assert entry["description"] == "native entry"
    assert entry["keywords"] == ["native"] and entry["strict"] is False
    assert prepare(_remote_request(target), copilot_command=command) == first
    assert json.loads((home / ".installation-complete.json").read_text()) == publication


def test_installed_metadata_ignores_nested_only_clones_and_cache_files(tmp_path: Path) -> None:
    from plugin_resolve.preparation import _installed_metadata

    home = tmp_path / "installation"
    cache = home / "cache" / "marketplaces"
    document = {
        "name": "synthetic", "owner": {"name": "Synthetic Publisher"},
        "plugins": [{"name": "remote", "source": "./remote", "version": "1.0.0"}],
    }
    nested = cache / "not-a-marketplace" / "tests" / ".github" / "plugin"
    nested.mkdir(parents=True)
    atomic_json(nested / "marketplace.json", document)
    atomic_json(cache / "freshness.json", document)
    (cache / "catalog.lock").write_text("locked", encoding="utf-8")
    assert _installed_metadata(home, "remote@synthetic", required=False) is None
    with pytest.raises(ValueError, match="missing or ambiguous"):
        _installed_metadata(home, "remote@synthetic")


def test_installed_metadata_still_rejects_competing_clone_roots(tmp_path: Path) -> None:
    from plugin_resolve.preparation import _installed_metadata

    home = tmp_path / "installation"
    cache = home / "cache" / "marketplaces"
    for label in ("one", "two"):
        root = cache / label
        root.mkdir(parents=True)
        atomic_json(root / "marketplace.json", {
            "name": "synthetic", "owner": {"name": label + " publisher"},
            "plugins": [{"name": "remote", "source": "./remote", "version": "1.0.0"}],
        })
    with pytest.raises(ValueError, match="missing or ambiguous"):
        _installed_metadata(home, "remote@synthetic", required=False)


@pytest.mark.parametrize("linked", ["clone", "manifest"])
def test_installed_metadata_refuses_linked_clone_or_selected_manifest(tmp_path: Path, linked: str) -> None:
    from plugin_resolve.preparation import _installed_metadata

    home = tmp_path / "installation"
    cache = home / "cache" / "marketplaces"
    cache.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    atomic_json(outside / "marketplace.json", {
        "name": "synthetic", "owner": {"name": "Synthetic Publisher"},
        "plugins": [{"name": "remote", "source": "./remote", "version": "1.0.0"}],
    })
    try:
        if linked == "clone":
            (cache / "clone").symlink_to(outside, target_is_directory=True)
        else:
            root = cache / "clone"
            root.mkdir()
            (root / "marketplace.json").symlink_to(outside / "marketplace.json")
    except OSError:
        pytest.skip("native symlink creation is unavailable")
    with pytest.raises(ValueError, match="Linked"):
        _installed_metadata(home, "remote@synthetic")


def _recorded_native_calls(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_one_preparation_shares_one_native_cache_per_marketplace_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    target = tmp_path / "target"
    init_checkout(target)
    origin = {"source": {"source": "github", "repo": "example/catalog"}}
    request = {"repo": str(target), "plugins": [
        {"source": f"{name}@synthetic", "enable": True, "marketplace": origin}
        for name in ("a", "b")
    ]}
    result = prepare(request, copilot_command=command)
    assert set(result) == {"a@synthetic", "b@synthetic"}
    calls = _recorded_native_calls(log)
    assert [call["argv"][:3] for call in calls] == [["plugin", "install", "a@synthetic"],
                                                    ["plugin", "install", "b@synthetic"]]
    # The second plugin reuses the first one's warm clone; equal cache paths alone prove nothing.
    assert [call["full_clone"] for call in calls] == [True, False]
    caches = {call["cache"] for call in calls}
    assert len(caches) == 1
    cache = Path(caches.pop())
    # The shared cache lives in the repository's Git directory, never the working tree.
    assert (target / ".git").resolve() in cache.resolve().parents
    assert cache.is_dir()


def _native_cache_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[tuple[str, ...], Path]:
    """Wrap the synthetic installer: record whether each call starts from a cold cache
    (a full clone) and make the fake clone carry the Git identity a real clone has."""
    fixture = Path(__file__).parent / "fixtures" / "venue_installer.py"
    wrapper = tmp_path / "counting_installer.py"
    wrapper.write_text(
        "import json, os, runpy, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"FIXTURE = {str(fixture)!r}\n"
        "cache = Path(os.environ['COPILOT_CACHE_HOME'])\n"
        "clone = cache / 'marketplaces' / 'opaque-clone'\n"
        "record = {'argv': sys.argv[1:], 'cache': str(cache), 'full_clone': not clone.exists()}\n"
        "with Path(os.environ['VENUE_CLONE_LOG']).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(record) + '\\n')\n"
        "if os.environ.get('VENUE_BLOCK') and os.environ['VENUE_BLOCK'] in ' '.join(sys.argv[1:]):\n"
        "    Path(os.environ['VENUE_BLOCKED_FLAG']).write_text('blocked')\n"
        "    for _ in range(600):\n"
        "        if Path(os.environ['VENUE_RELEASE_FLAG']).exists():\n"
        "            break\n"
        "        time.sleep(0.1)\n"
        "    else:\n"
        "        raise SystemExit('VENUE_RELEASE_FLAG was never set')\n"
        "code = 0\n"
        "try:\n"
        "    sys.argv[0] = FIXTURE\n"
        "    runpy.run_path(FIXTURE, run_name='__main__')\n"
        "except SystemExit as stop:\n"
        "    code = stop.code or 0\n"
        "if not code and clone.is_dir():\n"
        "    def git(*arguments):\n"
        "        return subprocess.run(\n"
        "            ['git', '-C', str(clone), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',\n"
        "             '-c', 'commit.gpgsign=false', *arguments],\n"
        "            check=True, capture_output=True, text=True).stdout.strip()\n"
        "    revision = os.environ['VENUE_REMOTE_REVISION']\n"
        "    if record['full_clone']:\n"
        "        subprocess.run(['git', 'init', '--quiet', str(clone)], check=True)\n"
        "        settings = json.loads((Path(os.environ['COPILOT_HOME']) / 'settings.json').read_text())\n"
        "        origin = next(iter(settings['extraKnownMarketplaces'].values()))['source']\n"
        "        git('remote', 'add', 'origin', origin.get('url') or 'https://github.com/' + origin['repo'] + '.git')\n"
        "        git('commit', '--allow-empty', '--quiet', '-m', revision)\n"
        "    elif sys.argv[1:3] == ['plugin', 'marketplace'] and git('log', '-1', '--format=%s') != revision:\n"
        "        git('commit', '--allow-empty', '--quiet', '-m', revision)\n"
        "raise SystemExit(code)\n",
        encoding="utf-8",
    )
    log = tmp_path / "native-clones.jsonl"
    monkeypatch.setenv("VENUE_CLONE_LOG", str(log))
    monkeypatch.setenv("VENUE_REMOTE_REVISION", "rev-1")
    return (sys.executable, str(wrapper)), log


def _worktrees(first: Path, *others: Path) -> None:
    """One repository with several linked worktrees: they share one Git common directory."""
    init_checkout(first)

    def git(*arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(first), *arguments], check=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "--quiet", "-m", "init")
    for other in others:
        git("worktree", "add", "--quiet", "--detach", str(other))


def test_second_independent_preparation_reuses_the_native_cache_without_a_full_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second = tmp_path / "first", tmp_path / "second"
    _worktrees(first, second)
    one = prepare(_remote_request(first), copilot_command=command)
    two = prepare(_remote_request(second), copilot_command=command)
    calls = _recorded_native_calls(log)
    assert [call["argv"][:3] for call in calls] == [
        ["plugin", "install", "remote@synthetic"],
        ["plugin", "marketplace", "update"], ["plugin", "install", "remote@synthetic"],
    ]
    assert [call["full_clone"] for call in calls] == [True, False, False]
    assert len({call["cache"] for call in calls}) == 1
    assert (first / ".git").resolve() in Path(calls[0]["cache"]).resolve().parents
    assert one["remote@synthetic"] != two["remote@synthetic"]


def test_changed_revision_refreshes_the_native_cache_instead_of_recloning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second = tmp_path / "first", tmp_path / "second"
    _worktrees(first, second)
    prepare(_remote_request(first), copilot_command=command)
    monkeypatch.setenv("VENUE_REMOTE_REVISION", "rev-2")
    prepare(_remote_request(second), copilot_command=command)
    calls = _recorded_native_calls(log)
    clone = Path(calls[0]["cache"]) / "marketplaces" / "opaque-clone"
    subject = subprocess.run(
        ["git", "-C", str(clone), "log", "-1", "--format=%s"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert subject == "rev-2"
    assert [call["full_clone"] for call in calls] == [True, False, False]


@pytest.mark.parametrize("damage", ["head", "origin", "marker"])
def test_unusable_native_cache_is_discarded_with_an_explicit_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, damage: str,
) -> None:
    import logging

    from plugin_resolve.preparation import _NATIVE_CACHE_MARKER

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second, third = tmp_path / "first", tmp_path / "second", tmp_path / "third"
    _worktrees(first, second, third)
    prepare(_remote_request(first), copilot_command=command)
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    git = cache / "marketplaces" / "opaque-clone" / ".git"
    if damage == "head":
        # A HEAD naming a commit this clone does not have (dangling), not just any text.
        (git / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    elif damage == "origin":
        (git / "config").write_text(
            '[remote "origin"]\n\turl = https://github.com/other/catalog.git\n', encoding="utf-8",
        )
    else:
        (cache.parent / _NATIVE_CACHE_MARKER).unlink()
    caplog.set_level(logging.WARNING, logger="plugin-resolve")
    context: dict[str, Any] = {}
    assert "remote@synthetic" in prepare(
        _remote_request(second), copilot_command=command, prepared_context=context,
    )
    assert [item["status"] for item in context["native_cache"]] == ["native-cache-discarded"]
    assert "native-cache-discarded" in caplog.text
    calls = _recorded_native_calls(log)[1:]
    assert [(call["argv"][:2], call["full_clone"]) for call in calls] == [(["plugin", "install"], True)]
    caplog.clear()
    context = {}
    assert "remote@synthetic" in prepare(
        _remote_request(third), copilot_command=command, prepared_context=context,
    )
    assert [item["status"] for item in context["native_cache"]] == ["native-cache-reused"]
    assert "native-cache" not in caplog.text
    assert [call["full_clone"] for call in _recorded_native_calls(log)[2:]] == [False, False]


def test_native_cache_failures_stay_observable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin_resolve.preparation import _NATIVE_CACHE_MARKER

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second, third, fourth = (tmp_path / name for name in ("first", "second", "third", "fourth"))
    _worktrees(first, second, third, fourth)
    monkeypatch.setenv("VENUE_FAIL_INSTALL", "1")
    with pytest.raises(RuntimeError, match="Required plugin installation failed"):
        prepare(_remote_request(first), copilot_command=command)
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    assert not cache.exists(), "an incomplete clone must not persist for later preparations"
    monkeypatch.delenv("VENUE_FAIL_INSTALL")
    prepare(_remote_request(second), copilot_command=command)
    assert [call["full_clone"] for call in _recorded_native_calls(log)] == [True, True]
    monkeypatch.setenv("VENUE_FAIL_REFRESH", "1")
    with pytest.raises(RuntimeError, match="Required marketplace refresh failed"):
        prepare(_remote_request(third), copilot_command=command)
    # A failed refresh never falls back to stale content and does not leave a cache that
    # every later preparation would reuse; the error still propagated above.
    assert not cache.exists()
    assert not (cache.parent / _NATIVE_CACHE_MARKER).exists()
    monkeypatch.delenv("VENUE_FAIL_REFRESH")
    prepare(_remote_request(fourth), copilot_command=command)
    assert _recorded_native_calls(log)[-1]["full_clone"] is True


def test_new_plugin_of_a_reused_marketplace_refreshes_before_its_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first = tmp_path / "first"
    _worktrees(first)
    origin = {"source": {"source": "github", "repo": "example/catalog"}}

    def request(*names: str) -> dict[str, Any]:
        return {"repo": str(first), "plugins": [
            {"source": f"{name}@synthetic", "enable": True, "marketplace": origin} for name in names
        ]}

    prepare(request("a"), copilot_command=command)
    _expect_installer_settings(monkeypatch, first)
    # "a" is receipt-reusable and runs no native command; "b" is new and must not install
    # from a stale cache.
    prepare(request("a", "b"), copilot_command=command)
    calls = _recorded_native_calls(log)[1:]
    assert [call["argv"][:3] for call in calls] == [
        ["plugin", "marketplace", "update"], ["plugin", "install", "b@synthetic"],
    ]
    assert [call["full_clone"] for call in calls] == [False, False]


def test_cache_lock_is_held_per_marketplace_not_for_the_whole_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second = tmp_path / "first", tmp_path / "second"
    _worktrees(first, second)
    blocked, release = tmp_path / "blocked.flag", tmp_path / "release.flag"
    monkeypatch.setenv("VENUE_BLOCK", "@beta")
    monkeypatch.setenv("VENUE_BLOCKED_FLAG", str(blocked))
    monkeypatch.setenv("VENUE_RELEASE_FLAG", str(release))

    def request(target: Path, *plugins: tuple[str, str]) -> dict[str, Any]:
        return {"repo": str(target), "plugins": [{
            "source": f"{name}@{market}", "enable": True,
            "marketplace": {"source": {"source": "github", "repo": f"example/{market}"}},
        } for market, name in plugins]}

    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            prepare(request(first, ("alpha", "a"), ("beta", "b")), copilot_command=command)
        except BaseException as error:  # reported by the main thread below
            outcome["error"] = error

    worker = threading.Thread(target=run)
    worker.start()
    try:
        deadline = time.monotonic() + 120
        while not blocked.exists():
            assert worker.is_alive() and time.monotonic() < deadline, outcome
            time.sleep(0.1)
        # Preparation 1 is inside marketplace "beta"; "alpha" is complete and unlocked.
        prepare(request(second, ("alpha", "a")), copilot_command=command)
    finally:
        release.write_text("go", encoding="utf-8")
        worker.join(120)
    assert not worker.is_alive(), "preparation 1 never finished"
    assert "error" not in outcome, outcome.get("error")
    calls = _recorded_native_calls(log)
    assert [call["argv"][:3] for call in calls] == [
        ["plugin", "install", "a@alpha"], ["plugin", "install", "b@beta"],
        ["plugin", "marketplace", "update"], ["plugin", "install", "a@alpha"],
    ]
    assert [call["full_clone"] for call in calls] == [True, True, False, False]


def test_marker_write_failure_degrades_the_cache_but_keeps_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugin_resolve.preparation as preparation

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second = tmp_path / "first", tmp_path / "second"
    _worktrees(first, second)
    real = atomic_json

    def flaky(path: Path, value: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name == preparation._NATIVE_CACHE_MARKER:
            raise OSError("synthetic marker failure")
        return real(path, value, *args, **kwargs)

    monkeypatch.setattr(preparation, "atomic_json", flaky)
    context: dict[str, Any] = {}
    assert "remote@synthetic" in prepare(
        _remote_request(first), copilot_command=command, prepared_context=context,
    )
    assert [item["status"] for item in context["native_cache"]] == ["native-cache-unverified"]
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    assert not (cache.parent / preparation._NATIVE_CACHE_MARKER).exists()
    monkeypatch.setattr(preparation, "atomic_json", real)
    context = {}
    prepare(_remote_request(second), copilot_command=command, prepared_context=context)
    # The unverified cache is never trusted: it is discarded and cloned afresh.
    assert [item["status"] for item in context["native_cache"]] == ["native-cache-discarded"]
    assert [call["full_clone"] for call in _recorded_native_calls(log)] == [True, True]


def test_unusable_cache_location_falls_back_to_a_temporary_cache_with_an_explicit_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first = tmp_path / "first"
    _worktrees(first)
    (first / ".git" / "copilot-venue-native-cache").write_text("not a directory", encoding="utf-8")
    context: dict[str, Any] = {}
    assert "remote@synthetic" in prepare(
        _remote_request(first), copilot_command=command, prepared_context=context,
    )
    assert [item["status"] for item in context["native_cache"]] == ["native-cache-unavailable"]
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    assert (first / ".git").resolve() not in cache.resolve().parents


def test_credential_failure_never_touches_the_warm_shared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugin_resolve.preparation as preparation

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second, third = tmp_path / "first", tmp_path / "second", tmp_path / "third"
    _worktrees(first, second, third)
    prepare(_remote_request(first), copilot_command=command)
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    real = plugin_management_environment

    def refused(*_: Any) -> Any:
        raise RuntimeError("synthetic credential failure")

    monkeypatch.setattr(preparation, "plugin_management_environment", refused)
    with pytest.raises(RuntimeError, match="synthetic credential failure"):
        prepare(_remote_request(second), copilot_command=command)
    assert len(_recorded_native_calls(log)) == 1, "no native command may start"
    assert (cache / "marketplaces" / "opaque-clone").is_dir()
    monkeypatch.setattr(preparation, "plugin_management_environment", real)
    prepare(_remote_request(third), copilot_command=command)
    assert [call["full_clone"] for call in _recorded_native_calls(log)[1:]] == [False, False]


@pytest.mark.parametrize("pin", [{"ref": "release"}, {"sha": "0123456789abcdef0123456789abcdef01234567"}])
def test_pinned_marketplace_origins_keep_a_private_per_preparation_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: dict[str, str],
) -> None:
    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first = tmp_path / "first"
    _worktrees(first)
    origin = {"source": {"source": "github", "repo": "example/catalog", **pin}}
    request = {"repo": str(first), "plugins": [
        {"source": f"{name}@synthetic", "enable": True, "marketplace": origin} for name in ("a", "b")
    ]}
    context: dict[str, Any] = {}
    prepare(request, copilot_command=command, prepared_context=context)
    calls = _recorded_native_calls(log)
    assert [call["full_clone"] for call in calls] == [True, False]
    cache = Path(calls[0]["cache"])
    assert not cache.exists(), "a pinned origin's cache is deleted with its preparation"
    assert (first / ".git").resolve() not in cache.resolve().parents
    assert "native_cache" not in context
    assert not (first / ".git" / "copilot-venue-native-cache").exists()


def test_ambiguous_shared_cache_is_invalidated_for_later_preparations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    command, log = _native_cache_installer(tmp_path, monkeypatch)
    first, second, third = tmp_path / "first", tmp_path / "second", tmp_path / "third"
    _worktrees(first, second, third)
    prepare(_remote_request(first), copilot_command=command)
    cache = Path(_recorded_native_calls(log)[0]["cache"])
    clone = cache / "marketplaces" / "opaque-clone"
    # A marked cache that also holds an older clone of the same origin (both valid, both
    # carrying the selected plugin) passes identity validation but is ambiguous.
    shutil.copytree(clone, clone.parent / "older-clone")
    with pytest.raises(ValueError, match="missing or ambiguous"):
        prepare(_remote_request(second), copilot_command=command)
    assert not cache.exists(), "the ambiguous shared cache must not be left to later preparations"
    prepare(_remote_request(third), copilot_command=command)
    assert [(call["argv"][:2], call["full_clone"]) for call in _recorded_native_calls(log)[1:]] == [
        (["plugin", "marketplace"], False), (["plugin", "install"], False), (["plugin", "install"], True),
    ]


def _legacy_native_cache(home: Path) -> None:
    receipt = json.loads((home / ".installation-complete.json").read_text())
    catalog = home / "cache" / "marketplaces" / "legacy-clone" / ".github" / "plugin"
    catalog.mkdir(parents=True)
    atomic_json(catalog / "marketplace.json", {**receipt["catalog"], "plugins": [receipt["entry"]]})


@pytest.mark.parametrize("available_catalog", [True, False])
def test_source_only_receipt_hydrates_without_duplicate_registration_or_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available_catalog: bool,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    log = tmp_path / "native-calls.jsonl"
    monkeypatch.setenv("VENUE_CALL_LOG", str(log))
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    first = prepare(_remote_request(target), copilot_command=command)
    payload = Path(first["remote@synthetic"])
    home = payload.parents[2]
    # Reproduce the actual old operation receipt; native registration, payload
    # and catalog were produced by the installation subprocess boundary.
    receipt = home / ".installation-complete.json"
    _legacy_native_cache(home)
    atomic_json(receipt, {"source": "remote@synthetic"})
    native_settings = (home / "settings.json").read_bytes()
    payload_manifest = (payload / "plugin.json").read_bytes()
    if not available_catalog:
        (home / "cache").rename(home / "prior-native-cache")
    log.write_text("", encoding="utf-8")
    _expect_installer_settings(monkeypatch, target)
    assert prepare(_remote_request(target), copilot_command=command) == first
    calls = _recorded_native_calls(log)
    assert [call["argv"] for call in calls] == (
        [] if available_catalog else [["plugin", "marketplace", "update", "synthetic"]]
    )
    assert (home / "settings.json").read_bytes() == native_settings
    assert (payload / "plugin.json").read_bytes() == payload_manifest
    upgraded = json.loads(receipt.read_text())
    assert upgraded["catalog"]["owner"]["name"] == "Synthetic Marketplace Publisher"
    assert upgraded["entry"]["name"] == "remote"
    for call in calls:
        assert not Path(call["cwd"]).is_relative_to(target)
        assert not Path(call["cwd"]).exists()
    if not available_catalog:
        assert (home / "prior-native-cache").is_dir()


def test_partial_install_retry_retains_registration_and_retries_only_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    log = tmp_path / "native-calls.jsonl"
    monkeypatch.setenv("VENUE_CALL_LOG", str(log))
    monkeypatch.setenv("VENUE_FAIL_INSTALL", "1")
    monkeypatch.setenv("VENUE_PARTIAL_PAYLOAD", "1")
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    with pytest.raises(RuntimeError, match="synthetic package extraction failed"):
        prepare(_remote_request(target), copilot_command=command)
    first_calls = _recorded_native_calls(log)
    assert [call["argv"][:3] for call in first_calls] == [
        ["plugin", "install", "remote@synthetic"],
    ]
    item = _remote_request(target)["plugins"][0]
    home = _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", item["source"], item["marketplace"])
    assert json.loads((home / "settings.json").read_text())["extraKnownMarketplaces"]["synthetic"] == (
        _remote_request(target)["plugins"][0]["marketplace"]
    )
    assert not (home / ".installation-complete.json").exists()
    assert not (home / "cache").exists()
    assert (home / "installed-plugins" / "synthetic" / "remote" / "partial-marker").read_text() == "retained"
    monkeypatch.delenv("VENUE_FAIL_INSTALL")
    log.write_text("", encoding="utf-8")
    assert "remote@synthetic" in prepare(_remote_request(target), copilot_command=command)
    calls = _recorded_native_calls(log)
    assert [call["argv"] for call in calls] == [["plugin", "install", "remote@synthetic"]]
    assert all(not Path(call["cwd"]).is_relative_to(target) for call in first_calls + calls)
    assert all(not Path(call["cwd"]).exists() for call in first_calls + calls)
    assert (home / "installed-plugins" / "synthetic" / "remote" / "partial-marker").read_text() == "retained"


def test_native_fixture_refuses_duplicate_add_without_repointing_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare(_remote_request(target), copilot_command=command)
    home = Path(result["remote@synthetic"]).parents[2]
    before = (home / "settings.json").read_bytes()
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    _expect_installer_settings(monkeypatch, target)
    env = {**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(home / "cache")}
    duplicate = subprocess.run(
        [*command, "plugin", "marketplace", "add", "example/catalog"], cwd=neutral,
        env=env, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert duplicate.returncode == 1
    assert "already registered" in duplicate.stderr
    assert (home / "settings.json").read_bytes() == before


@pytest.mark.parametrize("mismatch", ["receipt", "origin", "origin-null", "payload"])
def test_installation_identity_mismatch_refuses_before_native_operations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    log = tmp_path / "native-calls.jsonl"
    monkeypatch.setenv("VENUE_CALL_LOG", str(log))
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare(_remote_request(target), copilot_command=command)
    payload = Path(result["remote@synthetic"])
    home = payload.parents[2]
    if mismatch == "receipt":
        atomic_json(home / ".installation-complete.json", {"source": "different@synthetic"})
    elif mismatch in {"origin", "origin-null"}:
        settings = json.loads((home / "settings.json").read_text())
        settings["extraKnownMarketplaces"]["synthetic"] = {
            "source": {"source": "github", "repo": "example/another-origin"},
        } if mismatch == "origin" else None
        atomic_json(home / "settings.json", settings)
    else:
        atomic_json(payload / "plugin.json", {"name": "different", "version": "1.0.0"})
    log.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        prepare(_remote_request(target), copilot_command=command)
    assert _recorded_native_calls(log) == []


def test_legacy_catalog_refresh_failure_is_explicit_and_keeps_existing_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    log = tmp_path / "native-calls.jsonl"
    monkeypatch.setenv("VENUE_CALL_LOG", str(log))
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare(_remote_request(target), copilot_command=command)
    payload = Path(result["remote@synthetic"])
    home = payload.parents[2]
    receipt = home / ".installation-complete.json"
    _legacy_native_cache(home)
    atomic_json(receipt, {"source": "remote@synthetic"})
    (home / "cache").rename(home / "prior-native-cache")
    settings = target / ".github" / "copilot" / "settings.local.json"
    before = settings.read_bytes(), receipt.read_bytes(), (home / "settings.json").read_bytes()
    log.write_text("", encoding="utf-8")
    _expect_installer_settings(monkeypatch, target)
    monkeypatch.setenv("VENUE_FAIL_REFRESH", "1")
    with pytest.raises(RuntimeError, match="synthetic package extraction failed"):
        prepare(_remote_request(target), copilot_command=command)
    assert (settings.read_bytes(), receipt.read_bytes(), (home / "settings.json").read_bytes()) == before
    assert (home / "prior-native-cache").is_dir()
    assert [call["argv"] for call in _recorded_native_calls(log)] == [
        ["plugin", "marketplace", "update", "synthetic"],
    ]
    monkeypatch.delenv("VENUE_FAIL_REFRESH")
    assert prepare(_remote_request(target), copilot_command=command) == result


def test_failed_real_install_never_publishes_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VENUE_FAIL_INSTALL", "1")
    target = tmp_path / "target"
    init_checkout(target)
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    request = {"repo": str(target), "plugins": [{
        "source": "remote@synthetic", "enable": True,
        "marketplace": {"source": {"source": "github", "repo": "example/marketplace"}},
    }]}
    with pytest.raises(RuntimeError, match="installation failed") as error:
        prepare(request, copilot_command=command)
    assert "exit 1" in str(error.value)
    assert "synthetic repository unavailable" in str(error.value)
    assert "SYNTHETIC_SECRET_VALUE" not in str(error.value)
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_copied_alias_with_explicit_manifest_name_resolves(tmp_path: Path) -> None:
    """A settings alias whose local catalog has a different ``manifestName``.

    Copy mode stages the catalog under the alias, so the copied declaration must
    not keep the authored ``manifestName``; otherwise every plugin in that
    marketplace fails to resolve after staging.
    """
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host, marketplace="harness")
    atomic_json(host / ".github" / "copilot" / "settings.json", {
        "enabledPlugins": {"sample@harness-local": True},
        "extraKnownMarketplaces": {"harness-local": {"source": {
            "source": "directory", "path": "./.ai", "manifestName": "harness",
        }}},
    })
    init_checkout(target)
    plan = build_plan([{"source": "sample@harness-local"}], [host])
    assert plan["plugins"][0]["local_source"]["definition"]["source"]["manifestName"] == "harness"
    request = {"repo": str(target), **plan}
    result = prepare(request)
    assert set(result) == {"sample@harness-local"}
    assert prepare(request) == result
    declared = read_repo_settings(target).marketplaces["harness-local"]["source"]
    staged = json.loads((Path(declared["path"]) / "marketplace.json").read_text(encoding="utf-8"))
    assert declared.get("manifestName", "harness-local") == staged["name"]
    assert resolve_repo_plugins(target).resolved == {"sample@harness-local": Path(result["sample@harness-local"])}

def test_same_named_plugins_remain_marketplace_qualified(tmp_path: Path) -> None:
    first = local_plan(tmp_path / "first", marketplace="first")
    second = local_plan(tmp_path / "second", marketplace="second")
    target = tmp_path / "target"
    init_checkout(target)
    result = prepare({"repo": str(target), "plugins": first["plugins"] + second["plugins"]})
    assert set(result) == {"sample@first", "sample@second"}
    assert len(set(result.values())) == 2


@pytest.mark.parametrize("mode", ["copy", "reference"])
def test_native_plugins_in_the_same_marketplace_remain_resolvable(tmp_path: Path, mode: str) -> None:
    target = tmp_path / "target"
    local_plan(target, name="native")
    init_checkout(target)
    host = tmp_path / "host"
    plan = local_plan(host)
    if mode == "reference":
        plan = build_plan([{"source": "sample@local"}], [host], local_mode=mode)
    request = {"repo": str(target), **plan, "local_mode": mode}
    original_catalogs = [(root / ".ai" / "marketplace.json").read_bytes() for root in (host, target)]
    result = prepare(request)
    assert set(result) == {"sample@local", "native@local"}
    assert prepare(request) == result
    if mode == "reference":
        assert Path(result["sample@local"]) == host / ".ai" / "sample"
        assert Path(result["native@local"]) == target / ".ai" / "native"
        assert [(root / ".ai" / "marketplace.json").read_bytes() for root in (host, target)] == original_catalogs
        settings = read_repo_settings(target)
        assert settings.marketplaces["local"]["source"]["path"] == "./.ai"
        assert settings.enabled["native@local"] is True
        alias = next(source for source in settings.enabled if source.startswith("sample@"))
        assert alias != "sample@local"
        assert settings.marketplaces[alias.split("@")[1]]["source"]["manifestName"] == "local"
        assert resolve_repo_plugins(target).resolved == {
            alias: host / ".ai" / "sample", "native@local": target / ".ai" / "native",
        }
        assert not list((target / ".git").rglob("marketplace.json"))
        assert not list((target / ".git").rglob("snapshots"))


def test_mixed_reference_alias_operator_choices_and_owned_cleanup(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    local_plan(target, name="native")
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    request = {"repo": str(target), **plan, "local_mode": "reference"}
    prepare(request)
    settings_path = target / ".github" / "copilot" / "settings.local.json"
    settings = json.loads(settings_path.read_text())
    alias = next(source for source in settings["enabledPlugins"] if source.startswith("sample@"))
    settings["enabledPlugins"][alias] = False
    atomic_json(settings_path, settings)
    assert set(prepare(request)) == {"native@local"}
    assert json.loads(settings_path.read_text())["enabledPlugins"][alias] is False

    replacement = tmp_path / "replacement"
    local_plan(replacement)
    settings = json.loads(settings_path.read_text())
    settings["extraKnownMarketplaces"][alias.split("@")[1]]["source"]["path"] = str(replacement / ".ai")
    settings["enabledPlugins"][alias] = True
    atomic_json(settings_path, settings)
    assert Path(prepare(request)["sample@local"]) == replacement / ".ai" / "sample"
    assert Path(prepare(request)["sample@local"]) == replacement / ".ai" / "sample"
    base = target / ".github" / "copilot" / "settings.json"
    value = json.loads(base.read_text())
    value["enabledPlugins"]["sample@local"] = False
    atomic_json(base, value)
    settings = json.loads(settings_path.read_text())
    settings["enabledPlugins"][alias] = False
    atomic_json(settings_path, settings)
    assert "sample@local" not in prepare(request)


def test_reference_alias_cleanup_does_not_keep_selection_alive(tmp_path: Path) -> None:
    host, target = tmp_path / "host", tmp_path / "target"
    local_plan(host)
    local_plan(target, name="native")
    init_checkout(target)
    plan = build_plan([{"source": "sample@local"}], [host], local_mode="reference")
    prepare({"repo": str(target), **plan, "local_mode": "reference"})
    result = prepare({"repo": str(target), "plugins": [], "local_mode": "reference"})
    assert set(result) == {"native@local"}
    settings = read_repo_settings(target)
    assert not any("-venue-" in source for source in settings.enabled)
    assert not any("-venue-" in source for source in settings.marketplaces)


@pytest.mark.parametrize("related", [False, True])
def test_reference_installed_inventory_uses_child_home_without_network_or_catalog_writes(
    tmp_path: Path, related: bool,
) -> None:
    target, home, cache = tmp_path / "target", tmp_path / "child-home", tmp_path / "child-cache"
    init_checkout(target)
    payload = home / "installed-plugins" / "catalog" / "helper"
    payload.mkdir(parents=True)
    atomic_json(payload / "plugin.json", {"name": "helper"})
    if related:
        plan = build_plan([{"source": "helper@catalog"}], [], local_mode="reference")
    else:
        directory = target / ".github" / "copilot"
        directory.mkdir(parents=True)
        atomic_json(directory / "settings.json", {"enabledPlugins": {"helper@catalog": True}})
        plan = {"plugins": []}
    environment = {**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(cache)}
    request = {"repo": str(target), **plan, "local_mode": "reference"}
    for _ in range(2):
        result = prepare(request, environment=environment, copilot_command=("must-not-run",))
        assert result == {"helper@catalog": str(payload)}
        assert read_repo_settings(target).enabled["helper@catalog"] is True
        assert read_repo_settings(target).marketplaces == {}
    assert not list(target.rglob("marketplace.json"))
    assert not list(home.rglob("marketplace.json"))
    assert not list(target.rglob("snapshots"))


@pytest.mark.parametrize("bad", ["missing", "name", "namespace", "manifest", "registration", "catalog"])
def test_reference_installed_inventory_rejects_bad_qualified_metadata(tmp_path: Path, bad: str) -> None:
    target, home, cache = tmp_path / "target", tmp_path / "home", tmp_path / "cache"
    init_checkout(target)
    payload = home / "installed-plugins" / "catalog" / "helper"
    payload.mkdir(parents=True)
    manifest = {"name": "helper"}
    if bad == "name":
        manifest["name"] = "other"
    if bad == "namespace":
        manifest["marketplace"] = "other"
    if bad != "missing":
        atomic_json(payload / "plugin.json", manifest)
    else:
        payload.rmdir()
    if bad == "manifest":
        (payload / "plugin.json").write_text("{broken")
    if bad == "registration":
        atomic_json(home / "settings.json", {"extraKnownMarketplaces": {"catalog": {"source": "invalid"}}})
    if bad == "catalog":
        catalog = cache / "marketplaces" / "opaque"
        catalog.mkdir(parents=True)
        atomic_json(catalog / "marketplace.json", {
            "name": "catalog", "owner": {"name": "Synthetic"}, "plugins": [],
        })
    plan = build_plan([{"source": "helper@catalog"}], [], local_mode="reference")
    with pytest.raises(ValueError):
        prepare(
            {"repo": str(target), **plan, "local_mode": "reference"},
            environment={**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(cache)},
            copilot_command=("must-not-run",),
        )
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_reference_installed_inventory_validates_available_local_catalog_and_operator_disable(tmp_path: Path) -> None:
    target, home, cache = tmp_path / "target", tmp_path / "home", tmp_path / "cache"
    init_checkout(target)
    original = tmp_path / "original"
    local_plan(original, name="helper", marketplace="catalog")
    payload = home / "installed-plugins" / "catalog" / "helper"
    payload.mkdir(parents=True)
    atomic_json(payload / "plugin.json", {"name": "helper", "version": "1.2.3"})
    atomic_json(home / "settings.json", {
        "extraKnownMarketplaces": {"catalog": {"source": {"source": "directory", "path": str(original / ".ai")}}},
    })
    plan = build_plan([{"source": "helper@catalog"}], [], local_mode="reference")
    request = {"repo": str(target), **plan, "local_mode": "reference"}
    environment = {**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(cache)}
    assert prepare(request, environment=environment) == {
        "helper@catalog": str(original / ".ai" / "helper"),
    }
    path = target / ".github" / "copilot" / "settings.local.json"
    value = json.loads(path.read_text())
    value["enabledPlugins"]["helper@catalog"] = False
    atomic_json(path, value)
    assert prepare(request, environment=environment) == {}
    # An explicit target origin remains authoritative over that installed copy.
    value["enabledPlugins"]["helper@catalog"] = True
    value["extraKnownMarketplaces"]["catalog"] = {
        "source": {"source": "directory", "path": str(original / ".ai")},
    }
    atomic_json(path, value)
    assert prepare(request, environment=environment) == {
        "helper@catalog": str(original / ".ai" / "helper"),
    }


def test_child_registered_live_local_catalog_needs_no_installed_copy_and_reloads_home(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    atomic_json(directory / "settings.json", {"enabledPlugins": {"helper@catalog": True}})
    request = {"repo": str(target), "plugins": [], "local_mode": "reference"}
    for name in ("first", "second"):
        original, home = tmp_path / name / "original", tmp_path / name / "home"
        local_plan(original, name="helper", marketplace="catalog")
        home.mkdir()
        atomic_json(home / "settings.json", {
            "extraKnownMarketplaces": {
                "catalog": {"source": {"source": "directory", "path": str(original / ".ai")}},
            },
        })
        environment = {**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(home / "cache")}
        for _ in range(2):
            assert prepare(request, environment=environment, copilot_command=("must-not-run",)) == {
                "helper@catalog": str(original / ".ai" / "helper"),
            }
        assert not (home / "installed-plugins").exists()
        assert resolve_repo_plugins(target).resolved == {"helper@catalog": original / ".ai" / "helper"}
    legacy_home = tmp_path / "legacy"
    payload = legacy_home / "installed-plugins" / "catalog" / "helper"
    payload.mkdir(parents=True)
    atomic_json(payload / "plugin.json", {"name": "helper"})
    assert prepare(
        request, copilot_command=("must-not-run",),
        environment={**os.environ, "COPILOT_HOME": str(legacy_home), "COPILOT_CACHE_HOME": str(legacy_home / "cache")},
    ) == {"helper@catalog": str(payload)}
    assert read_repo_settings(target).marketplaces == {}


@pytest.mark.parametrize("native", [False, True])
def test_declared_remote_selection_reuses_matching_qualified_local_inventory(tmp_path: Path, native: bool) -> None:
    target, home = tmp_path / "target", tmp_path / "home"
    init_checkout(target)
    payload = home / "installed-plugins" / "catalog" / "helper"
    payload.mkdir(parents=True)
    atomic_json(payload / "plugin.json", {"name": "helper"})
    definition = {"source": {"source": "github", "repo": "example/registered"}}
    atomic_json(home / "settings.json", {"extraKnownMarketplaces": {"catalog": definition}})
    if native:
        directory = target / ".github" / "copilot"
        directory.mkdir(parents=True)
        atomic_json(directory / "settings.json", {
            "enabledPlugins": {"helper@catalog": True}, "extraKnownMarketplaces": {"catalog": definition},
        })
    plan = build_plan(
        [{"source": "helper@catalog"}], [], marketplaces={"catalog": definition}, local_mode="reference",
    )
    assert prepare(
        {"repo": str(target), **plan, "local_mode": "reference"},
        environment={**os.environ, "COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(home / "cache")},
        copilot_command=("must-not-run",),
    ) == {"helper@catalog": str(payload)}
    assert read_repo_settings(target).marketplaces["catalog"] == definition


def test_documentation_links_do_not_expand_payload_closure(tmp_path: Path) -> None:
    host = tmp_path / "host"
    local_plan(host)
    (host / "CONTRIBUTING.md").write_text("not a runtime asset")
    (host / ".ai" / "sample" / "README.md").write_text("[contribute](../../CONTRIBUTING.md)")
    target = tmp_path / "target"
    init_checkout(target)
    result = prepare({"repo": str(target), **build_plan([{"source": "sample@local"}], [host])})
    snapshot = Path(result["sample@local"]).parent.parent
    assert not (snapshot / "CONTRIBUTING.md").exists()


def test_malformed_local_settings_are_not_overwritten(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    directory = tmp_path / "target" / ".github" / "copilot"
    directory.mkdir(parents=True)
    init_checkout(tmp_path / "target")
    path = directory / "settings.local.json"
    path.write_text("{broken")
    with pytest.raises(ValueError):
        prepare({"repo": str(tmp_path / "target"), **plan})
    assert path.read_text() == "{broken"


def test_interrupted_publication_leaves_previous_settings_valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = local_plan(tmp_path / "host")
    target = tmp_path / "target"
    init_checkout(target)
    prepare({"repo": str(target), **plan})
    path = target / ".github" / "copilot" / "settings.local.json"
    previous = path.read_bytes()
    replace = os.replace

    def interrupted(source: str | Path, destination: str | Path) -> None:
        if Path(destination) == path:
            raise OSError("interrupted settings publication")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        prepare({"repo": str(target), **plan})
    assert path.read_bytes() == previous
    assert json.loads(previous)["enabledPlugins"] == {"sample@local": True}


def test_declared_sibling_dependency_is_prepared_and_resolved(tmp_path: Path) -> None:
    host = tmp_path / "host"
    local_plan(host)
    sibling = host / ".ai" / "support"
    sibling.mkdir()
    atomic_json(sibling / "plugin.json", {"name": "support", "version": "1.2.3"})
    atomic_json(host / ".ai" / "sample" / "plugin.json", {
        "name": "sample", "version": "1.2.3",
        "dependencies": [{"name": "support", "marketplace": "local"}],
    })
    atomic_json(host / ".ai" / "marketplace.json", {
        "name": "local", "owner": {"name": "Synthetic Publisher"}, "plugins": [
            {"name": "sample", "source": "sample"}, {"name": "support", "source": "support"},
        ],
    })
    plan = build_plan([{"source": "sample@local"}, {"source": "support@local"}], [host])
    target = tmp_path / "target"
    init_checkout(target)
    assert set(prepare({"repo": str(target), **plan})) == {"sample@local", "support@local"}


def test_object_dependencies_and_native_publication_schema(tmp_path: Path) -> None:
    host = tmp_path / "host"
    local_plan(host)
    sibling = host / ".ai" / "support"
    sibling.mkdir()
    atomic_json(sibling / "plugin.json", {"name": "support", "version": "1.2.3"})
    atomic_json(host / ".ai" / "sample" / "plugin.json", {
        "name": "sample", "version": "1.2.3", "description": "Synthetic skill provider",
        "dependencies": [
            {"name": "support", "marketplace": "local"},
            {"name": "external", "marketplace": "remote"},
        ],
    })
    claude = host / ".ai" / "sample" / ".claude-plugin"
    claude.mkdir()
    (host / ".ai" / "sample" / "plugin.json").rename(claude / "plugin.json")
    atomic_json(host / ".ai" / "marketplace.json", {
        "name": "local", "owner": {"name": "Synthetic Publisher"},
        "description": "Preserved marketplace metadata",
        "plugins": [{"name": name, "source": name, "version": "1.2.3",
                     "keywords": ["synthetic"]} for name in ("sample", "support")],
    })
    path = host / ".github" / "copilot" / "settings.json"
    settings = json.loads(path.read_text())
    settings["extraKnownMarketplaces"]["remote"] = {
        "source": {"source": "github", "repo": "example/marketplace"},
    }
    atomic_json(path, settings)
    plan = build_plan([
        {"source": "sample@local"}, {"source": "support@local"}, {"source": "external@remote"},
    ], [host])
    target = tmp_path / "target"
    init_checkout(target)
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare({"repo": str(target), **plan}, copilot_command=command)
    assert set(result) == {"sample@local", "support@local", "external@remote"}
    local = json.loads((target / ".github" / "copilot" / "settings.local.json").read_text())
    for name, definition in local["extraKnownMarketplaces"].items():
        if definition["source"]["source"] in {"github", "git", "url", "git-subdir"}:
            assert definition == settings["extraKnownMarketplaces"][name]
            assert Path(result[f"external@{name}"], "plugin.json").exists()
            continue
        catalog = json.loads((Path(definition["source"]["path"]) / "marketplace.json").read_text())
        # These fields are required by the native consumer even though the
        # shared path resolver deliberately accepts a smaller reading surface.
        assert catalog["name"] == name
        assert catalog["owner"]["name"]
        assert all(entry["version"] and entry["source"].startswith("./")
                   for entry in catalog["plugins"])
        if name == "local":
            assert catalog["description"] == "Preserved marketplace metadata"
            assert all(entry["keywords"] == ["synthetic"] for entry in catalog["plugins"])
    assert git_status(target) == ""


def test_target_native_remote_is_installed_alongside_host_local(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    target = tmp_path / "target"
    init_checkout(target)
    settings = target / ".github" / "copilot"
    settings.mkdir(parents=True)
    atomic_json(settings / "settings.json", {
        "enabledPlugins": {"native@remote": True},
        "extraKnownMarketplaces": {
            "remote": {"source": {"source": "github", "repo": "example/marketplace"}},
        },
    })
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    result = prepare({"repo": str(target), **plan}, copilot_command=command)
    assert set(result) == {"sample@local", "native@remote"}
    assert Path(result["native@remote"]).parents[2] == _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", "native@remote", read_repo_settings(target).marketplaces["remote"])
    assert (Path(result["native@remote"]) / "plugin.json").is_file()


def test_disabled_companion_preserves_the_override_and_reports_external_ownership(tmp_path: Path) -> None:
    host = tmp_path / "host"
    local_plan(host)
    sibling = host / ".ai" / "support"
    sibling.mkdir()
    atomic_json(sibling / "plugin.json", {"name": "support", "version": "1.2.3"})
    atomic_json(host / ".ai" / "sample" / "plugin.json", {
        "name": "sample", "version": "1.2.3",
        "dependencies": [{"name": "support", "marketplace": "local"}],
    })
    atomic_json(host / ".ai" / "marketplace.json", {
        "name": "local", "owner": {"name": "Synthetic Publisher"},
        "plugins": [{"name": name, "source": name, "version": "1.2.3"}
                    for name in ("sample", "support")],
    })
    plan = build_plan([{"source": "sample@local"}, {"source": "support@local", "enable": False}], [host])
    target = tmp_path / "target"
    init_checkout(target)
    diagnostics: list[dict[str, Any]] = []
    result = prepare({"repo": str(target), **plan}, diagnostics=diagnostics)
    assert set(result) == {"sample@local"}
    assert diagnostics == [{
        "source": "sample@local", "dependency": "support@local", "status": "disabled",
    }]
    settings = json.loads((target / ".github" / "copilot" / "settings.local.json").read_text())
    assert settings["enabledPlugins"]["support@local"] is False


def test_host_disable_and_explicit_target_enable_have_distinct_authority(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    plan["plugins"][0]["enable"] = False
    target = tmp_path / "target"
    init_checkout(target)
    assert prepare({"repo": str(target), **plan}) == {}
    path = target / ".github" / "copilot" / "settings.local.json"
    value = json.loads(path.read_text())
    assert value["enabledPlugins"]["sample@local"] is False
    value["enabledPlugins"]["sample@local"] = True
    atomic_json(path, value)
    assert "sample@local" in prepare({"repo": str(target), **plan})


def test_target_native_external_marketplace_retains_its_original_path(tmp_path: Path) -> None:
    native = tmp_path / "native"
    local_plan(native, name="native")
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    atomic_json(directory / "settings.json", {
        "enabledPlugins": {"native@local": True},
        "extraKnownMarketplaces": {
            "local": {"source": {"source": "directory", "path": str(native / ".ai")}},
        },
    })
    result = prepare({"repo": str(target), "plugins": []})
    assert set(result) == {"native@local"}
    assert Path(result["native@local"]) == native / ".ai" / "native"


def test_git_file_checkout_keeps_all_generated_state_in_its_git_metadata(tmp_path: Path) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    metadata = tmp_path / "metadata"
    (target / ".git").rename(metadata)
    (target / ".git").write_text(f"gitdir: {metadata.as_posix()}\n")
    result = prepare({"repo": str(target), **local_plan(tmp_path / "host")})
    assert all(Path(path).is_relative_to(metadata) for path in result.values())
    assert not (target / ".github" / "copilot" / ".venue-plugin-ownership.json").exists()
    assert git_status(target) == ""


def test_inherited_git_selectors_cannot_redirect_the_supplied_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, other = tmp_path / "target", tmp_path / "other"
    init_checkout(target)
    init_checkout(other)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    result = prepare({"repo": str(target), **local_plan(tmp_path / "host")})
    assert all(Path(path).is_relative_to(target / ".git") for path in result.values())
    assert not (other / ".github").exists()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("filename, permitted", [
    (".env", False), (".env.production", False),
    (".ENV", False), (".ENV.production", False), (".eNv.local", False),
    (".EnV.DeVeLoPmEnT", False), (".env.EXAMPLE.backup", False),
    (".ENV.SAMPLE.old", False), (".env.TEMPLATE.secret", False),
    (".env.example", True), (".ENV.EXAMPLE", True), (".env.EXAMPLE", True),
    (".env.SaMpLe", True), (".env.TeMpLaTe", True),
    (".eNv.production.SaMpLe", True), (".ENV.local.TeMpLaTe", True),
    (".Env.SAMPLE", True), (".eNv.TeMpLaTe", True),
    (".environment", True), (".ENVIRONMENT", True), ("settings.env", True),
])
def test_reflection_environment_basename_policy_matches_native_staging(
    tmp_path: Path, filename: str, permitted: bool, nested: bool,
) -> None:
    host = tmp_path / "control"
    local_plan(host)
    payload = host / ".ai" / "sample"
    directory = payload / "references" if nested else payload
    directory.mkdir(exist_ok=True)
    marker = b"SYNTHETIC_ENV_CASE_MARKER\n"
    (directory / filename).write_bytes(marker)
    guide = host / ".ai" / "support" / "guide.md"
    guide.parent.mkdir()
    guide.write_text("Synthetic required sibling guide", encoding="utf-8")
    skill = payload / "skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("[guide](../../../support/guide.md)", encoding="utf-8")
    plan = build_plan([{"source": "sample@local"}], [host])
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(plan["plugins"][0]["archive"]))) as archive:
        contents = {
            item.name: cast(BinaryIO, archive.extractfile(item)).read()
            for item in archive.getmembers()
        }
    member = (directory / filename).relative_to(host).as_posix()
    assert (member in contents) is permitted
    if permitted:
        assert contents[member] == marker
    else:
        assert not any(marker in content for content in contents.values())
    assert contents[".ai/support/guide.md"] == b"Synthetic required sibling guide"
    assert ".ai/sample/skills/example/SKILL.md" in contents
    assert ".ai/sample/plugin.json" in contents


def test_script_root_expressions_do_not_reflect_ancestor_directories(tmp_path: Path) -> None:
    host = tmp_path / "control"
    local_plan(host)
    payload = host / ".ai" / "sample"
    scripts = payload / "scripts"
    scripts.mkdir()
    (scripts / "relative-root.py").write_text("ROOT='../../..'\nPARENT='../../../..'\nPLUGIN='..'\n")
    (host / "unrelated-control-state.json").write_text('{"must_not_copy":true}')
    (host / ".ai" / "unrelated-marketplace-state.json").write_text("{}")
    guide = host / ".ai" / "support" / "guide.md"
    guide.parent.mkdir()
    guide.write_text("required sibling guide")
    skill = payload / "skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("[guide](../../../support/guide.md)")
    plan = build_plan([{"source": "sample@local"}], [host])
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(plan["plugins"][0]["archive"]))) as archive:
        members = set(archive.getnames())
    assert ".ai/support/guide.md" in members
    assert ".ai/sample/scripts/relative-root.py" in members
    assert len(members) == 4
    assert ".github/copilot/settings.json" not in members
    assert "unrelated-control-state.json" not in members
    assert ".ai/unrelated-marketplace-state.json" not in members


def test_unselected_companions_are_diagnostics_not_propagation_authority(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    host = tmp_path / "control"
    local_plan(host)
    companion = host / ".ai" / "host-companion"
    companion.mkdir()
    atomic_json(companion / "plugin.json", {"name": "host-companion", "version": "1.2.3"})
    (companion / "host-state-marker").write_text("must not project")
    atomic_json(host / ".ai" / "sample" / "plugin.json", {
        "name": "sample", "version": "1.2.3",
        "dependencies": [
            {"name": "host-companion", "marketplace": "local"},
            {"name": "control-harness", "marketplace": "external"},
        ],
    })
    catalog = host / ".ai" / "marketplace.json"
    value = json.loads(catalog.read_text())
    value["plugins"].append({"name": "host-companion", "source": "host-companion", "version": "1.2.3"})
    atomic_json(catalog, value)
    plan = build_plan([{"source": "sample@local"}], [host])
    assert [item["source"] for item in plan["plugins"]] == ["sample@local"]
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(plan["plugins"][0]["archive"]))) as archive:
        assert not any("host-companion" in name for name in archive.getnames())
    target = tmp_path / "target"
    init_checkout(target)
    assert set(prepare({"repo": str(target), **plan})) == {"sample@local"}
    settings = json.loads((target / ".github" / "copilot" / "settings.local.json").read_text())
    assert settings["enabledPlugins"] == {"sample@local": True}
    root = Path(settings["extraKnownMarketplaces"]["local"]["source"]["path"])
    assert [entry["name"] for entry in json.loads((root / "marketplace.json").read_text())["plugins"]] == ["sample"]
    assert "host-companion@local" in caplog.text
    assert "control-harness@external" in caplog.text
    assert "caller must supply its execution owner" in caplog.text


@pytest.mark.parametrize("host_selects_same_identity", [False, True])
def test_native_remote_origin_in_local_settings_is_preserved_and_localized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_selects_same_identity: bool,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    path = directory / "settings.local.json"
    origin = {"source": {"source": "github", "repo": "example/native-marketplace"}}
    atomic_json(path, {
        "enabledPlugins": {"native@remote": True},
        "extraKnownMarketplaces": {"remote": origin}, "unrelated": {"retained": True},
    })
    monkeypatch.setenv("VENUE_EXPECTED_SETTINGS_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    plan = local_plan(tmp_path / "host", name="native", marketplace="remote") if host_selects_same_identity else {"plugins": []}
    command = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    diagnostics: list[dict[str, Any]] = []
    result = prepare({"repo": str(target), **plan}, copilot_command=command, diagnostics=diagnostics)
    assert set(result) == {"native@remote"}
    assert Path(result["native@remote"]).parents[2] == _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", "native@remote", origin)
    assert json.loads((Path(result["native@remote"]) / "plugin.json").read_text())["version"] == "2.3.4"
    value = json.loads(path.read_text())
    assert value["unrelated"] == {"retained": True}
    assert value["extraKnownMarketplaces"]["remote"] == origin
    receipt = json.loads((target / ".git" / "copilot-venue-plugins" / "ownership.json").read_text())
    assert "remote" not in receipt["marketplaceOrigins"]
    assert any(item["status"] == "native-origin-preserved" for item in diagnostics)
    assert prepare({"repo": str(target), **plan}, copilot_command=command) == result


def test_explicit_target_local_payload_path_is_not_replaced(tmp_path: Path) -> None:
    plan = local_plan(tmp_path / "host")
    other = tmp_path / "operator"
    local_plan(other)
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    origin = {"source": {"source": "directory", "path": str(other / ".ai")}}
    atomic_json(directory / "settings.local.json", {
        "enabledPlugins": {"sample@local": True}, "extraKnownMarketplaces": {"local": origin},
    })
    result = prepare({"repo": str(target), **plan})
    assert Path(result["sample@local"]) == (other / ".ai" / "sample").resolve()
    value = json.loads((directory / "settings.local.json").read_text())
    assert value["extraKnownMarketplaces"]["local"] == origin


def test_explicit_target_only_nondefault_plugin_is_deferred_then_prepared(tmp_path: Path) -> None:
    plan = build_plan([{"source": "nondefault@target"}], [])
    assert plan["plugins"] == [{
        "source": "nondefault@target", "enable": True, "resolve_on_target": True,
    }]
    assert plan["marketplaces"] == {}
    target = tmp_path / "target"
    local_plan(target, name="default", marketplace="target")
    extra = target / ".ai" / "nondefault"
    extra.mkdir()
    atomic_json(extra / "plugin.json", {"name": "nondefault", "version": "1.2.3"})
    catalog = target / ".ai" / "marketplace.json"
    value = json.loads(catalog.read_text())
    value["plugins"].append({"name": "nondefault", "source": "nondefault", "version": "1.2.3"})
    atomic_json(catalog, value)
    init_checkout(target)
    result = prepare({"repo": str(target), **plan})
    assert set(result) == {"default@target", "nondefault@target"}
    assert (Path(result["nondefault@target"]) / "plugin.json").is_file()
    settings = json.loads((target / ".github" / "copilot" / "settings.local.json").read_text())
    assert settings["enabledPlugins"]["nondefault@target"] is True


@pytest.mark.parametrize("missing", ["marketplace", "payload"])
def test_deferred_target_selection_missing_authority_or_payload_blocks_publication(tmp_path: Path, missing: str) -> None:
    plan = build_plan([{"source": "nondefault@target"}], [])
    target = tmp_path / "target"
    if missing == "payload":
        local_plan(target, name="default", marketplace="target")
    init_checkout(target)
    with pytest.raises(ValueError, match="Required"):
        prepare({"repo": str(target), **plan})
    assert not (target / ".github" / "copilot" / "settings.local.json").exists()


def test_two_plugins_localize_one_operator_origin_without_deactivating_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    path = directory / "settings.local.json"
    origin = {"source": {"source": "github", "repo": "example/operator-marketplace"}}
    atomic_json(path, {
        "enabledPlugins": {"a@remote": True, "b@remote": True},
        "extraKnownMarketplaces": {"remote": origin},
    })
    monkeypatch.setenv("VENUE_EXPECTED_SETTINGS_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    installer = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    diagnostics: list[dict[str, Any]] = []
    first = prepare({"repo": str(target), "plugins": []}, copilot_command=installer, diagnostics=diagnostics)
    receipt_path = target / ".git" / "copilot-venue-plugins" / "ownership.json"
    receipt = json.loads(receipt_path.read_text())
    assert "remote" not in receipt["marketplaceOrigins"]
    assert sum(item["status"] == "native-origin-preserved" for item in diagnostics) == 1
    host = local_plan(tmp_path / "host", name="a", marketplace="remote")
    again = prepare({"repo": str(target), **host}, copilot_command=installer)
    assert again == first
    assert all(Path(payload).parents[2] == _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", source, origin) for source, payload in again.items())
    assert all(json.loads((Path(payload) / "plugin.json").read_text())["version"] == "2.3.4"
               for payload in again.values())


@pytest.mark.parametrize("origin_file", ["settings.json", "settings.local.json"])
def test_new_native_selection_uses_active_origin_and_respects_changed_local_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin_file: str,
) -> None:
    target = tmp_path / "target"
    init_checkout(target)
    directory = target / ".github" / "copilot"
    directory.mkdir(parents=True)
    path = directory / origin_file
    origin = {"source": {"source": "github", "repo": "example/operator-marketplace"}}
    atomic_json(path, {
        "enabledPlugins": {"a@remote": True}, "extraKnownMarketplaces": {"remote": origin},
    })
    installer = (sys.executable, str(Path(__file__).parent / "fixtures" / "venue_installer.py"))
    if origin_file == "settings.local.json":
        monkeypatch.setenv("VENUE_EXPECTED_SETTINGS_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    else:
        monkeypatch.delenv("VENUE_EXPECTED_SETTINGS_SHA256", raising=False)
    prepare({"repo": str(target), "plugins": []}, copilot_command=installer)
    path = directory / "settings.local.json"
    value = json.loads(path.read_text())
    value["enabledPlugins"]["b@remote"] = True
    atomic_json(path, value)
    monkeypatch.setenv("VENUE_EXPECTED_SETTINGS_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    result = prepare({"repo": str(target), "plugins": []}, copilot_command=installer)
    assert set(result) == {"a@remote", "b@remote"}
    assert all(Path(payload).parents[2] == _installation_home(target / ".git" / "copilot-venue-plugins" / "marketplaces", source, origin) for source, payload in result.items())
    assert all(json.loads((Path(payload) / "plugin.json").read_text())["version"] == "2.3.4"
               for payload in result.values())

    operator = tmp_path / "operator"
    local_plan(operator, name="a", marketplace="remote")
    (operator / ".ai" / "b").mkdir()
    for name in ("a", "b"):
        atomic_json(operator / ".ai" / name / "plugin.json", {"name": name, "version": "9.8.7"})
    atomic_json(operator / ".ai" / "marketplace.json", {
        "name": "remote", "owner": {"name": "Synthetic Operator"},
        "plugins": [{"name": name, "source": name, "version": "9.8.7"} for name in ("a", "b")],
    })
    value = json.loads(path.read_text())
    override = {"source": {"source": "directory", "path": str(operator / ".ai")}}
    value["extraKnownMarketplaces"]["remote"] = override
    atomic_json(path, value)
    result = prepare({"repo": str(target), "plugins": []}, copilot_command=installer)
    assert all(Path(payload).is_relative_to(operator / ".ai") for payload in result.values())
    assert json.loads(path.read_text())["extraKnownMarketplaces"]["remote"] == override
    receipt = json.loads((target / ".git" / "copilot-venue-plugins" / "ownership.json").read_text())
    if origin_file == "settings.local.json":
        assert "remote" not in receipt["marketplaceOrigins"]
    else:
        assert json.loads((directory / origin_file).read_text())["extraKnownMarketplaces"]["remote"] == origin
