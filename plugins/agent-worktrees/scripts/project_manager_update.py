"""Prepare with the project reader, then publish from the verified incoming Manager."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import subprocess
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


def publish(root: Path, evidence: Path, generation: str, *, reused: bool) -> None:
    from worktree_manager import runtime_recovery, self_install
    from worktree_manager.runtime_identity import running_slot

    slot = running_slot()
    if slot is None or slot.parent != root / "versions" or slot.name != generation:
        raise ValueError("Manager publication must run from the verified incoming slot")
    verify_adoption = _adoption_verifier(Path(__file__).resolve().with_name("project-manager-release"))
    verify_adoption(evidence, root)
    admission = getattr(runtime_recovery, "adoption_publication_verifier", None)
    before_publish = (
        admission(evidence, root, slot, verifier=verify_adoption)
        if admission is not None else lambda: verify_adoption(evidence, root)
    )
    payload = slot / "payload"
    version = self_install.payload_version(payload)
    if version is None:
        raise ValueError("Verified Manager release has no package version")
    installer = self_install._runtime_installer()

    def activate(selected: Path) -> None:
        outcome = installer._activate_after_bootstrap_update(root, selected, start_if_missing=True)
        if outcome.get("action") in ("error", "refused") or outcome.get("result", {}).get("ok") is False:
            raise RuntimeError(f"Manager cutover failed: {outcome}")

    result = self_install._complete_candidate(
        SimpleNamespace(slot=slot, reused=reused), payload, root,
        previous=self_install.current_version(root), was_current=not self_install.needs_install(version, root),
        before_publish=before_publish,
        after_activate=activate, transactional_activation=True,
    )
    if result.action not in {"installed", "already-current"}:
        raise RuntimeError(result.reason or "Manager did not publish the verified release")


def _stage_receipt(root: Path, slot: Path | None, reused: bool = False) -> None:
    completion = hashlib.sha256((slot / ".install-complete.json").read_bytes()).hexdigest() if slot else None
    print(json.dumps({
        "schema": "worktree-manager.project-release-stage", "root": str(root),
        "slot": str(slot) if slot else None, "completion": completion, "reused": reused,
    }), flush=True)


def install(root: Path, evidence: Path, *, stage_only: bool = False) -> None:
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
            if stage_only:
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
            if stage_only:
                _stage_receipt(root, ready.slot, ready.reused)
                return
            native = installer.engine._native_retained_path
            command = [
                native(python), "-I", "-S", "-B", "-X", "utf8",
                native(ready.slot / ".runtime-bootstrap" / "runtime_launcher.py"),
                native(Path(__file__).resolve()), "--publish", str(root), str(evidence), ready.slot.name,
            ]
            if ready.reused:
                command.append("--reused")
            with subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", cwd=Path(python.anchor) if os.name == "nt" else root,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
                **installer._installation_child_options(),
            ) as process:
                try:
                    stdout, stderr = process.communicate()
                except BaseException:
                    # The child may already be publishing. Repeated cancellation must not release its leases.
                    while True:
                        try:
                            process.communicate()
                            break
                        except (KeyboardInterrupt, SystemExit):
                            continue
                    raise
            if stdout:
                print(stdout, end="", flush=True)
            if stderr:
                print(stderr, end="", file=sys.stderr, flush=True)
            if process.returncode:
                raise RuntimeError(f"Incoming Manager did not publish the verified release (exit {process.returncode})")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--publish"]:
        publish(Path(sys.argv[2]).resolve(strict=True), Path(sys.argv[3]), sys.argv[4], reused=sys.argv[5:] == ["--reused"])
    else:
        install(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]), stage_only=sys.argv[3:] == ["--stage-only"])
