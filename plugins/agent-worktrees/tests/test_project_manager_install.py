from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
import json
import inspect
import os
from pathlib import Path
import runpy
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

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
    entry["stage"](root, evidence)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["schema"] == "worktree-manager.project-release-stage" and receipt["slot"] == str(incoming)
    assert receipt["completion"] and receipt["reused"] is True
    assert events == ["admitted", "candidate-held", "candidate-released", "released"]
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


@pytest.mark.parametrize("case", ["manual", "automatic", "different-root", "unattributed"])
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
    owner = Mock()
    owner._runtime_installer.return_value._installation_custody.return_value = nullcontext(custody)
    settle = Mock(return_value=None if case == "unattributed" else ("1.0.0", "1.0.0"))
    monkeypatch.setitem(sys.modules, "worktree_manager", Mock(
        self_install=owner, self_install_recovery=Mock(settle_pending_manager_publication=settle),
    ))
    monkeypatch.setitem(sys.modules, "worktree_manager.runtime_identity", Mock(running_slot=lambda: slot))
    monkeypatch.setattr(core, "status", Mock(return_value=SimpleNamespace(spec=spec, state="running")))
    reconcile = runpy.run_path(str(entry))["reconcile"]
    if case == "manual":
        reconcile(root, slot.name, "example")
        assert json.loads(capsys.readouterr().out) == {
            "schema": "worktree-manager.project-release-reconciled", "root": str(root), "generation": slot.name,
        }
    else:
        reason = "no attributable" if case == "unattributed" else "explicit root-bound"
        with pytest.raises(RuntimeError, match=reason):
            reconcile(root, slot.name, "example")
        assert not capsys.readouterr().out
    if case in ("manual", "unattributed"):
        custody.assert_owned.assert_called_once_with()
        settle.assert_called_once_with(root, recover_generation=slot.name)
    else:
        settle.assert_not_called()
