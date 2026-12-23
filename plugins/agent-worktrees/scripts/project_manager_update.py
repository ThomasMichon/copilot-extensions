"""Prepare with the project reader, then publish from the verified incoming Manager."""

from __future__ import annotations

import importlib.util
import hashlib
import inspect
import json
import os
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
import sys
from types import SimpleNamespace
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


def publish(
    root: Path, evidence: Path, generation: str, *, reused: bool,
    on_refused: Callable[[Exception], None] | None = None,
    on_rollback: Callable[[Exception], None] | None = None,
) -> None:
    from worktree_manager import runtime_recovery, self_install
    from worktree_manager.runtime_identity import running_slot

    rolled_back = False
    rolled_back_error: Exception | None = None
    with ExitStack() as owner:
        try:
            slot = running_slot()
            if slot is None or slot.parent != root / "versions" or slot.name != generation:
                raise ValueError("Manager publication must run from the verified incoming slot")
            verify_adoption = _adoption_verifier(Path(__file__).resolve().with_name("project-manager-release"))
            verify_adoption(evidence, root)
            admission = getattr(runtime_recovery, "adoption_publication_verifier", None)
            if not callable(admission):
                raise RuntimeError("Incoming Manager lacks the adopted publication contract; refusing activation")
            before_publish = admission(evidence, root, slot, verifier=verify_adoption)
            payload = slot / "payload"
            version = self_install.payload_version(payload)
            if version is None:
                raise ValueError("Verified Manager release has no package version")
            installer = self_install._runtime_installer()
            if os.name == "nt" and os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1":
                custody = owner.enter_context(installer._installation_custody())
                if custody is None:
                    raise RuntimeError("Manager release publication requires live installation custody")
                custody.assert_owned()
        except (OSError, ValueError, RuntimeError) as error:
            if on_refused is not None:
                on_refused(error)
            raise

        def activate(selected: Path) -> None:
            outcome = installer._activate_after_bootstrap_update(root, selected, start_if_missing=True)
            if outcome.get("action") in ("error", "refused") or outcome.get("result", {}).get("ok") is False:
                raise RuntimeError(f"Manager cutover failed: {outcome}")

        def proof() -> None:
            nonlocal rolled_back
            rolled_back = True

        complete = self_install._complete_candidate
        rollback: dict[str, Callable[[], None]] = (
            {"on_rollback": proof} if "on_rollback" in inspect.signature(complete).parameters else {}
        )
        # Completion may already reconcile an earlier publication before its admission callback.
        try:
            result = complete(
                SimpleNamespace(slot=slot, reused=reused), payload, root,
                previous=self_install.current_version(root), was_current=not self_install.needs_install(version, root),
                before_publish=before_publish, after_activate=activate, transactional_activation=True, **rollback,
            )
        except Exception as error:
            if not rolled_back or on_rollback is None:
                raise
            rolled_back_error = error
        else:
            if result.action not in {"installed", "already-current"}:
                raise RuntimeError(result.reason or "Manager did not publish the verified release")
    if rolled_back_error is not None and on_rollback is not None:
        on_rollback(rolled_back_error)
        raise rolled_back_error


def _publish_command(root: Path, evidence: Path, generation: str, *, reused: bool) -> None:
    def report(error: Exception, outcome: str, exit_code: int) -> None:
        print(str(error), file=sys.stderr, flush=True)
        print(json.dumps({
            "schema": f"worktree-manager.project-release-{outcome}",
            "root": str(root), "generation": generation,
        }), flush=True)
        raise SystemExit(exit_code) from error

    publish(
        root, evidence, generation, reused=reused,
        on_refused=lambda error: report(error, "no-effect", 78),
        on_rollback=lambda error: report(error, "rolled-back", 79),
    )


def reconcile(root: Path, generation: str, project: str) -> None:
    from update_driver import core
    from worktree_manager import self_install, self_install_recovery
    from worktree_manager.runtime_identity import running_slot

    slot = running_slot()
    if slot is None or slot.parent != root / "versions" or slot.name != generation:
        raise ValueError("Manager recovery must run from the attempted publication slot")
    installer = self_install._runtime_installer()
    with installer._installation_custody() as custody:
        if custody is None:
            raise RuntimeError("Manager publication recovery requires live installation custody")
        request = core.status(custody.request_id, root=custody.root)
        spec = request.spec
        if (
            request.state != "running" or spec.backend not in {"engine", "manager"} or not spec.repair
            or spec.project != project or dict(spec.context).get("WORKTREE_MANAGER_ROOT") != str(root)
            or any(arg.split("=", 1)[0] in {"--auto", "--automatic-trigger", "--unattended"} for arg in spec.argv)
        ):
            raise RuntimeError("Manager publication recovery requires an explicit root-bound update")
        custody.assert_owned()
        if self_install_recovery.settle_pending_manager_publication(root, recover_generation=generation) is None:
            raise RuntimeError("Manager publisher left no attributable installation recovery journal")
    print(json.dumps({
        "schema": "worktree-manager.project-release-reconciled", "root": str(root), "generation": generation,
    }), flush=True)

def _stage_receipt(root: Path, slot: Path | None, reused: bool = False) -> None:
    completion = hashlib.sha256((slot / ".install-complete.json").read_bytes()).hexdigest() if slot else None
    print(json.dumps({
        "schema": "worktree-manager.project-release-stage", "root": str(root),
        "slot": str(slot) if slot else None, "completion": completion, "reused": reused,
    }), flush=True)


def stage(root: Path, evidence: Path) -> None:
    from worktree_manager import self_install, update_auth
    from worktree_manager.runtime_identity import running_slot
    from worktree_manager.self_install_payload import _copy_payload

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
            _stage_receipt(root, None)
            return
        payload, options = admitted
        verify_adoption(evidence, root)
        installer = self_install._runtime_installer()
        with ExitStack() as custody:
            if os.name == "nt" and os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1":
                if custody.enter_context(installer._installation_custody()) is None:
                    raise RuntimeError("Manager release construction requires live installation custody")
            ready = custody.enter_context(installer.candidate(
                payload, root, assemble=_copy_payload,
                wheel_inputs=options["_wheel_inputs"], local_packages=options["_local_packages"],
            ))
            python = installer.runtime.slot_python(root, ready.slot.name)
            if python is None:
                raise RuntimeError("Verified Manager release has no interpreter")
            verify_adoption(evidence, root)
            _stage_receipt(root, ready.slot, ready.reused)


if __name__ == "__main__":
    if len(sys.argv) in (5, 6) and sys.argv[1:2] == ["--publish"] and sys.argv[5:] in ([], ["--reused"]):
        _publish_command(
            Path(sys.argv[2]).resolve(strict=True), Path(sys.argv[3]), sys.argv[4], reused=sys.argv[5:] == ["--reused"],
        )
    elif len(sys.argv) == 5 and sys.argv[1] == "--reconcile":
        reconcile(Path(sys.argv[2]).resolve(strict=True), sys.argv[3], sys.argv[4])
    elif len(sys.argv) == 4 and sys.argv[3] == "--stage-only":
        stage(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]))
    else:
        raise SystemExit("Expected --stage-only, --publish, or --reconcile with their Manager inputs")
