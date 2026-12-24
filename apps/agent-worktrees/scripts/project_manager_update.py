"""Prepare with the project reader, then publish from the verified incoming Manager."""

from __future__ import annotations

import importlib.util
import hashlib
import inspect
import json
import os
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, cast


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
    project_attempt: str | None = None,
    record_settlement: Callable[[str], None] | None = None,
    begin_effects: Callable[[], None] | None = None,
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
            complete = self_install._complete_candidate
            parameters = inspect.signature(complete).parameters
            if project_attempt is not None and not {"project_attempt", "record_settlement", "begin_effects"} <= parameters.keys():
                raise RuntimeError("Incoming Manager lacks attempt-bound publication; refusing activation")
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

        options: dict[str, Any] = {"on_rollback": proof} if "on_rollback" in parameters else {}
        if project_attempt is not None:
            options.update(project_attempt=project_attempt, record_settlement=record_settlement, begin_effects=begin_effects)
        # Completion may already reconcile an earlier publication before its admission callback.
        try:
            result = complete(
                SimpleNamespace(slot=slot, reused=reused), payload, root,
                previous=self_install.current_version(root), was_current=not self_install.needs_install(version, root),
                before_publish=before_publish, after_activate=activate, transactional_activation=True, **options,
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


def _attempt_protocol() -> ModuleType:
    helper = Path(__file__).resolve().with_name("project_manager_attempt.py")
    if helper.is_symlink() or helper.resolve() != helper:
        raise ValueError("Manager publication attempt helper is indirect")
    spec = importlib.util.spec_from_file_location("project_manager_attempt", helper)
    if spec is None or spec.loader is None:
        raise RuntimeError("Manager publication attempt helper is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _attempt(root: Path, generation: str, token: str, *, start: bool) -> AbstractContextManager[Any]:
    from worktree_manager import self_install
    from worktree_manager.runtime_identity import running_slot

    slot = running_slot()
    if slot is None or slot.parent != root / "versions" or slot.name != generation:
        raise ValueError("Manager publication must run from the attempted slot")
    publication = self_install._runtime_installer().runtime._runtime_component("versioned_runtime_publication")
    protocol = _attempt_protocol()
    return cast(AbstractContextManager[Any], protocol.open_attempt(root, slot, token, publication, start=start))


def _publish_command(root: Path, evidence: Path, generation: str, *, reused: bool, token: str | None = None) -> None:
    if token is not None and evidence != root / ".installer-inputs/manager-project-release-stage/adoption.json":
        raise ValueError("Manager publication evidence is outside the attempted workspace")

    def report(error: Exception, outcome: str, exit_code: int) -> None:
        print(str(error), file=sys.stderr, flush=True)
        print(json.dumps({
            "schema": f"worktree-manager.project-release-{outcome}",
            "root": str(root), "generation": generation,
            **({"attempt": token} if token is not None else {}),
        }), flush=True)
        raise SystemExit(exit_code) from error

    with ExitStack() as owner:
        attempt = owner.enter_context(_attempt(root, generation, token, start=True)) if token is not None else None

        def refused(error: Exception) -> None:
            if attempt is not None:
                attempt.settle("no-effect")
            report(error, "no-effect", 78)

        try:
            publish(
                root, evidence, generation, reused=reused, on_refused=refused,
                on_rollback=lambda error: report(error, "rolled-back", 79),
                project_attempt=token, record_settlement=attempt.settle if attempt is not None else None,
                begin_effects=attempt.begin_effects if attempt is not None else None,
            )
        except Exception as error:
            if attempt is not None and attempt.settlement() == "no-effect":
                report(error, "no-effect", 78)
            raise
        if attempt is not None and attempt.settlement() != "published":
            raise RuntimeError("Manager publisher left no durable success receipt")


def reconcile(root: Path, generation: str, project: str, token: str) -> None:
    from update_driver import core
    from worktree_manager import self_install, self_install_recovery
    installer = self_install._runtime_installer()
    with installer._installation_custody() as custody:
        if custody is None:
            raise RuntimeError("Manager publication recovery requires live installation custody")
        def reassert() -> None:
            request = core.status(custody.request_id, root=custody.root)
            spec = request.spec
            if (
                request.state != "running" or spec.backend not in {"engine", "manager"} or not spec.repair
                or spec.project != project or dict(spec.context).get("WORKTREE_MANAGER_ROOT") != str(root)
                or any(arg.split("=", 1)[0] in {"--auto", "--automatic-trigger", "--unattended"} for arg in spec.argv)
            ):
                raise RuntimeError("Manager publication recovery requires an explicit root-bound update")
            custody.assert_owned()

        def verify_target() -> None:
            reassert()
            importlib.import_module("update_entry").validate_manager_provider(root)

        verify_target()
        with _attempt(root, generation, token, start=False) as attempt:
            outcome = attempt.settlement()
            if outcome != "no-effect":
                recovered = self_install_recovery.settle_pending_manager_publication(
                    root, recover_generation=generation, project_attempt=token, record_settlement=attempt.settle,
                    settlement_known=outcome is not None, authorize_cold_takeover=verify_target,
                )
                if recovered is None and outcome is None and not attempt.effects_possible():
                    attempt.settle("no-effect")
            if attempt.settlement() is None:
                raise RuntimeError("Manager publisher left no attributable installation recovery journal")
    print(json.dumps({
        "schema": "worktree-manager.project-release-reconciled", "root": str(root), "generation": generation,
        "attempt": token,
    }), flush=True)


def _stage_receipt(root: Path, slot: Path | None, reused: bool = False) -> None:
    completion = hashlib.sha256((slot / ".install-complete.json").read_bytes()).hexdigest() if slot else None
    print(json.dumps({
        "schema": "worktree-manager.project-release-stage", "root": str(root),
        "slot": str(slot) if slot else None, "completion": completion, "reused": reused,
    }), flush=True)


def stage(root: Path, evidence: Path, begin_construction: Callable[[], None]) -> None:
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
            begin_construction()
            ready = custody.enter_context(installer.candidate(
                payload, root, assemble=_copy_payload,
                wheel_inputs=options["_wheel_inputs"], local_packages=options["_local_packages"],
            ))
            python = installer.runtime.slot_python(root, ready.slot.name)
            if python is None:
                raise RuntimeError("Verified Manager release has no interpreter")
            verify_adoption(evidence, root)
            _stage_receipt(root, ready.slot, ready.reused)


def _stage_command(root: Path, evidence: Path) -> None:
    from worktree_manager import self_install

    publication = self_install._runtime_installer().runtime._runtime_component("versioned_runtime_publication")
    token = os.environ.get("WORKTREE_MANAGER_STAGE_ATTEMPT", "")
    with _attempt_protocol().open_staging(root, evidence, token, publication) as begin:
        stage(root, evidence, begin)


if __name__ == "__main__":
    if len(sys.argv) in (6, 7) and sys.argv[1] == "--publish" and sys.argv[6:] in ([], ["--reused"]):
        _publish_command(
            Path(sys.argv[2]).resolve(strict=True), Path(sys.argv[3]), sys.argv[4],
            token=sys.argv[5], reused=sys.argv[6:] == ["--reused"],
        )
    elif len(sys.argv) == 6 and sys.argv[1] == "--reconcile":
        reconcile(Path(sys.argv[2]).resolve(strict=True), sys.argv[3], sys.argv[4], sys.argv[5])
    elif len(sys.argv) == 4 and sys.argv[3] == "--stage-only":
        _stage_command(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]))
    else:
        raise SystemExit("Expected --stage-only, --publish, or --reconcile with their Manager inputs")
