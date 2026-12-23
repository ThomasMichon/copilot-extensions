from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from unittest.mock import Mock, call

import pytest


@pytest.mark.parametrize("outcome", ["published", "cutover-refused", "interrupted", "staged"])
@pytest.mark.parametrize("packaged_verification", [False, True])
def test_incoming_installer_publishes_verified_release_with_an_unreadable_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    outcome: str, packaged_verification: bool,
) -> None:
    cutover_failed = outcome == "cutover-refused"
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
    installer.engine._native_retained_path.side_effect = str
    installer._installation_child_options.return_value = {}
    incoming_owner = Mock()
    incoming_owner.payload_version.return_value = "1.2.3"
    incoming_installer = incoming_owner._runtime_installer.return_value
    incoming_installer._activate_after_bootstrap_update.return_value = {
        "action": "refused" if cutover_failed else "started",
    }
    checked_commands = {tmp_path / "verified-manager": b"verified launcher"}

    def admission(path: Path, selected: Path, candidate_slot: Path, **options: object) -> object:
        assert path == evidence and selected == root and candidate_slot == incoming
        verifier = options["verifier"]
        assert callable(verifier)

        def verify() -> dict[Path, bytes]:
            verifier(path, selected)
            return checked_commands

        return verify

    incoming_recovery = Mock(adoption_publication_verifier=admission)
    inputs = {"_wheel_inputs": object(), "_local_packages": ("verified",)}
    events: list[str] = []
    waits: list[int] = []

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

    def complete(ready: object, payload: Path, selected: Path, **options: object) -> Mock:
        assert payload == incoming / "payload" and selected == root and options["transactional_activation"] is True
        before, activate = options["before_publish"], options["after_activate"]
        assert callable(before) and callable(activate)
        assert before() == checked_commands
        activate(incoming)
        return Mock(action="installed")

    def launch(argv: list[str], **_options: object) -> Mock:
        retained = recovery.verify_adoption
        chosen, unused = (packaged_verify, retained) if packaged_verification else (retained, packaged_verify)
        assert chosen.call_args_list == [call(evidence, root)] * 3
        unused.assert_not_called()
        assert events == ["admitted", "candidate-held"]
        assert argv == [
            str(python), "-I", "-S", "-B", "-X", "utf8",
            str(incoming / ".runtime-bootstrap" / "runtime_launcher.py"),
            str(wrapper), "--publish", str(root), str(evidence), incoming.name, "--reused",
        ]
        events.append("incoming-publication")
        error = ""
        with monkeypatch.context() as child:
            child.setitem(sys.modules, "worktree_manager", Mock(
                self_install=incoming_owner, runtime_recovery=incoming_recovery,
            ))
            child.setitem(sys.modules, "worktree_manager.runtime_identity", Mock(running_slot=lambda: incoming))
            try:
                entry["publish"](root, evidence, incoming.name, reused=True)
            except RuntimeError as failure:
                assert cutover_failed and "Manager cutover failed" in str(failure)
                error = str(failure)
        process = Mock(returncode=1 if error else 0)

        def wait() -> tuple[str, str]:
            assert events == ["admitted", "candidate-held", "incoming-publication"]
            waits.append(len(waits))
            if outcome == "interrupted" and len(waits) < 3:
                raise KeyboardInterrupt
            return "", error

        process.communicate.side_effect = wait
        context = Mock()
        context.__enter__ = Mock(return_value=process)
        context.__exit__ = Mock(return_value=False)
        return context

    installer.candidate.side_effect = candidate
    incoming_owner._complete_candidate.side_effect = complete
    monkeypatch.setattr(subprocess, "Popen", launch)
    entry = runpy.run_path(str(wrapper))
    install = entry["install"]
    if outcome == "staged":
        install(root, evidence, stage_only=True)
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["schema"] == "worktree-manager.project-release-stage" and receipt["slot"] == str(incoming)
        assert receipt["completion"] and receipt["reused"] is True
        assert events == ["admitted", "candidate-held", "candidate-released", "released"]
        incoming_installer._activate_after_bootstrap_update.assert_not_called()
        return
    if cutover_failed:
        with pytest.raises(RuntimeError, match="Incoming Manager did not publish"):
            install(root, evidence)
    elif outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            install(root, evidence)
    else:
        install(root, evidence)
    owner.self_install.assert_not_called()
    owner._complete_candidate.assert_not_called()
    installer._activate_after_bootstrap_update.assert_not_called()
    incoming_installer._activate_after_bootstrap_update.assert_called_once_with(root, incoming, start_if_missing=True)
    assert len(waits) == (3 if outcome == "interrupted" else 1)
    assert events == ["admitted", "candidate-held", "incoming-publication", "candidate-released", "released"]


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
