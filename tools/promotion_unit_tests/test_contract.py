"""In-process negative admission cases for the unit packet itself."""

from __future__ import annotations

import copy
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

from promotion_unit_contract import (
    COMPACT_PROFILE, PREFIX_COMPACT_PROFILE, PROFILE, UnitEvidenceError, admit_manifest, bounded_bytes, changed_paths, ci_requires_code_checks, ci_requires_units, compact_manifest, decode_json, manifest_digest, relative_file,
    requires_units, source_sha, verify_observations, verify_sources, windows_native_manifest,
)

NODE = "tools/promotion_unit_tests/test_example.py::test_example"
SOURCE = "tools/example.py"


def manifest() -> dict[str, Any]:
    return {
        "profile": PROFILE, "nodes": [NODE],
        "sources": {NODE.split("::")[0]: "a" * 64, SOURCE: "b" * 64},
        "coverage_targets": [SOURCE], "max_seconds": 300,
    }


def reports() -> list[dict[str, str]]:
    return [{"node": NODE, "phase": phase, "outcome": "passed"}
            for phase in ("setup", "call", "teardown")]


def test_positive_unit_manifest_and_complete_observations() -> None:
    data = manifest()
    assert admit_manifest(data) == data
    verify_observations([NODE], [NODE], reports(), [], 1.25, 300)
    assert manifest_digest(data) == manifest_digest(copy.deepcopy(data))
    assert source_sha("a" * 40) == "a" * 40
    native = windows_native_manifest(data, platform="win32")
    assert data == manifest()
    assert native["nodes"] == data["nodes"] and native["sources"] == data["sources"]
    assert native["coverage_targets"] == data["coverage_targets"]
    assert admit_manifest(native, allow_windows_native=True) == native
    with pytest.raises(UnitEvidenceError, match="profile"):
        admit_manifest(native)
    for platform in ("linux", "darwin"):
        with pytest.raises(UnitEvidenceError, match="requires Windows"):
            windows_native_manifest(data, platform=platform)
    for maximum in (0, 601, True):
        with pytest.raises(UnitEvidenceError):
            admit_manifest({**native, "max_seconds": maximum}, allow_windows_native=True)
    verify_observations([NODE], [NODE], reports(), [], 599.0, native["max_seconds"])
    with pytest.raises(UnitEvidenceError, match="budget"):
        verify_observations([NODE], [NODE], reports(), [], 600.0, native["max_seconds"])


def test_phase_validation_does_not_rescan_the_complete_inventory_per_report() -> None:
    comparisons = 0

    class ObservedNode(str):
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            nonlocal comparisons
            comparisons += 1
            return str.__eq__(self, other)

    expected: list[str] = [ObservedNode(f"{NODE}_{index}") for index in range(48)]
    collected = [str(node) for node in expected]
    observed = [
        {"node": str(node), "phase": phase, "outcome": "passed"}
        for node in expected for phase in ("setup", "call", "teardown")
    ]
    verify_observations(expected, collected, observed, [], 1.0, 300)
    assert comparisons <= 10 * len(expected)


def test_duplicate_json_fields_cannot_hide_unit_selection() -> None:
    with pytest.raises(UnitEvidenceError, match="duplicate"):
        decode_json('{"profile":"units","profile":"full"}')
    with pytest.raises(UnitEvidenceError, match="duplicate"):
        decode_json('{"nested":{"nodes":[],"nodes":["hidden"]}}')


