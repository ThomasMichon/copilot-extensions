"""Canonical export and data-only compatibility controls."""
from __future__ import annotations

import hashlib
import io
import tarfile
import time
from pathlib import Path

import local_install_export as export
import local_install_source as source
import prepare_runtime_source as preparation
import pytest


def test_archive_digest_binds_complete_stream_after_hash_owner_closes(tmp_path: Path) -> None:
    archive = tmp_path / "source.tar"
    payload = b"selected\0member\n"
    with tarfile.open(archive, "w") as stream:
        member = tarfile.TarInfo("selected.txt")
        member.size = len(payload)
        stream.addfile(member, io.BytesIO(payload))
    with archive.open("ab") as stream:
        stream.write(b"trailing observed bytes\0" * 10000)
    expected = hashlib.sha256(archive.read_bytes()).digest()
    deadline = time.monotonic() + 30
    with export._archive_pass(archive, deadline) as (stream, digest):
        assert [member.name for member in stream] == ["selected.txt"]
    assert digest() == expected
    assert digest() == export._archive_digest(archive, deadline)


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    files = {
        "pyproject.toml": '[tool.copilot-extensions.python-projects]\ndemo="apps/demo"\n',
        "apps/demo/pyproject.toml": (
            '[project]\nname="demo"\nversion="1.0"\n'
            '[tool.uv.sources]\nfirst={path="../../libs/first",editable=true}\n'
        ),
        "apps/demo/src/demo/__init__.py": "VALUE = 1\n",
        "libs/first/pyproject.toml": (
            '[project]\nname="first"\nversion="1.0"\n'
            '[tool.uv.sources]\nsecond={path="../second",editable=true}\n'
        ),
        "libs/first/src/first/__init__.py": "VALUE = 2\n",
        "libs/second/pyproject.toml": '[project]\nname="second"\nversion="1.0"\n',
        "libs/second/src/second/__init__.py": "VALUE = 3\n",
        "plugins/unselected/pyproject.toml": '[project]\nname="unselected"\nversion="1.0"\n',
        "plugins/unselected/src/unselected/__init__.py": "UNRELATED = True\n",
        "unrelated/large.txt": "not part of the application\n",
    }
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git = source.preparation._git
    git(repo, "init", "--quiet")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Export fixture")
    return repo, git(repo, "rev-parse", "HEAD")


def test_closed_source_exports_actual_transitive_closure_and_committed_bytes(
    repository: tuple[Path, str], tmp_path: Path,
) -> None:
    repo, commit = repository
    payload = repo / "libs/second/src/second/__init__.py"
    original = payload.read_bytes()
    payload.write_text("DIRTY = True\n")
    output = tmp_path / "prepared"
    record = source.compose(
        repo, commit, None, output, projects=("demo",),
        closed_wheel_source=True, deadline=time.monotonic() + 30,
    )
    retained = output / "source"
    assert record["source_commit"] == commit
    assert record["source_tree"] == source.preparation._git(repo, "rev-parse", f"{commit}^{{tree}}")
    assert (retained / "libs/second/src/second/__init__.py").read_bytes() == original
    assert (retained / "libs/first/src/first/__init__.py").is_file()
    assert (retained / "plugins/unselected/pyproject.toml").is_file()
    assert not (retained / "plugins/unselected/src").exists()
    assert not (retained / "unrelated").exists()
    assert not list(output.glob("export-*"))
    assert source._application_export_paths(retained, ("demo",)) == source._application_export_paths(repo, ("demo",))


def test_standalone_export_retains_its_canonical_build_resources(
    repository: tuple[Path, str], tmp_path: Path,
) -> None:
    repo, _commit = repository
    dispatch = repo / "services/dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "pyproject.toml").write_text('[project]\nname="dispatch"\nversion="1.0"\n')
    helper = repo / "libs/versioned-runtime/standalone_build.py"
    helper.parent.mkdir(parents=True)
    helper.write_bytes(b"# retained build resource\n")
    source.preparation._git(repo, "add", ".")
    source.preparation._git(
        repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Standalone build resource",
    )
    commit = source.preparation._git(repo, "rev-parse", "HEAD")
    output = tmp_path / "prepared"
    source.compose(
        repo, commit, None, output, projects=("standalone:dispatch-service",),
        closed_wheel_source=True, deadline=time.monotonic() + 30,
    )
    assert (output / "source/libs/versioned-runtime/standalone_build.py").read_bytes() == helper.read_bytes()
    assert not (output / "source/unrelated").exists()
    assert not (output / "source/apps/demo/src").exists()


