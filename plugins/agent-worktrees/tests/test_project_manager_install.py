from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
import hashlib
import json
import inspect
import os
from pathlib import Path
import runpy
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

import pytest


@pytest.mark.parametrize("outcome", [
    "published", "cutover-refused", "rolled-back", "older-publisher", "staged", "custody-lost",
])
@pytest.mark.parametrize("packaged_verification", [False, True])
def test_incoming_installer_publishes_verified_release_with_an_unreadable_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    outcome: str, packaged_verification: bool,
) -> None:
    cutover_failed = outcome in ("cutover-refused", "rolled-back")
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    wrapper = tmp_path / "project_manager_update.py"
    shutil.copyfile(scripts / wrapper.name, wrapper)
    reader = tmp_path / "project-manager-release"
    reader.mkdir()
    (reader / "runtime_source_release.py").write_text(
        "from retained_release_fixture import prepared\n", encoding="utf-8",
    )
    if packaged_verification:
        (reader / "runtime_recovery.py").write_text(
            "from retained_release_fixture import verify_adoption\n", encoding="utf-8",
        )
    root = tmp_path / "manager"
    slot = root / "versions" / "old"
    incoming = root / "versions" / "new"
    incoming.mkdir(parents=True)
    (incoming / ".install-complete.json").write_text("fixture completion", encoding="utf-8")
    python = incoming / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    registry = tmp_path / "registry"
    registry.mkdir()
    card = registry / "worktree-manager.json"
    card.touch()
    evidence = tmp_path / "adoption.json"
    evidence.write_text(json.dumps({
        "schema": "copilot-extensions.manager-adoption", "version": 2, "root": str(root),
        "registry": str(registry), "advisory_cards": "canonical", "effective_registrations": [], "evidence": [],
    }), encoding="utf-8")
    verifier_path = scripts.parents[2] / "worktree-manager" / "src" / "worktree_manager" / "runtime_recovery.py"
    verified = runpy.run_path(str(verifier_path))["verify_adoption"]
    read = Path.read_bytes

    def unreadable(path: Path) -> bytes:
        if path == card:
            raise PermissionError("test discovery card is unreadable")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    owner = Mock()
    owner.current_version.return_value = slot.name
    owner.manager_ref.return_value = "main"
    owner.manager_repo.return_value = "example"
    auth, recovery = Mock(), Mock()
    installer = owner._runtime_installer.return_value
    packaged_verify = Mock(side_effect=verified)
    recovery.verify_adoption.side_effect = verified
    installer.runtime.slot_python.return_value = python
    incoming_owner = Mock()
    incoming_owner.payload_version.return_value = "1.2.3"
    incoming_installer = incoming_owner._runtime_installer.return_value
    incoming_installer._activate_after_bootstrap_update.return_value = {
        "action": "refused" if cutover_failed else "started",
    }
    checked_commands = {tmp_path / "verified-manager": b"verified launcher"}
    custody = SimpleNamespace(assert_owned=Mock())
    incoming_installer._installation_custody.return_value = nullcontext(
        None if outcome == "custody-lost" else custody,
    )

    def admission(path: Path, selected: Path, candidate_slot: Path, **options: object) -> object:
        assert path == evidence and selected == root and candidate_slot == incoming
        verifier = options["verifier"]
        assert callable(verifier)

        def verify() -> dict[Path, bytes]:
            verifier(path, selected)
            return checked_commands

        return verify

    incoming_recovery = SimpleNamespace(
        adoption_publication_verifier=None if outcome == "older-publisher" else admission,
    )
    inputs = {"_wheel_inputs": object(), "_local_packages": ("verified",)}
    events: list[str] = []

    @contextmanager
    def prepared(
        repo: str, selected: Path, *, environment: object, _installed_provider: Path,
    ) -> Iterator[tuple[Path, dict[str, object]]]:
        assert repo == "example" and selected == root
        assert environment is auth.environment.return_value
        assert _installed_provider == reader / "tools/bootstrap_manager_release.py"
        events.append("admitted")
        try:
            yield tmp_path / "verified", inputs
        finally:
            events.append("released")

    package = Mock(self_install=owner, update_auth=auth)
    for name, module in {
        "worktree_manager": package,
        "worktree_manager.runtime_identity": Mock(running_slot=lambda: slot),
        "worktree_manager.runtime_recovery": recovery,
        "worktree_manager.self_install_payload": Mock(_copy_payload=Mock()),
        "retained_release_fixture": Mock(prepared=prepared, verify_adoption=packaged_verify),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    @contextmanager
    def candidate(payload: Path, selected: Path, **options: object) -> Iterator[Mock]:
        assert payload == tmp_path / "verified" and selected == root
        assert options["wheel_inputs"] is inputs["_wheel_inputs"]
        assert options["local_packages"] == inputs["_local_packages"]
        events.append("candidate-held")
        try:
            yield Mock(slot=incoming, reused=True)
        finally:
            events.append("candidate-released")

    def complete(
        ready: object, payload: Path, selected: Path, *, on_rollback: Callable[[], None] | None = None,
        **options: object,
    ) -> Mock:
        assert payload == incoming / "payload" and selected == root and options["transactional_activation"] is True
        before, activate = options["before_publish"], options["after_activate"]
        assert callable(before) and callable(activate)
        custody.assert_owned.assert_called_once_with()
        assert before() == checked_commands
        try:
            activate(incoming)
        except RuntimeError:
            if outcome == "rolled-back":
                assert on_rollback is not None
                on_rollback()
            raise
        return Mock(action="installed")

    installer.candidate.side_effect = candidate
    incoming_owner._complete_candidate.side_effect = complete
    incoming_owner._complete_candidate.__signature__ = inspect.signature(complete)
    entry = runpy.run_path(str(wrapper))
    entry["stage"](root, evidence, lambda: events.append("construction-start"))
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["schema"] == "worktree-manager.project-release-stage" and receipt["slot"] == str(incoming)
    assert receipt["completion"] and receipt["reused"] is True
    assert events == ["admitted", "construction-start", "candidate-held", "candidate-released", "released"]
    chosen, unused = (packaged_verify, recovery.verify_adoption) if packaged_verification else (
        recovery.verify_adoption, packaged_verify,
    )
    assert chosen.call_args_list == [call(evidence, root)] * 3
    unused.assert_not_called()
    owner.self_install.assert_not_called()
    owner._complete_candidate.assert_not_called()
    installer._activate_after_bootstrap_update.assert_not_called()
    incoming_installer._activate_after_bootstrap_update.assert_not_called()
    if outcome == "staged":
        return

    incoming_recovery.verify_adoption = recovery.verify_adoption
    monkeypatch.setitem(sys.modules, "worktree_manager", Mock(
        self_install=incoming_owner, runtime_recovery=incoming_recovery,
    ))
    monkeypatch.setitem(sys.modules, "worktree_manager.runtime_recovery", incoming_recovery)
    monkeypatch.setitem(sys.modules, "worktree_manager.runtime_identity", Mock(running_slot=lambda: incoming))
    publish = entry["publish"]
    monkeypatch.setitem(publish.__globals__, "os", SimpleNamespace(name="nt", environ={}))
    if outcome in ("older-publisher", "custody-lost"):
        reason = "lacks the adopted publication contract" if outcome == "older-publisher" else "requires live installation custody"
        with pytest.raises(SystemExit) as refused:
            entry["_publish_command"](root, evidence, incoming.name, reused=True)
        assert refused.value.code == 78
        report = capsys.readouterr()
        assert reason in report.err
        assert json.loads(report.out) == {
            "schema": "worktree-manager.project-release-no-effect", "root": str(root), "generation": incoming.name,
        }
        incoming_owner._complete_candidate.assert_not_called()
        return
    if outcome == "rolled-back":
        with pytest.raises(SystemExit) as refused:
            entry["_publish_command"](root, evidence, incoming.name, reused=True)
        assert refused.value.code == 79
        report = capsys.readouterr()
        assert "Manager cutover failed" in report.err
        assert json.loads(report.out) == {
            "schema": "worktree-manager.project-release-rolled-back", "root": str(root), "generation": incoming.name,
        }
    elif cutover_failed:
        with pytest.raises(RuntimeError, match="Manager cutover failed"):
            entry["_publish_command"](root, evidence, incoming.name, reused=True)
        assert "project-release-" not in capsys.readouterr().out
    else:
        publish(root, evidence, incoming.name, reused=True)
    incoming_installer._activate_after_bootstrap_update.assert_called_once_with(root, incoming, start_if_missing=True)


def test_incoming_publication_refuses_a_slot_from_another_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = Path(__file__).resolve().parents[1] / "scripts" / "project_manager_update.py"
    actual = tmp_path / "other" / "versions" / "candidate"
    owner = Mock()
    monkeypatch.setitem(sys.modules, "worktree_manager", Mock(self_install=owner))
    monkeypatch.setitem(sys.modules, "worktree_manager.runtime_identity", Mock(running_slot=lambda: actual))
    with pytest.raises(ValueError, match="verified incoming slot"):
        runpy.run_path(str(entry))["publish"](
            tmp_path / "manager", tmp_path / "evidence.json", actual.name, reused=False,
        )
    owner._complete_candidate.assert_not_called()


@pytest.mark.parametrize("stage_outcome", ("refused", "interrupted", "settled"))
def test_native_attempt_registers_before_effects_and_reopens_only_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage_outcome: str,
) -> None:
    from agent_worktrees import manager_release_custody
    from zdd import process_exit
    from zdd.diagnostics import process_start_time

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    runtime = runpy.run_path(str(scripts.parents[2] / "libs/versioned-runtime/versioned_runtime.py"))
    publication = runtime["_runtime_component"]("versioned_runtime_publication")
    protocol = runpy.run_path(str(scripts / "project_manager_attempt.py"))
    open_attempt = protocol["open_attempt"]
    root = tmp_path
    slot = root / "versions/1.2.3"
    slot.mkdir(parents=True)
    completion = b"fixture install completion"
    (slot / ".install-complete.json").write_bytes(completion)
    workspace = root / ".installer-inputs/manager-project-release-stage"
    workspace.mkdir(parents=True)
    birth = process_start_time(os.getpid())
    assert birth
    stage = manager_release_custody.StageWorkspace(workspace, os.getpid(), birth, publication)
    evidence = workspace / "adoption.json"
    evidence.touch()
    stage_token = stage.start_staging({})["WORKTREE_MANAGER_STAGE_ATTEMPT"]
    with pytest.raises(RuntimeError, match="fixture refusal") if stage_outcome != "settled" else nullcontext():
        with protocol["open_staging"](root, evidence, stage_token, publication) as begin:
            assert json.loads((workspace / "stager.json").read_bytes())["stage_token"] == stage_token
            assert not (workspace / "staging-started.json").exists()
            if stage_outcome != "refused":
                begin()
                assert json.loads((workspace / "staging-started.json").read_bytes())["stage_token"] == stage_token
            if stage_outcome != "settled":
                raise RuntimeError("fixture refusal")
    assert (workspace / "staging-settled.json").exists() == (stage_outcome == "settled")
    assert manager_release_custody._staging_settled(
        workspace, stage_token, publication, lambda pid, identity: (pid, identity) == (os.getpid(), birth),
    ) == (stage_outcome != "interrupted")
    with pytest.raises(ValueError, match="staging custody has changed"):
        with protocol["open_staging"](root, evidence, stage_token, publication):
            pytest.fail("the staging claim is single-use")
    binding = stage.begin_publication(slot.name, hashlib.sha256(completion).hexdigest())
    with open_attempt(root, slot, binding.token, publication, start=True) as started:
        claimed = started.read("publisher.json")
        assert claimed is not None and (claimed["pid"], claimed["birth"]) == (os.getpid(), birth)
        assert claimed["attempt"] == binding.token and claimed["completion"] == binding.completion
        assert started.settlement() is None
        assert not started.effects_possible()
        started.begin_effects()
        assert started.effects_possible()
        started.settle("published")
    with pytest.raises(RuntimeError, match="publisher exit is not established"):
        with open_attempt(root, slot, binding.token, publication, start=False):
            pytest.fail("the publisher still lives")
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, identity: (pid, identity) == (os.getpid(), birth))
    with open_attempt(root, slot, binding.token, publication, start=False) as recovered:
        assert recovered.settlement() == "published"
    with pytest.raises(ValueError, match="already started"):
        with open_attempt(root, slot, binding.token, publication, start=True):
            pytest.fail("the same token cannot start a second publication")
    other = stage.begin_publication(slot.name, binding.completion)
    with pytest.raises(ValueError, match="custody has changed"):
        with open_attempt(root, slot, binding.token, publication, start=True):
            pytest.fail("a delayed publisher cannot claim a different workspace attempt")
    with pytest.raises(RuntimeError, match="publisher exit is not established"):
        with open_attempt(root, slot, other.token, publication, start=False):
            pytest.fail("a previous attempt's receipt is not a settlement")