def test_compact_manifest_preserves_interleaved_nodes_and_logical_identity() -> None:
    data = manifest()
    path = NODE.partition("::")[0]
    other = "tools/promotion_unit_tests/test_other.py"
    data["sources"][other] = "c" * 64
    data["nodes"] = [NODE, other + "::test_other", path + "::TestScope::test_nested[a::b]"]
    compact = {
        **data, "profile": COMPACT_PROFILE,
        "node_groups": [
            [path, ["test_example"]],
            [other, ["test_other"]],
            [path, ["TestScope::test_nested[a::b]"]],
        ],
    }
    del compact["nodes"]
    original = copy.deepcopy(compact)
    admitted = admit_manifest(decode_json(json.dumps(compact)))
    assert admitted == data and compact == original
    assert manifest_digest(admitted) == manifest_digest(data)
    assert admit_manifest(data) == data
    prefixed = {
        **compact, "profile": PREFIX_COMPACT_PROFILE,
        "node_groups": [
            [path, [["test_example", [""]]]],
            [other, [["test_other", [""]]]],
            [path, [["TestScope::test_nested", ["[a::b]"]]]],
        ],
    }
    assert compact_manifest(data) == prefixed
    assert admit_manifest(decode_json(json.dumps(prefixed))) == data
    assert compact == original
    edge = {**data, "nodes": [
        path + "::test_many[\u00e9::\u03bb]", path + "::test_many[]",
        path + "::TestGroup[a]::test_inner[x]", other + "::test_other",
        path + "::test_many[last]", path + "::[opaque]",
    ]}
    before = copy.deepcopy(edge)
    encoded = compact_manifest(edge)
    assert encoded["node_groups"] == [
        [path, [["test_many", ["[\u00e9::\u03bb]", "[]"]], ["TestGroup", ["[a]::test_inner[x]"]]]],
        [other, [["test_other", [""]]]],
        [path, [["test_many", ["[last]"]], ["[opaque]", [""]]]],
    ]
    assert admit_manifest(decode_json(json.dumps(encoded))) == edge and edge == before
    assert list(encoded["sources"]) == list(edge["sources"])
    assert encoded["coverage_targets"] == edge["coverage_targets"]
    assert manifest_digest(admit_manifest(encoded)) == manifest_digest(edge)
    assert compact_manifest(compact) == prefixed


@pytest.mark.parametrize("groups", [
    None, [], [[NODE.partition("::")[0]]],
    [[NODE.partition("::")[0], []]],
    [[NODE.partition("::")[0], "test_example"]],
    [[NODE.partition("::")[0], [True]]],
    [[NODE.partition("::")[0], [""]]],
    [[NODE.partition("::")[0], ["test_\ud800"]]],
    [[NODE.partition("::")[0], ["test_example", "test_example"]]],
], ids=["absent", "empty", "missing-cases", "empty-cases", "scalar-cases", "boolean-case", "empty-case", "invalid-unicode", "duplicate"])
def test_compact_manifest_refuses_incomplete_or_duplicate_groups(groups: object) -> None:
    data = manifest()
    data.pop("nodes")
    data.update(profile=COMPACT_PROFILE, node_groups=groups)
    with pytest.raises(UnitEvidenceError):
        admit_manifest(data)
    prefixed_groups = copy.deepcopy(groups)
    if isinstance(prefixed_groups, list):
        for group in prefixed_groups:
            if isinstance(group, list) and len(group) == 2 and isinstance(group[1], list):
                group[1] = [[case, [""]] for case in group[1]]
    with pytest.raises(UnitEvidenceError):
        admit_manifest({**data, "profile": PREFIX_COMPACT_PROFILE, "node_groups": prefixed_groups})


def test_compact_manifest_cannot_waive_flat_admission_or_add_fields() -> None:
    compact = manifest()
    compact.pop("nodes")
    compact.update(profile=COMPACT_PROFILE, node_groups=[[NODE.partition("::")[0], ["test_example"]]])
    changes: tuple[dict[str, Any], ...] = (
        {"max_seconds": 301}, {"max_seconds": True},
        {"sources": {SOURCE: "b" * 64}}, {"coverage_targets": ["tools/unknown.py"]},
        {"nodes": [NODE]}, {"composition": {}},
        {"profile": "copilot-extensions.promotion-units/v3"},
        {"node_groups": [["tools/outside.py", ["test_example"]]]},
    )
    for change in changes:
        with pytest.raises(UnitEvidenceError):
            admit_manifest({**compact, **change})
    prefixed = compact_manifest(manifest())
    path = NODE.partition("::")[0]
    invalid_runs: tuple[object, ...] = (
        None, [], ["test_example"], [["test_example"]], [[True, [""]]],
        [["", [""]]], [["test_example", []]], [["test_example", ""]],
        [["test_example", [True]]], [["test_example", [None]]],
        [["test_example", [[]]]], [["test_example", ["\ud800"]]],
        [["test_\ud800", [""]]], [["test_example", ["", ""]]],
        [["test_", ["example"]], ["test_example", [""]]],
    )
    for runs in invalid_runs:
        with pytest.raises(UnitEvidenceError):
            admit_manifest({**prefixed, "node_groups": [[path, runs]]})
    for change in (
        {"max_seconds": 301}, {"max_seconds": True}, {"nodes": [NODE]},
        {"composition": {}}, {"sources": {SOURCE: "b" * 64}},
        {"coverage_targets": ["tools/unknown.py"]},
        {"profile": "copilot-extensions.promotion-units/v4"},
        {"node_groups": [["tools/outside.py", [["test_example", [""]]]]]},
        {"node_groups": [[path, [["test_example", [""]]], "extra"]]},
        {"node_groups": [[path, [["test_example", [""]], "extra"]]]},
    ):
        with pytest.raises(UnitEvidenceError):
            admit_manifest({**prefixed, **change})
    bad_path = "tools/promotion_unit_tests/test_\ud800.py"
    with pytest.raises(UnitEvidenceError, match="valid UTF-8"):
        admit_manifest({**prefixed, "node_groups": [[bad_path, [["test_example", [""]]]]]})