def test_prefetch_clamps_escaping_metadata_before_resolving_in_tree_references(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import build_python_artifacts as builder

    repo, _commit = repository
    (repo / "apps/demo/pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="1.0"\n'
        '[tool.uv.sources]\nexternal={path="../../../outside",editable=true}\n',
    )

    def forbidden(_project: Path) -> list[tuple[str, str, str]]:
        raise AssertionError("filesystem-resolving reader ran before containment")

    monkeypatch.setattr(builder, "find_in_tree_lib_sources", forbidden)
    with pytest.raises(ValueError, match="outside the source"):
        export._prefetch_paths(repo, ("apps/demo",), ("pyproject.toml",), time.monotonic() + 30)


@pytest.mark.parametrize("fault", ["unsafe", "collision", "link", "changed", "deadline"])
def test_export_never_falls_back_around_archive_or_deadline_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as stream:
        for name in ("app/pyproject.toml", "unselected/file"):
            member = tarfile.TarInfo(name)
            member.size = 1
            stream.addfile(member, io.BytesIO(b"x"))
        if fault in {"unsafe", "collision", "link"}:
            member = tarfile.TarInfo({
                "unsafe": "../escape", "collision": "unselected/file", "link": "unselected/link",
            }[fault])
            if fault == "link":
                member.type = tarfile.SYMTYPE
                member.linkname = "file"
            stream.addfile(member)
    destination = tmp_path / "source"
    destination.mkdir()
    real_extract = preparation._extract_archive
    calls: list[tuple[str, ...] | None] = []
    deadline = time.monotonic() + 30

    def extract(
        archive: Path, target: Path, *, deadline: float,
        include_paths: tuple[str, ...] | None = None,
        archive_stream: tarfile.TarFile | None = None,
    ) -> None:
        calls.append(include_paths)
        real_extract(
            archive, target, deadline=deadline, include_paths=include_paths,
            archive_stream=archive_stream,
        )
        if fault == "changed":
            with archive.open("ab") as stream:
                stream.write(b"changed")
        if fault == "deadline":
            monkeypatch.setattr(time, "monotonic", lambda: deadline + 1)

    monkeypatch.setattr(preparation, "_extract_archive", extract)
    with pytest.raises(preparation.SourcePreparationError):
        export.extract_application(
            archive, destination, project_paths=("app",), projects=("app",),
            deadline=deadline, select=source._application_export_paths,
        )
    assert calls and all(selection is not None for selection in calls)
    assert not list(destination.iterdir())
    assert not list(tmp_path.glob("export-*"))


def test_unsupported_build_metadata_remains_data_only(
    repository: tuple[Path, str], tmp_path: Path,
) -> None:
    repo, _commit = repository
    metadata = repo / "apps/demo/pyproject.toml"
    metadata.write_text(
        '[project]\nname="demo"\nversion="1.0"\n'
        '[tool.uv.sources]\nlegacy={path="legacy.whl"}\n'
        '[build-system]\nrequires=[]\nbuild-backend="never_execute"\n',
    )
    backend = repo / "apps/demo/never_execute.py"
    backend.write_text('raise RuntimeError("candidate backend executed")\n')
    (repo / "apps/demo/legacy.whl").write_bytes(b"development data")
    source.preparation._git(repo, "add", ".")
    source.preparation._git(
        repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Legacy development metadata",
    )
    commit = source.preparation._git(repo, "rev-parse", "HEAD")
    output = tmp_path / "prepared"
    source.compose(repo, commit, None, output, projects=("demo",), closed_wheel_source=True,
                   deadline=time.monotonic() + 30)
    assert (output / "source/apps/demo/pyproject.toml").read_bytes() == metadata.read_bytes()
    assert (output / "source/apps/demo/never_execute.py").read_bytes() == backend.read_bytes()
    assert (output / "source/apps/demo/legacy.whl").read_bytes() == b"development data"


def test_selected_project_paths_names_absent_project(repository: tuple[Path, str]) -> None:
    repo, commit = repository
    with pytest.raises(
        ValueError,
        match=r"selected Python project is absent or not ordinary at the source commit: budget-guidance",
    ):
        export.selected_project_paths(repo, commit, ("demo", "budget-guidance"), time.monotonic() + 30)


def test_rename_with_retry_recovers_from_transient_windows_winerror_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    src = tmp_path / "candidate"
    src.mkdir()
    (src / "mod.py").write_text("X = 1\n", encoding="utf-8")
    dst = tmp_path / "target"
    attempts = 0
    real_rename = Path.rename

    def flaky_rename(self: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            err = PermissionError("Access is denied")
            setattr(err, "winerror", 5)
            raise err
        return real_rename(self, target)

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(Path, "rename", flaky_rename)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    export._rename_with_retry(src, dst, deadline=time.monotonic() + 10.0)
    assert attempts == 3
    assert (dst / "mod.py").read_text(encoding="utf-8") == "X = 1\n"


def test_large_metadata_inventory_keeps_the_application_archive_scoped(
    repository: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, commit = repository
    files = preparation._git(repo, "ls-tree", "-r", "--name-only", commit).splitlines()
    expected = {p for p in files if export._is_meta(p)}
    monkeypatch.setattr(export, "_PATHSPEC_LIMIT", sum(len(p) + 1 for p in expected) - 1)
    selectors = export._metadata_pathspecs(tuple(expected), set())
    assert selectors
    archive = tmp_path / "metadata.tar"
    preparation._archive(repo, commit, archive, paths=selectors)
    with tarfile.open(archive) as stream:
        assert {m.name for m in stream if m.isfile()} == expected
    paths = export.scoped_archive_paths(
        repo, commit, project_paths=("apps/demo",), work_parent=tmp_path, deadline=time.monotonic() + 30,
    )
    assert paths and "libs/second" in paths and "unrelated/large.txt" not in paths
    assert export._metadata_pathspecs(tuple(expected), {"nested/pyproject.toml"}) is None


def test_scoped_archive_excludes_unrelated_paths_and_falls_back_when_incomplete(
    repository: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, commit = repository
    archive_calls: list[tuple[str, ...] | None] = []
    real_archive = preparation._archive

    def spy_archive(
        src: Path, rev: str, dest: Path, *,
        deadline: float | None = None, paths: tuple[str, ...] | None = None,
    ) -> None:
        archive_calls.append(paths)
        real_archive(src, rev, dest, deadline=deadline, paths=paths)

    monkeypatch.setattr(preparation, "_archive", spy_archive)
    out1 = tmp_path / "scoped"
    source.compose(
        repo, commit, None, out1, projects=("demo",),
        closed_wheel_source=True, deadline=time.monotonic() + 30,
    )
    # 1st call: metadata-only prefetch; 2nd call: scoped project closure excluding unrelated/.
    assert len(archive_calls) == 2
    assert archive_calls[1] is not None
    assert "unrelated" not in archive_calls[1]
    assert "unrelated/large.txt" not in archive_calls[1]
    assert "plugins/unselected/pyproject.toml" in archive_calls[1]
    assert "apps/demo" in archive_calls[1]
    assert (out1 / "source/libs/second/src/second/__init__.py").is_file()
    assert not (out1 / "source/unrelated").exists()

    # Fallback: if scoped extraction signals _ScopedArchiveIncomplete, compose retries full archive.
    archive_calls.clear()
    real_extract = export.extract_application
    tripped = {"done": False}

    def flaky_extract(*args: object, **kwargs: object) -> None:
        if not tripped["done"] and kwargs.get("allow_full_fallback") is False:
            tripped["done"] = True
            raise export._ScopedArchiveIncomplete()
        real_extract(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(source, "extract_application", flaky_extract)
    out2 = tmp_path / "fallback"
    source.compose(
        repo, commit, None, out2, projects=("demo",),
        closed_wheel_source=True, deadline=time.monotonic() + 30,
    )
    assert tripped["done"] is True
    assert archive_calls[-1] is None
    assert (out2 / "source/libs/second/src/second/__init__.py").is_file()
    assert not (out2 / "source/unrelated").exists()
