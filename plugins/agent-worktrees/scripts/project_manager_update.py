"""Use the project's installed release reader with the registered Manager's installer."""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from pathlib import Path
import sys
from typing import cast


def _adoption_verifier(tools: Path) -> Callable[[Path, Path], None]:
    path = tools / "runtime_recovery.py"
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("The installed project adoption verifier is indirect")
    if not path.exists():
        from worktree_manager.runtime_recovery import verify_adoption

        return verify_adoption
    spec = importlib.util.spec_from_file_location("project_adoption_verifier", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("The installed project adoption verifier is unavailable")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    return cast(Callable[[Path, Path], None], verifier.verify_adoption)


def install(root: Path, evidence: Path) -> None:
    from worktree_manager import self_install, update_auth
    from worktree_manager.runtime_identity import running_slot

    slot = running_slot()
    if slot is None or slot.parent != root / "versions" or self_install.current_version(root) != slot.name:
        raise ValueError("Manager selection changed before project update")
    tools = Path(__file__).resolve().with_name("project-manager-release")
    verify_adoption = _adoption_verifier(tools)
    verify_adoption(evidence, root)
    if self_install.manager_ref(root) != "main":
        raise ValueError("Manager release selection changed before project update")
    repo = self_install.manager_repo(root)
    spec = importlib.util.spec_from_file_location("project_release_inputs", tools / "runtime_source_release.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("The installed project release reader is unavailable")
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    environment = update_auth.environment(repo, cwd=root)
    with reader.prepared(
        repo, root, environment=environment, _installed_provider=tools / "tools/bootstrap_manager_release.py",
    ) as admitted:
        if admitted is None:
            return
        payload, options = admitted
        verify_adoption(evidence, root)
        installer = self_install._runtime_installer()

        def activate(selected: Path) -> None:
            outcome = installer._activate_after_bootstrap_update(root, selected, start_if_missing=True)
            if outcome.get("action") in ("error", "refused") or outcome.get("result", {}).get("ok") is False:
                raise RuntimeError(f"Manager cutover failed: {outcome}")

        result = self_install.self_install(
            payload_dir=payload, root=root, dry_run=False, **options,
            _before_publish=lambda: verify_adoption(evidence, root),
            _after_activate=activate,
            _transactional_activation=True,
        )
        if result.action not in {"installed", "already-current"}:
            raise RuntimeError(result.reason or "Manager did not install the verified release")


if __name__ == "__main__":
    install(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]))