def test_compact_manifest_bounds_expanded_utf8_before_creating_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    import promotion_unit_contract as contract

    data = manifest()
    data.pop("nodes")
    case = "test_\u00e9"
    path = NODE.partition("::")[0]
    data.update(profile=COMPACT_PROFILE, node_groups=[[path, [case]]])
    prefixed = {
        **data, "profile": PREFIX_COMPACT_PROFILE,
        "node_groups": [[path, [[case, [""]]]]],
    }
    size = len((path + "::" + case).encode())
    monkeypatch.setattr(contract, "MAX_PACKET_FILE_BYTES", size)
    assert admit_manifest(data)["nodes"] == [path + "::" + case]
    assert admit_manifest(prefixed)["nodes"] == [path + "::" + case]
    monkeypatch.setattr(contract, "MAX_PACKET_FILE_BYTES", size - 1)
    with pytest.raises(UnitEvidenceError, match="expanded byte bound"):
        admit_manifest(data)
    with pytest.raises(UnitEvidenceError, match="expanded byte bound"):
        admit_manifest(prefixed)

    class UnmaterializedSuffix(str):
        def __radd__(self, _other: object) -> str:
            raise AssertionError("expanded node was allocated before its byte bound")

    prefixed["node_groups"] = [[path, [["test_", [UnmaterializedSuffix("\u00e9")]]]]]
    with pytest.raises(UnitEvidenceError, match="expanded byte bound"):
        admit_manifest(prefixed)
    first, second = "[a]", UnmaterializedSuffix("[b]")
    maximum = sum(len((path + "::test_" + str(value)).encode()) for value in (first, second)) - 1
    monkeypatch.setattr(contract, "MAX_PACKET_FILE_BYTES", maximum)
    prefixed["node_groups"] = [[path, [["test_", [first, second]]]]]
    with pytest.raises(UnitEvidenceError, match="expanded byte bound"):
        admit_manifest(prefixed)


@pytest.mark.parametrize("size", [3, 200001], ids=["small", "overflow"])
def test_bounded_reads_do_not_allocate_the_packet_limit(size: int) -> None:
    class ObservedStream(io.BytesIO):
        requests: list[int] = []

        def read(self, size: Any=-1) -> bytes:
            self.requests.append(size)
            return super().read(size)

    stream = ObservedStream(b"x" * size)
    assert bounded_bytes(stream, 200000) == b"x" * min(size, 200001)
    assert max(stream.requests) <= 64 * 1024
    assert sum(stream.requests) < 400000


def test_unit_source_inventory_cannot_have_case_aliases() -> None:
    data = manifest()
    data["sources"][SOURCE.upper().replace(".PY", ".py")] = "c" * 64
    with pytest.raises(UnitEvidenceError, match="case aliases"):
        admit_manifest(data)


@pytest.mark.parametrize("path", [
    "../test.py", "/test.py", "tools/./test.py", "tools//test.py",
    "tools\\test.py", ".git/test.py", "tools/test.pyc",
])
def test_noncanonical_or_git_source_is_refused(path: str) -> None:
    with pytest.raises(UnitEvidenceError):
        relative_file(path)


