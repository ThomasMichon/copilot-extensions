"""Commit-bound unit evidence: directory selection, read policy and derived packets."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

import promotion_commit_units as derived
import qualify_promotion_candidate as qualification
from promotion_unit_contract import UnitEvidenceError, manifest_digest
from promotion_unit_effects import UnitRun

# The qualification fixture stubs provider reads, Git and candidate validation.
_spec = importlib.util.spec_from_file_location(
    "promotion_commit_units_qualification_case", Path(__file__).with_name("test_qualification.py"),
)
assert _spec is not None and _spec.loader is not None
qualified_case: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = qualified_case
_spec.loader.exec_module(qualified_case)
unit_case = qualified_case.unit_case

DEV, TREE = "a" * 40, "b" * 40
FEATURE = "tools/unit_feature.py"


def _tests(root: Path, *names: str) -> list[str]:
    directory = root / derived.PACKET_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("def test_case():\n    assert True\n", encoding="utf-8")
    return [f"{derived.PACKET_DIRECTORY}/{name}" for name in names]


def _write(root: Path, name: str, raw: bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def _packet(
    directory: Path, manifest: dict[str, Any], *, source: str = DEV, mapping: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write what the runner emits for one passing case per node."""
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        name: {
            "executed_lines": [1], "missing_lines": [], "excluded_lines": [],
            "summary": {}, "functions": {}, "classes": {},
            "contexts": {"1": [f"{node}|call" for node in manifest["nodes"]]},
        }
        for name in manifest["coverage_targets"]
    }
    coverage: dict[str, Any] = {"meta": {}, "totals": {}, "files": files}
    if mapping is not None:
        coverage["development_mapping"] = mapping
    raw = json.dumps(coverage, sort_keys=True).encode()
    (directory / "coverage.json").write_bytes(raw)
    proof = {
        "profile": manifest["profile"], "source_sha": source, "manifest_sha256": manifest_digest(manifest),
        "elapsed_seconds": 0.5, "collected": list(manifest["nodes"]),
        "reports": [{"node": node, "phase": phase, "outcome": "passed"}
                    for node in manifest["nodes"] for phase in ("setup", "call", "teardown")],
        "effects": [], "imported_sources": list(manifest["sources"]),
        "coverage_file": "coverage.json", "coverage_sha256": hashlib.sha256(raw).hexdigest(),
    }
    (directory / "unit-proof.json").write_text(json.dumps(proof), encoding="utf-8")
    (directory / "unit-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return proof


def _dev_case(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "dev"
    tests = _tests(root, "test_alpha.py", "test_beta.py")
    _write(root, FEATURE, b"def value():\n    return 1\n")
    manifest = derived.build_manifest(
        nodes=[test + "::test_case" for test in tests], sources=[*tests, FEATURE], coverage_targets=[FEATURE],
    )
    return root, manifest


def test_directory_is_the_selection_and_helpers_are_not_tests(tmp_path: Path) -> None:
    root = tmp_path / "root"
    selected = _tests(root, "test_beta.py", "test_alpha.py")
    _write(root, f"{derived.PACKET_DIRECTORY}/helper_model.py", b"VALUE = 1\n")
    _write(root, f"{derived.PACKET_DIRECTORY}/fixtures/test_nested.py", b"")
    assert derived.selected_test_files(root) == sorted(selected)
    (root / derived.PACKET_DIRECTORY / "test_link.py").symlink_to(root / selected[0])
    with pytest.raises(UnitEvidenceError, match="indirect"):
        derived.selected_test_files(root)


def test_empty_or_missing_directory_selects_nothing(tmp_path: Path) -> None:
    with pytest.raises(UnitEvidenceError, match="missing"):
        derived.selected_test_files(tmp_path)
    _tests(tmp_path)
    with pytest.raises(UnitEvidenceError, match="no test files"):
        derived.selected_test_files(tmp_path)


def test_manifest_presence_selects_the_admitted_inventory(tmp_path: Path) -> None:
    assert derived.manifest_absent(tmp_path)
    _write(tmp_path, derived.LEGACY_MANIFEST, b"{}")
    assert not derived.manifest_absent(tmp_path)


def test_clean_commit_identity_replaces_per_file_digests(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def git(root: Path, *arguments: str) -> str:
        calls.append(arguments)
        return {
            ("status", "--porcelain", "--untracked-files=no"): "",
            ("rev-parse", "HEAD"): DEV, ("rev-parse", "HEAD^{tree}"): TREE,
            ("ls-files", "-z"): "a.py\0tools/b.py\0",
        }[arguments]

    assert derived.checkout_identity(tmp_path, git) == (DEV, TREE, frozenset({"a.py", "tools/b.py"}))
    with pytest.raises(UnitEvidenceError, match="clean checkout"):
        derived.checkout_identity(tmp_path, lambda root, *arguments: " M a.py")


def test_reads_must_be_committed_regular_and_released(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", b"")
    _write(tmp_path, "b.json", b"{}")
    _write(tmp_path, "efforts/note.md", b"")
    assert derived.verify_reads(tmp_path, ["b.json", "a.py", "a.py"], tracked={"a.py", "b.json"}) == ["a.py", "b.json"]
    with pytest.raises(UnitEvidenceError, match="b.json"):
        derived.verify_reads(tmp_path, ["a.py", "b.json"], tracked={"a.py"})
    with pytest.raises(UnitEvidenceError, match="efforts/note.md"):
        derived.verify_reads(
            tmp_path, ["a.py", "efforts/note.md"], tracked={"a.py", "efforts/note.md"},
            released=lambda name: not name.startswith("efforts/"),
        )
    (tmp_path / "c.py").symlink_to(tmp_path / "a.py")
    with pytest.raises(UnitEvidenceError, match="c.py"):
        derived.verify_reads(tmp_path, ["c.py"], tracked={"c.py"})


@pytest.mark.parametrize("change", [
    {"nodes": ["tools/promotion_unit_tests/fixtures/test_x.py::test_case"]},
    {"nodes": ["tools/promotion_unit_tests/helper.py::test_case"]},
    {"coverage_targets": ["tools/promotion_unit_tests/test_alpha.py"]},
    {"coverage_targets": ["tools/unread.py"]},
    {"sources": ["tools/unit_feature.py", "tools/promotion_unit_tests/test_alpha.py"]},
    {"max_seconds": 600},
    {"profile": derived.CANDIDATE_PROFILE},
], ids=["nested", "not-a-test", "test-target", "unread-target", "unsorted", "budget", "no-composition"])
def test_derived_manifest_refuses_selection_or_closure_drift(tmp_path: Path, change: dict[str, Any]) -> None:
    _root, manifest = _dev_case(tmp_path)
    with pytest.raises(UnitEvidenceError):
        derived.admit_manifest({**manifest, **change})


def test_candidate_manifest_binds_commits_and_origins_without_digests(tmp_path: Path) -> None:
    _root, manifest = _dev_case(tmp_path)
    origins = {name: name for name in manifest["sources"]}
    candidate = derived.build_manifest(
        nodes=manifest["nodes"], sources=manifest["sources"], coverage_targets=manifest["coverage_targets"],
        dev_sha=DEV, candidate_tree=TREE, origins=origins,
    )
    assert candidate["profile"] == derived.CANDIDATE_PROFILE
    assert candidate["composition"] == {"dev_sha": DEV, "candidate_tree": TREE, "origins": origins}
    assert not any(len(value) == 64 for value in json.dumps(candidate).split('"'))
    with pytest.raises(UnitEvidenceError, match="origins are incomplete"):
        derived.admit_manifest({**candidate, "composition": {**candidate["composition"], "origins": {}}})
    with pytest.raises(UnitEvidenceError, match="requires the Dev SHA"):
        derived.build_manifest(nodes=manifest["nodes"], sources=manifest["sources"], coverage_targets=[], dev_sha=DEV)


def test_every_reviewed_test_file_must_contribute_a_node(tmp_path: Path) -> None:
    root, manifest = _dev_case(tmp_path)
    derived.verify_selection(manifest, root)
    _tests(root, "test_gamma.py")
    with pytest.raises(UnitEvidenceError, match="test_gamma.py"):
        derived.verify_selection(manifest, root)


def test_vendored_copy_maps_to_its_dev_origin_and_must_match_it(tmp_path: Path) -> None:
    dev, candidate = tmp_path / "dev", tmp_path / "candidate"
    _write(dev, "plugins/demo/pyproject.toml", b'[tool.uv.sources]\nlib = { path = "../../libs/lib" }\n')
    _write(candidate, "plugins/demo/pyproject.toml", b'[tool.uv.sources]\nlib = { path = "libs/lib" }\n')
    for root in (dev, candidate):
        _write(root, "libs/lib/core.py", b"X = 1\n")
        _write(root, FEATURE, b"Y = 1\n")
    _write(candidate, "plugins/demo/libs/lib/core.py", b"X = 1\n")
    names = ["plugins/demo/libs/lib/core.py", FEATURE]
    assert derived.candidate_origins(dev, candidate, names) == {
        "plugins/demo/libs/lib/core.py": "libs/lib/core.py", FEATURE: FEATURE,
    }
    _write(candidate, "plugins/demo/libs/lib/core.py", b"X = 2\n")
    with pytest.raises(UnitEvidenceError, match="differs from its composed canonical origin"):
        derived.candidate_origins(dev, candidate, names)
    with pytest.raises(UnitEvidenceError, match="not a regular checkout file"):
        derived.candidate_origins(dev, candidate, ["tools/composed_only.py"])
    _write(dev, "libs/lib/pyproject.toml", b'[project]\nname = "lib"\n')
    _write(candidate, "libs/lib/pyproject.toml", b'[project]\nname = "lib"\n')
    _write(candidate, "plugins/demo/libs/lib/pyproject.toml", b'[project]\nname = "lib"\nversion = "1"\n')
    assert derived.candidate_origins(dev, candidate, ["plugins/demo/libs/lib/pyproject.toml"]) == {
        "plugins/demo/libs/lib/pyproject.toml": "libs/lib/pyproject.toml",
    }
    _write(candidate, "plugins/demo/assets/generated.mjs", b"export {};\n")
    assert derived.candidate_origins(dev, candidate, ["plugins/demo/assets/generated.mjs"]) == {
        "plugins/demo/assets/generated.mjs": "plugins/demo/assets/generated.mjs",
    }
    _write(candidate, "tools/composed_only.py", b"")
    with pytest.raises(UnitEvidenceError, match="not a regular checkout file"):
        derived.candidate_origins(dev, candidate, ["tools/composed_only.py"])


def test_transitive_library_copies_route_to_their_dev_origins(tmp_path: Path) -> None:
    dev, candidate = tmp_path / "dev", tmp_path / "candidate"
    _write(dev, "plugins/demo/pyproject.toml", b'[tool.uv.sources]\nlib = { path = "../../libs/lib", editable = true }\n')
    _write(candidate, "plugins/demo/pyproject.toml", b'[tool.uv.sources]\nlib = { path = "libs/lib" }\n')
    # Nested materialization copies each sibling dependency beside its dependent and keeps
    # its "../<library>" path. A cycle ends the walk; a non-sibling path is not a copy.
    for name, dependency in (("lib", "leaf"), ("leaf", "deep"), ("deep", "lib")):
        _write(dev, f"libs/{name}/pyproject.toml", (
            f'[tool.uv.sources]\n{dependency} = {{ path = "../{dependency}", editable = true }}\n'
            'other = { path = "../../plugins/other", editable = true }\n'
        ).encode())
        _write(candidate, f"plugins/demo/libs/{name}/pyproject.toml", (
            f'[tool.uv.sources]\n{dependency} = {{ path = "../{dependency}" }}\n'
            'other = { path = "../../plugins/other", editable = true }\n'
        ).encode())
    assert sorted(derived._uv_routes(dev, candidate)) == [
        ("plugins/demo/libs/deep/", "libs/deep/"),
        ("plugins/demo/libs/leaf/", "libs/leaf/"),
        ("plugins/demo/libs/lib/", "libs/lib/"),
    ]
    for root in (dev, candidate):
        _write(root, "libs/deep/core.py", b"Z = 1\n")
    _write(candidate, "plugins/demo/libs/deep/core.py", b"Z = 1\n")
    assert derived.candidate_origins(dev, candidate, ["plugins/demo/libs/deep/core.py"]) == {
        "plugins/demo/libs/deep/core.py": "libs/deep/core.py",
    }


def test_packaged_source_tools_carry_the_qualifier_import_closure() -> None:
    import promotion_release_helpers as helpers

    # Qualification also runs from the packaged source tools, so every repository tool it
    # imports, including deferred imports, must ship beside it.
    root = Path(__file__).resolve().parents[2]
    sources, _ = helpers.helper_closure(root, entrypoints=("qualify_promotion_candidate",))
    groups = json.loads((root / "worktree-manager/packaged-assets.json").read_text(encoding="utf-8"))["groups"]
    packaged = {
        "tools/" + name for group in groups
        if group["canonicalDir"] == "tools" and group["payloadDir"] == "scripts/runtime-source-tools/tools"
        for name in group["files"]
    }
    assert "tools/promotion_commit_units.py" in sources
    assert {name for name in sources if name.startswith("tools/")} - packaged == set()


def test_derived_dev_packet_verifies_without_a_manifest_or_digests(tmp_path: Path) -> None:
    root, manifest = _dev_case(tmp_path)
    _packet(tmp_path / "packet", manifest)
    verified = derived.verify_packet(tmp_path / "packet", source_sha_value=DEV, source_root=root)
    assert verified["manifest"] == manifest and verified["manifest_sha256"] == manifest_digest(manifest)


@pytest.mark.parametrize("mutation", ["missed-node", "failed-call", "no-call-coverage", "foreign-source", "new-test"])
def test_derived_packet_refuses_incomplete_evidence(tmp_path: Path, mutation: str) -> None:
    root, manifest = _dev_case(tmp_path)
    directory = tmp_path / "packet"
    proof = _packet(directory, manifest)
    if mutation == "missed-node":
        proof["collected"] = proof["collected"][:1]
    elif mutation == "failed-call":
        proof["reports"][1]["outcome"] = "failed"
    elif mutation == "no-call-coverage":
        coverage = json.loads((directory / "coverage.json").read_bytes())
        coverage["files"][FEATURE]["contexts"]["1"] = [manifest["nodes"][0] + "|call"]
        raw = json.dumps(coverage).encode()
        (directory / "coverage.json").write_bytes(raw)
        proof["coverage_sha256"] = hashlib.sha256(raw).hexdigest()
    elif mutation == "foreign-source":
        proof["imported_sources"].append("tools/elsewhere.py")
    else:
        _tests(root, "test_gamma.py")
    (directory / "unit-proof.json").write_text(json.dumps(proof), encoding="utf-8")
    with pytest.raises(UnitEvidenceError):
        derived.verify_packet(directory, source_sha_value=DEV, source_root=root)


def test_derived_candidate_packet_anchors_both_commits(tmp_path: Path) -> None:
    from promotion_development_map import build_mapping

    dev, manifest = _dev_case(tmp_path)
    candidate = tmp_path / "candidate"
    _tests(candidate, "test_alpha.py", "test_beta.py")
    _write(candidate, FEATURE, b"def value():\n    return 1\n")
    origins = {name: name for name in manifest["sources"]}
    composed = derived.build_manifest(
        nodes=manifest["nodes"], sources=manifest["sources"], coverage_targets=manifest["coverage_targets"],
        dev_sha=DEV, candidate_tree=TREE, origins=origins,
    )
    raw = (dev / FEATURE).read_bytes()
    mapping = build_mapping(
        dev_sha=DEV, candidate_tree=TREE, sources={FEATURE: raw},
        candidate_sources={FEATURE: raw}, origins={FEATURE: FEATURE},
    )
    _packet(tmp_path / "packet", composed, mapping=mapping)
    binding, inputs = derived.packet_binding(
        tmp_path / "packet", dev_root=dev, candidate_root=candidate, dev_sha=DEV, candidate_tree=TREE,
    )
    assert binding["unit_profile"] == derived.CANDIDATE_PROFILE
    assert set(binding["packet_files"]) == set(derived.PACKET_FILES) and len(inputs) == 64
    with pytest.raises(UnitEvidenceError, match="different Dev or candidate anchor"):
        derived.packet_binding(
            tmp_path / "packet", dev_root=dev, candidate_root=candidate, dev_sha=DEV, candidate_tree="c" * 40,
        )
    _write(candidate, derived.LEGACY_MANIFEST, b"{}")
    with pytest.raises(UnitEvidenceError, match="without a unit manifest"):
        derived.packet_binding(
            tmp_path / "packet", dev_root=dev, candidate_root=candidate, dev_sha=DEV, candidate_tree=TREE,
        )


def test_observation_without_inventory_records_reads_and_collects_the_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    tests = _tests(root, "test_alpha.py")
    _write(root, "data.json", b"{}")
    run = UnitRun(cast(Any, None), root, None, tmp_path / "temporary", test_files=tests)
    run.active = True
    run.audit("open", (str(root / "data.json"), "r", 0))
    run.audit("open", (str(root / tests[0]), "r", 0))
    run.audit("open", (str(root / "<unknown>"), "r", 0))
    run.audit("open", (str(root / "optional.py"), "r", 0))
    run.audit("open", (str(root / "tools"), None, os.O_RDONLY))
    assert run.opened_files == {"data.json", tests[0]} and run.opened_sources == {tests[0]}
    assert run.effects == []
    with pytest.raises(UnitEvidenceError, match="either an admitted inventory or test files"):
        UnitRun(cast(Any, None), root, None, tmp_path, nodes=[tests[0] + "::test_case"], test_files=tests)


class _Item:
    def __init__(self, nodeid: str, module: object) -> None:
        self.nodeid, self.module = nodeid, module

    def getparent(self, _kind: object) -> object:
        return self.module


class _Module:
    def __init__(self, **attributes: object) -> None:
        self.obj = type("Module", (), attributes)


def _collection(tests: list[str], exclusions: object) -> list[Any]:
    excluding, plain = _Module(PROMOTION_UNIT_EXCLUSIONS=exclusions), _Module()
    return [
        _Item(f"{tests[0]}::test_case[a]", excluding), _Item(f"{tests[0]}::Case::test_case", excluding),
        _Item(f"{tests[0]}::test_case[b]", excluding), _Item(f"{tests[1]}::test_case[a]", plain),
    ]


def test_in_file_exclusions_deselect_only_the_named_nodes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    tests = _tests(root, "test_alpha.py", "test_beta.py")
    items = _collection(tests, {"Case::test_case": "starts a subprocess", "test_case[b]": "reads Git"})
    deselected: list[Any] = []
    config = type("Config", (), {"hook": type("Hook", (), {
        "pytest_deselected": staticmethod(lambda items: deselected.extend(items)),
    })})
    run = UnitRun(cast(Any, None), root, None, tmp_path / "temporary", test_files=tests)
    run.pytest_collection_modifyitems(cast(Any, None), cast(Any, config), items)
    assert [item.nodeid for item in items] == [f"{tests[0]}::test_case[a]", f"{tests[1]}::test_case[a]"]
    assert [item.nodeid for item in deselected] == [f"{tests[0]}::Case::test_case", f"{tests[0]}::test_case[b]"]


@pytest.mark.parametrize("exclusions", [
    {"test_case[c]": "stale"}, {"test_case[a]": " "}, {"test_case[a]": None}, ["test_case[a]"], {},
])
def test_in_file_exclusions_need_a_reason_and_a_collected_node(tmp_path: Path, exclusions: object) -> None:
    from promotion_unit_effects import in_file_exclusions

    tests = _tests(tmp_path / "root", "test_alpha.py", "test_beta.py")
    with pytest.raises(UnitEvidenceError, match="PROMOTION_UNIT_EXCLUSIONS|names no collected node"):
        in_file_exclusions(_collection(tests, exclusions))


def test_repository_bytecode_is_refused_in_derived_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The unit runner's cache prefix contains tmp_path; keep this checkout outside it.
    prefix = tmp_path / "prefix"
    monkeypatch.setattr(sys, "pycache_prefix", str(prefix))
    root = tmp_path / "root"
    run = UnitRun(cast(Any, None), root, None, tmp_path / "temporary", test_files=_tests(root, "test_alpha.py"))
    cached = root / "pkg" / "__pycache__" / f"mod.{sys.implementation.cache_tag}.pyc"
    _write(root, cached.relative_to(root).as_posix(), b"")
    run.active = True
    with pytest.raises(UnitEvidenceError, match="repository bytecode"):
        run.audit("open", (str(cached), "r", 0))
    # A source beside the cache does not bind the cached bytes, which may differ from it.
    _write(root, "pkg/mod.py", b"VALUE = 1\n")
    run.effects.clear()
    with pytest.raises(UnitEvidenceError, match="repository bytecode"):
        run.audit("open", (str(cached), "r", 0))
    # The runner-owned cache outside the checkout is still attributed to its source.
    external = Path(importlib.util.cache_from_source(str(root / "pkg" / "mod.py")))
    assert external.is_relative_to(prefix)
    _write(tmp_path, external.relative_to(tmp_path).as_posix(), b"")
    run.effects.clear()
    run.audit("open", (str(external), "r", 0))
    assert run.effects == [] and run.opened_sources == {"pkg/mod.py"}


def test_descriptor_relative_repository_bytecode_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "prefix"))
    root = tmp_path / "root"
    run = UnitRun(cast(Any, None), root, None, tmp_path / "temporary", test_files=_tests(root, "test_alpha.py"))
    _write(root, "pkg/mod.py", b"VALUE = 1\n")
    cached = f"__pycache__/mod.{sys.implementation.cache_tag}.pyc"
    _write(root, "pkg/" + cached, b"")
    # The working directory is outside the checkout, so only the descriptor locates the file.
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "readlink", lambda path: str(root / "pkg"))
    run._os_open = cast(Any, lambda *args, **kwargs: 17)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="repository bytecode"):
        run.guarded_open(cached, os.O_RDONLY, dir_fd=41)
    assert run.effects == ["repository bytecode"] and run._open_paths == []


