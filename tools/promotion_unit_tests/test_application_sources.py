"""Actor-free controls for explicit associated application inputs."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, cast

import pytest
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "libs" / "installer-engine"))
sys.path.insert(0, str(ROOT / "libs" / "versioned-runtime"))

from application_sources import (
    application_sources, canonical_application, declared_projects, is_application, project_locations,
)
from installer_wheel_inputs import _check_deadline
from runtime_profile import ProfileError, _requirement


@pytest.mark.parametrize(("selected", "present", "retained"), [
    (("worktree-manager",), True, ("apps/worktree-manager", "worktree-manager")),
    (("worktree-manager",), False, ("worktree-manager",)),
    (("plugins/other",), True, ("plugins/other",)),
], ids=["selected-output", "missing-output", "different-source"])
def test_local_source_application_exports_follow_the_selected_producer(
    tmp_path: Path, selected: tuple[str, ...], present: bool,
    retained: tuple[str, ...],
) -> None:
    from materialize_source_applications import retain_outputs

    (tmp_path / "worktree-manager").mkdir()
    (tmp_path / "worktree-manager/application-source.json").write_text(
        '{"schema": "copilot-extensions.application-source", "version": 1, "name": "worktree-manager"}',
        encoding="utf-8",
    )
    if present:
        (tmp_path / "apps/worktree-manager").mkdir(parents=True)
    assert retain_outputs(tmp_path, selected) == retained


def test_legacy_promotion_does_not_query_source_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from materialize_source_applications import bind_promotion_source, promotion_outputs

    monkeypatch.setattr(Path, "is_file", lambda _path: False)

    def forbidden() -> str:
        raise AssertionError("an unselected source app must not query Git identity")

    assert bind_promotion_source(Path("candidate"), forbidden) == []
    assert promotion_outputs(Path("candidate")) == ()


@pytest.mark.parametrize("fault", [
    "", "duplicate-source", "remote-source", "absolute-source", "extra-marker", "namespace-root", "module-collision",
    "setup-config", "sdist-manifest", "backend-path", "setuptools-extension", "setuptools-floor", "legacy-dev",
    "missing-version",
])
def test_release_embedder_preserves_library_proof_or_refuses(tmp_path: Path, fault: str) -> None:
    from source_application_embedding import embed_libraries

    source = tmp_path / "app"
    (source / "src").mkdir(parents=True)
    library = source / "libs/alpha"
    package = library / "src/alpha_package"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (library / "COPYING").write_text("license", encoding="utf-8")
    (library / "NOTICE").write_text("notice", encoding="utf-8")
    data = (
        '[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "alpha-lib"\nversion = "1"\nrequires-python = ">=3.11"\n'
        'license-files = ["COPYING", "NOTICE"]\n'
        'dependencies = ["network>=1"]\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
    )
    manifest: dict[str, Any] = {
        "build-system": {"requires": ["setuptools>=83"], "build-backend": "setuptools.build_meta"},
        "project": {"name": "app", "requires-python": ">=3.11", "dependencies": ["alpha-lib"]},
        "tool": {
            "setuptools": {"packages": {"find": {"where": ["src"]}}},
            "uv": {"sources": {"alpha-lib": {"path": "libs/alpha"}}},
        },
    }
    if fault == "duplicate-source":
        data += '\n[tool.uv.sources]\nalpha-lib = {path = "../other-copy"}\n'
    elif fault == "remote-source":
        data += '\n[tool.uv.sources]\nalpha-lib = {index = "other"}\n'
    elif fault == "absolute-source":
        data += f'\n[tool.uv.sources]\nalpha-lib = {{path = {json.dumps(library.as_posix())}}}\n'
    elif fault == "extra-marker":
        data = data.replace('"network>=1"', '"network>=1; extra == \'feature\'"')
    elif fault == "namespace-root":
        (library / "src/namespace_root").mkdir()
        (library / "src/namespace_root/parser.py").write_text("", encoding="utf-8")
    elif fault == "module-collision":
        manifest["tool"]["setuptools"]["py-modules"] = ["alpha_package"]
        (source / "src/alpha_package.py").write_text("", encoding="utf-8")
    elif fault == "setup-config":
        (library / "setup.cfg").write_text("[options]", encoding="utf-8")
    elif fault == "sdist-manifest":
        (library / "MANIFEST.in").write_text("graft native\n", encoding="utf-8")
    elif fault == "backend-path":
        data = data.replace("[project]", 'backend-path = ["backend"]\n[project]')
    elif fault == "setuptools-extension":
        data = data.replace('["setuptools>=68"]', '["setuptools>=68", "wheel-hook"]')
    elif fault == "setuptools-floor":
        data = data.replace("setuptools>=68", "setuptools>=90")
    elif fault == "legacy-dev":
        manifest["tool"]["uv"]["dev-dependencies"] = ["alpha-lib"]
    elif fault == "missing-version":
        data = data.replace('version = "1"\n', "")
    (library / "pyproject.toml").write_text(data, encoding="utf-8")
    if fault:
        with pytest.raises(ValueError, match="embedded library|library-local extra marker"):
            embed_libraries(source, manifest, {"alpha-lib": library})
        return
    result = embed_libraries(source, manifest, {"alpha-lib": library})
    assert result.project["dependencies"] == ["network>=1"]
    assert not result.sources
    assert result.members["src/alpha_package/NOTICE"].read_text(encoding="utf-8") == "notice"
    assert result.package_data == {"alpha_package": ["COPYING", "NOTICE"]}


@pytest.mark.parametrize("packages", [(), ("example_core",), ("example_core", "example_context")],
                         ids=["missing", "single", "multiple"])
def test_source_manifest_retains_notices_for_each_embedded_import_root(
    tmp_path: Path, packages: tuple[str, ...],
) -> None:
    from materialize_source_applications import _project_manifest
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    project = tmp_path / "application"
    library = project / "libs/example"
    (library / "src").mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        '[project]\nname = "application"\nversion = "1"\n'
        '[dependency-groups]\nfirst-party-core = ["example-core"]\ndev = ["pytest"]\n'
        '[tool.uv.sources]\nexample-core = {path = "libs/example", editable = false}\n'
        '[tool.setuptools.package-data]\napplication = ["data/*.toml"]\n',
        encoding="utf-8",
    )
    (library / "pyproject.toml").write_text(
        '[project]\nname = "example-core"\nversion = "1"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        + ('[tool.setuptools.package-data]\nexample_core = ["data/*.txt"]\n'
           if packages else ""),
        encoding="utf-8",
    )
    for package in packages:
        root = library / "src" / package
        root.mkdir()
        (root / "__init__.py").write_text("", encoding="utf-8")
    if not packages:
        with pytest.raises(ValueError, match="embedded application library"):
            _project_manifest(project)
        return
    metadata = tomllib.loads(_project_manifest(project))
    expected = {"application": ["data/*.toml"], "example_core": ["LICENSE", "data/*.txt"]}
    if "example_context" in packages:
        expected["example_context"] = ["LICENSE"]
    assert metadata["tool"]["setuptools"]["package-data"] == expected
    assert metadata["dependency-groups"] == {"dev": ["pytest"]}
    assert "sources" not in metadata["tool"].get("uv", {})


@pytest.mark.parametrize("package", ["1.2.3", "1.2.3+local"])
def test_pure_source_identity_roundtrip_preserves_version_and_payload_binding(package: str) -> None:
    from versioned_runtime_identity import (
        SourceIdentity, SourceIdentityError, parse_source_identity, runtime_version,
    )

    identity = SourceIdentity(
        "example", package, "a" * 40, "b" * 40, "c" * 64,
        runtime_version(package, "a" * 40, "c" * 64),
    )
    assert parse_source_identity(
        identity.document(), package_version=package, plugin="example",
    ) == identity
    with pytest.raises(SourceIdentityError, match="immutable inputs"):
        parse_source_identity({**identity.document(), "source_commit": "d" * 40})
    with pytest.raises(SourceIdentityError, match="plugin and package"):
        parse_source_identity(identity.document(), plugin="other")


def test_pure_source_fingerprint_preserves_framing_and_relocation(tmp_path: Path) -> None:
    import hashlib
    from versioned_runtime_fingerprint import fingerprint_source

    observed: list[tuple[Path, bytes]] = []
    roots = [tmp_path / "first", tmp_path / "relocated"]
    for root in roots:
        root.mkdir()
        (root / "a").write_bytes(b"first\0content")
        (root / "b").write_bytes(b"second")
    digest = fingerprint_source([roots[0]], on_file=lambda *entry: observed.append(entry))
    expected = hashlib.sha256()
    for label, content in ((b"./a", b"first\0content"), (b"./b", b"second")):
        for value in (label, b"file", content):
            expected.update(len(value).to_bytes(8, "big") + value)
    assert digest == expected.hexdigest()
    assert observed == [(roots[0] / "a", b"first\0content"), (roots[0] / "b", b"second")]
    assert fingerprint_source([roots[1]], on_file=lambda *_entry: None) == digest
    (roots[1] / "a").write_bytes(b"changed")
    assert fingerprint_source([roots[1]], on_file=lambda *_entry: None) != digest


@pytest.fixture(autouse=True)
def marker_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "packaging.markers.default_environment",
        lambda: {"extra": "", "python_full_version": "3.12.0"},
    )


@pytest.fixture(scope="module")
def registry_roots() -> Callable[..., list[str]]:
    source = ROOT / "tools" / "local_install_profile.py"
    tree = ast.parse(source.read_bytes(), filename=str(source))
    selected: list[ast.stmt] = [
        node for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "__future__"
        or isinstance(node, ast.FunctionDef) and node.name == "registry_roots"
    ]
    assert len(selected) == 2
    namespace: dict[str, Any] = {
        "__name__": "unit_application_sources", "_check_deadline": _check_deadline,
        "_requirement": _requirement, "canonicalize_name": canonicalize_name,
        "ProfileError": ProfileError,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec"), namespace)
    return cast(Callable[..., list[str]], namespace["registry_roots"])


@pytest.mark.parametrize(("selected", "owner"), [
    (False, None),
    (True, "standalone:fleet-manager"),
    (True, None),
    (True, "different"),
], ids=["default", "selected", "missing", "different"])
def test_declared_application_is_required_only_when_selected(
    registry_roots: Callable[..., list[str]], selected: bool, owner: str | None,
) -> None:
    sources = application_sources({"tool": {"copilot-extensions": {
        "application-sources": {"sdk": "standalone:fleet-manager"},
    }}})
    wheels: dict[str, dict[str, Any]] = {"consumer": {
        "version": "1", "provides_extras": ["feature"],
        "requires_dist": ['sdk>=1; extra == "feature"'],
        "application_sources": sources,
    }}
    if owner is not None:
        wheels["sdk"] = {
            "version": "1", "provides_extras": [],
            "requires_dist": ["external>=1"], "source_project": owner,
        }
    root = "consumer[feature]==1" if selected else "consumer==1"
    if selected and owner != "standalone:fleet-manager":
        with pytest.raises(ProfileError, match="selected associated application"):
            registry_roots(wheels, root, {}, deadline=time.monotonic() + 5)
    else:
        assert registry_roots(
            wheels, root, {}, deadline=time.monotonic() + 5,
        ) == (["external>=1"] if selected else [])


@pytest.mark.parametrize("sources", [
    False,
    {"sdk": "../outside"},
    {"some-sdk": "plugin", "SOME_SDK": "plugin"},
], ids=["table", "selector", "collision"])
def test_application_source_declaration_refuses_invalid_or_ambiguous_values(sources: object) -> None:
    with pytest.raises(ValueError):
        application_sources({"tool": {"copilot-extensions": {
            "application-sources": sources,
        }}})


def test_undeclared_application_name_is_not_a_source_exemption(
    registry_roots: Callable[..., list[str]],
) -> None:
    assert registry_roots({
        "consumer": {
            "version": "1", "provides_extras": [], "requires_dist": ["sdk>=1"],
            "application_sources": application_sources({}),
        },
    }, "consumer==1", {}, deadline=time.monotonic() + 5) == ["sdk>=1"]


def test_repository_declares_independent_projects_without_scanning_their_marketplace(
    tmp_path: Path,
) -> None:
    from promotion_python_artifacts import candidate_projects

    (tmp_path / "pyproject.toml").write_text(
        '[tool.copilot-extensions.python-projects]\n'
        'first = ".marketplace/first"\nsecond = "applications/second"\n',
    )
    for relative, version in (
        (".marketplace/first", "1.0"), ("applications/second", "2.0"),
        (".marketplace/unselected", "3.0"), ("plugins/ordinary", "4.0"),
    ):
        directory = tmp_path / relative
        directory.mkdir(parents=True)
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "{directory.name}"\nversion = "{version}"\n',
        )
    first, second = tmp_path / ".marketplace/first", tmp_path / "applications/second"
    assert candidate_projects(tmp_path) == {"first": "1.0", "second": "2.0", "ordinary": "4.0"}
    assert canonical_application(tmp_path, "first") == first
    assert canonical_application(tmp_path, "second") == second
    assert is_application(tmp_path, first) and is_application(tmp_path, second)
    assert not is_application(tmp_path, tmp_path / ".marketplace/unselected")
    for relative in ("libs/example", "applications/second/libs/example"):
        (tmp_path / "pyproject.toml").write_text(
            f'[tool.copilot-extensions.python-projects]\nexample = "{relative}"\n',
        )
        with pytest.raises(ValueError, match="cannot be a vendored library"):
            is_application(tmp_path, tmp_path / relative)


@pytest.mark.parametrize("locations", [
    False, {"standalone:example": "apps/example"},
    {"app": "../outside"}, {"app": "/outside"}, {"app": "C:/outside"},
    {"app": "apps\\example"}, {"app": "apps/./example"}, {"app": "apps//example"},
    {"app": ".git/example"}, {"app": "apps/example/"},
    {"first": "apps/example", "second": "apps/example"},
])
def test_project_declarations_refuse_unsafe_or_aliased_locations(locations: object) -> None:
    with pytest.raises(ValueError):
        project_locations({"tool": {"copilot-extensions": {"python-projects": locations}}})


@pytest.mark.parametrize("name,relative", [
    ("ordinary", "apps/replacement"),
    ("renamed", "plugins/ordinary"),
    ("worktree-manager", "apps/replacement"),
])
def test_project_declarations_cannot_replace_builtin_identity(
    tmp_path: Path, name: str, relative: str,
) -> None:
    directory = tmp_path / "plugins/ordinary"
    directory.mkdir(parents=True)
    (directory / "pyproject.toml").write_text('[project]\nname="ordinary"\nversion="1"\n')
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.copilot-extensions.python-projects]\n{name} = "{relative}"\n',
    )
    with pytest.raises(ValueError, match="collides"):
        declared_projects(tmp_path)


@pytest.mark.parametrize("declaration", [
    {"setup": [], "start": []},
    {"setup": ["prepare", "--existing-config"], "start": ["serve"]},
])
def test_project_owned_callbacks_use_declared_arguments_without_a_central_app_name(
    declaration: dict[str, list[str]],
) -> None:
    from runtime_application_project import install_callbacks

    metadata = {"tool": {"copilot-extensions": {"application": declaration}}}
    assert install_callbacks("example-worker", metadata=metadata) == (
        declaration["setup"], declaration["start"],
    )
    assert install_callbacks("agent-worktrees") == (["__source-setup"], ["__source-start"])
    assert install_callbacks("agent-codespaces") == (["__source-setup"], ["__source-start"])
    assert install_callbacks("agent-containers") == (["__source-setup"], [])
    assert install_callbacks("agent-logger") == ([], [])
    assert install_callbacks("agent-pull-requests-service") == ([], [])
    assert install_callbacks("agent-chat-service") == ([], [])
    for name in ("agent-index", "agent-index-service", "agent-index-engine"):
        assert install_callbacks(name) == ([], [])
    assert install_callbacks("example-worker") == (None, None)


@pytest.mark.parametrize("declaration", [
    False, {}, {"setup": []}, {"setup": [], "start": [], "unknown": []},
    {"setup": "prepare", "start": []}, {"setup": [], "start": [False]},
    {"setup": [], "start": ["serve\0"]},
])
def test_project_owned_callbacks_refuse_incomplete_or_nonargument_values(declaration: object) -> None:
    from runtime_application_project import install_callbacks

    with pytest.raises(ValueError, match="requires setup and start"):
        install_callbacks("example-worker", metadata={
            "tool": {"copilot-extensions": {"application": declaration}},
        })


@pytest.mark.parametrize("budgets", [
    None, [], False, {"other": 60}, {"start": False}, {"start": "600"},
    {"start": 0}, {"setup": -1}, {"start": float("inf")},
    {"start": float("nan")}, {"setup": 3601}, {"start": 10 ** 400},
])
def test_project_callback_budgets_refuse_invalid_values_before_emission(budgets: object) -> None:
    from runtime_application_project import install_callbacks

    with pytest.raises(ValueError, match="callback timeouts"):
        install_callbacks("example-worker", metadata={
            "tool": {"copilot-extensions": {"application": {
                "setup": ["prepare"], "start": ["serve"],
                "callback_timeout_seconds": budgets,
            }}},
        })


def test_project_callback_budgets_preserve_declared_arguments() -> None:
    from runtime_application_project import install_callbacks

    assert install_callbacks("example-worker", metadata={
        "tool": {"copilot-extensions": {"application": {
            "setup": ["prepare"], "start": ["serve"],
            "callback_timeout_seconds": {"start": 600},
        }}},
    }) == (["prepare"], ["serve"])


def test_runtime_scope_resolves_decoupled_application_scopes_and_rejects_invalid() -> None:
    from runtime_application_project import install_callbacks, runtime_scope

    assert runtime_scope("agent-worktrees") == "universal"
    assert runtime_scope("agent-bridge") == "machine-gated"
    assert runtime_scope("example-worker", metadata={
        "tool": {"copilot-extensions": {"application": {
            "setup": [], "start": [], "runtime_scope": "universal",
        }}},
    }) == "universal"
    assert install_callbacks("example-worker", metadata={
        "tool": {"copilot-extensions": {"application": {
            "setup": [], "start": [], "runtime_scope": "machine-gated",
        }}},
    }) == ([], [])
    with pytest.raises(ValueError, match="runtime_scope"):
        runtime_scope("example-worker", metadata={
            "tool": {"copilot-extensions": {"application": {
                "setup": [], "start": [], "runtime_scope": "bogus",
            }}},
        })

    # Round-trip emitted application.json (with and without runtime_scope) through the bundled installer validator.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "libs" / "installer-engine"))
    import runtime_application_install
    import runtime_application_qualification

    base_record = {
        "name": "agent-logger",
        "module": "agent_logger.__main__:main",
        "commands": ["agent-logger"],
        "root_environment": "AGENT_LOGGER_HOME",
        "default_directory": ".agent-logger",
        "setup": [],
        "start": [],
        "construction": {},
    }
    assert runtime_application_qualification._validate_application(runtime_application_install, dict(base_record))
    with_scope = {**base_record, "runtime_scope": "universal"}
    assert runtime_application_qualification._validate_application(runtime_application_install, with_scope)["runtime_scope"] == "universal"
    with pytest.raises(ValueError, match="invalid application install declaration"):
        runtime_application_qualification._validate_application(runtime_application_install, {**base_record, "runtime_scope": "bogus"})


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> Any:
    from types import SimpleNamespace

    import published_application

    identity_owner = published_application._identity_owner

    def serial_identity_owner() -> tuple[Any, Any]:
        # An ``on_file`` observer selects the fingerprint's serial reader, which hashes the same
        # bytes; a unit may not start the parallel reader's threads.
        owner, fingerprints = identity_owner()
        return owner, SimpleNamespace(
            native_path=fingerprints.native_path,
            fingerprint_source=lambda paths, **options: fingerprints.fingerprint_source(
                paths, on_file=lambda *_observed: None, **options,
            ),
        )

    monkeypatch.setattr(published_application, "_identity_owner", serial_identity_owner)
    return published_application


def test_a_published_application_is_bound_once_and_adopted_only_for_its_own_source(
    tmp_path: Path, published: Any,
) -> None:
    commit, tree = "a" * 40, "b" * 40
    application, source, wrong = tmp_path / "apps/example", tmp_path / "source", tmp_path / "wrong"
    (application / "src/example").mkdir(parents=True)
    (application / "pyproject.toml").write_bytes(b'[project]\nname = "example_app"\nversion = "1.2.3"\n')
    (application / "src/example/__init__.py").write_bytes(b"VALUE = 1\n")
    for path, name in ((source, "Example-App"), (wrong, "other")):
        path.mkdir()
        (path / "pyproject.toml").write_bytes(f'[project]\nname = "{name}"\nversion = "1.2.3"\n'.encode())
    project = tmp_path / "plugins/example"
    project.mkdir(parents=True)
    (project / "stale.txt").write_bytes(b"old")

    def adopt(name: str = "example", *, source_commit: str = commit) -> None:
        published.adopt(tmp_path, project, name, source_commit=source_commit, source_tree=tree)

    with pytest.raises(ValueError, match="is not published"):
        adopt("missing")
    with pytest.raises(ValueError, match="no valid source identity"):
        adopt()
    with pytest.raises(ValueError, match="project identity is invalid"):
        published.bind(tmp_path, wrong, "example", commit, tree)
    assert published.bind(tmp_path, source, "example", commit, tree).startswith("OK")
    with pytest.raises(ValueError, match="already exists"):
        published.bind(tmp_path, source, "example", commit, tree)
    with pytest.raises(ValueError, match="bound to another source"):
        adopt(source_commit="c" * 40)
    (application / "src/example/__init__.py").write_bytes(b"VALUE = 2\n")
    with pytest.raises(ValueError, match="does not match its source identity"):
        adopt()
    assert (project / "stale.txt").read_bytes() == b"old"

    (application / "src/example/__init__.py").write_bytes(b"VALUE = 1\n")
    adopt()
    assert not (project / "stale.txt").exists()
    assert sorted(path.relative_to(project).as_posix() for path in project.rglob("*") if path.is_file()) == [
        "pyproject.toml", "runtime-source.json", "src/example/__init__.py",
    ]
    assert (project / "src/example/__init__.py").read_bytes() == b"VALUE = 1\n"


def _bound(root: Path, published: Any) -> tuple[Path, Path]:
    """``apps/example`` bound to one source, and the ``plugins/example`` project it would replace."""
    application, source = root / "apps/example", root / "source"
    (application / "src/example").mkdir(parents=True)
    (application / "pyproject.toml").write_bytes(b'[project]\nname = "example"\nversion = "1.2.3"\n')
    (application / "src/example/__init__.py").write_bytes(b"VALUE = 1\n")
    (application / "src/example/data.txt").write_bytes(b"data\n")
    source.mkdir()
    (source / "pyproject.toml").write_bytes(b'[project]\nname = "example"\nversion = "1.2.3"\n')
    assert published.bind(root, source, "example", "a" * 40, "b" * 40).startswith("OK")
    project = root / "plugins/example"
    project.mkdir(parents=True)
    (project / "stale.txt").write_bytes(b"old")
    return application, project


def _adopt(root: Path, project: Path, published: Any, bound: bool) -> None:
    # A finalized Main adopts an application bound to the promotion that produced it, so only
    # the promotion check compares the bound source; both must verify the complete digest.
    published.adopt(
        root, project, "example", bound=bound,
        source_commit=("a" if bound else "c") * 40, source_tree=("b" if bound else "d") * 40,
    )


def _change_a_byte(application: Path) -> None:
    (application / "src/example/__init__.py").write_bytes(b"VALUE = 2\n")


def _change_a_line_ending(application: Path) -> None:
    (application / "src/example/__init__.py").write_bytes(b"VALUE = 1\r\n")


def _add_a_file(application: Path) -> None:
    (application / "src/example/extra.py").write_bytes(b"EXTRA = 1\n")


def _remove_a_file(application: Path) -> None:
    (application / "src/example/data.txt").unlink()


def _rename_a_file(application: Path) -> None:
    (application / "src/example/data.txt").rename(application / "src/example/moved.txt")


@pytest.mark.parametrize("bound", [True, False], ids=["promotion", "finalized-main"])
def test_an_intact_application_replaces_its_project_with_exactly_its_bytes(
    tmp_path: Path, published: Any, bound: bool,
) -> None:
    # A finalized Main passes Main's own source, not the promotion the application is bound to.
    application, project = _bound(tmp_path, published)
    _adopt(tmp_path, project, published, bound)

    def files(root: Path) -> dict[str, bytes]:
        return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    assert files(project) == files(application)
    assert sorted(files(project)) == [
        "pyproject.toml", "runtime-source.json", "src/example/__init__.py", "src/example/data.txt",
    ]


@pytest.mark.parametrize("bound", [True, False], ids=["promotion", "finalized-main"])
@pytest.mark.parametrize("damage", [
    _change_a_byte, _change_a_line_ending, _add_a_file, _remove_a_file, _rename_a_file,
], ids=lambda damage: damage.__name__.strip("_"))
def test_an_application_is_adopted_only_when_its_files_are_exactly_what_its_digest_covers(
    tmp_path: Path, published: Any, damage: Callable[[Path], None], bound: bool,
) -> None:
    application, project = _bound(tmp_path, published)
    damage(application)
    with pytest.raises(ValueError, match="does not match its source identity"):
        _adopt(tmp_path, project, published, bound)
    assert [path.name for path in project.iterdir()] == ["stale.txt"]


@pytest.mark.parametrize("bound", [True, False], ids=["promotion", "finalized-main"])
@pytest.mark.parametrize(("planted", "reported"), [
    ("__pycache__/module.txt", "__pycache__"), ("src/example/module.pyc", "src/example/module.pyc"),
    ("src/example/module.pyo", "src/example/module.pyo"), (".venv/marker", ".venv"),
    ("example.egg-info/PKG-INFO", "example.egg-info"), ("build/lib/module.txt", "build"),
    ("dist/example.whl", "dist"), ("snapshot-provenance.json", "snapshot-provenance.json"),
])
def test_an_application_carrying_a_file_its_digest_skips_is_not_adopted(
    tmp_path: Path, published: Any, planted: str, reported: str, bound: bool,
) -> None:
    # The digest skips generated content, so the record could not vouch for these bytes.
    application, project = _bound(tmp_path, published)
    target = application / planted
    target.parent.mkdir(parents=True, exist_ok=True)
    # The unit runner refuses opening loose bytecode by name, so plant every file by rename.
    staged = target.with_name(target.name + ".planted")
    staged.write_bytes(b"outside the digest\n")
    staged.rename(target)
    with pytest.raises(ValueError, match=f"outside its source identity: {re.escape(reported)}$"):
        _adopt(tmp_path, project, published, bound)
    assert [path.name for path in project.iterdir()] == ["stale.txt"]


def test_a_project_outside_the_composed_tree_is_never_replaced(tmp_path: Path, published: Any) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    _bound(root, published)
    outside.mkdir()
    (outside / "stale.txt").write_bytes(b"old")
    with pytest.raises(ValueError, match="is not in the subpath of"):
        published.adopt(root, outside, "example", source_commit="a" * 40, source_tree="b" * 40)
    assert [path.name for path in outside.iterdir()] == ["stale.txt"]


def test_an_application_carrying_a_path_promotion_does_not_release_is_not_bound(
    tmp_path: Path, published: Any,
) -> None:
    from promotion_release_scope import POLICY_PATH

    application, source = tmp_path / "apps/example", tmp_path / "source"
    for path in (application / "tests", source):
        path.mkdir(parents=True)
    (application / "pyproject.toml").write_bytes(b'[project]\nname = "example"\nversion = "1.2.3"\n')
    (application / "tests/test_example.py").write_bytes(b"def test_example():\n    pass\n")
    (source / "pyproject.toml").write_bytes(b'[project]\nname = "example"\nversion = "1.2.3"\n')
    policy = tmp_path / POLICY_PATH
    policy.parent.mkdir()
    policy.write_text(json.dumps({
        "schema": "copilot-extensions.promotion-release-scope/v1", "release_roots": ["apps"],
        "excluded": {"apps/example/tests": "tests are not released"},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match=r"outside the release scope: apps/example/tests/test_example\.py$"):
        published.bind(tmp_path, source, "example", "a" * 40, "b" * 40)
    assert not (application / "runtime-source.json").exists()


_COMPOSED = {
    "plugins/agent-example/application-source.json": json.dumps({
        "schema": "copilot-extensions.application-source", "version": 1, "name": "agent-example",
    }),
    "plugins/agent-example/pyproject.toml": (
        '[project]\nname = "agent-example"\nversion = "0.4.0"\nrequires-python = ">=3.11"\n'
        '[project.scripts]\nagent-example = "agent_example.cli:main"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
    ),
    "plugins/agent-example/README.md": "example\n",
    "plugins/agent-example/src/agent_example/__init__.py": "",
    "plugins/agent-example/src/agent_example/cli.py": "def main():\n    return 0\n",
    "plugins/agent-example/skills/example/SKILL.md": "legacy plugin payload\n",
    "plugins/agent-example/hooks.json": "{}\n",
    "plugins/agent-legacy/pyproject.toml": '[project]\nname = "agent-legacy"\nversion = "1.0"\n',
    "plugins/agent-legacy/src/agent_legacy/__init__.py": "",
    "libs/installer-engine/runtime_application_install.py": "# installer\n",
    "libs/installer-engine/runtime_application_qualification.py": "# qualification\n",
}


def _composed_outside_apps(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*") if path.relative_to(root).parts[0] != "apps"
    }


@pytest.mark.parametrize("emitted", [True, False], ids=["published", "refused"])
def test_publishing_applications_leaves_every_legacy_byte_of_the_composition_unchanged(
    tmp_path: Path, published: Any, emitted: bool,
) -> None:
    # Promotion emits and binds ``apps/`` after composing the legacy tree; neither step may touch it.
    import materialize_source_applications as applications

    for relative, text in _COMPOSED.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8", newline="\n")
    if not emitted:
        (tmp_path / "plugins/agent-example/src/agent_example/__init__.py").unlink()
    legacy = _composed_outside_apps(tmp_path)
    report = applications.materialize(tmp_path)
    assert len(report) == 1, report
    assert report[0].startswith("OK") if emitted else report[0].endswith("application source package is missing")
    if emitted:
        assert all(line.startswith("OK") for line in applications.bind_source(
            tmp_path, source_commit="a" * 40, source_tree="b" * 40,
        ))
        assert applications.promotion_outputs(tmp_path) == ("apps/agent-example",)
        assert not (tmp_path / "apps/agent-example/skills").exists()
    else:
        assert not (tmp_path / "apps/agent-example").exists()
    assert _composed_outside_apps(tmp_path) == legacy


def test_every_first_party_application_dependency_declares_application_sources() -> None:
    """Every runtime dependency naming a first-party application must declare application-sources."""
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    from application_sources import application_sources, canonical_application, declared_projects
    from standalone_python_artifacts import COMPONENTS

    repo = Path(__file__).resolve().parents[2]
    distributions: dict[str, str] = {}
    project_files: list[Path] = []
    for pyproject in sorted((repo / "plugins").glob("*/pyproject.toml")):
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        distributions[canonicalize_name(data["project"]["name"])] = pyproject.parent.name
        project_files.append(pyproject)
    for component, relative in sorted(COMPONENTS.items()):
        pyproject = repo / relative / "pyproject.toml"
        if pyproject.is_file():
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            distributions[canonicalize_name(data["project"]["name"])] = f"standalone:{component}"
            project_files.append(pyproject)
    for name, path in sorted(declared_projects(repo).items()):
        pyproject = path / "pyproject.toml"
        if pyproject.is_file():
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            distributions[canonicalize_name(data["project"]["name"])] = name
            project_files.append(pyproject)

    missing: list[str] = []
    for pyproject in project_files:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        self_name = canonicalize_name(data["project"]["name"])
        associations = application_sources(data)
        deps = list(data["project"].get("dependencies", []))
        for extra, values in data["project"].get("optional-dependencies", {}).items():
            if extra not in {"dev", "test"}:
                deps.extend(values)
        for raw in deps:
            req = canonicalize_name(Requirement(raw).name)
            if req not in distributions or req == self_name:
                continue
            expected = distributions[req]
            if associations.get(req) != expected:
                missing.append(
                    f"{pyproject.relative_to(repo).as_posix()}: {req} -> expected {expected!r}, "
                    f"got {associations.get(req)!r}"
                )
            else:
                assert canonical_application(repo, expected).is_dir()
    assert missing == []


def test_local_install_profile_gates_runtime_scope_on_selected_helper_capability(
    tmp_path: Path,
) -> None:
    """New preparation tooling omits runtime_scope for older snapshots whose install_source.py rejects it."""
    import runtime_application_project as app_project

    old_payload = tmp_path / "old-snapshot"
    (old_payload / "scripts").mkdir(parents=True)
    (old_payload / "scripts" / "install_source.py").write_text(
        'APPLICATION_INSTALL_CAPABILITIES = ("callback-timeouts/v1", "global-bin/v1", "closed-wheel-source/v1")\n',
        encoding="utf-8",
    )
    assert app_project.helper_supports_runtime_scope(old_payload) is False

    new_payload = tmp_path / "new-snapshot"
    (new_payload / "scripts").mkdir(parents=True)
    (new_payload / "scripts" / "install_source.py").write_text(
        'APPLICATION_INSTALL_CAPABILITIES = ("callback-timeouts/v1", "global-bin/v1", "closed-wheel-source/v1", "runtime-scope/v1")\n',
        encoding="utf-8",
    )
    assert app_project.helper_supports_runtime_scope(new_payload) is True

    # Emitting with runtime_scope gated on helper capability produces an old-validator-compatible declaration.
    wheel = tmp_path / "agent_example-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    for label, payload, expect_scope in (("old", old_payload, False), ("new", new_payload, True)):
        dest = tmp_path / f"app-{label}"
        app_project.emit(
            dest, distribution="agent-example", version="1.0.0", requires_python=">=3.11",
            commands={"agent-example": "agent_example.cli:main"}, primary="agent-example",
            setup=[], start=[], wheels={"agent-example": wheel},
            construction={"identity": {}, "runtime_version": "1.0.0", "payload_hash": "a" * 64, "extras": [], "local_packages": []},
            runtime_scope="universal" if app_project.helper_supports_runtime_scope(payload) else None,
        )
        decl = json.loads((dest / "application.json").read_text(encoding="utf-8"))
        if expect_scope:
            assert decl["runtime_scope"] == "universal"
        else:
            assert "runtime_scope" not in decl
            # Legacy validator strict key set (without runtime_scope) accepts the declaration.
            legacy_fields = {"name", "module", "commands", "root_environment", "default_directory", "setup", "start", "construction"}
            assert set(decl) - {"callback_timeout_seconds", "remove"} == legacy_fields