@pytest.mark.parametrize("name", [
    "libs/payload-invocation/templates/catalog-python.tmpl",
    "fleet-manager/containers/gateway/Dockerfile",
    "fleet-manager/containers/gateway/Dockerfile.dockerignore",
    "worktree-manager/vendor/dbus_next-0.2.3-py3-none-any.whl",
    "plugins/agent-worktrees/bin/agent-worktrees",
    "libs/installer-engine/installer-engine.ps1",
    "plugins/agent-bridge/plugin.json",
    "plugins/agent-mcp/scripts/uninstall-profile.json",
    "tools/fixtures/installed-footprint-v2.json",
], ids=[
    "catalog", "gateway-recipe", "gateway-ignore", "bundled-wheel",
    "native-command-text", "native-writer-text", "command-metadata",
    "footprint-profile", "footprint-history",
])
def test_build_data_is_hash_bound_but_never_executable_unit_source(tmp_path: Path, name: str) -> None:
    data = manifest()
    content = b"def emitted() -> str:\n    return 'catalog'\n"
    data["sources"][name] = hashlib.sha256(content).hexdigest()
    assert admit_manifest(data) == data
    for source in data["sources"]:
        path = tmp_path / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if source == name else b"pass\n")
        data["sources"][source] = hashlib.sha256(path.read_bytes()).hexdigest()
    verify_sources(tmp_path, data["sources"])
    (tmp_path / name).write_bytes(content + b"\n")
    with pytest.raises(UnitEvidenceError, match="changed without admission"):
        verify_sources(tmp_path, data["sources"])
    with pytest.raises(UnitEvidenceError, match="source must be"):
        relative_file(name + ".unreviewed")
    with pytest.raises(UnitEvidenceError, match="outside the admitted unit packet"):
        admit_manifest({**data, "nodes": [name + "::test_template"]})
    with pytest.raises(UnitEvidenceError, match="coverage target"):
        admit_manifest({**data, "coverage_targets": [name]})


@pytest.mark.parametrize("change", [
    {"profile": "full"},
    {"nodes": []},
    {"nodes": [NODE, NODE]},
    {"nodes": ["tools/test_mixed.py::test_example"]},
    {"coverage_targets": ["tools/unadmitted.py"]},
    {"max_seconds": 301},
    {"max_seconds": True},
    {"selection": "-k smoke"},
])
def test_invalid_manifest_is_refused(change: dict[str, Any]) -> None:
    data = manifest()
    data.update(change)
    with pytest.raises(UnitEvidenceError):
        admit_manifest(data)


@pytest.mark.parametrize("collected", [[], [NODE, NODE], [NODE + "_unexpected"]])
def test_missing_duplicate_or_unexpected_collection_is_refused(collected: list[str]) -> None:
    with pytest.raises(UnitEvidenceError):
        verify_observations([NODE], collected, reports(), [], 1, 300)


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
@pytest.mark.parametrize("outcome", ["skipped", "failed"])
def test_every_phase_must_pass_without_skips(phase: str, outcome: str) -> None:
    observed = reports()
    next(report for report in observed if report["phase"] == phase)["outcome"] = outcome
    with pytest.raises(UnitEvidenceError):
        verify_observations([NODE], [NODE], observed, [], 1, 300)


@pytest.mark.parametrize("observed", [[], reports()[:-1], reports() + reports()[:1]])
def test_missing_or_duplicate_phase_is_refused(observed: list[dict[str, str]]) -> None:
    with pytest.raises(UnitEvidenceError):
        verify_observations([NODE], [NODE], observed, [], 1, 300)


@pytest.mark.parametrize("effects,elapsed", [(["subprocess.Popen"], 1), ([], 300)])
def test_effect_attempt_and_whole_packet_timeout_are_refused(effects: list[str], elapsed: int) -> None:
    with pytest.raises(UnitEvidenceError):
        verify_observations([NODE], [NODE], reports(), effects, elapsed, 300)


