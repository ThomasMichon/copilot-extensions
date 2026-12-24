"""Complete adopted recovery under the constructed Manager's own interpreter."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

def _effective_registrations(
    registry: Path, advisory: str, *, manager_command: object,
) -> list[str]:
    result = []
    canonical_manager_card = registry / "worktree-manager.json"
    for path in sorted(registry.glob("*.json")):
        canonical = path == canonical_manager_card
        if canonical or advisory == "application":
            ignore_unknown_card = canonical
            try:
                if (
                    not stat.S_ISREG(path.lstat().st_mode)
                    or path.is_symlink() or path.resolve() != path.absolute()
                ):
                    if ignore_unknown_card:
                        continue
                else:
                    document = json.loads(path.read_bytes())
                    provider = document.get("provider") if isinstance(document, dict) else None
                    if canonical and (not isinstance(provider, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", provider)):
                        continue
                    if advisory == "legacy-alias":
                        resident = document.get("resident_picker") if isinstance(document, dict) else None
                        session = resident.get("session") if isinstance(resident, dict) else None
                        if (
                            provider == "worktree-manager" and isinstance(document, dict)
                            and type(document.get("schema_version")) is int and document["schema_version"] == 1
                            and document.get("minimum_version") == "0.1.0-dev21"
                            and isinstance(manager_command, list) and len(manager_command) == 1
                            and document.get("command") == manager_command
                            and isinstance(document.get("provider_root"), str) and Path(document["provider_root"]).is_absolute()
                            and isinstance(resident, dict) and type(resident.get("version")) is int
                            and resident["version"] == 1 and resident.get("command") == [*manager_command, "--resident-picker"]
                            and isinstance(session, dict) and type(session.get("version")) is int and session["version"] == 1
                            and isinstance(session.get("root"), str)
                            and Path(session["root"]) == Path(document["provider_root"])
                        ):
                            continue
                    elif provider == "worktree-manager":
                        continue
            except (OSError, RuntimeError, ValueError):
                if ignore_unknown_card:
                    continue
        result.append(path.name)
    return result


def verify_adoption(path: Path, root: Path) -> None:
    evidence = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(evidence, dict)
        or evidence.get("schema") != "copilot-extensions.manager-adoption"
        or type(evidence.get("version")) is not int or evidence["version"] not in (1, 2)
        or evidence.get("root") != str(root)
    ):
        raise RuntimeError("Recovery adoption does not identify this Manager root")
    registry = Path(evidence["registry"])
    if registry.is_symlink() or registry.resolve() != registry.absolute():
        raise RuntimeError("Manager provider registry became indirect")
    advisory = evidence.get("advisory_cards")
    if evidence["version"] == 2:
        if advisory not in ("canonical", "application", "legacy-alias"):
            raise RuntimeError("Manager recovery has invalid advisory registration evidence")
        observed_registrations = _effective_registrations(
            registry, advisory, manager_command=evidence.get("manager_command"),
        )
        expected_registrations = evidence["effective_registrations"]
    else:
        observed_registrations = sorted(item.name for item in registry.glob("*.json"))
        expected_registrations = evidence["registrations"]
    if observed_registrations != expected_registrations:
        raise RuntimeError("Manager provider registrations changed before publication")
    for name, expected in evidence["evidence"]:
        item = Path(name)
        if item.is_symlink() or item.resolve() != item.absolute():
            raise RuntimeError(f"Manager adoption path became indirect: {item}")
        try:
            if not stat.S_ISREG(item.lstat().st_mode):
                raise RuntimeError(f"Manager adoption path is not a regular file: {item}")
            data = item.read_bytes()
        except FileNotFoundError:
            data = None
        observed = hashlib.sha256(data).hexdigest() if data is not None else None
        if observed != expected:
            raise RuntimeError(f"Manager adoption changed before publication: {item}")


def adoption_publication_verifier(
    evidence: Path, root: Path, slot: Path, *, verifier: Callable[[Path, Path], None] = verify_adoption,
) -> Callable[[], dict[Path, bytes | None]]:
    from .runtime_identity import is_application_slot
    from .self_install import _runtime_installer

    _runtime_installer()
    from update_entry import validate_manager_ownership

    verifier(evidence, root)
    application = slot if is_application_slot(slot) else None
    payload = slot / "payload"
    prior = validate_manager_ownership(root, payload, prepared_application=application)

    def verify() -> dict[Path, bytes | None]:
        verifier(evidence, root)
        return validate_manager_ownership(root, payload, expected=prior, prepared_application=application)

    return verify


def main(argv: list[str] | None = None) -> int:
    from . import mux_daemon_cutover, self_install
    from .runtime_identity import running_slot

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--reused", action="store_true")
    args = parser.parse_args(argv)
    slot = running_slot()
    root = args.root.resolve()
    if slot is None or slot.parent != root / "versions" or not (slot / ".runtime-bootstrap").is_dir():
        raise RuntimeError("Adopted activation must execute from its constructed Manager slot")
    before_publish = adoption_publication_verifier(args.evidence, root, slot)

    def cutover(target: Path) -> None:
        result = mux_daemon_cutover.activate_after_update(root=root, slot=target, version=target.name)
        detail = result.get("result")
        if result.get("action") in ("error", "refused") or isinstance(detail, dict) and detail.get("ok") is False:
            raise RuntimeError(f"Adopted Manager cutover failed: {result}")

    payload = slot / "payload"
    previous = self_install.current_version(root)
    version = self_install.payload_version(payload)
    if version is None:
        raise RuntimeError("Constructed Manager has no package version")
    result = self_install._complete_candidate(
        SimpleNamespace(slot=slot, reused=args.reused), payload, root,
        previous=previous, was_current=not self_install.needs_install(version, root),
        before_publish=before_publish,
        after_activate=cutover, transactional_activation=True,
    )
    print(json.dumps({"status": result.action, "slot": result.slot, "version": result.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