@pytest.mark.parametrize("case", [
    "manual", "settled", "unstarted", "automatic", "automatic-after-admission", "different-root", "unattributed",
])
def test_reconciliation_receipt_requires_explicit_custody_and_installer_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    from update_driver import core

    entry = Path(__file__).resolve().parents[1] / "scripts" / "project_manager_update.py"
    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    spec = core.RequestSpec(
        "engine", ("--auto",) if case == "automatic" else (), project="example", repair=True,
        context=(("WORKTREE_MANAGER_ROOT", str(tmp_path if case == "different-root" else root)),),
    )
    custody = SimpleNamespace(request_id="fixture", root=tmp_path, assert_owned=Mock())
    validator = Mock()
    owner = Mock()
    owner._runtime_installer.return_value._installation_custody.return_value = nullcontext(custody)
    token = "b" * 32
    outcome = "published" if case == "settled" else None

    def store(value: str) -> None:
        nonlocal outcome
        outcome = value

    def recover(*_args: object, **kwargs: object) -> None:
        if case in ("manual", "automatic-after-admission"):
            authorize = kwargs["authorize_cold_takeover"]
            assert callable(authorize)
            authorize()
            store("reconciled")

    settle = Mock(side_effect=recover)
    monkeypatch.setitem(sys.modules, "worktree_manager", Mock(
        self_install=owner, self_install_recovery=Mock(settle_pending_manager_publication=settle),
    ))
    monkeypatch.setitem(sys.modules, "worktree_manager.runtime_identity", Mock(running_slot=lambda: slot))
    monkeypatch.setitem(sys.modules, "update_entry", Mock(validate_manager_provider=validator))
    changed = core.RequestSpec(
        "engine", ("--auto",), project="example", repair=True, context=(("WORKTREE_MANAGER_ROOT", str(root)),),
    )
    initial = SimpleNamespace(spec=spec, state="running")
    current = SimpleNamespace(spec=changed, state="running") if case == "automatic-after-admission" else initial
    status = Mock(side_effect=(initial, current))
    monkeypatch.setattr(core, "status", status)
    reconcile = runpy.run_path(str(entry))["reconcile"]
    open_attempt = Mock(return_value=nullcontext(SimpleNamespace(
        settlement=lambda: outcome, settle=store, effects_possible=lambda: case != "unstarted",
    )))
    monkeypatch.setitem(reconcile.__globals__, "_attempt", open_attempt)
    if case in ("manual", "settled", "unstarted"):
        reconcile(root, slot.name, "example", token)
        assert json.loads(capsys.readouterr().out) == {
            "schema": "worktree-manager.project-release-reconciled", "root": str(root), "generation": slot.name,
            "attempt": token,
        }
    else:
        reason = "no attributable" if case == "unattributed" else "explicit root-bound"
        with pytest.raises(RuntimeError, match=reason):
            reconcile(root, slot.name, "example", token)
        assert not capsys.readouterr().out
    if case in ("manual", "settled", "unattributed", "automatic-after-admission", "unstarted"):
        assert custody.assert_owned.call_count == (2 if case == "manual" else 1)
        open_attempt.assert_called_once_with(root, slot.name, token, start=False)
        settle.assert_called_once_with(
            root, recover_generation=slot.name, project_attempt=token, record_settlement=store,
            settlement_known=case == "settled", authorize_cold_takeover=ANY,
        )
        if case == "unstarted":
            assert outcome == "no-effect"
    else:
        open_attempt.assert_not_called()
        settle.assert_not_called()
    assert validator.call_args_list == [call(root)] * (
        2 if case == "manual" else 0 if case in ("automatic", "different-root") else 1
    )