def test_source_digest_rejects_changed_or_missing_bytes(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    path = root / "example.py"
    original = b"value = 1\n"
    path.write_bytes(original)
    expected = {"example.py": hashlib.sha256(original).hexdigest()}
    verify_sources(root, expected)
    path.write_bytes(b"value = 2\n")
    with pytest.raises(UnitEvidenceError, match="changed"):
        verify_sources(root, expected)
    with pytest.raises(UnitEvidenceError, match="missing"):
        verify_sources(root, {"missing.py": "a" * 64})


def test_only_known_narrative_changes_can_skip_the_admitted_packet() -> None:
    assert not requires_units(["docs/guide.md", "efforts/active/example/README.md"])
    assert not requires_units(["plugins/example/skills/task/SKILL.md"])
    assert requires_units(["tools/unknown.py"])
    assert requires_units(["docs/guide.md", "tools/promotion_unit_contract.py"])
    assert requires_units([])
    with pytest.raises(UnitEvidenceError):
        requires_units(["../unsafe"])


def test_source_to_document_rename_preserves_the_deleted_source_for_impact() -> None:
    commands = []

    def read(arguments: list[str]) -> bytes:
        commands.append(arguments)
        return b"tools/deleted.py\0docs/example.md\0"

    paths = changed_paths("a" * 40, "b" * 40, read)
    assert paths == ["tools/deleted.py", "docs/example.md"]
    assert commands == [[
        "git", "diff", "--no-renames", "--name-only", "-z", "a" * 40, "b" * 40,
    ]]
    assert requires_units(paths)


@pytest.mark.parametrize("event,expected", [
    ("push", False), ("workflow_dispatch", True), ("unknown", True),
])
def test_ci_events_preserve_promotion_ownership_and_conservative_fallback(event: str, expected: bool) -> None:
    def no_diff(arguments: list[str]) -> bytes:
        pytest.fail("non-PR admission must not attempt a Git diff")

    assert ci_requires_units(event, "", "", no_diff) is expected


@pytest.mark.parametrize("paths,expected", [
    (b"docs/guide.md\0", False),
    (b"tools/source.py\0", True),
    (b"tools/source.py\0docs/guide.md\0", True),
    (b"", True),
])
def test_combined_pr_admission_preserves_exact_source_and_narrative_selection(paths: bytes, expected: bool) -> None:
    assert ci_requires_units("pull_request", "a" * 40, "b" * 40, lambda _: paths) is expected


@pytest.mark.parametrize("path", [
    "README.md", "AGENTS.md", "plugins/example/README.md",
    "plugins/example/skills/task/SKILL.md", "worktree-manager/docs/usage.MD",
    ".github/workflows/example.md", "arbitrary/new-document.md",
])
def test_markdown_has_no_executable_unit_or_guard_overlap(path: str) -> None:
    assert not requires_units([path])
    for event in ("pull_request", "push"):
        assert not ci_requires_code_checks(
            event, "a" * 40, "b" * 40, lambda _: path.encode() + b"\0",
        )


@pytest.mark.parametrize("paths", [
    b"docs/readme.md\0tools/source.py\0", b"docs/example.json\0",
    b".github/workflows/example.yml\0", b"tools/deleted.py\0docs/moved.md\0", b"",
    b"tools/check-pre-uv-tier\0", b"tools/check_pre_uv_tier.py\0",
    b"tools/pre-uv-tier.txt\0", b"libs/uv-python/uv_python.py\0",
    b".github/workflows/review.lock.yml\0", b".github/gh-aw-version.txt\0",
    b"tools/check-gh-aw-action-pins.py\0", b"tools/check-gh-aw-compiler-version.py\0",
    b".github/workflows/removed.lock.yml\0docs/moved.md\0",
])
def test_code_guard_selection_keeps_mixed_unknown_and_empty_changes(paths: bytes) -> None:
    assert ci_requires_code_checks(
        "pull_request", "a" * 40, "b" * 40, lambda _: paths,
    )


@pytest.mark.parametrize("event,base,head", [
    ("workflow_dispatch", "", ""), ("future-event", "a" * 40, "b" * 40),
    ("push", "0" * 40, "b" * 40), ("pull_request", "", ""),
])
def test_unavailable_code_guard_inputs_never_claim_no_overlap(event: str, base: str, head: str) -> None:
    def no_diff(_: list[str]) -> bytes:
        pytest.fail("unavailable input must not be mistaken for an empty diff")

    assert ci_requires_code_checks(event, base, head, no_diff)


@pytest.mark.parametrize("event,merge_base", [("pull_request", True), ("push", False)])
def test_pr_scope_uses_merge_base_while_push_scope_retains_both_tips(event: str, merge_base: bool) -> None:
    calls = []

    def read(argv: list[str]) -> bytes:
        calls.append(argv)
        return b"docs/guide.md\0" if "--merge-base" in argv else b"tools/upstream.py\0docs/guide.md\0"

    assert ci_requires_code_checks(event, "a" * 40, "b" * 40, read) is (not merge_base)
    assert ("--merge-base" in calls[0]) is merge_base
    if merge_base:
        assert not ci_requires_units(event, "a" * 40, "b" * 40, read)
