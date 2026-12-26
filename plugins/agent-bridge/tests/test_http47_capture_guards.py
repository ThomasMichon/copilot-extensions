"""Real temporary Git commits exercise capture guards; never commit this checkout."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from types import TracebackType
from typing import Any, cast

import pytest
from agent_procutil import no_window_flags

import agent_bridge_contract_git as git_evidence
import agent_bridge_contract_registry as registry_codec
import bridge_http47_evidence as evidence
import capture_bridge_http47 as capture
from capture_bridge_host_inspection import INPUT as H1_INSPECTION_INPUT

ROOT = Path(__file__).resolve().parents[3]
SEED_STATES = pytest.mark.parametrize(
    "repository", ["initial", "registered-refresh"], indirect=True
)
RETAINED_INPUT_BLOBS = {
    evidence.CURRENT + "worktree-render-worktree_entry-generation-36.json":
        "851a79d528f24a0910b4a88dc82fcd80ef243f81",
    "plugins/agent-bridge/docs/delegation-contract.md":
        "01c333a5e9c2bc255808b6d1afdb63f7bd77c033",
    "plugins/agent-bridge/tests/test_session_host.py":
        "2d080256bfefd5fa548e36eb1bf3bb7cf2548316",
}


def test_http47_capture_source_lookup_scans_the_proof_only_at_admission() -> None:
    from bridge_http47_runtime import _source_locator

    class Proof(dict[str, Any]):
        scans = 0

        def __iter__(self) -> Iterator[str]:
            self.scans += 1
            return super().__iter__()

    proof = Proof({
        "libs/core/src/pkg/source.py": {},
        "libs/other/src/source.py": {},
        "tools/source.py": {},
        "tools/not-python.json": {},
    })
    lookup = _source_locator(proof)
    for _ in range(10):
        assert lookup(r"C:\retained\pkg\source.py") == "libs/core/src/pkg/source.py"
        assert lookup("/retained/source.py") == "libs/other/src/source.py"
        assert lookup("/retained/tools/source.py") == "tools/source.py"
        assert lookup("<string>") is None
        assert lookup("/retained/source.pyc") is None
    assert proof.scans == 1


def test_http47_interpreter_log_retains_distinct_admissions_after_pid_reuse(tmp_path: Path) -> None:
    from bridge_http47_runtime import _interpreter_log

    prior = tmp_path / f"{os.getpid()}.jsonl"
    prior.write_text("retained")
    logs = [_interpreter_log(tmp_path) for _ in range(2)]
    assert logs[0] != logs[1] and prior not in logs
    assert all(path.read_bytes() == b"" and path.name.startswith(f"{os.getpid()}-") for path in logs)
    assert prior.read_text() == "retained"


def remove_fixture(root: Path) -> None:
    """Release only this completed composed Git fixture, including readonly objects."""
    def readonly(
        function: Callable[..., Any], path: str,
        error: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        target = Path(path)
        info = target.lstat()
        if (
            not target.absolute().is_relative_to(root.absolute())
            or target.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1
        ):
            raise error[1]
        target.chmod(info.st_mode | stat.S_IWRITE)
        function(path)

    shutil.rmtree(root, onerror=readonly)


def read_registry(root: Path) -> dict[str, Any]:
    return registry_codec.load(root).materialized


def write_registry(root: Path, registry: dict[str, Any]) -> None:
    snapshot = registry_codec.load(root)
    for relative, data in registry_codec.plan(root, snapshot, registry).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def fixture_git(root: Path, *args: str) -> str:
    options = ("-c", "core.longpaths=true") if os.name == "nt" else ()
    return evidence.git(root, *options, *args).decode("utf-8").strip()


def retained_fixture_bytes(path: str, expected: str, blobs: Iterator[str]) -> bytes:
    for blob in dict.fromkeys(blobs):
        assert re.fullmatch(r"[0-9a-f]{40}", blob)
        try:
            data = evidence.git(ROOT, "--no-replace-objects", "cat-file", "blob", blob)
        except ValueError:
            continue
        if git_evidence.sha256_bytes(data) == expected:
            return data
    raise ValueError(f"no retained fixture blob matches the registered digest: {path}")


def copy_fixture_source(
    destination: Path, path: str, registry: dict[str, Any], *, retain_cohort: bool = False,
) -> None:
    foreign = {
        row["path"]: (row["sha256"], contract["provenance"])
        for contract in registry["contracts"] if contract["id"] != "agent-bridge.http-wire"
        for row in contract["source_paths"]
    } if retain_cohort else {}
    if retain_cohort and path in RETAINED_INPUT_BLOBS:
        expected = {
            row["path"]: row["sha256"] for contract in registry["contracts"] for row in contract["fixtures"]
        } | {
            row["reference_path"]: row["reference_sha256"]
            for row in registry["deferred_contracts"] if "reference_path" in row
        } | {name: identity[0] for name, identity in foreign.items()}
        # Reconstruct the registered inputs in the disposable cohort only.
        destination.write_bytes(retained_fixture_bytes(
            path, expected[path], iter((RETAINED_INPUT_BLOBS[path],)),
        ))
        return
    source = ROOT / path
    if source.exists():
        if path in foreign:
            expected, provenance = foreign[path]
            if git_evidence.sha256_bytes(source.read_bytes()) != expected:
                destination.write_bytes(retained_fixture_bytes(path, expected, (
                    item["source_git_blob"] for item in provenance if item["source_path"] == path
                )))
                return
        shutil.copyfile(source, destination)
        return
    sources = {
        row["path"]: row for contract in registry["contracts"]
        for row in contract["source_paths"]
    }
    row = sources[path]
    canonical_path = row["current_path"]
    canonical = sources[canonical_path]
    assert "current_path" not in canonical and row["sha256"] == canonical["sha256"]
    data = (ROOT / canonical_path).read_bytes()
    if git_evidence.sha256_bytes(data) != row["sha256"]:
        data = retained_fixture_bytes(path, row["sha256"], (
            item["source_git_blob"] for contract in registry["contracts"]
            for item in contract["provenance"] if item["source_path"] == canonical_path
        ))
    destination.write_bytes(data)


def test_http47_registry_encoding_is_lossless_and_bounded() -> None:
    registry = registry_codec.load(ROOT).index
    compact = evidence.encode(registry, indent=None)
    assert json.loads(compact) == registry
    assert len(compact) <= 1024 * 1024
    assert len(compact) < len(evidence.encode(registry, indent=1))


@pytest.fixture(scope="module")
def source_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    seed = tmp_path_factory.mktemp("http47-registered-seed")
    metadata = registry_codec.load(ROOT)
    registry = metadata.materialized
    paths = evidence.proof_paths(ROOT, registry) | {
        evidence.REGISTRY,
        evidence.CONTRACT + "registry.schema.json",
        H1_INSPECTION_INPUT,
    }
    paths.update(f["path"] for c in registry["contracts"] for f in c["fixtures"])
    paths.update(
        item["reference_path"]
        for item in registry["deferred_contracts"]
        if "reference_path" in item
    )
    paths.update(metadata.inputs)
    for path in paths:
        destination = seed / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_fixture_source(destination, path, registry, retain_cohort=True)
    # Reconstruct a removed duplicate only inside this composed historical cohort.
    for contract in registry["contracts"]:
        for row in contract["source_paths"]:
            if "current_path" in row:
                destination = seed / row["path"]
                destination.parent.mkdir(parents=True, exist_ok=True)
                copy_fixture_source(destination, row["path"], registry)
                row.pop("current_path")
                if row["path"] in evidence.AFFECTED:
                    row.update(semantic=True, non_semantic_reason=None)
    http = next(c for c in registry["contracts"] if c["id"] == "agent-bridge.http-wire")
    if http["declared_range"]["current"] > 47:
        # This is a composed, disposable HTTP-47 test cohort, not a rewrite of
        # the current receiver or a claim to reproduce a historical commit.
        protocol = seed / evidence.PREFIX / "protocol.py"
        text = protocol.read_text(encoding="utf-8")
        text = text.replace("RETAINED_INBOX_PROTOCOL_VERSION = 48\n", "")
        text = text.replace("RETAINED_INBOX_PRODUCER_PROTOCOL_VERSION = 49\n", "")
        text = re.sub(r"(?m)^HTTP_PROTOCOL_VERSION = \d+$", "HTTP_PROTOCOL_VERSION = 47", text)
        protocol.write_text(text, encoding="utf-8", newline="\n")
        http["declared_range"].update(current=47, previous_generation=46)
        http["capability_versions"].pop("retained_inbox", None)
        http["capability_versions"].pop("retained_inbox_producer", None)
        captured_sources = set()
        for fixture in http["fixtures"]:
            if fixture["generation"] < 48:
                captured = json.loads((seed / fixture["path"]).read_bytes()).get(
                    "captured_from", {},
                )
                captured_sources.add((
                    captured.get("source_path"), captured.get("source_sha256"),
                ))
        for row in http["source_paths"]:
            if row["path"] == evidence.PREFIX + "protocol.py":
                row["sha256"] = evidence.digest(protocol.read_bytes())
            elif row["path"] not in evidence.AFFECTED:
                row["sha256"] = git_evidence.sha256_bytes((seed / row["path"]).read_bytes())
                if row["semantic"] and (row["path"], row["sha256"]) not in captured_sources:
                    row.update(semantic=False, non_semantic_reason=(
                        "Disposable HTTP-47 test cohort excludes the later adapter's semantics."
                    ))
        write_registry(seed, registry)
    evidence.check_history(seed, registry)
    fixture_git(seed, "init", "-q")
    commit = commit_fixture(seed, "Synthetic capture source seed")
    proof = evidence.source_snapshot(seed, commit, registry)
    expected = capture.expected_input(seed)
    # This fixture models registered ownership, not a real probe execution.
    outputs = evidence.build_outputs(seed, commit, registry, proof, expected["expected"])
    for path, data in outputs.items():
        target = seed / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return seed


def test_http47_shared_capture_seed_has_owned_committed_inputs(source_seed: Path) -> None:
    registry = read_registry(source_seed)
    http = next(c for c in registry["contracts"] if c["id"] == "agent-bridge.http-wire")
    assert http["declared_range"]["current"] == 47
    packet = json.loads((source_seed / evidence.PRIMARY).read_bytes())
    assert fixture_git(source_seed, "rev-parse", "HEAD") == packet["captured_from"]["commit"]


def commit_fixture(root: Path, message: str) -> str:
    fixture_git(root, "add", ".")
    fixture_git(
        root,
        "-c",
        "user.name=CaptureFixture",
        "-c",
        "user.email=capture@example.invalid",
        "commit",
        "-qm",
        message,
    )
    commit = fixture_git(root, "rev-parse", "HEAD")
    assert len(commit) == 40 and fixture_git(root, "cat-file", "-t", commit) == "commit"
    return commit


@pytest.fixture
def repository(
    request: pytest.FixtureRequest, tmp_path: Path, source_seed: Path
) -> Iterator[tuple[Path, str]]:
    root = tmp_path / "repository"
    state = getattr(request, "param", "registered-refresh")
    assert state in {"initial", "registered-refresh"}
    registry = read_registry(source_seed)
    owned = evidence.output_paths(registry) - {evidence.REGISTRY}

    def omit_owned(directory: str, names: list[str]) -> list[str]:
        return [
            name for name in names
            if (Path(directory) / name).relative_to(source_seed).as_posix() in owned
        ]

    shutil.copytree(source_seed, root, ignore=omit_owned if state == "initial" else None)
    if state == "initial":
        # Preserve every unplanned/historical packet and foreign contract.
        for contract in registry["contracts"]:
            if contract["id"] == "agent-bridge.http-wire":
                contract["fixtures"] = [
                    item for item in contract["fixtures"]
                    if item["path"] not in owned or item["generation"] != 47
                ]
        write_registry(root, registry)
    assert (root / evidence.PRIMARY).exists() == (state == "registered-refresh")
    evidence.check_history(root, registry)
    fixture_git(root, "init", "-q")
    commit = commit_fixture(root, "Synthetic capture source")
    try:
        yield root, commit
    finally:
        remove_fixture(root)


def output_bytes(root: Path, paths: set[str] | None = None) -> dict[str, bytes | None]:
    if paths is None:
        paths = evidence.output_paths(read_registry(root))
    return {
        path: (root / path).read_bytes() if (root / path).is_file() else None
        for path in sorted(paths)
    }


def test_http47_generated_registry_is_lossless_and_bounded(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, commit = repository
    original = evidence.baseline(root, commit)
    proof = evidence.source_snapshot(root, commit, original)
    historical = {
        root / item["path"] for contract in original["contracts"]
        if contract["id"] == "agent-bridge.http-wire"
        for item in contract["fixtures"] if item["generation"] < 47
    }
    reads: dict[Path, int] = {}
    read_bytes = Path.read_bytes

    def recorded(path: Path) -> bytes:
        if path in historical:
            reads[path] = reads.get(path, 0) + 1
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", recorded)
        outputs = evidence.build_outputs(
            root, commit, original, proof, capture.expected_input(root)["expected"],
        )
    assert reads and all(count == 1 for count in reads.values())
    data = outputs[evidence.REGISTRY]
    assert len(data) <= 1024 * 1024
    generated = registry_codec.load(
        root, read=lambda path: outputs[path] if path in outputs
        else registry_codec.read_file(root, path),
    ).materialized
    for before, after in zip(original["contracts"], generated["contracts"], strict=True):
        assert after["provenance"][:len(before["provenance"])] == before["provenance"]
    assert generated["deferred_contracts"] == original["deferred_contracts"]


@pytest.mark.parametrize("fault", ["none", "dirty", "unregistered", "foreign"])
def test_http47_capture_semantic_upgrade_requires_registered_same_source(
    repository: tuple[Path, str], fault: str,
) -> None:
    root, commit = repository
    source = evidence.PREFIX + "routes/sessions.py"
    path = evidence.source_fixture_path(source)
    registry = evidence.baseline(root, commit)
    packet = json.loads((root / path).read_bytes())
    packet["evidence_family"] = "http47-unchanged-source-link-v1"
    if fault == "foreign":
        packet["captured_from"]["source_path"] = evidence.PREFIX + "app.py"
    data = evidence.encode(packet)
    (root / path).write_bytes(data)
    http = next(c for c in registry["contracts"] if c["id"] == "agent-bridge.http-wire")
    record = next(item for item in http["fixtures"] if item["path"] == path)
    record["sha256"] = evidence.digest(data)
    write_registry(root, registry)
    commit = commit_fixture(root, "Synthetic prior current-family ownership")
    proof = evidence.source_snapshot(root, commit, registry)
    outputs = evidence.build_outputs(
        root, commit, registry, proof, capture.expected_input(root)["expected"],
    )
    if fault == "dirty":
        (root / path).write_bytes(data + b"\n")
    elif fault == "unregistered":
        http["fixtures"].remove(record)
    if fault == "none":
        evidence.check_history(root, registry, outputs)
    else:
        with pytest.raises(ValueError, match="capture output"):
            evidence.check_history(root, registry, outputs)


def checker_environment() -> dict[str, str]:
    environment = git_evidence.clean_git_environment()
    # Static checker controls do not contribute native-operation observations.
    # Keep their subprocesses outside any enclosing portfolio capture context.
    environment.pop(capture.REQUEST_ENV, None)
    environment.pop(capture.REQUEST_SHA_ENV, None)
    return environment


def public_hashes(root: Path) -> dict[str, str]:
    paths = [root / evidence.REGISTRY, *(root / evidence.CONTRACT / "fixtures").rglob("*.json")]
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in paths
        if not path.is_symlink()
    }


def stub_transport(
    monkeypatch: pytest.MonkeyPatch,
    callback: Callable[[Path, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    calls: list[tuple[Path, dict[str, Any]]] = []

    def runner(root: Path, proof: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
        calls.append((root, proof))
        if callback is not None:
            return callback(root, proof, expected)
        return cast(dict[str, Any], copy.deepcopy(expected["expected"]))

    # Only the external runner transport is stubbed in guard/persistence tests.
    # Real ASGI/native observations have their own contained probe test.
    monkeypatch.setattr(capture, "run_probes", runner)
    return calls


@SEED_STATES
def test_http47_capture_reproducible_real_commit_preserves_history(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, commit = repository
    initial_commit = commit
    before = public_hashes(root)
    calls = stub_transport(monkeypatch)
    outputs = capture.capture(root, commit, write=True)
    registry = json.loads(outputs[evidence.REGISTRY])
    assert outputs[evidence.REGISTRY] == evidence.encode(registry, indent=None)
    after = public_hashes(root)
    for path, sha in before.items():
        if path not in outputs:
            assert after[path] == sha
    bytes_before = output_bytes(root)
    times_before = {path: (root / path).stat().st_mtime_ns for path in outputs}
    assert capture.capture(root, commit, write=False) == outputs
    assert output_bytes(root) == bytes_before
    assert times_before == {path: (root / path).stat().st_mtime_ns for path in outputs}
    assert len(calls) == 2
    packets = [
        json.loads(data) for path, data in outputs.items()
        if path != evidence.REGISTRY and not path.startswith(registry_codec.PROVENANCE)
    ]
    committed = git_evidence.read_files(
        root, commit, [packet["captured_from"]["source_path"] for packet in packets],
    )
    for packet in packets:
        proof = packet["captured_from"]
        assert proof["commit"] == commit and proof["protocol_generation"] == 47
        data = committed[proof["source_path"]]
        assert hashlib.sha1(
            b"blob " + str(len(data)).encode() + b"\0" + data,
            usedforsecurity=False,
        ).hexdigest() == proof["source_git_blob"]
    updated = read_registry(root)
    old = evidence.baseline(root, initial_commit)
    current = next(c for c in updated["contracts"] if c["id"] == "agent-bridge.http-wire")
    previous = next(c for c in old["contracts"] if c["id"] == "agent-bridge.http-wire")
    assert current["capability_versions"] == previous["capability_versions"]
    assert current["declared_range"] == previous["declared_range"]
    assert all(
        item in current["fixtures"]
        for item in previous["fixtures"] if item["path"] not in outputs
    )
    current_provenance = {evidence.encode(item) for item in current["provenance"]}
    assert all(evidence.encode(item) in current_provenance for item in previous["provenance"])
    assert updated["contracts"][1:] == old["contracts"][1:]
    checked = subprocess.run(
        [sys.executable, str(root / "tools/check-agent-bridge-contracts.py")],
        capture_output=True,
        text=True,
        timeout=90,
        env=checker_environment(),
        creationflags=no_window_flags(),
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


@pytest.mark.parametrize(
    "path",
    [
        evidence.PREFIX + "protocol.py",
        evidence.INPUT,
        "tools/capture_bridge_http47.py",
    ],
)
def test_http47_capture_dirty_source_and_input_refuse_before_probes(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    root, commit = repository
    node = root / path
    node.write_bytes(node.read_bytes() + b"\n")
    before = public_hashes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="dirty/unproven"):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before


@pytest.mark.parametrize(
    "constant", ["HTTP_PROTOCOL_VERSION", "NEGOTIATED_DRAIN_PROTOCOL_VERSION"]
)
def test_http47_capture_wrong_generation_genuine_commit_refuses(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, constant: str,
) -> None:
    root, _commit = repository
    protocol = root / evidence.PREFIX / "protocol.py"
    protocol.write_text(protocol.read_text().replace(constant + " = 47", constant + " = 45"))
    fixture_git(root, "add", ".")
    fixture_git(
        root,
        "-c",
        "user.name=CaptureFixture",
        "-c",
        "user.email=capture@example.invalid",
        "commit",
        "-qm",
        "Synthetic generation 45",
    )
    commit = fixture_git(root, "rev-parse", "HEAD")
    before = public_hashes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="generation 47|capability floor"):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before


@pytest.mark.parametrize("mutation", ["source", "input", "report", "boolean-type", "history"])
@SEED_STATES
def test_http47_capture_post_probe_substitution_cannot_write(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    root, commit = repository
    before = public_hashes(root)
    outputs_before = output_bytes(root)
    owned = set(outputs_before)
    history_path: str | None = None

    def altered(root: Path, _proof: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
        nonlocal history_path
        observed: dict[str, Any] = copy.deepcopy(expected["expected"])
        if mutation in {"source", "input"}:
            path = root / (
                evidence.PREFIX + "client.py" if mutation == "source" else evidence.INPUT
            )
            path.write_bytes(path.read_bytes() + b"\n")
        elif mutation == "history":
            original = read_registry(root)
            history_path = next(
                f["path"] for f in original["contracts"][0]["fixtures"]
                if f["path"] not in owned
            )
            packet = root / history_path
            packet.write_bytes(packet.read_bytes() + b"\n")
        elif mutation == "report":
            observed["original_exit"]["child"] = False
        else:
            observed["cold"]["clean"] = 0
        return observed

    stub_transport(monkeypatch, altered)
    with pytest.raises(ValueError):
        capture.capture(root, commit, write=True)
    after = public_hashes(root)
    assert output_bytes(root) == outputs_before
    assert {p: sha for p, sha in after.items() if p != history_path} == {
        p: sha for p, sha in before.items() if p != history_path
    }


@pytest.mark.parametrize("target", [evidence.PRIMARY, evidence.REGISTRY])
@SEED_STATES
def test_http47_capture_hardlink_output_refuses_before_write(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    root, commit = repository
    paths = evidence.output_paths(read_registry(root))
    node = root / target
    if target == evidence.PRIMARY:
        node.unlink(missing_ok=True)  # Only this isolated fixture's owned output.
        node.hardlink_to(root / evidence.REGISTRY)
    else:
        (root / "registry-alias.json").hardlink_to(node)
    before = public_hashes(root)
    outputs_before = output_bytes(root, paths)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="aliased"):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before
    assert output_bytes(root, paths) == outputs_before
    assert node.stat().st_nlink == 2


@pytest.mark.skipif(
    os.name == "nt", reason="no Windows symlink privilege ceremony in capture tests"
)
@SEED_STATES
def test_http47_capture_symlink_output_refuses_without_external_write(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, commit = repository
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"untouched")
    node = root / evidence.PRIMARY
    node.unlink(missing_ok=True)  # Only this isolated fixture's owned output.
    node.symlink_to(outside)
    outputs_before = output_bytes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="linked"):
        capture.capture(root, commit, write=True)
    assert calls == [] and outside.read_bytes() == b"untouched"
    assert node.is_symlink() and output_bytes(root) == outputs_before


@pytest.mark.parametrize("kind", ["unowned", "registry-boolean", "foreign-owner"])
@SEED_STATES
def test_http47_capture_unowned_or_dirty_output_is_not_overwritten(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    root, commit = repository
    if kind == "unowned":
        (root / evidence.PRIMARY).write_text('{"unowned":true}')
    elif kind == "registry-boolean":
        registry = read_registry(root)
        registry["contracts"][0]["declared_range"]["minimum"] = True
        write_registry(root, registry)
    else:
        (root / evidence.PRIMARY).write_text(
            json.dumps(
                {
                    "evidence_family": evidence.FAMILY,
                    "captured_from": {
                        "protocol_generation": 47,
                        "source_path": evidence.PREFIX + "models.py",
                    },
                }
            )
        )
    if kind != "registry-boolean":
        registry = read_registry(root)
        registered = next(
            (f for c in registry["contracts"] for f in c["fixtures"]
             if f["path"] == evidence.PRIMARY), None
        )
        if registered is not None:
            registered["sha256"] = evidence.digest((root / evidence.PRIMARY).read_bytes())
            write_registry(root, registry)
            commit = commit_fixture(root, "Commit a coherent negative ownership baseline")
        evidence.check_history(root, evidence.baseline(root, commit))
    before = public_hashes(root)
    outputs_before = output_bytes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="unowned|dirty capture registry"):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before
    assert output_bytes(root) == outputs_before


@SEED_STATES
def test_http47_capture_no_write_drift_never_materializes_or_rewrites_outputs(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, commit = repository
    before = public_hashes(root)
    outputs_before = output_bytes(root)
    stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="capture output drift"):
        capture.capture(root, commit, write=False)
    assert public_hashes(root) == before and output_bytes(root) == outputs_before


@pytest.mark.parametrize("owner", ["other-contract", "deferred", "http-historical"])
@SEED_STATES
def test_http47_capture_immutable_reference_collision_precedes_probes(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, owner: str, source_seed: Path,
) -> None:
    root, _commit = repository
    primary = root / evidence.PRIMARY
    if not primary.exists():
        shutil.copyfile(source_seed / evidence.PRIMARY, primary)
    registry = read_registry(root)
    sha = git_evidence.sha256_bytes(primary.read_bytes())
    error = "collision.*immutable reference"
    if owner == "deferred":
        reference = next(
            item for item in registry["deferred_contracts"] if "reference_path" in item
        )
        reference.update(reference_path=evidence.PRIMARY, reference_sha256=sha)
    else:
        contract = next(
            c for c in registry["contracts"]
            if (c["id"] != "agent-bridge.http-wire") == (owner == "other-contract")
        )
        if owner == "http-historical" and not any(
            f["path"] == evidence.PRIMARY for f in contract["fixtures"]
        ):
            error = "capture output would replace historical evidence"
        record = copy.deepcopy(contract["fixtures"][0])
        record.update(
            path=evidence.PRIMARY, sha256=sha,
            generation=45 if owner == "http-historical" else record["generation"],
        )
        contract["fixtures"].append(record)
    write_registry(root, registry)
    commit = commit_fixture(root, "Commit a coherent conflicting evidence reference")
    original = evidence.baseline(root, commit)
    evidence.check_history(root, original)
    before = public_hashes(root)
    outputs_before = output_bytes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match=error):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before
    assert output_bytes(root) == outputs_before


@SEED_STATES
def test_http47_capture_unplanned_prior_generation_packet_remains_immutable(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, commit = repository
    path = evidence.CURRENT + "startup-observation-generation-46.json"
    registry = read_registry(root)
    assert path not in evidence.output_paths(registry)
    assert any(
        f["path"] == path and f["generation"] == 46
        for c in registry["contracts"] for f in c["fixtures"]
    )
    node = root / path
    node.write_bytes(node.read_bytes() + b"\n")
    before = public_hashes(root)
    outputs_before = output_bytes(root)
    calls = stub_transport(monkeypatch)
    with pytest.raises(ValueError, match="baseline fixture drift"):
        capture.capture(root, commit, write=True)
    assert calls == [] and public_hashes(root) == before
    assert output_bytes(root) == outputs_before


@SEED_STATES
def test_http47_capture_history_accepts_only_the_committed_closed_plan(
    repository: tuple[Path, str],
) -> None:
    root, commit = repository
    original = evidence.baseline(root, commit)
    proof = evidence.source_snapshot(root, commit, original)
    expected = capture.expected_input(root)
    outputs = evidence.build_outputs(root, commit, original, proof, expected["expected"])
    unplanned = evidence.CURRENT + "startup-observation-generation-46.json"
    assert unplanned not in outputs
    outputs[unplanned] = (root / unplanned).read_bytes()
    before = public_hashes(root)
    with pytest.raises(ValueError, match="plan differs from committed ownership"):
        evidence.check_history(root, original, outputs)
    assert public_hashes(root) == before


@pytest.mark.parametrize("mutation", ["dirty-packet", "exact-planned-packet", "exact-planned-registry"])
@SEED_STATES
def test_http47_capture_owned_output_probe_mutation_is_never_accepted(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    root, commit = repository
    before = output_bytes(root)
    expected_after = dict(before)

    def mutate(root: Path, proof: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
        original = evidence.baseline(root, commit)
        observed = json.loads(capture.canonical(expected["expected"]))
        planned = evidence.build_outputs(root, commit, original, proof, observed)
        path = evidence.REGISTRY if mutation == "exact-planned-registry" else evidence.PRIMARY
        data = planned[path]
        if mutation == "dirty-packet":
            packet = json.loads(data)
            packet["scope"] = "Unadmitted concurrent output."
            data = evidence.encode(packet)
        (root / path).write_bytes(data)
        expected_after[path] = data
        return cast(dict[str, Any], copy.deepcopy(expected["expected"]))

    calls = stub_transport(monkeypatch, mutate)
    with pytest.raises(ValueError, match="dirty capture output|evidence changed during capture"):
        capture.capture(root, commit, write=True)
    assert len(calls) == 1 and output_bytes(root) == expected_after


@pytest.mark.parametrize("status", ["skipped", "failure", "missing", "duplicate"])
def test_http47_capture_requires_complete_unskipped_probe_portfolio(
    tmp_path: Path, status: str,
) -> None:
    from xml.etree.ElementTree import Element, SubElement, ElementTree

    suite = Element("testsuite")
    for name, count in evidence.PROBES.items():
        for index in range(count):
            case = SubElement(suite, "testcase", name=f"{name}[{index}]")
            if status in {"skipped", "failure"}:
                SubElement(case, status)
    if status == "missing":
        suite.remove(suite[0])
    if status == "duplicate":
        SubElement(suite, "testcase", name=next(iter(evidence.PROBES)))
    path = tmp_path / "junit.xml"
    ElementTree(suite).write(path)
    with pytest.raises(ValueError, match="portfolio"):
        capture.verify_junit(path)


@pytest.mark.parametrize("fault", ["none", "input", "missing-report", "skipped"])
def test_http47_capture_contained_dispatch_binds_input_report_and_portfolio(
    repository: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    from agent_procutil import owned_process
    from xml.etree.ElementTree import Element, SubElement, ElementTree

    root, _commit = repository
    expected = capture.expected_input(root)
    calls: list[list[str]] = []

    def contained(argv: list[str], **limits: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert argv[:3] == [
            sys.executable,
            str(root / "tools/run-plugin-tests.py"),
            "agent-bridge",
        ]
        assert limits["timeout"] == 240
        assert argv[3:-2] == [
            "--test-file", "tests/test_http47_capture_probes.py",
            "--test-file", "tests/test_cold_drain.py",
            "--test-file", "tests/test_cold_recovery_races.py",
            "--test-file", "tests/test_cold_recovery_drain.py",
            "--test-file", "tests/test_cold_recovery_handoff_fence.py",
            "--test-file", "tests/test_cold_recovery_stop.py",
            "--test-file", "tests/test_cold_recovery_launch_cancellation.py",
        ]
        assert argv[-2] == "-k"
        assert set(argv[-1].split(" or ")) == set(evidence.PROBES)
        request = Path(os.environ[capture.REQUEST_ENV])
        raw = request.read_bytes()
        assert evidence.digest(raw) == os.environ[capture.REQUEST_SHA_ENV]
        manifest = json.loads(raw)
        assert manifest["root"] == str(root)
        assert manifest["input_sha256"] == evidence.digest((root / evidence.INPUT).read_bytes())
        report = Path(manifest["report"])
        if fault != "missing-report":
            report.write_bytes(evidence.encode(expected["expected"]))
        suite = Element("testsuite")
        for name, count in evidence.PROBES.items():
            for index in range(count):
                case = SubElement(suite, "testcase", name=f"{name}[{index}]")
                if fault == "skipped":
                    SubElement(case, "skipped")
        junit = Path(os.environ["PYTEST_ADDOPTS"].removeprefix("--junitxml="))
        ElementTree(suite).write(junit)
        if fault == "input":
            request.write_bytes(raw + b"\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(owned_process, "run_caller_owned", contained)
    import bridge_http47_runtime
    # Dispatch unit test only; real interpreter receipts are exercised by the
    # separately selected owned-process portfolio and substitution regressions.
    monkeypatch.setattr(
        bridge_http47_runtime, "verify_interpreters",
        lambda *_: {"policy": "every-owned-interpreter-source-and-entrypoint-v1"},
    )
    if fault == "none":
        assert capture.run_probes(root, {}, expected) == expected["expected"]
        assert capture.run_probes(root, {}, expected) == expected["expected"]
    else:
        with pytest.raises(ValueError):
            capture.run_probes(root, {}, expected)
    assert len(calls) == (2 if fault == "none" else 1)


@pytest.mark.parametrize("fault", ["none", "digest", "output", "input"])
def test_http47_capture_probe_request_binding_refuses_substitution(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    import test_http47_capture_probes as probes

    root, commit = repository
    monkeypatch.setattr(probes, "ROOT", root)
    original = evidence.baseline(root, commit)
    proof = evidence.source_snapshot(root, commit, original)
    directory = root / ".test-venvs/http47-capture-request-test"
    directory.mkdir(parents=True)
    path = directory / "request.json"
    request = {
        "root": str(root),
        "source_proof": proof,
        "report": str(directory / "observed.json"),
        "input_sha256": evidence.digest((root / evidence.INPUT).read_bytes()),
        "control_sha256": evidence.digest((root / evidence.CONTROL_INPUT).read_bytes()),
    }
    if fault == "output":
        request["report"] = str(root.parent / "outside.json")
    raw = evidence.encode(request)
    path.write_bytes(raw)
    monkeypatch.setenv(capture.REQUEST_ENV, str(path))
    monkeypatch.setenv(capture.REQUEST_SHA_ENV, evidence.digest(raw))
    if fault == "digest":
        path.write_bytes(raw + b"\n")
    if fault == "input":
        (root / evidence.INPUT).write_bytes((root / evidence.INPUT).read_bytes() + b"\n")
    if fault == "none":
        assert probes.bound_request() == request
    else:
        with pytest.raises(ValueError):
            probes.bound_request()
    assert not (root.parent / "outside.json").exists()


def test_http47_capture_loaded_production_bytes_are_not_an_import_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import test_http47_capture_probes as probes
    from agent_bridge import protocol

    # Check the currently imported cohort, not the deliberately composed
    # HTTP-47 publication fixture's different protocol implementation.
    registry = registry_codec.load(ROOT).materialized
    proof = {
        path: {"sha256": git_evidence.sha256_bytes((ROOT / path).read_bytes())}
        for path in evidence.proof_paths(ROOT, registry)
    }
    probes.loaded_source_proof(proof)
    canonical_path = "libs/copilot-driver-core/src/agent_remote_driver/session_host/protocol.py"
    without_canonical = {path: pin for path, pin in proof.items() if path != canonical_path}
    with pytest.raises(ValueError, match=r"unproven production bytes: agent_bridge\.session_host\.protocol"):
        probes.loaded_source_proof(without_canonical)
    wrong = tmp_path / "unproven-protocol.py"
    wrong.write_text("HTTP_PROTOCOL_VERSION = 45\n")
    monkeypatch.setattr(protocol, "__file__", str(wrong))
    with pytest.raises(ValueError, match="unproven production bytes"):
        probes.loaded_source_proof(proof)


@pytest.mark.parametrize("fault", ["missing-termination", "wrong-blob", "wrong-sha", "missing-manifest"])
def test_http47_capture_canonical_closure_rejects_self_consistent_tamper(
    repository: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    root, commit = repository
    stub_transport(monkeypatch)
    outputs = capture.capture(root, commit, write=True)
    packet = json.loads(outputs[evidence.PRIMARY])
    closure = packet["execution_closure"]
    termination = evidence.PREFIX + "session_cold_drain.py"
    assert termination in closure
    source_packet = json.loads(outputs[evidence.source_fixture_path(termination)])
    assert source_packet["shared_operation_evidence"]["path"] == evidence.PRIMARY
    if fault == "missing-termination":
        del closure[termination]
    elif fault == "wrong-blob":
        closure[termination]["blob"] = closure[evidence.PREFIX + "protocol.py"]["blob"]
    elif fault == "wrong-sha":
        closure[termination]["sha256"] = "0" * 64
    else:
        del packet["execution_closure"]
    packet["execution_closure_sha256"] = evidence.digest(evidence.encode(closure))
    (root / evidence.PRIMARY).write_bytes(evidence.encode(packet))
    registry = json.loads(outputs[evidence.REGISTRY])
    primary = next(
        f for c in registry["contracts"] for f in c["fixtures"]
        if f["path"] == evidence.PRIMARY
    )
    primary["sha256"] = evidence.digest(evidence.encode(packet))
    # Keep all public fixture links consistent, so rejection is specifically
    # canonical manifest verification rather than an outer packet hash.
    for fixture in registry["contracts"][0]["fixtures"]:
        path = root / fixture["path"]
        value = json.loads(path.read_bytes())
        if "shared_operation_evidence" in value:
            value["shared_operation_evidence"]["sha256"] = primary["sha256"]
            path.write_bytes(evidence.encode(value))
            fixture["sha256"] = evidence.digest(path.read_bytes())
    (root / evidence.REGISTRY).write_bytes(registry_codec.encode(registry))
    checked = subprocess.run(
        [sys.executable, str(root / "tools/check-agent-bridge-contracts.py")],
        capture_output=True, text=True, timeout=90,
        env=checker_environment(),
        creationflags=no_window_flags(),
    )
    assert checked.returncode != 0
    assert "HTTP-47 execution closure" in checked.stdout + checked.stderr


@pytest.mark.parametrize("fault", ["none", "host-only-module", "host-entry", "worker-entry"])
def test_http47_capture_real_subprocess_source_and_entrypoint_binding(
    tmp_path: Path, fault: str,
) -> None:
    from bridge_http47_runtime import sha

    root = tmp_path / "runtime"
    proof = {
        path: {"sha256": sha((ROOT / path).read_bytes())}
        for path in evidence.proof_paths(ROOT, read_registry(ROOT))
    }
    for path in ("tools/bridge_http47_runtime.py", "tools/http47_capture_bootstrap/sitecustomize.py"):
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, destination)
    directory = root / ".test-venvs/http47-capture-child-test"
    directory.mkdir(parents=True)
    request = directory / "request.json"
    raw = evidence.encode({"root": str(root), "source_proof": proof})
    request.write_bytes(raw)
    from agent_bridge import session_host
    package = Path(session_host.__file__).parent.parent
    foreign = tmp_path / "foreign"
    shutil.copytree(package, foreign / "agent_bridge", ignore=shutil.ignore_patterns("__pycache__"))
    marker = tmp_path / "must-not-execute"
    poison = f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n"
    # Execute the genuine entrypoint under its own request, distinct from the
    # enclosing portfolio's production launch receipts during a combined run.
    argv = [
        sys.executable, "-c",
        "import runpy; runpy.run_module('agent_bridge.session_host', run_name='__main__', alter_sys=True)",
        "--help",
    ]
    if fault == "host-only-module":
        (foreign / "agent_bridge/session_host/launcher.py").write_text(poison)
    elif fault == "host-entry":
        (foreign / "agent_bridge/session_host/__main__.py").write_text(poison)
    elif fault == "worker-entry":
        script = foreign / "cold_recovery_worker.py"
        script.write_text(poison)
        argv = [
            sys.executable, "-c",
            f"import runpy; runpy.run_path({str(script)!r}, run_name='__main__')",
        ]
    env = dict(os.environ)
    env.update({
        capture.REQUEST_ENV: str(request),
        capture.REQUEST_SHA_ENV: evidence.digest(raw),
        "PYTHONPATH": os.pathsep.join([
            str(root / "tools/http47_capture_bootstrap"),
            str(root / "tools"), str(foreign), env.get("PYTHONPATH", ""),
        ]),
    })
    checked = subprocess.run(
        argv, capture_output=True, text=True, timeout=30, env=env,
        creationflags=no_window_flags(),
    )
    if fault == "none":
        assert checked.returncode == 0, checked.stdout + checked.stderr
        events = [
            json.loads(line) for p in (directory / "interpreters").glob("*.jsonl")
            for line in p.read_text().splitlines()
        ]
        assert any(e.get("role") == "host" and e["kind"] == "exec" for e in events)
        assert any(e.get("source") == evidence.PREFIX + "session_host/launcher.py" for e in events)
    else:
        assert checked.returncode != 0, checked.stdout + checked.stderr
        assert "HTTP-47" in checked.stdout + checked.stderr
    assert not marker.exists()
    assert all(sha((ROOT / path).read_bytes()) == item["sha256"] for path, item in proof.items())


@pytest.mark.parametrize("fault", ["none", "pid-reuse", "missing-child", "duplicate-launch", "refusal"])
def test_http47_capture_every_launch_requires_its_own_entrypoint_receipt(
    tmp_path: Path, fault: str,
) -> None:
    from bridge_http47_runtime import verify_interpreters

    directory = tmp_path / "interpreters"
    directory.mkdir()
    observer = [
        {"kind": "start", "pid": 10, "parent": 1, "observer": True},
        {"kind": "observer-entry", "distribution": "pytest"},
        *({"kind": "launch", "role": role} for role in ("worker", "host", "peer")),
    ]
    if fault == "duplicate-launch":
        observer.append({"kind": "launch", "role": "host"})
    (directory / "10.jsonl").write_text("".join(json.dumps(e) + "\n" for e in observer))
    proof: dict[str, dict[str, Any]] = {}
    for pid, role in enumerate(("worker", "host", "peer"), start=11):
        pid = 11 if fault == "pid-reuse" else pid
        if fault == "missing-child" and role == "host":
            continue
        source = "fixture-" + role
        proof[source] = {}
        events = [
            {"kind": "start", "pid": pid, "parent": 10, "observer": False},
            {"kind": "exec", "source": source, "role": role},
        ]
        if fault == "refusal" and role == "worker":
            events.append({"kind": "refused", "source": source})
        (directory / f"{pid}-{role}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    if fault in ("none", "pid-reuse"):
        assert verify_interpreters(directory, proof)["roles"] == ["observer", "worker", "host", "peer"]
    else:
        with pytest.raises(ValueError, match="coverage mismatch|rejected unproven"):
            verify_interpreters(directory, proof)
