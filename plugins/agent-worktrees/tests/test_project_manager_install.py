from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import runpy
import shutil
import sys
from unittest.mock import Mock, call

import pytest


@pytest.mark.parametrize("cutover_failed", [False, True])
@pytest.mark.parametrize("packaged_verification", [False, True])
def test_install_verified_inputs_with_stopped_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cutover_failed: bool, packaged_verification: bool,
) -> None:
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
    evidence = tmp_path / "adoption.json"
    owner = Mock()
    owner.current_version.return_value = slot.name
    owner.manager_ref.return_value = "main"
    owner.manager_repo.return_value = "example"
    auth, recovery = Mock(), Mock()
    packaged_verify = Mock()
    installer = owner._runtime_installer.return_value
    installer._activate_after_bootstrap_update.return_value = {
        "action": "refused" if cutover_failed else "started",
    }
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
        "retained_release_fixture": Mock(prepared=prepared, verify_adoption=packaged_verify),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    def retained_install(**options: object) -> Mock:
        assert options["payload_dir"] == tmp_path / "verified"
        assert options["_wheel_inputs"] is inputs["_wheel_inputs"]
        assert options["_local_packages"] == inputs["_local_packages"]
        assert options["_transactional_activation"] is True
        before, activate = options["_before_publish"], options["_after_activate"]
        assert callable(before) and callable(activate)
        before()
        retained = recovery.verify_adoption
        chosen, unused = (packaged_verify, retained) if packaged_verification else (retained, packaged_verify)
        assert chosen.call_args_list == [call(evidence, root)] * 3
        unused.assert_not_called()
        assert events == ["admitted"]
        activate(root / "versions/new")
        return Mock(action="installed")

    owner.self_install.side_effect = retained_install
    install = runpy.run_path(str(wrapper))["install"]
    if cutover_failed:
        with pytest.raises(RuntimeError, match="Manager cutover failed"):
            install(root, evidence)
    else:
        install(root, evidence)
    installer._activate_after_bootstrap_update.assert_called_once_with(
        root, root / "versions/new", start_if_missing=True,
    )
    assert events == ["admitted", "released"]