def test_runner_git_ignores_inherited_repository_selectors(monkeypatch: pytest.MonkeyPatch) -> None:
    runner_spec = importlib.util.spec_from_file_location(
        "promotion_commit_units_runner", Path(__file__).resolve().parents[1] / "run-promotion-unit-tests.py",
    )
    assert runner_spec is not None and runner_spec.loader is not None
    runner: Any = importlib.util.module_from_spec(runner_spec)
    runner_spec.loader.exec_module(runner)
    environments: list[dict[str, str]] = []

    def run(arguments: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        environments.append(options["env"])
        return subprocess.CompletedProcess(arguments, 0, DEV + "\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    for selector in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.setenv(selector, "/elsewhere")
    assert runner._git(Path("/checkout"), "rev-parse", "HEAD") == DEV
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & set(environments[0])


def test_repository_extension_modules_are_refused_before_loading(tmp_path: Path) -> None:
    root = tmp_path / "root"
    run = UnitRun(cast(Any, None), root, None, tmp_path / "temporary", test_files=_tests(root, "test_alpha.py"))
    loaded: list[str] = []

    def load(_loader: Any, spec: ModuleSpec) -> ModuleType:
        loaded.append(spec.name)
        return ModuleType(spec.name)

    create = run.guarded_extension(load)
    run.active = True
    create(None, ModuleSpec("outside", None, origin=str(tmp_path / "outside.so")))
    with pytest.raises(UnitEvidenceError, match="repository extension module load: native"):
        create(None, ModuleSpec("native", None, origin=str(root / "libs" / "native.so")))
    assert loaded == ["outside"] and run.effects == ["repository extension module load: native"]


def test_derived_helper_contract_binds_a_copy_through_its_read_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import promotion_release_helpers as helpers

    root = Path(__file__).resolve().parents[2]
    controllers = (helpers._controller(root),)
    sources, decisions = helpers.helper_closure(root, controllers=controllers)

    def reuse(where: Path, **options: Any) -> tuple[set[str], set[str]]:
        # The closure walks the real repository; both contract checks below ask for this same one.
        assert where == root and options == {"controllers": controllers}
        return set(sources), set(decisions)

    monkeypatch.setattr(helpers, "helper_closure", reuse)
    copied, canonical = next(iter(helpers.BUILD_ORIGINS.items()))
    read = (sources | set(helpers.BUILD_INPUTS) | helpers.BUILD_DECISIONS) - {copied}
    manifest: dict[str, Any] = {
        "sources": sorted(read), "coverage_targets": sorted(decisions | helpers.BUILD_DECISIONS),
    }
    helpers.verify_helper_contract(root, manifest)
    manifest["sources"].remove(canonical)
    with pytest.raises(UnitEvidenceError, match="unbound=.*" + re.escape(copied)):
        helpers.verify_helper_contract(root, manifest)


def _write_json(path: Path, value: object) -> bytes:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(raw)
    return raw


def _derived_packet(case: dict[str, Any]) -> None:
    """A Dev commit without a unit manifest: the packet records what the run read."""
    from promotion_development_map import build_mapping

    source, candidate = case["args"]["dev_root"], case["args"]["candidate_root"]
    dev, tree = qualified_case.DEV, qualified_case.TREE
    case["args"]["unit_manifest"] = derived.LEGACY_MANIFEST
    sources = sorted(case["manifest"]["sources"])
    manifest = derived.build_manifest(
        nodes=[qualified_case.NODE], sources=sources, coverage_targets=[FEATURE],
        dev_sha=dev, candidate_tree=tree, origins={name: name for name in sources},
    )
    case["coverage"]["development_mapping"] = build_mapping(
        dev_sha=dev, candidate_tree=tree, sources={FEATURE: (source / FEATURE).read_bytes()},
        candidate_sources={FEATURE: (candidate / FEATURE).read_bytes()}, origins={FEATURE: FEATURE},
    )
    directory = case["args"]["unit_packet_dir"]
    digest = hashlib.sha256(_write_json(directory / "coverage.json", case["coverage"])).hexdigest()
    _write_json(directory / "unit-manifest.json", manifest)
    case["proof"].update(
        profile=manifest["profile"], manifest_sha256=manifest_digest(manifest),
        coverage_sha256=digest, imported_sources=sources,
    )
    _write_json(directory / "unit-proof.json", case["proof"])
    case["reseal"]()


def test_v3_qualifies_commit_bound_evidence_when_dev_has_no_unit_manifest(unit_case: dict[str, Any]) -> None:
    _derived_packet(unit_case)
    value = qualification.qualify_units(**unit_case["args"], profile=qualification.CANDIDATE_UNIT_PROFILE)
    assert value["version"] == 3 and value["unit_profile"] == derived.CANDIDATE_PROFILE
    assert value["source_manifest_sha256"] is None and value["unit_manifest"] == derived.LEGACY_MANIFEST
    assert len(value["unit_inputs_digest"]) == 64 and len(value["unit_manifest_digest"]) == 64
    arguments = {
        key: val for key, val in unit_case["args"].items()
        if key not in ("candidate_ref", "unit_artifact_id", "unit_artifact_digest")
    }
    assert qualification.verify_receipt(
        value, expected_profile=qualification.CANDIDATE_UNIT_PROFILE, **arguments,
    ) == qualification.receipt_digest(value)
    assert unit_case["downloads"] == [789, 789]


@pytest.mark.parametrize("change", ["candidate-manifest", "dev-test-added", "historical-profile"])
def test_commit_bound_evidence_requires_both_commits_without_manifest_and_one_test_directory(
    unit_case: dict[str, Any], change: str,
) -> None:
    _derived_packet(unit_case)
    arguments = {**unit_case["args"], "profile": qualification.CANDIDATE_UNIT_PROFILE}
    if change == "candidate-manifest":
        (unit_case["args"]["candidate_root"] / derived.LEGACY_MANIFEST).write_bytes(b"{}")
    elif change == "dev-test-added":
        (unit_case["args"]["dev_root"] / derived.PACKET_DIRECTORY / "test_more.py").write_bytes(b"")
    else:
        arguments.pop("profile")
    with pytest.raises(ValueError):
        qualification.qualify_units(**arguments)
    assert not unit_case["downloads"]


@pytest.mark.parametrize("derived_mode", [True, False], ids=["derived", "listed"])
def test_hosted_archive_bound_follows_the_evidence_mode(
    unit_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, derived_mode: bool,
) -> None:
    import promotion_unit_contract

    if derived_mode:
        _derived_packet(unit_case)
    coverage = unit_case["args"]["unit_packet_dir"] / "coverage.json"
    monkeypatch.setattr(promotion_unit_contract, "MAX_UNIT_EVIDENCE_FILE_BYTES", coverage.stat().st_size - 1)
    if derived_mode:
        value = qualification.qualify_units(**unit_case["args"], profile=qualification.CANDIDATE_UNIT_PROFILE)
        assert value["unit_profile"] == derived.CANDIDATE_PROFILE
    else:
        with pytest.raises(ValueError, match="unexpected member inventory"):
            qualification.qualify_units(**unit_case["args"])


def test_derived_verify_packet_validates_mapping_without_deepcopy_when_projection_is_absent(
    unit_case: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    _derived_packet(unit_case)
    monkeypatch.setattr(
        copy, "deepcopy",
        lambda *_a, **_k: pytest.fail("verify_packet must not deepcopy coverage when development_projection is absent"),
    )
    verified = derived.verify_packet(
        unit_case["args"]["unit_packet_dir"],
        source_sha_value=qualified_case.DEV,
        source_root=unit_case["args"]["candidate_root"],
        development_root=unit_case["args"]["dev_root"],
        candidate_tree=qualified_case.TREE,
    )
    assert verified["profile"] == derived.CANDIDATE_PROFILE

