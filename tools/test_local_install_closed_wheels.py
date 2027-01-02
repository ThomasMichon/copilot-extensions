"""Contained Source preparation controls; no backend, environment or application runs."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any, cast
import zipfile

from packaging.markers import default_environment
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name
import pytest

import local_install_closed_wheels as closed
import local_install_profile as profiles
import local_install_source as source
from installer_wheel_inputs import inspect_archive
from wheel_input_fixture import wheel_bytes as _wheel_bytes

wheel_bytes = cast(Callable[..., bytes], _wheel_bytes)


@pytest.fixture
def application(tmp_path: Path, request: pytest.FixtureRequest) -> dict[str, Any]:
    repo = tmp_path / "repository"
    package = repo / "app" / "src" / "demo_app"
    package.mkdir(parents=True)
    body = b"VALUE = 1\n\ndef main():\n    return 0\n"
    (package / "__init__.py").write_bytes(body)
    (repo / "pyproject.toml").write_text(
        '[tool.copilot-extensions.python-projects]\ndemo-app="app"\n',
    )
    metadata = (
        '[project]\nname="demo-app"\nversion="1.0.0"\nrequires-python=">=3.10"\n'
        'dependencies=["helper>=1"]\n'
        '[project.scripts]\ndemo-app="demo_app:main"\n'
        '[project.optional-dependencies]\nlegacy=["helper==0.5"]\n'
        '[build-system]\nrequires=["setuptools>=77"]\n'
        'build-backend="setuptools.build_meta"\n'
        '[tool.setuptools.packages.find]\nwhere=["src"]\n'
        '[tool.uv.sources]\nhelper={path="legacy.whl"}\n'
    ).encode()
    development_wheel = getattr(request, "param", "legacy.whl")
    metadata = metadata.replace(b'path="legacy.whl"', f'path="{development_wheel}"'.encode())
    (repo / "app" / "pyproject.toml").write_bytes(metadata)
    development = repo / "app" / development_wheel
    development.parent.mkdir(parents=True, exist_ok=True)
    development.write_bytes(b"development-only retained bytes")
    git = source.preparation._git
    git(repo, "init", "--quiet")
    git(repo, "add", ".")
    git(
        repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Application source",
    )
    pool = tmp_path / "wheels"
    pool.mkdir()
    archives = {}
    for name in ("demo_app", "helper"):
        filename = name + "-1.0.0-py3-none-any.whl"
        path = pool / filename
        path.write_bytes(wheel_bytes(
            name=name, prefix=name + "-1.0.0.dist-info/",
            metadata=(
                f"Metadata-Version: 2.3\nName: {name}\nVersion: 1.0.0\n"
                "Requires-Python: >=3.10\n"
                + ("Requires-Dist: helper>=1\nProvides-Extra: legacy\n"
                   'Requires-Dist: helper==0.5; extra == "legacy"\n' if name == "demo_app" else "")
                + "\n"
            ).encode(),
            extra={
                "demo_app/__init__.py": body,
                "demo_app-1.0.0.dist-info/entry_points.txt":
                    b"[console_scripts]\ndemo-app = demo_app:main\n",
            } if name == "demo_app" else {},
        ))
        archives[filename] = path
    uv = shutil.which("uv")
    assert uv is not None, "existing UV is required; this fixture never provisions it"
    return {
        "repository": repo, "commit": git(repo, "rev-parse", "HEAD"),
        "component": "demo-app", "output": tmp_path / "prepared",
        "archives": archives,
        "digests": {name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                    for name, path in archives.items()},
        "target": {
            "environment": default_environment(), "tags": [str(tag) for tag in sys_tags()],
            "device": "cpu",
        },
        "roots": ["demo-app==1.0.0"], "artifact_provenance": {"producer": "synthetic-source-fixture"},
        "policy_id": "fixture-source-admission", "acquisition_id": "fixture-offline-inputs",
        "uv": uv, "deadline": time.monotonic() + 30,
    }


@pytest.mark.parametrize("application", ["legacy.whl", "dist/legacy.whl", "build/legacy.whl"], indirect=True)
def test_closed_wheels_preserve_development_source_and_real_application_lock(
    application: dict[str, Any],
) -> None:
    original = application["repository"] / "app"
    expected = (original / "pyproject.toml").read_bytes()
    development_wheel = profiles.dependencies._toml(original / "pyproject.toml")["tool"]["uv"]["sources"]["helper"]["path"]
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    assert selected.closed_wheel_source
    assert (selected.payload / "pyproject.toml").read_bytes() == expected
    assert (selected.payload / development_wheel).read_bytes() == (original / development_wheel).read_bytes()
    assert (original / "pyproject.toml").read_bytes() == expected
    emitted = prepared / selected.project["application"]
    project = profiles.dependencies._toml(emitted / "pyproject.toml")
    assert project["project"]["dependencies"] == ["demo-app==1.0.0", "helper==1.0.0"]
    lock = (emitted / "uv.lock").read_text()
    assert "helper" in lock and "legacy.whl" not in lock
    with profiles.source_inputs.project_inputs(prepared, "demo-app") as (observed, inputs):
        construction = profiles.source_inputs.application_inputs(observed, inputs)
        assert json.loads((emitted / "application.json").read_text())["construction"] == construction
        assert construction["local_packages"] == ["demo-app"]
        frozen = profiles.engine.freeze_inputs(
            selected.payload, prepared.parent / "independent-frozen",
            closed_wheel_source=True, deadline=application["deadline"],
        )
        assert (frozen.plugin / "pyproject.toml").read_bytes() == expected
        assert (frozen.plugin / development_wheel).read_bytes() == (original / development_wheel).read_bytes()
        assert frozen.packages == (frozen.plugin,)
        from installer_source_build import retained_input_graph

        source_inputs = profiles.engine.FrozenInputs(
            selected.payload, (selected.payload,), construction["payload_hash"],
            local_packages=("demo-app",), wheel_inputs=inputs, application=emitted,
            closed_wheel_source=True,
        )
        with retained_input_graph(
            source_inputs, Path(application["uv"]), Path(sys.executable),
            refresh=False, on_progress=lambda: None, engine=profiles.engine,
        ) as held:
            assert held.closed_wheel_source and held.plugin != selected.payload
            assert (held.plugin / "pyproject.toml").read_bytes() == expected
            assert (held.plugin / development_wheel).read_bytes() == (original / development_wheel).read_bytes()
            profiles.engine._revalidate_input_content(held)
    with pytest.raises(profiles.dependencies.DependencyPolicyError, match="release age"):
        profiles.engine._package_roots(selected.payload)
    with pytest.raises(ValueError, match="already exists"):
        closed.prepare(**application)


def test_snapshot_retains_one_inspected_wheel_scope_through_real_lock(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_inputs = profiles.source_inputs.project_inputs
    original_lock = profiles._lock_application
    entered = 0
    active = 0

    @contextmanager
    def project_inputs(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered, active
        entered += 1
        with original_inputs(*args, **kwargs) as selected:
            active += 1
            try:
                yield selected
            finally:
                active -= 1

    def lock(*args: Any, **kwargs: Any) -> None:
        assert active == 1, "application emission must retain its inspected wheel custody"
        original_lock(*args, **kwargs)

    monkeypatch.setattr(profiles.source_inputs, "project_inputs", project_inputs)
    monkeypatch.setattr(profiles, "_lock_application", lock)
    prepared = closed.prepare(**application)
    assert entered == 1 and active == 0
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    assert (prepared / selected.project["application"] / "uv.lock").is_file()


def test_closed_source_reaches_final_snapshot_without_another_copy(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = source._source_projects
    sources: list[tuple[int, int]] = []

    def selected_source(directory: Path, *args: Any, **kwargs: Any) -> Any:
        result = original(directory, *args, **kwargs)
        identity = (directory / "app/src/demo_app/__init__.py").stat()
        sources.append((identity.st_dev, identity.st_ino))
        return result

    monkeypatch.setattr(source, "_source_projects", selected_source)
    prepared = closed.prepare(**application)
    identity = (prepared / "source/app/src/demo_app/__init__.py").stat()
    assert sources == [(identity.st_dev, identity.st_ino)]
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    assert (prepared / selected.project["application"] / "uv.lock").is_file()


@pytest.mark.parametrize("application", ["dist/legacy.whl"], indirect=True)
@pytest.mark.parametrize("changed", ["content", "file-set"])
def test_in_place_snapshot_refuses_changed_generated_source_inputs(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    original_lock = profiles._lock_application

    def lock(directory: Path, *, uv: str, deadline: float) -> None:
        original_lock(directory, uv=uv, deadline=deadline)
        generated = directory.parent.parent / "source/app/dist"
        if changed == "file-set":
            (generated / "added.bin").write_bytes(b"added during emission")
        else:
            path = generated / "legacy.whl"
            before = path.stat()
            content = path.read_bytes()
            path.write_bytes(bytes((content[0] ^ 1,)) + content[1:])
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(profiles, "_lock_application", lock)
    with pytest.raises((ValueError, RuntimeError), match="changed|differs|identity"):
        closed.prepare(**application)


@pytest.mark.parametrize("changed", ["profile", "wheel", "application-wheel", "source"])
def test_snapshot_retained_scope_refuses_changes_during_real_lock(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    original_lock = profiles._lock_application

    def lock(directory: Path, *, uv: str, deadline: float) -> None:
        original_lock(directory, uv=uv, deadline=deadline)
        prepared = directory.parent.parent
        if changed == "profile":
            path = prepared / "profiles" / "demo-app.json"
            record = json.loads(path.read_bytes())
            record["approval_source"] += "-changed"
            path.write_text(json.dumps(record))
        else:
            path = (
                prepared / "wheels" / "demo-app" / "helper-1.0.0-py3-none-any.whl"
                if changed == "wheel"
                else directory / "wheels" / "helper-1.0.0-py3-none-any.whl"
                if changed == "application-wheel"
                else prepared / "source" / "app" / "src" / "demo_app" / "__init__.py"
            )
            before = path.stat()
            content = path.read_bytes()
            path.write_bytes(bytes((content[0] ^ 1,)) + content[1:])
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(profiles, "_lock_application", lock)
    with pytest.raises((ValueError, RuntimeError), match="changed|differs|identity|digest"):
        closed.prepare(**application)


@pytest.mark.parametrize("invalid_dependency", [False, True])
def test_application_lookup_hints_do_not_replace_complete_wheel_inspection(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch, invalid_dependency: bool,
) -> None:
    original_association = original_profile = inspect_archive
    associated: list[str] = []
    inspected: list[str] = []

    def association(*args: Any, **kwargs: Any) -> Any:
        facts = original_association(*args, **kwargs)
        associated.append(canonicalize_name(facts.name))
        return facts

    def profile(*args: Any, **kwargs: Any) -> Any:
        inspected.append(str(args[0].name))
        return original_profile(*args, **kwargs)

    monkeypatch.setattr(closed, "inspect_archive", association)
    monkeypatch.setattr(profiles, "inspect_archive", profile)
    if invalid_dependency:
        path = application["archives"]["helper-1.0.0-py3-none-any.whl"]
        path.write_bytes(b"not a wheel archive")
        application["digests"][path.name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        monkeypatch.setattr(
            profiles, "_lock_application",
            lambda *_args, **_kwargs: pytest.fail("invalid dependency reached application lock"),
        )
        with pytest.raises((ValueError, RuntimeError), match="archive|wheel|ZIP"):
            closed.prepare(**application)
    else:
        closed.prepare(**application)
    assert associated == ["demo-app"]
    assert len(inspected) == 2


@pytest.mark.parametrize("isolated_preparation", [False, True])
def test_closed_application_lock_survives_configuration_discovery_changes(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    isolated_preparation: bool,
) -> None:
    from source_preparation_process import run

    if isolated_preparation:
        monkeypatch.setenv("UV_NO_CONFIG", "1")
    else:
        monkeypatch.delenv("UV_NO_CONFIG", raising=False)
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    emitted = prepared / selected.project["application"]
    lock = (emitted / "uv.lock").read_bytes()
    monkeypatch.delenv("UV_NO_CONFIG", raising=False)
    result = run(
        [application["uv"], "lock", "--check", "--offline", "--python", sys.executable],
        cwd=emitted, env=dict(os.environ), capture_output=True, text=True,
        deadline=application["deadline"],
    )
    assert result.returncode == 0, result.stderr
    assert (emitted / "uv.lock").read_bytes() == lock
    assert not (emitted / ".venv").exists()


def test_pack_acquisition_chunks_deduplicates_uses_strictest_cutoff_and_splits_version_conflicts(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    t1 = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
    shared = {"name": "pydantic", "filename": "pydantic-2.10.0-py3-none-any.whl", "sha256": "sha256:" + "a" * 64}
    foo_v1 = {"name": "foo", "filename": "foo-1.0.0-py3-none-any.whl", "sha256": "sha256:" + "b" * 64}
    foo_v2 = {"name": "foo", "filename": "foo-2.0.0-py3-none-any.whl", "sha256": "sha256:" + "c" * 64}

    item_a = closed._LockedComponent(
        1, "app-a", tmp_path / "a", SimpleNamespace(), {},
        {"files": [shared, foo_v1]}, {},
        SimpleNamespace(cutoffs={"pydantic": t1, "foo": t1}),
    )
    item_b = closed._LockedComponent(
        2, "app-b", tmp_path / "b", SimpleNamespace(), {},
        {"files": [shared, foo_v2]}, {},
        SimpleNamespace(cutoffs={"pydantic": t2, "foo": t2}),
    )
    chunks = closed._pack_acquisition_chunks([item_a, item_b])
    assert len(chunks) == 2
    all_filenames = sorted(row["filename"] for rows, _cutoffs in chunks for row in rows)
    assert all_filenames == [
        "foo-1.0.0-py3-none-any.whl",
        "foo-2.0.0-py3-none-any.whl",
        "pydantic-2.10.0-py3-none-any.whl",
    ]
    pydantic_chunk = next(cutoffs for rows, cutoffs in chunks if any(r["name"] == "pydantic" for r in rows))
    assert pydantic_chunk["pydantic"] == t2  # strictest (earliest) cutoff preserved


def test_prepare_applications_batch_deduplicates_acquisition_and_runs_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    import ssl
    import subprocess
    import threading
    from types import SimpleNamespace
    import installer_wheel_acquisition as acquisition_mod

    snapshot = tmp_path / "inputs"
    output = tmp_path / "profiles"
    output.mkdir()
    (snapshot / "source").mkdir(parents=True)

    shared_whl_name = "shared_dep-1.0.0-py3-none-any.whl"
    shared_whl_bytes = wheel_bytes(
        name="shared-dep", prefix="shared_dep-1.0.0.dist-info/",
        metadata=b"Metadata-Version: 2.3\nName: shared-dep\nVersion: 1.0.0\nRequires-Python: >=3.10\n\n",
    )
    shared_sha = "sha256:" + hashlib.sha256(shared_whl_bytes).hexdigest()
    downloaded_dir = tmp_path / "downloaded"
    downloaded_dir.mkdir()
    (downloaded_dir / shared_whl_name).write_bytes(shared_whl_bytes)

    first_party_files: dict[str, tuple[str, str]] = {}
    record: dict[str, Any] = {"schema": "copilot-extensions.install-source", "version": 1, "projects": {}}
    for comp in ("app-a", "app-b", "app-c"):
        wdir = snapshot / "wheels" / comp
        wdir.mkdir(parents=True)
        fname = f"{comp.replace('-', '_')}-1.0.0-py3-none-any.whl"
        wbytes = wheel_bytes(
            name=comp, prefix=f"{comp.replace('-', '_')}-1.0.0.dist-info/",
            metadata=f"Metadata-Version: 2.3\nName: {comp}\nVersion: 1.0.0\nRequires-Python: >=3.10\nRequires-Dist: shared-dep>=1\n\n".encode(),
        )
        (wdir / fname).write_bytes(wbytes)
        wsha = "sha256:" + hashlib.sha256(wbytes).hexdigest()
        first_party_files[comp] = (fname, wsha)
        pdir = snapshot / "source" / comp
        pdir.mkdir(parents=True)
        (pdir / "pyproject.toml").write_text(f'[project]\nname="{comp}"\nversion="1.0.0"\n', encoding="utf-8")
        record["projects"][comp] = {
            "payload": f"source/{comp}",
            "wheels": f"wheels/{comp}",
            "source": {"plugin": comp, "package_version": "1.0.0"},
        }
    (snapshot / profiles.source_inputs.MANIFEST).write_text(json.dumps(record), encoding="utf-8")

    assoc_calls: list[str] = []
    identities: dict[str, Any] = {
        comp: SimpleNamespace(
            plugin=comp, package_version="1.0.0", source_commit="a" * 40,
            assembly_hash="b" * 64, document=(lambda c=comp: {"plugin": c, "package_version": "1.0.0"}),
        )
        for comp in ("app-a", "app-b", "app-c")
    }

    def _fake_associated(_snap: Path, *, deadline: float, component: str) -> tuple[Any, dict[str, dict[str, Any]]]:
        assoc_calls.append(component)
        fname, wsha = first_party_files[component]
        selected = SimpleNamespace(
            payload=snapshot / "source" / component,
            identity=identities[component],
            record=record,
            project=record["projects"][component],
            project_key=component,
        )
        wheels = {
            component: {
                "name": component, "version": "1.0.0", "filename": fname, "sha256": wsha,
                "wheel_directory": f"wheels/{component}", "requires_python": ">=3.10",
                "requires_dist": ["shared-dep>=1"], "provides_extras": [],
            }
        }
        return selected, wheels

    compile_barrier = threading.Barrier(3, timeout=5.0)
    emit_barrier = threading.Barrier(3, timeout=5.0)
    cutoff = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    fake_feed_ctx = ssl.create_default_context()

    @contextmanager
    def _fake_retain_uv_compile(_uv: str, args: list[str], **kw: Any) -> Iterator[Any]:
        out_idx = args.index("--output-file") + 1
        out_file = Path(args[out_idx])
        kw["_projection"].extend(["orig", "proj"])
        yield SimpleNamespace(argv=["fake-uv", str(out_file)], cwd=kw["cwd"], environment={})

    def _fake_subprocess_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        compile_barrier.wait()
        Path(argv[1]).write_bytes(b"# fake pylock\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _fake_profile_feed(selected: Any, *_a: Any, **_kw: Any) -> tuple[dict[str, Any], Any]:
        comp = selected.identity.plugin
        policy_id = "sha256:" + hashlib.sha256(comp.encode()).hexdigest()
        feed = SimpleNamespace(
            feeds=(acquisition_mod.WheelFeed("sha256:" + "1" * 64, "https://example.invalid/simple"),),
            download_origins=(),
            cutoffs={"shared-dep": cutoff},
            policy_id=policy_id,
            context=fake_feed_ctx,
            proxies={},
        )
        return {"policyId": policy_id}, feed

    acquire_calls: list[list[str]] = []

    @contextmanager
    def _fake_acquire(expected: list[dict[str, Any]], **_kw: Any) -> Iterator[Any]:
        acquire_calls.append([item["filename"] for item in expected])
        wheel_bytes_total = len(expected) * len(shared_whl_bytes)
        ev = {
            "schema": "copilot-extensions.wheel-acquisition",
            "version": 1,
            "policy_id": _kw["policy_id"],
            "metadata_bytes": 512,
            "wheel_bytes": wheel_bytes_total,
            "request_count": 2 * len(expected),
            "redirect_count": 0,
            "control_bytes": 1024,
            "temporary_highwater_bytes": max(1024 + wheel_bytes_total, 2 * wheel_bytes_total),
            "files": [
                {
                    "filename": item["filename"],
                    "sha256": item["sha256"],
                    "size": len(shared_whl_bytes),
                    "feed": "sha256:" + "1" * 64,
                    "uploaded": "2026-12-01T00:00:00+00:00",
                    "source_origins": ["a" * 64],
                    "yanked": False,
                    "withdrawn": False,
                }
                for item in expected
            ],
        }
        yield SimpleNamespace(
            snapshot=SimpleNamespace(paths={item["filename"]: downloaded_dir / item["filename"] for item in expected}),
            evidence=lambda: ev,
        )

    def _fake_write_snapshot(selected: Any, out_dir: Path, *_a: Any, **_kw: Any) -> Path:
        emit_barrier.wait()
        snap_dir = out_dir / "snapshot"
        snap_dir.mkdir(parents=True)
        return snap_dir

    @contextmanager
    def _fake_project_inputs(_snap: Path, comp: str, **_kw: Any) -> Iterator[tuple[Any, Any]]:
        yield SimpleNamespace(identity=SimpleNamespace(plugin=comp)), SimpleNamespace(verify=lambda: None)

    import local_install_adopter as adopter_mod
    import runtime_source_lock as lock_mod

    marker_env = default_environment()
    monkeypatch.setattr(profiles, "_associated_first_party", _fake_associated)
    monkeypatch.setattr(profiles.engine, "_selected_extras", lambda _p, e: e)
    monkeypatch.setattr(profiles.engine, "_package_name", lambda p: p.name)
    monkeypatch.setattr(profiles.engine, "_package_roots", lambda p: (p,))
    monkeypatch.setattr(profiles.dependencies, "retain_uv_compile", _fake_retain_uv_compile)
    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr(lock_mod, "_wheel_pins", lambda *_a, **_kw: [
        {"name": "shared-dep", "filename": shared_whl_name, "sha256": shared_sha}
    ])
    monkeypatch.setattr(profiles, "_profile_feed", _fake_profile_feed)
    monkeypatch.setattr(adopter_mod, "producer_procutil", lambda _r: SimpleNamespace())
    monkeypatch.setattr(acquisition_mod, "acquire_wheel_inputs", _fake_acquire)
    monkeypatch.setattr(profiles, "complete_profile", lambda *_a, **_kw: SimpleNamespace(
        record=lambda: {"wheels": [{"filename": shared_whl_name}]}
    ))
    monkeypatch.setattr(closed, "profile_wheel_inputs", lambda *_a, **_kw: SimpleNamespace(verify=lambda: None))
    monkeypatch.setattr(profiles, "_write_snapshot", _fake_write_snapshot)
    monkeypatch.setattr(profiles.source_inputs, "select_project", lambda _s, c: _fake_associated(_s, deadline=0, component=c)[0])
    monkeypatch.setattr(profiles.source_inputs, "project_inputs", _fake_project_inputs)
    monkeypatch.setattr(profiles, "_verify_application", lambda *_a, **_kw: None)
    monkeypatch.setattr(profiles, "_BATCH_MARKER_ENVIRONMENT", marker_env)

    result = profiles.prepare_applications(
        snapshot,
        output,
        ["app-a", "app-b", "app-c"],
        extras={},
        uv="uv",
        deadline=time.monotonic() + 30,
        source_record_sha256=hashlib.sha256(json.dumps(record, sort_keys=True).encode("utf-8")).hexdigest(),
    )
    assert list(result) == ["app-a", "app-b", "app-c"]
    # Single deduplicated acquisition for all 3 apps sharing shared-dep!
    assert acquire_calls == [[shared_whl_name]]
    # Distinct per-component policy_id stamped AND full v1 schema accepted by WheelInstallInputs._acquisition().
    from installer_wheel_snapshot import WheelInstallInputs, retain_wheel_inputs

    policy_ids: set[str] = set()
    for comp in ("app-a", "app-b", "app-c"):
        raw_ev = (output / comp / "acquisition.json").read_text(encoding="ascii")
        ev_doc = json.loads(raw_ev)
        policy_ids.add(ev_doc["policy_id"])
        with retain_wheel_inputs(
            {shared_whl_name: downloaded_dir / shared_whl_name},
            {shared_whl_name: shared_sha},
            max_wheels=8, max_archive_bytes=16 << 20, max_total_bytes=16 << 20,
            max_snapshot_bytes=32 << 20, deadline=time.monotonic() + 30,
        ) as retained_snap:
            validated = WheelInstallInputs(
                snapshot=retained_snap, binding_json="{}", distributions=(), acquisition_json=raw_ev,
            )._acquisition()
            assert validated["policy_id"] == ev_doc["policy_id"]
            assert validated["wheel_bytes"] == len(shared_whl_bytes)
        lock_doc = json.loads((output / comp / "registry-lock.json").read_text(encoding="utf-8"))
        assert lock_doc["phase"] == "profile-prepared"
        assert lock_doc["install_ready"] is True
    assert len(policy_ids) == 3


def test_acquire_chunk_bounded_splits_over_512mib_union_and_run_pool_preserves_cleanup_error(
    tmp_path: Path,
) -> None:
    from contextlib import ExitStack
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import source_preparation_process as processes
    from installer_wheel_inputs import WheelError

    # 1. Six 100 MiB wheels from two individually valid 300 MiB apps exceed 512 MiB combined:
    #    _acquire_chunk_bounded bisects cleanly when byte budget is exceeded.
    cutoff = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    files = [
        {"name": f"pkg-{i}", "filename": f"pkg_{i}-1.0.0-py3-none-any.whl", "sha256": f"sha256:{i:064x}"}
        for i in range(6)
    ]
    cutoffs = {f"pkg-{i}": cutoff for i in range(6)}
    seen_chunks: list[int] = []

    @contextmanager
    def _budget_limited_acquire(expected: list[dict[str, Any]], **_kw: Any) -> Iterator[Any]:
        seen_chunks.append(len(expected))
        if len(expected) * (100 << 20) > (512 << 20):
            raise WheelError("wheel acquisition byte budget exceeded")
        yield SimpleNamespace(names=[r["filename"] for r in expected])

    with ExitStack() as owner:
        acquired = closed._acquire_chunk_bounded(
            owner, files, cutoffs, acquire_fn=_budget_limited_acquire, kwargs={},
        )
    assert seen_chunks == [6, 3, 3]
    assert sum(len(sub) for sub, _acq in acquired) == 6

    # 2. _run_pool preserves OwnedCleanupError custody even when an ordinary error occurs first.
    owned_mod = processes.procutil_module("owned_process")
    cleanup_err = owned_mod.OwnedCleanupError("unsettled child job", object())

    def _fail_ordinary() -> None:
        raise RuntimeError("ordinary failure")

    def _fail_cleanup() -> None:
        raise cleanup_err

    with pytest.raises(closed.BatchPreparationError) as caught:
        closed._run_pool([_fail_ordinary, _fail_cleanup], max_workers=2)
    assert processes._cleanup_unconfirmed(caught.value)
    assert cleanup_err in caught.value.exceptions
    assert any(isinstance(e, RuntimeError) and str(e) == "ordinary failure" for e in caught.value.exceptions)


@pytest.mark.parametrize("fault", [
    "digest", "missing", "extra", "metadata", "payload", "target", "environment", "unselected-extra",
])
def test_closed_wheel_refusals_never_build_install_or_invoke(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    app = application["archives"]["demo_app-1.0.0-py3-none-any.whl"]
    if fault == "digest":
        application["digests"][app.name] = "sha256:" + "0" * 64
    elif fault == "missing":
        del application["archives"]["helper-1.0.0-py3-none-any.whl"]
        del application["digests"]["helper-1.0.0-py3-none-any.whl"]
    elif fault == "extra":
        application["roots"] = ["helper==1.0.0"]
    elif fault in ("metadata", "payload"):
        with zipfile.ZipFile(app) as archive:
            metadata = archive.read("demo_app-1.0.0.dist-info/METADATA")
            body = archive.read("demo_app/__init__.py")
            entry_points = archive.read("demo_app-1.0.0.dist-info/entry_points.txt")
        app.write_bytes(wheel_bytes(
            name="demo_app", prefix="demo_app-1.0.0.dist-info/",
            metadata=metadata.replace(b"helper>=1", b"helper>=2") if fault == "metadata" else metadata,
            extra={
                "demo_app/__init__.py": b"VALUE = 99\n" if fault == "payload" else body,
                "demo_app-1.0.0.dist-info/entry_points.txt": entry_points,
            },
        ))
        application["digests"][app.name] = "sha256:" + hashlib.sha256(app.read_bytes()).hexdigest()
    elif fault == "target":
        application["target"]["tags"] = ["cp310-cp310-impossible_platform"]
    elif fault == "environment":
        application["target"]["environment"]["sys_platform"] = "foreign"
    else:
        application["roots"] = ["demo-app[legacy]==1.0.0"]
    monkeypatch.setattr(
        profiles, "_lock_application",
        lambda *_a, **_kw: pytest.fail("invalid inputs reached application lock execution"),
    )
    messages = {
        "digest": "digest|hash", "missing": "incomplete|missing",
        "extra": "unselected", "metadata": "runtime dependencies",
        "payload": "payload differs", "target": "target tags disagree",
        "environment": "selected native interpreter",
        "unselected-extra": "violates|specifier|version",
    }
    with pytest.raises((ValueError, RuntimeError), match=messages[fault]):
        closed.prepare(**application)
    assert not (application["output"] / "snapshot" / "applications").exists()


@pytest.mark.parametrize("selection", ["base", "missing", "foreign"])
def test_closed_wheel_associations_follow_selected_extras(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch, selection: str,
) -> None:
    repository = application["repository"]
    metadata = repository / "app/pyproject.toml"
    content = metadata.read_text().replace(
        'legacy=["helper==0.5"]',
        'legacy=["helper==0.5"]\nfeature=["addon>=1"]',
    ) + '\n[tool.copilot-extensions.application-sources]\naddon="addon"\n'
    metadata.write_text(content)
    git = source.preparation._git
    git(repository, "add", ".")
    git(
        repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Optional associated application",
    )
    application["commit"] = git(repository, "rev-parse", "HEAD")
    app = application["archives"]["demo_app-1.0.0-py3-none-any.whl"]
    with zipfile.ZipFile(app) as archive:
        wheel_metadata = archive.read("demo_app-1.0.0.dist-info/METADATA")
        body = archive.read("demo_app/__init__.py")
        entry_points = archive.read("demo_app-1.0.0.dist-info/entry_points.txt")
    app.write_bytes(wheel_bytes(
        name="demo_app", prefix="demo_app-1.0.0.dist-info/",
        metadata=wheel_metadata.replace(
            b"Provides-Extra: legacy\n",
            b'Provides-Extra: legacy\nProvides-Extra: feature\n'
            b'Requires-Dist: addon>=1; extra == "feature"\n',
        ),
        extra={
            "demo_app/__init__.py": body,
            "demo_app-1.0.0.dist-info/entry_points.txt": entry_points,
        },
    ))
    application["digests"][app.name] = "sha256:" + hashlib.sha256(app.read_bytes()).hexdigest()
    if selection == "base":
        prepared = closed.prepare(**application)
        selected = profiles.source_inputs.select_project(prepared, "demo-app")
        assert (selected.payload / "pyproject.toml").read_text() == content
        emitted = prepared / selected.project["application"]
        assert (emitted / "uv.lock").is_file()
        assert "addon" not in profiles.dependencies._toml(emitted / "pyproject.toml")["tool"]["uv"]["sources"]
        return
    application["roots"] = ["demo-app[feature]==1.0.0"]
    if selection == "foreign":
        addon = app.parent / "addon-1.0.0-py3-none-any.whl"
        addon.write_bytes(wheel_bytes(
            name="addon", prefix="addon-1.0.0.dist-info/",
            metadata=b"Metadata-Version: 2.3\nName: addon\nVersion: 1.0.0\n\n",
        ))
        application["archives"][addon.name] = addon
        application["digests"][addon.name] = "sha256:" + hashlib.sha256(addon.read_bytes()).hexdigest()
    monkeypatch.setattr(
        profiles, "_write_snapshot",
        lambda *_a, **_kw: pytest.fail("unassociated selected application reached snapshot emission"),
    )
    message = "incomplete|missing" if selection == "missing" else "associated application source is missing or different"
    with pytest.raises(profiles.ProfileError, match=message):
        closed.prepare(**application)
    assert not (application["output"] / "snapshot").exists()


def test_closed_source_mode_requires_complete_wheel_construction_before_root_creation(tmp_path: Path) -> None:
    root = tmp_path / "never-created"
    with pytest.raises(ValueError, match="immutable inspected wheels"):
        with profiles.engine.numbered_candidate(
            root, "1.0", plugin=tmp_path, uv=Path(sys.executable),
            base_python=Path(sys.executable), health_module="demo_app",
            closed_wheel_source=True,
        ):
            pytest.fail("closed-wheel source fell through to source building")
    assert not root.exists()


@pytest.mark.parametrize("fault", ["input-mode", "wheel-binding", "source-bytes", "held-association"])
def test_prepared_source_readers_reject_changed_bindings(
    application: dict[str, Any], fault: str,
) -> None:
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    manifest = prepared / source.MANIFEST
    record = json.loads(manifest.read_text())
    project = record["projects"]["demo-app"]
    if fault == "input-mode":
        project["input_mode"] = "unknown"
    elif fault == "wheel-binding":
        project["source_artifact"]["wheel"]["sha256"] = "sha256:" + "0" * 64
    elif fault == "source-bytes":
        (selected.payload / "src/demo_app/__init__.py").write_bytes(b"changed")
    else:
        with pytest.raises(ValueError, match="association changed"):
            with profiles.source_inputs.project_inputs(prepared, "demo-app"):
                project["source_artifact"]["provenance"]["producer"] = "changed"
                manifest.write_text(json.dumps(record))
        return
    manifest.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        with profiles.source_inputs.project_inputs(prepared, "demo-app") as (observed, inputs):
            profiles.source_inputs.native_selection(observed, inputs)


def test_preparation_deadline_and_unknown_lock_outcome_do_not_replay(
    application: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = application["deadline"]
    application["deadline"] = time.monotonic() - 1
    with pytest.raises(ValueError, match="deadline"):
        closed.prepare(**application)
    assert not application["output"].exists()
    application["deadline"] = deadline
    calls = []

    def unknown(application: Path, **_options: Any) -> None:
        calls.append(application)
        (application / "partial-lock-evidence").write_bytes(b"unknown child outcome")
        raise TimeoutError("owned lock operation did not complete")

    monkeypatch.setattr(profiles, "_lock_application", unknown)
    with pytest.raises(TimeoutError, match="did not complete"):
        closed.prepare(**application)
    assert len(calls) == 1
    evidence = calls[0] / "partial-lock-evidence"
    assert evidence.read_bytes() == b"unknown child outcome"
    with pytest.raises(ValueError, match="already exists"):
        closed.prepare(**application)
    assert len(calls) == 1 and evidence.is_file()


def test_source_preparation_never_overwrites_reserved_identity(application: dict[str, Any]) -> None:
    from versioned_runtime_source import SOURCE_FILE

    repository = application["repository"]
    reserved = repository / "app" / SOURCE_FILE
    reserved.write_bytes(b"retained original metadata")
    git = source.preparation._git
    git(repository, "add", ".")
    git(
        repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Reserved deployment metadata",
    )
    application["commit"] = git(repository, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="reserved deployment metadata"):
        closed.prepare(**application)
    assert reserved.read_bytes() == b"retained original metadata"
    assert (application["output"] / "source/app" / reserved.name).read_bytes() == reserved.read_bytes()


def test_registry_wheel_cache_48h_reuse_tamper_fallback_and_bounded_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import ExitStack
    from datetime import datetime, timezone
    import ssl
    from types import ModuleType, SimpleNamespace
    import installer_wheel_acquisition as acquisition_mod
    from installer_wheel_snapshot import WheelInstallInputs, retain_wheel_inputs

    cache_dir = tmp_path / ".registry-wheel-cache"
    cache_dir.mkdir()
    src_dir = tmp_path / "upstream"
    src_dir.mkdir()

    def _make_whl(name: str, ver: str) -> tuple[str, str, bytes, Path, dict[str, Any]]:
        fn = f"{name.replace('-', '_')}-{ver}-py3-none-any.whl"
        body = wheel_bytes(
            name=name, prefix=f"{name.replace('-', '_')}-{ver}.dist-info/",
            metadata=f"Metadata-Version: 2.3\nName: {name}\nVersion: {ver}\nRequires-Python: >=3.10\n\n".encode(),
        )
        sh = "sha256:" + hashlib.sha256(body).hexdigest()
        p = src_dir / fn
        p.write_bytes(body)
        ev_row = {
            "filename": fn, "sha256": sh, "size": len(body),
            "feed": "sha256:" + "1" * 64, "uploaded": "2026-12-10T00:00:00+00:00",
            "source_origins": ["2" * 64], "yanked": False, "withdrawn": False,
        }
        return fn, sh, body, p, ev_row

    fn_a, sh_a, body_a, path_a, ev_a = _make_whl("alpha-pkg", "1.0.0")
    fn_b, sh_b, body_b, path_b, ev_b = _make_whl("beta-pkg", "2.0.0")
    fn_b2, sh_b2, body_b2, path_b2, ev_b2 = _make_whl("beta-pkg", "2.1.0")
    policy_id = "sha256:" + "a" * 64
    cutoff = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    cutoffs = {"alpha-pkg": cutoff, "beta-pkg": cutoff}
    by_fn = {fn_a: (path_a, ev_a), fn_b: (path_b, ev_b), fn_b2: (path_b2, ev_b2)}

    downloaded_batches: list[list[str]] = []
    admitted_batches: list[list[str]] = []
    withdrawn_fns: set[str] = set()

    @contextmanager
    def _fake_acquire(expected: list[dict[str, Any]], **_kw: Any) -> Iterator[Any]:
        fns = [r["filename"] for r in expected]
        downloaded_batches.append(fns)
        ev_files = [by_fn[fn][1] for fn in fns]
        wb = sum(r["size"] for r in ev_files)
        ev_doc = {
            "schema": "copilot-extensions.wheel-acquisition", "version": 1, "policy_id": policy_id,
            "files": ev_files, "metadata_bytes": 100, "wheel_bytes": wb,
            "request_count": len(fns), "redirect_count": 0, "control_bytes": 50,
            "temporary_highwater_bytes": max(50 + wb, 2 * wb),
        }
        yield SimpleNamespace(
            snapshot=SimpleNamespace(paths={fn: by_fn[fn][0] for fn in fns}),
            evidence=(lambda d=ev_doc: d),
        )

    def _fake_worker(
        _root: Path, selected: list[dict[str, Any]], *_args: Any, retained_sizes: dict[str, int] | None = None, **_kw: Any,
    ) -> dict[str, Any]:
        assert retained_sizes is not None
        fns = [r["filename"] for r in selected]
        admitted_batches.append(fns)
        for fn in fns:
            if fn in withdrawn_fns:
                raise acquisition_mod.AcquisitionUnavailable("selected exact wheel is refused by its feed")
        return {
            "files": [by_fn[fn][1] for fn in fns],
            "metadata_bytes": 64 * len(fns),
            "wheel_bytes": 0,
            "request_count": len(fns),
            "redirect_count": 0,
            "control_bytes": 32,
        }

    monkeypatch.setattr(acquisition_mod, "_run_worker", _fake_worker)
    base_kw: dict[str, Any] = {
        "feeds": (acquisition_mod.WheelFeed("sha256:" + "1" * 64, "https://feed.invalid/simple"),),
        "download_origins": (),
        "policy_id": policy_id,
        "limits": closed._acquisition_limits(),
        "deadline": time.monotonic() + 60.0,
        "ssl_context": ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
        "proxies": {},
        "procutil": ModuleType("test_procutil"),
    }
    kw = dict(base_kw)

    def cache_key(*certificates: str) -> str:
        feed = SimpleNamespace(feeds=kw["feeds"], download_origins=(), proxies={}, context=kw["ssl_context"])
        record = acquisition_mod._tls_record(feed.context)
        record["certificates"] = list(certificates)
        with monkeypatch.context() as patch:
            patch.setattr(acquisition_mod, "_tls_record", lambda _ctx: record)
            return closed._transport_key_sha256(closed._transport_key(feed))

    tk_hash = cache_key("YQ==", "Yg==")
    rows_v1 = [
        {"name": "alpha-pkg", "filename": fn_a, "sha256": sh_a},
        {"name": "beta-pkg", "filename": fn_b, "sha256": sh_b},
    ]

    # 1. Cold cache: downloads both wheels and populates cache.
    with ExitStack() as owner:
        res1 = closed.acquire_with_registry_cache(
            owner, rows_v1, cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
            transport_key_sha256=tk_hash, cache_dir=cache_dir,
        )
    assert downloaded_batches == [[fn_a, fn_b]]
    assert admitted_batches == []
    assert len(res1) == 1

    # 2. Warm cache (<48h) with unchanged alpha + changed beta (2.1.0): re-admits alpha via
    #    real admit_retained_wheel_inputs() with zero wheel downloads and downloads ONLY beta 2.1.0!
    downloaded_batches.clear()
    admitted_batches.clear()
    rows_v2 = [
        {"name": "alpha-pkg", "filename": fn_a, "sha256": sh_a},
        {"name": "beta-pkg", "filename": fn_b2, "sha256": sh_b2},
    ]
    with ExitStack() as owner:
        res2 = closed.acquire_with_registry_cache(
            owner, rows_v2, cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
            transport_key_sha256=tk_hash, cache_dir=cache_dir,
        )
        assert downloaded_batches == [[fn_b2]]
        assert admitted_batches == [[fn_a]]
        # Verify cached acquisition.json passes strict WheelInstallInputs._acquisition().
        hit_sfiles, hit_paths, hit_ev = res2[0]
        assert [r["filename"] for r in hit_sfiles] == [fn_a]
        assert hit_ev["metadata_bytes"] == 64
        assert hit_ev["control_bytes"] == 32
        raw_ev = closed._component_acquisition_bytes(policy_id, hit_ev["files"], [hit_ev]).decode("ascii")
        with retain_wheel_inputs(
            {fn_a: hit_paths[fn_a]}, {fn_a: sh_a},
            max_wheels=8, max_archive_bytes=16 << 20, max_total_bytes=16 << 20,
            max_snapshot_bytes=32 << 20, deadline=time.monotonic() + 30.0,
        ) as retained_snap:
            validated = WheelInstallInputs(
                snapshot=retained_snap, binding_json="{}", distributions=(), acquisition_json=raw_ev,
            )._acquisition()
            assert validated["wheel_bytes"] == len(body_a)

    # 2b. Withdrawal after cache population fails closed via admit_retained_wheel_inputs()
    #     without bypassing feed admission or downloading wheel bytes.
    downloaded_batches.clear()
    admitted_batches.clear()
    withdrawn_fns.add(fn_a)
    try:
        with pytest.raises(acquisition_mod.AcquisitionUnavailable, match="refused by its feed"):
            with ExitStack() as owner:
                closed.acquire_with_registry_cache(
                    owner, [rows_v1[0]], cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
                    transport_key_sha256=tk_hash, cache_dir=cache_dir,
                )
        assert admitted_batches == [[fn_a]]
        assert downloaded_batches == []
    finally:
        withdrawn_fns.discard(fn_a)

    # 3. One corrupt wheel in a multi-wheel chunk isolates and downloads ONLY the corrupt wheel
    #    while preserving valid hits in invocation-owned copies immune to subsequent cache pruning.
    hex_b = sh_b.removeprefix("sha256:")
    cached_b = cache_dir / hex_b[:2] / hex_b / fn_b
    cached_b.write_bytes(b"corrupted" + body_b[9:])
    downloaded_batches.clear()
    with ExitStack() as owner:
        res3 = closed.acquire_with_registry_cache(
            owner, rows_v1, cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
            transport_key_sha256=tk_hash, cache_dir=cache_dir,
        )
        assert downloaded_batches == [[fn_b]]
        # Pruning the shared cache immediately must NOT invalidate the retained invocation-owned copy.
        hit_path_a = next(paths[fn_a] for sfiles, paths, _ev in res3 if fn_a in paths)
        assert not hit_path_a.resolve().is_relative_to(cache_dir.resolve())
        closed.prune_registry_wheel_cache(cache_dir, now=time.time() + closed.REGISTRY_WHEEL_CACHE_TTL_S + 60.0)
        assert hit_path_a.read_bytes() == body_a
    # Re-populate alpha+beta+beta2 for remaining lookup/prune checks.
    with ExitStack() as owner:
        closed.acquire_with_registry_cache(
            owner, rows_v1, cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
            transport_key_sha256=tk_hash, cache_dir=cache_dir,
        )
        closed.acquire_with_registry_cache(
            owner, [rows_v2[1]], cutoffs, acquire_fn=_fake_acquire, kwargs=kw,
            transport_key_sha256=tk_hash, cache_dir=cache_dir,
        )

    # 3b. COPILOT_EXTENSIONS_CONTEXT disables wheel cache resolution even for explicit paths.
    prev_ctx = os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
    try:
        os.environ["COPILOT_EXTENSIONS_CONTEXT"] = "isolated-cell"
        assert closed.resolve_registry_wheel_cache_dir(cache_dir) is None
    finally:
        if prev_ctx is None:
            os.environ.pop("COPILOT_EXTENSIONS_CONTEXT", None)
        else:
            os.environ["COPILOT_EXTENSIONS_CONTEXT"] = prev_ctx

    # 4. Cross-commit and cross-application reuse using production _profile_policy():
    #    a different commit or component (e.g. suite app vs worktree-manager) generates a different
    #    source-bound policyId, yet unchanged wheels still hit on the same transport_key and emit
    #    the current source's acquisition policyId; a different transport_key or stricter cutoff misses.
    sel_suite = SimpleNamespace(identity=SimpleNamespace(document=lambda: {"plugin": "agent-vault", "source_commit": "c" * 40}))
    sel_mgr = SimpleNamespace(identity=SimpleNamespace(document=lambda: {"plugin": "worktree-manager", "source_commit": "d" * 40}))
    _, pol_suite = profiles._profile_policy(sel_suite, {}, ())  # type: ignore[arg-type]
    _, pol_mgr = profiles._profile_policy(sel_mgr, {}, ())  # type: ignore[arg-type]
    assert pol_suite["policyId"] != pol_mgr["policyId"]
    downloaded_batches.clear()
    with ExitStack() as owner:
        res_mgr = closed.acquire_with_registry_cache(
            owner, [rows_v1[0]], cutoffs, acquire_fn=_fake_acquire,
            kwargs={**base_kw, "policy_id": pol_mgr["policyId"], "deadline": time.monotonic() + 60.0},
            transport_key_sha256=cache_key("Yg==", "YQ=="), cache_dir=cache_dir,
        )
        assert downloaded_batches == []
        assert res_mgr[0][2]["policy_id"] == pol_mgr["policyId"]

    hits_diff_tk, misses_diff_tk = closed.lookup_registry_wheel_cache(
        cache_dir, [rows_v1[0]], transport_key_sha256=cache_key("YQ==", "Yw=="), cutoffs=cutoffs,
    )
    assert hits_diff_tk == {} and len(misses_diff_tk) == 1
    strict_cutoff = {"alpha-pkg": datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)}
    hits_cut, misses_cut = closed.lookup_registry_wheel_cache(
        cache_dir, [rows_v1[0]], transport_key_sha256=tk_hash, cutoffs=strict_cutoff,
    )
    assert hits_cut == {} and len(misses_cut) == 1

    # 4b. Expired deadline propagates WheelDeadlineError without deleting valid cached wheels.
    from installer_wheel_inputs import WheelDeadlineError

    hex_a = sh_a.removeprefix("sha256:")
    cached_a_path = cache_dir / hex_a[:2] / hex_a / fn_a
    assert cached_a_path.is_file()
    with pytest.raises(WheelDeadlineError):
        with ExitStack() as owner:
            closed.acquire_with_registry_cache(
                owner, [rows_v1[0]], cutoffs, acquire_fn=_fake_acquire,
                kwargs={**base_kw, "deadline": time.monotonic() - 1.0},
                transport_key_sha256=tk_hash, cache_dir=cache_dir,
            )
    assert cached_a_path.is_file()

    # 5. >48h TTL expires on lookup and is deleted by prune_registry_wheel_cache.
    future = time.time() + closed.REGISTRY_WHEEL_CACHE_TTL_S + 60.0
    hits_exp, misses_exp = closed.lookup_registry_wheel_cache(
        cache_dir, [rows_v1[0]], transport_key_sha256=tk_hash, cutoffs=cutoffs, now=future,
    )
    assert hits_exp == {} and len(misses_exp) == 1
    pruned_lru = closed.prune_registry_wheel_cache(cache_dir, max_entries=1)
    assert pruned_lru["evicted"] >= 2 and pruned_lru["kept"] <= 1
    pruned_exp = closed.prune_registry_wheel_cache(cache_dir, now=future)
    assert pruned_exp["expired"] >= 1 and pruned_exp["kept"] == 0
    assert list(cache_dir.iterdir()) == []


def test_isolated_preparation_provider_uses_its_own_siblings(tmp_path: Path) -> None:
    (tmp_path / "local_install_source.py").write_text(
        'raise AssertionError("caller must not supply preparation code")\n',
    )
    result = source.preparation_process.run(
        [sys.executable, "-I", "-B", str(Path(closed.__file__).resolve())],
        cwd=tmp_path, capture_output=True, text=True, deadline=time.monotonic() + 15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("spelling", ["demo_app", "Demo-App"])
def test_equivalent_distribution_names_keep_original_primary_command(
    application: dict[str, Any], spelling: str,
) -> None:
    repository = application["repository"]
    metadata = repository / "app/pyproject.toml"
    content = metadata.read_text().replace('name="demo-app"', f'name="{spelling}"').replace(
        'demo-app="demo_app:main"', 'aaa-probe="demo_app:main"\ndemo-app="demo_app:main"',
    )
    metadata.write_text(content)
    git = source.preparation._git
    git(repository, "add", ".")
    git(
        repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Equivalent distribution name",
    )
    application["commit"] = git(repository, "rev-parse", "HEAD")
    app = application["archives"]["demo_app-1.0.0-py3-none-any.whl"]
    with zipfile.ZipFile(app) as archive:
        wheel_metadata = archive.read("demo_app-1.0.0.dist-info/METADATA")
        body = archive.read("demo_app/__init__.py")
    app.write_bytes(wheel_bytes(
        name="demo_app", prefix="demo_app-1.0.0.dist-info/", metadata=wheel_metadata,
        extra={
            "demo_app/__init__.py": body,
            "demo_app-1.0.0.dist-info/entry_points.txt":
                b"[console_scripts]\naaa-probe = demo_app:main\ndemo-app = demo_app:main\n",
        },
    ))
    application["digests"][app.name] = "sha256:" + hashlib.sha256(app.read_bytes()).hexdigest()
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    assert (selected.payload / "pyproject.toml").read_text() == content
    declaration = json.loads((prepared / selected.project["application"] / "application.json").read_text())
    assert declaration["name"] == "aaa-probe"
    assert (prepared / selected.project["application"] / "uv.lock").is_file()


@pytest.mark.parametrize("sibling", ["unselected", "demo_app_extra"])
def test_original_flat_package_discovery_is_bound_to_the_actual_wheel(
    application: dict[str, Any], sibling: str,
) -> None:
    repository = application["repository"]
    project = repository / "app"
    (project / "src/demo_app").rename(project / "demo_app")
    extra = project / sibling
    extra.mkdir()
    (extra / "__init__.py").write_bytes(b"UNSELECTED = True\n")
    metadata = project / "pyproject.toml"
    content = metadata.read_text().replace('where=["src"]', 'include=["demo_app*"]')
    metadata.write_text(content)
    git = source.preparation._git
    git(repository, "add", "--all")
    git(
        repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Original flat package discovery",
    )
    application["commit"] = git(repository, "rev-parse", "HEAD")
    if sibling == "demo_app_extra":
        with pytest.raises(RuntimeError, match="Python member set differs"):
            closed.prepare(**application)
        return
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    assert (selected.payload / "pyproject.toml").read_text() == content
    assert (selected.payload / "demo_app/__init__.py").read_bytes() == (project / "demo_app/__init__.py").read_bytes()
    assert (selected.payload / sibling / "__init__.py").read_bytes() == b"UNSELECTED = True\n"
    assert (prepared / selected.project["application"] / "uv.lock").is_file()


@pytest.mark.parametrize("layout", ["runtime-input-provider", "runtime-source-tools"])
def test_packaged_provider_completes_preparation_without_checkout_imports(
    tmp_path: Path, layout: str, request: pytest.FixtureRequest,
) -> None:
    import materialize_launch_wrapper_assets as wrappers

    root = Path(closed.__file__).resolve().parents[1]
    destination = tmp_path / "packaged/worktree-manager"
    destination.mkdir(parents=True)
    report = wrappers.materialize_into(
        source_consumer_dir=root / "worktree-manager", dest_consumer_dir=destination,
        canonical_root=root, manifest_name="packaged-assets.json",
    )
    assert report and all(line.startswith("OK") for line in report), report
    tools = destination / "scripts" / layout / "tools"
    # Packaging is test setup, not part of the preparation invocation's budget.
    application = cast(dict[str, Any], request.getfixturevalue("application"))
    options = dict(application)
    options["repository"] = str(options["repository"])
    options["output"] = str(options["output"])
    options["archives"] = {name: str(path) for name, path in options["archives"].items()}
    code = (
        "import json,sys; from pathlib import Path; "
        "sys.path.insert(0,sys.argv[1]); import local_install_closed_wheels as owner; "
        "assert Path(owner.__file__).parent == Path(sys.argv[1]); "
        "options=json.loads(sys.argv[2]); "
        "options['repository']=Path(options['repository']); options['output']=Path(options['output']); "
        "options['archives']={name:Path(path) for name,path in options['archives'].items()}; "
        "snapshot=owner.prepare(**options); "
        "selected=owner.profiles.source_inputs.select_project(snapshot,'demo-app'); "
        "application=snapshot/selected.project['application']; "
        "assert (application/'uv.lock').is_file(); "
        "assert (application/'runtime/daemon_instance_runtime.pyz').is_file(); "
        "print(snapshot)"
    )
    result = source.preparation_process.run(
        [sys.executable, "-I", "-B", "-c", code, str(tools), json.dumps(options)],
        cwd=tmp_path, capture_output=True, text=True, deadline=application["deadline"],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(result.stdout.strip()).samefile(application["output"] / "snapshot")


def test_move_payload_reaches_final_snapshot_without_copy_and_preserves_identity(
    application: dict[str, Any], tmp_path: Path,
) -> None:
    """Disjoint closed-wheel payload move skips freeze_inputs copying while verifying integrity."""
    prepared = closed.prepare(**application)
    selected = profiles.source_inputs.select_project(prepared, "demo-app")
    before_stat = (selected.payload / "src/demo_app/__init__.py").stat()
    out_dir = tmp_path / "moved-out"
    out_dir.mkdir()
    with profiles._retain_wheels(
        dict(application["archives"]), dict(application["digests"]),
        deadline=application["deadline"], read_only=True,
    ) as retained:
        profile = profiles.complete_profile(
            selected, application["target"], application["roots"], retained,
            policy_id=application["policy_id"], acquisition_id=application["acquisition_id"],
            deadline=application["deadline"],
        )
        moved = profiles._write_snapshot(
            selected, out_dir, profile, retained,
            deadline=application["deadline"], uv=application["uv"],
            move_payload=True,
        )
    after_selected = profiles.source_inputs.select_project(moved, "demo-app")
    after_stat = (after_selected.payload / "src/demo_app/__init__.py").stat()
    assert (after_stat.st_dev, after_stat.st_ino) == (before_stat.st_dev, before_stat.st_ino)
    assert after_selected.identity == selected.identity
    assert not selected.payload.exists()
    assert (moved / after_selected.project["application"] / "uv.lock").is_file()


def test_prepare_applications_batch_move_closed_source_eligibility_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch move_closed_source moves disjoint closed payloads and falls back to copy otherwise."""
    from datetime import datetime, timezone
    import subprocess
    from types import SimpleNamespace
    import installer_wheel_acquisition as acquisition_mod
    import local_install_adopter as adopter_mod
    import runtime_source_lock as lock_mod

    marker_env = default_environment()

    def _run_case(
        case_name: str, *, mode: str,
    ) -> tuple[list[bool], dict[str, Path], dict[str, tuple[int, int]], dict[str, Path]]:
        case_root = tmp_path / case_name
        snapshot = case_root / "inputs"
        output = case_root / "out"
        output.mkdir(parents=True)
        src_root = snapshot / "source"
        if mode == "disjoint":
            p_a, p_b = src_root / "plugins" / "app-a", src_root / "plugins" / "app-b"
        elif mode == "equal":
            p_a, p_b = src_root / "plugins" / "app-a", src_root / "plugins" / "app-b"
        elif mode == "overlapping":
            p_a, p_b = src_root / "plugins" / "app-a", src_root / "plugins" / "app-a" / "nested"
        else:  # non_closed
            p_a, p_b = src_root / "plugins" / "app-a", src_root / "plugins" / "app-b"

        payload_map = {"app-a": p_a, "app-b": p_b}
        selected_payload_map = {"app-a": p_a, "app-b": p_a if mode == "equal" else p_b}
        before_inodes: dict[str, tuple[int, int]] = {}
        for comp, pdir in payload_map.items():
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "pyproject.toml").write_text(
                f'[project]\nname = "{comp}"\nversion = "1.0.0"\n', encoding="utf-8",
            )
            marker = pdir / "marker.txt"
            marker.write_text(f"{comp}-body\n", encoding="utf-8")
            st = marker.stat()
            before_inodes[comp] = (st.st_dev, st.st_ino)

        whl_dir = snapshot / "wheels"
        whl_dir.mkdir(parents=True)
        record: dict[str, Any] = {"projects": {}}
        first_party_wheels: dict[str, dict[str, Any]] = {}
        for comp, pdir in payload_map.items():
            pkg_u = comp.replace("-", "_")
            wname = f"{pkg_u}-1.0.0-py3-none-any.whl"
            wbytes = wheel_bytes(
                name=comp,
                prefix=f"{pkg_u}-1.0.0.dist-info/",
                metadata=f"Metadata-Version: 2.3\nName: {comp}\nVersion: 1.0.0\nRequires-Python: >=3.10\n\n".encode(),
            )
            (whl_dir / wname).write_bytes(wbytes)
            wsha = "sha256:" + hashlib.sha256(wbytes).hexdigest()
            rel_p = pdir.relative_to(snapshot).as_posix()
            first_party_wheels[comp] = {
                "name": comp, "version": "1.0.0", "filename": wname,
                "sha256": wsha, "wheel_directory": "wheels",
                "requires_dist": [], "provides_extras": [], "requires_python": ">=3.10",
            }
            record["projects"][comp] = {
                "payload": rel_p, "wheels": "wheels",
                "source": {"plugin": comp, "package_version": "1.0.0"},
            }
        (snapshot / profiles.source_inputs.MANIFEST).write_text(json.dumps(record), encoding="utf-8")

        identities = {
            comp: SimpleNamespace(
                plugin=comp, assembly_hash="a" * 64,
                document=lambda c=comp: record["projects"][c]["source"],
            )
            for comp in payload_map
        }

        def _fake_associated(_snap: Path, *, deadline: float, component: str) -> tuple[Any, dict[str, dict[str, Any]]]:
            is_closed = not (mode == "non_closed" and component == "app-b")
            sel = SimpleNamespace(
                payload=selected_payload_map[component],
                project=record["projects"][component],
                closed_wheel_source=is_closed,
                identity=identities[component],
                record=record,
            )
            wheels_for_comp = dict(first_party_wheels) if mode == "equal" else {component: first_party_wheels[component]}
            return sel, wheels_for_comp

        @contextmanager
        def _fake_retain_uv_compile(_uv: str, args: list[str], **_kw: Any) -> Iterator[Any]:
            yield SimpleNamespace(argv=["fake", *args], cwd=case_root, environment={})

        def _fake_subprocess_run(_argv: list[str], **_kw: Any) -> Any:
            idx = _argv.index("--output-file") + 1
            Path(_argv[idx]).write_text("version = 1\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def _fake_profile_feed(sel: Any, *_a: Any, **_kw: Any) -> tuple[dict[str, Any], Any]:
            pid = f"policy-{sel.identity.plugin}"
            feed = SimpleNamespace(
                policy_id=pid, feeds=(), download_origins=(), proxies={}, context=None,
                cutoffs={sel.identity.plugin: datetime(2026, 1, 1, tzinfo=timezone.utc)},
            )
            return {"policyId": pid}, feed

        observed_moves: list[bool] = []
        emitted_payloads: dict[str, Path] = {}

        def _fake_write_snapshot(
            selected: Any, out: Path, _profile: Any, _retained: Any, *,
            deadline: float, uv: str | None = None,
            source_in_place: bool = False, move_payload: bool = False,
        ) -> Path:
            observed_moves.append(move_payload)
            snap_dir = out / "snapshot"
            target = snap_dir / selected.project["payload"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if move_payload:
                selected.payload.rename(target)
            else:
                shutil.copytree(selected.payload, target)
            emitted_payloads[selected.identity.plugin] = target
            return snap_dir

        @contextmanager
        def _fake_project_inputs(_snap: Path, comp: str, **_kw: Any) -> Iterator[tuple[Any, Any]]:
            yield SimpleNamespace(identity=SimpleNamespace(plugin=comp)), SimpleNamespace(verify=lambda: None)

        monkeypatch.setattr(profiles, "_associated_first_party", _fake_associated)
        monkeypatch.setattr(profiles.engine, "_selected_extras", lambda _p, e: e)
        monkeypatch.setattr(profiles.engine, "_package_name", lambda p: "app-b" if p.name == "nested" else (p.name if p.name in payload_map else "app-a"))
        monkeypatch.setattr(profiles.engine, "_package_roots", lambda p, **_kw: (p,))
        monkeypatch.setattr(profiles.dependencies, "retain_uv_compile", _fake_retain_uv_compile)
        monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
        monkeypatch.setattr(lock_mod, "_wheel_pins", lambda *_a, **_kw: [])
        monkeypatch.setattr(profiles, "_profile_feed", _fake_profile_feed)
        monkeypatch.setattr(adopter_mod, "producer_procutil", lambda _r: SimpleNamespace())
        monkeypatch.setattr(acquisition_mod, "acquire_wheel_inputs", lambda *_a, **_kw: None)
        monkeypatch.setattr(profiles, "complete_profile", lambda sel, *_a, **_kw: SimpleNamespace(
            record=lambda c=sel.identity.plugin: {"wheels": [{"filename": first_party_wheels[c]["filename"]}]}
        ))
        monkeypatch.setattr(closed, "profile_wheel_inputs", lambda *_a, **_kw: SimpleNamespace(verify=lambda: None))
        monkeypatch.setattr(profiles, "_write_snapshot", _fake_write_snapshot)
        monkeypatch.setattr(profiles.source_inputs, "select_project", lambda _s, c: _fake_associated(_s, deadline=0, component=c)[0])
        monkeypatch.setattr(profiles.source_inputs, "project_inputs", _fake_project_inputs)
        monkeypatch.setattr(profiles, "_verify_application", lambda *_a, **_kw: None)
        monkeypatch.setattr(profiles, "_BATCH_MARKER_ENVIRONMENT", marker_env)

        closed.prepare_applications_batch(
            snapshot, output, ["app-a", "app-b"],
            extras={}, projects={"app-a": "app-a", "app-b": "app-b"},
            record=record, uv="uv", deadline=time.monotonic() + 30,
            move_closed_source=True,
        )
        return observed_moves, payload_map, before_inodes, emitted_payloads

    # 1. Disjoint closed-wheel payloads move in place preserving (st_dev, st_ino).
    moves, pmap, inodes, emitted = _run_case("disjoint", mode="disjoint")
    assert moves == [True, True]
    for comp in ("app-a", "app-b"):
        assert not pmap[comp].exists()
        after = (emitted[comp] / "marker.txt").stat()
        assert (after.st_dev, after.st_ino) == inodes[comp]

    # 2. Equal, overlapping, and non-closed payloads fall back to copy without consuming sources.
    for fallback_mode in ("equal", "overlapping", "non_closed"):
        moves, pmap, _inodes, emitted = _run_case(fallback_mode, mode=fallback_mode)
        assert moves == [False, False], f"{fallback_mode} must fall back to copy"
        for comp in ("app-a", "app-b"):
            assert (pmap[comp] / "marker.txt").is_file(), f"{fallback_mode} consumed {comp} source"
            assert (emitted[comp] / "marker.txt").is_file()


