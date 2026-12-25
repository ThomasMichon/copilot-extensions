"""Update-only recovery of an already-adopted standalone Worktree Manager."""

from __future__ import annotations

import ast
import hashlib
from importlib import import_module
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, replace
from contextlib import ExitStack
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from agent_procutil import SyncProcessLaunchError, no_window_kwargs
from agent_procutil.owned_process import OwnedCleanupError

from . import control_plane_providers as providers, manager_launch_cli, output, update_events
from .manager_release_custody import (
    PublicationAttempt, RecoveryPublicationUnconfirmed as RecoveryPublicationUnconfirmed,
    RecoveryRefused as RecoveryRefused, StageWorkspace,
    await_durable_publication as _await_durable_publication, explicit_publication_retry,
    has_retained_publication, publication_receipt, reconcile_previous_publication, release_staging_workspace,
    settle_failed_staging,
)
from .manager_launcher_ownership import _OWNED_STUBS as _OWNED_STUBS
from .manager_launcher_ownership import (
    owns_current_application_launcher,
    owns_historical_application_launcher,
    owns_launcher,
)

try:
    tomllib = import_module("tomllib")
except ModuleNotFoundError:
    tomllib = import_module("tomli")


class RecoveryTimeout(RecoveryRefused):
    """An owned child timed out after verified process-tree cleanup."""


_CLEAN_PUBLICATION_FAILURES = {78: "no-effect", 79: "rolled-back"}


def _ordinary(path: Path, *, directory: bool = False) -> None:
    if path.is_symlink() or path.resolve() != path.absolute():
        raise RecoveryRefused(f"Manager ownership path is indirect: {path}")
    if not (path.is_dir() if directory else path.is_file()):
        raise RecoveryRefused(f"Manager ownership path is missing: {path}")


def _read(path: Path) -> bytes | None:
    if path.is_symlink() or path.resolve() != path.absolute():
        raise RecoveryRefused(f"Manager ownership path is indirect: {path}")
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise RecoveryRefused(f"Manager ownership path is not a regular file: {path}")
        value = path.read_bytes()
    except FileNotFoundError:
        return None
    _ordinary(path)
    return value


def _digest(path: Path) -> str | None:
    value = _read(path)
    return hashlib.sha256(value).hexdigest() if value is not None else None


def _project_release_scripts() -> Path:
    scripts = Path(__file__).resolve().parent / "_runtime_assets/scripts"
    if not scripts.is_relative_to(Path(sys.prefix).resolve()):
        raise RecoveryRefused("Project release preparation requires the installed Worktrees package")
    return scripts


def _publisher_invocation(
    root: Path, version: str, completion: str, entry: Path, runtime: ModuleType,
) -> list[str]:
    from .runtime_candidate import _native

    slot = _slot(root, version.encode())
    if slot is None or not runtime.is_complete(root, version) or _digest(slot / ".install-complete.json") != completion:
        raise RecoveryRefused("Prepared Manager release changed before publication")
    python = runtime.slot_python(root, version)
    if python is None:
        raise RecoveryRefused("Prepared Manager release has no interpreter")
    launcher = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    for path in (python, launcher, entry):
        _ordinary(path)
    return [str(_native(python)), "-I", "-S", "-B", "-X", "utf8", str(_native(launcher)), str(_native(entry))]


def _reconcile_prior_release(root: Path, project: str, inputs: Path, env: dict[str, str]) -> None:
    runtime = _runtime_api()
    publication = runtime._runtime_component("versioned_runtime_publication")
    entry = _project_release_scripts() / "project_manager_update.py"
    _ordinary(inputs, directory=True)

    def authorize() -> None:
        if not explicit_publication_retry(root, project, env):
            raise RecoveryRefused("Manager staging requires an explicit update to reconcile retained publication")

    def reconcile(attempt: PublicationAttempt) -> None:
        with runtime.retention_lease(root, attempt.generation):
            command = [*_publisher_invocation(root, attempt.generation, attempt.completion, entry, runtime),
                       "--reconcile", str(root), attempt.generation, project, attempt.token]
            result = _await_durable_publication(command, cwd=Path(root.anchor) if os.name == "nt" else root, env=env, timeout=1800)
        if not publication_receipt(result, root, attempt.generation, "reconciled", exit_code=0, token=attempt.token):
            raise RecoveryPublicationUnconfirmed("Manager publication recovery was not confirmed; staging remains fenced")

    reconcile_previous_publication(inputs, publication, reconcile, authorize)


def prepare_project_manager_release(command: tuple[str, ...], project: str) -> None:
    """Prepare Main before handing the suite update to a retained, incompatible reader."""
    from update_driver import participant_environment

    witness = participant_environment()
    if not project or not witness:
        return
    adoption = adopted_manager()
    if adoption is None or tuple(command) != adoption.command:
        return
    inputs = adoption.root / ".installer-inputs"
    if has_retained_publication(inputs):
        _reconcile_prior_release(adoption.root, project, inputs, {
            **os.environ, **witness, "WORKTREE_MANAGER_ROOT": str(adoption.root),
        })
        adoption = adopted_manager(expected_root=adoption.root)
        if adoption is None or tuple(command) != adoption.command:
            raise RecoveryRefused("Selected Manager changed during publication recovery")
    slot = _slot(adoption.root, _read(adoption.root / "current-version"))
    if slot is None or (slot / "application.json").exists():
        return
    helper = Path("libs/versioned-runtime/standalone_build.py")
    incumbent = _read(slot / "payload/scripts/runtime-input-provider" / helper)
    if incumbent is None:
        return
    scripts = _project_release_scripts()
    reader = scripts / "project-manager-release"
    trusted = _read(reader / helper)
    if trusted is None:
        raise RecoveryRefused("Worktrees has no packaged Manager release reader")
    if trusted == incumbent:
        return
    adoption = adoption.with_source()
    if adoption.ref != "main":
        return
    config = _read(adoption.root / "config.toml")
    if config and tomllib.loads(config.decode("utf-8")).get("runtime_source", {}).get("channel", "marketplace") != "marketplace":
        return
    runtime = _runtime_api()
    entry = scripts / "project_manager_update.py"
    _ordinary(entry)
    inputs.mkdir(exist_ok=True)
    _ordinary(inputs, directory=True)
    publication = runtime._runtime_component("versioned_runtime_publication")
    with release_staging_workspace(inputs, runtime.retention_lease(adoption.root, slot.name), publication) as stage:
        adoption.verify()
        evidence = stage.path / "adoption.json"
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        _ordinary(python)
        environment = {
            **os.environ, **witness, "WORKTREE_MANAGER_ROOT": str(adoption.root),
            "WORKTREE_MANAGER_ENGINE_ARGV": json.dumps(manager_launch_cli._agent_worktrees_launch_command(None)),
        }
        _prepare_project_adoption_evidence(
            adoption, evidence, python=python, env=environment, verifier=reader / "runtime_recovery.py",
        )
        _stage_and_publish_release(adoption, entry, evidence, python, environment, runtime, stage=stage)


def _stage_and_publish_release(
    adoption: Adoption, entry: Path, evidence: Path, python: Path, environment: dict[str, str],
    runtime: ModuleType, *, stage: StageWorkspace | None = None,
) -> None:
    from agent_procutil.owned_process import run_caller_owned
    from .runtime_candidate import _native

    root = adoption.root
    cwd = Path(python.anchor) if os.name == "nt" else Path.cwd()
    def stage_settled() -> None:
        if stage is not None:
            stage.mark("stage-settled")
    try:
        if stage is not None:
            environment = stage.start_staging(environment)
        result = run_caller_owned(
            [str(_native(python)), "-I", "-B", str(_native(entry)), str(root), str(evidence), "--stage-only"],
            cwd=cwd, env=environment, timeout=1800, on_settled=stage_settled,
            max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20,
        )
    except OwnedCleanupError as error:
        settle_failed_staging(error)
        stage_settled()
        raise RecoveryRefused("Manager release preparation failed before publication; staging cleanup confirmed") from error
    except subprocess.TimeoutExpired as error:
        raise RecoveryTimeout("Manager release preparation timed out before publication") from error
    if result.returncode:
        detail = update_events.bounded((result.stdout or "") + (result.stderr or ""), 1600, tail=True)
        raise RecoveryRefused(f"Manager release preparation failed (exit {result.returncode}): {detail}")
    try:
        lines = (result.stdout or "").splitlines()
        receipt = json.loads(lines[-1]) if lines and len(lines[-1]) <= 65536 else None
    except ValueError as error:
        raise RecoveryRefused("Manager release preparation returned invalid evidence") from error
    if (
        not isinstance(receipt, dict) or set(receipt) != {"schema", "root", "slot", "completion", "reused"}
        or receipt["schema"] != "worktree-manager.project-release-stage" or receipt["root"] != str(root)
        or type(receipt["reused"]) is not bool
    ):
        raise RecoveryRefused("Manager release preparation returned invalid evidence")
    if receipt["slot"] is None and receipt["completion"] is None and not receipt["reused"]:
        return
    if not isinstance(receipt["slot"], str) or not isinstance(receipt["completion"], str):
        raise RecoveryRefused("Manager release preparation returned no attributable slot")
    slot = Path(receipt["slot"])
    if slot.parent != root / "versions" or _slot(root, slot.name.encode()) != slot:
        raise RecoveryRefused("Manager release preparation returned a foreign slot")
    _ordinary(slot, directory=True)
    with runtime.retention_lease(root, slot.name):
        if stage is None:
            raise RecoveryRefused("Prepared Manager release has no durable staging owner")
        # Verify the candidate before marking a workspace potentially effectful.
        invocation = _publisher_invocation(root, slot.name, receipt["completion"], entry, runtime)
        adoption.verify()
        attempt = stage.begin_publication(slot.name, receipt["completion"])
        command = [*invocation, "--publish", str(root), str(evidence), slot.name, attempt.token]
        if receipt["reused"]:
            command.append("--reused")
        def no_effect(result: subprocess.CompletedProcess[str]) -> bool:
            clean = _CLEAN_PUBLICATION_FAILURES.get(result.returncode)
            return clean is not None and publication_receipt(
                result, root, slot.name, clean, exit_code=result.returncode, token=attempt.token,
            )

        published = _await_durable_publication(
            command, cwd=cwd, env=environment, timeout=1800, on_settled=lambda: stage.mark("settled"), no_effect=no_effect,
        )
        if published.returncode:
            detail = update_events.bounded((published.stdout or "") + (published.stderr or ""), 1600, tail=True)
            if no_effect(published):
                if published.returncode == 79:
                    raise RecoveryRefused(f"Manager release publication rolled back: {detail}")
                raise RecoveryRefused(f"Manager release publication refused before activation: {detail}")
            raise RecoveryPublicationUnconfirmed(
                f"Manager release publication could not be confirmed (exit {published.returncode}): {detail}",
            )


def _prepare_project_adoption_evidence(
    adoption: Adoption, evidence: Path, *, python: Path, env: dict[str, str], verifier: Path | None = None,
) -> None:
    _write_adoption_evidence(adoption, evidence, advisory_supported=True)
    if not adoption.advisory_cards:
        return
    if verifier is not None and _read(verifier) is not None:
        return
    verify = (
        "import sys;from pathlib import Path;"
        "from worktree_manager.runtime_recovery import verify_adoption;"
        "verify_adoption(Path(sys.argv[1]),Path(sys.argv[2]))"
    )
    probe = _run(
        [str(python), "-I", "-B", "-c", verify, str(evidence), str(adoption.root)],
        cwd=adoption.root, env=env, timeout=30,
    )
    if probe.returncode == 0:
        return
    strict = _strict_adoption_evidence(adoption)
    if strict is None:
        raise RecoveryRefused("Selected Manager reader cannot verify advisory registration evidence")
    _write_adoption_evidence(strict, evidence, advisory_supported=False)


def _strict_adoption_evidence(adoption: Adoption) -> Adoption | None:
    entries = tuple(sorted(adoption.registry.glob("*.json")))
    if len(entries) != 1:
        return None
    card = entries[0]
    evidence = adoption.evidence
    if adoption.advisory_cards == "legacy-alias":
        if adoption.registrations != (card.name,) or not any(
            path == card and digest is not None for path, digest in evidence
        ):
            return None
    elif adoption.advisory_cards == "canonical" and card == adoption.registry / "worktree-manager.json":
        adoption.verify()
        body = _read(card)
        if body is None:
            return None
        try:
            document = json.loads(body)
            manifest = providers._parse_control_plane_provider_manifest(
                document, source_path=str(card), selected_root=adoption.root,
            )
        except (TypeError, ValueError, RecursionError):
            return None
        if not (
            manifest.provider == "worktree-manager"
            and type(document.get("schema_version")) is int
            and document.get("minimum_version") == providers._MANAGER_VERSION_FLOOR
            and _is_generated_legacy_card(manifest, adoption.root, adoption.command)
        ):
            return None
        evidence = (*evidence, (card, hashlib.sha256(body).hexdigest()))
    else:
        return None
    strict = replace(adoption, advisory_cards="", registrations=(card.name,), evidence=evidence)
    strict.verify()
    return strict


def _negotiate_source_recovery(
    adoption: Adoption, entry: Path, snapshot: Path, python: str, env: dict[str, str],
) -> Adoption:
    def supports(advisory: bool) -> bool:
        options = ("--advisory-evidence",) if advisory else ()
        protocol = _run([
            python, "-I", "-S", "-B", "-X", "utf8", str(entry), "--describe-recovery", *options,
        ], cwd=snapshot, env=env, timeout=30)
        try:
            descriptor = json.loads(protocol.stdout)
        except ValueError:
            return False
        expected = {
            "schema": "copilot-extensions.manager-recovery-entry",
            "version": 1, "provider": "worktree-manager",
        }
        if advisory:
            expected["advisory_evidence"] = 1
        return bool(
            not protocol.returncode and isinstance(descriptor, dict)
            and all(type(descriptor.get(key)) is type(value) for key, value in expected.items())
            and descriptor == expected
        )

    if supports(bool(adoption.advisory_cards)):
        return adoption
    strict = _strict_adoption_evidence(adoption)
    if strict is not None and supports(False):
        return strict
    raise RecoveryRefused("Selected Manager source has an incompatible recovery protocol")


def _write_adoption_evidence(
    adoption: Adoption, evidence: Path, *, advisory_supported: bool,
) -> None:
    if adoption.advisory_cards and not advisory_supported:
        raise RecoveryRefused("Selected Manager reader cannot verify advisory registration evidence")
    document = {
        "schema": "copilot-extensions.manager-adoption", "version": 2 if adoption.advisory_cards else 1,
        "root": str(adoption.root), "evidence": [[str(path), digest] for path, digest in adoption.evidence],
        "registry": str(adoption.registry), "registrations": list(adoption.registrations),
    }
    if adoption.advisory_cards:
        document["advisory_cards"] = adoption.advisory_cards
        document["effective_registrations"] = list(adoption.registrations)
        if adoption.advisory_cards == "legacy-alias":
            document["manager_command"] = list(adoption.command)
    evidence.write_text(json.dumps(document), encoding="utf-8")


def _slot(root: Path, selection: bytes | None) -> Path | None:
    if selection is None:
        return None
    version = selection.decode("utf-8").strip()
    if not version:
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version) or version.endswith("."):
        raise RecoveryRefused("Manager selection is not an ordinary slot name")
    slot = root / "versions" / version
    if not slot.is_dir():
        return None
    _ordinary(slot, directory=True)
    return slot


@dataclass(frozen=True)
class Adoption:
    root: Path
    command: tuple[str, ...]
    evidence: tuple[tuple[Path, str | None], ...]
    registry: Path
    registrations: tuple[str, ...]
    minimum_version: tuple[int, int, int, int]
    repo: str = ""
    ref: str = ""
    advisory_cards: str = ""

    def selected_application(self, slot: Path) -> bool:
        return any(path == slot / "application.json" for path, _ in self.evidence)

    def verify(self) -> None:
        if self.advisory_cards:
            selected, entries = _registration(self.registry, root=self.root, advisory_cards=self.advisory_cards)
            if (
                selected is None or selected.command != self.command or selected.provider != "worktree-manager"
                or Path(selected.provider_root) != self.root
            ):
                raise RecoveryRefused("Manager provider selection changed during recovery")
        else:
            entries = tuple(sorted(self.registry.glob("*.json")))
        if tuple(path.name for path in entries) != self.registrations:
            raise RecoveryRefused("Manager provider registrations changed during recovery")
        for path, digest in self.evidence:
            if _digest(path) != digest:
                raise RecoveryRefused(f"Manager adoption/source changed during recovery: {path}")

    def with_source(self) -> Adoption:
        self.verify()
        repo, ref, evidence = _source(self.root, _slot(self.root, _read(self.root / "current-version")))
        snapshots = dict(self.evidence)
        for path, digest in evidence:
            if path in snapshots and snapshots[path] != digest:
                raise RecoveryRefused(f"Manager source changed during recovery: {path}")
            snapshots[path] = digest
        selected = Adoption(
            self.root, self.command, tuple(snapshots.items()),
            self.registry, self.registrations, self.minimum_version, repo, ref,
            self.advisory_cards,
        )
        selected.verify()
        return selected


@dataclass(frozen=True)
class ControllerSelection:
    registry: Path
    selected: providers._ControlPlaneProviderManifest | None
    registrations: tuple[Path, ...]
    adoption: Adoption | None

    def verify(self) -> None:
        advisory_cards = self.adoption.advisory_cards if self.adoption is not None else ""
        selected, registrations = _registration(self.registry, advisory_cards=advisory_cards)
        if selected != self.selected or registrations != self.registrations:
            raise RecoveryRefused("Manager provider selection changed during integration")
        if self.adoption is not None:
            self.adoption.verify()


def _package(
    slot: Path, *, include_source: bool = False,
) -> tuple[bytes | None, list[tuple[Path, str | None]]]:
    payload = slot / "payload" if (slot / "payload").is_dir() else slot
    project_path = payload / "pyproject.toml"
    project_bytes = _read(project_path)
    if project_bytes is None:
        raise RecoveryRefused("Registered Manager slot has no package metadata")
    project = tomllib.loads(project_bytes.decode("utf-8"))
    name = project.get("project", {}).get("name", "")
    normalized = re.sub(r"[-_.]+", "-", name).lower() if isinstance(name, str) else ""
    if normalized == "uv-application-copilot-extensions-worktree-manager":
        from .manager_application_identity import inspect_application

        try:
            return inspect_application(payload, project_bytes, _read)
        except (OSError, AttributeError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
            raise RecoveryRefused(f"Registered Manager application identity is invalid: {error}") from error
    if normalized != "copilot-extensions-worktree-manager":
        raise RecoveryRefused("Registered Manager slot belongs to another package")
    evidence: list[tuple[Path, str | None]] = [
        (project_path, hashlib.sha256(project_bytes).hexdigest()),
    ]
    source_bytes = None
    if include_source:
        source = payload / "src" / "worktree_manager" / "source_config.py"
        source_bytes = _read(source)
        if source_bytes is not None:
            evidence.append((source, hashlib.sha256(source_bytes).hexdigest()))
    return source_bytes, evidence


def _source(root: Path, slot: Path | None) -> tuple[str, str, list[tuple[Path, str | None]]]:
    config = root / "config.toml"
    data = _read(config)
    document = tomllib.loads(data.decode("utf-8")) if data is not None else {}
    explicit = document.get("source", {})
    if not isinstance(explicit, dict):
        raise RecoveryRefused("Manager source configuration is not a table")
    defaults: dict[str, str] = {}
    evidence = [(config, hashlib.sha256(data).hexdigest() if data is not None else None)]
    if slot is not None:
        source_bytes, package_evidence = _package(slot, include_source=True)
        if source_bytes is None:
            raise RecoveryRefused("Registered Manager has no attributable source defaults")
        evidence += package_evidence
        # Read the installed Manager's own literal defaults; never execute its
        # unconstructed application or substitute the updater's marketplace.
        for node in ast.parse(source_bytes.decode("utf-8")).body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("DEFAULT_REPO", "DEFAULT_REF"):
                        if isinstance(node.value.value, str):
                            defaults[target.id] = node.value.value
    values = []
    for field, key in (("repo", "DEFAULT_REPO"), ("ref", "DEFAULT_REF")):
        value = explicit[field] if field in explicit else defaults.get(key)
        if not isinstance(value, str) or not value.strip() or value.startswith("-") or "\n" in value:
            raise RecoveryRefused(f"Selected Manager source has no attributable {field}")
        values.append(value)
    repo, ref = values
    if not re.match(r"^[^/\\:]+:", repo) and not Path(repo).is_absolute():
        raise RecoveryRefused("Relative Manager source requires an explicit absolute source selection")
    return repo, ref, evidence


def _is_generated_legacy_card(
    manifest: providers._ControlPlaneProviderManifest, root: Path, command: tuple[str, ...],
) -> bool:
    return (
        not manifest.layout_bound and root.is_absolute()
        and len(command) == 1 and manifest.command == command
        and manifest.minimum_version_text == providers._MANAGER_VERSION_FLOOR
        and Path(manifest.provider_root) == root
        and manifest.resident_picker_command == (*command, "--resident-picker")
        and Path(manifest.resident_picker_session_root) == root
    )


def _registration(
    directory: Path, *, root: Path | None = None, advisory_cards: str = "",
) -> tuple[providers._ControlPlaneProviderManifest | None, tuple[Path, ...]]:
    if directory.is_symlink() or directory.resolve() != directory.absolute():
        raise RecoveryRefused("Manager provider registry is indirect")
    if directory.exists():
        _ordinary(directory, directory=True)
    manifests: dict[str, providers._ControlPlaneProviderManifest] = {}
    entries = tuple(sorted(directory.glob("*.json")))
    advisory: set[Path] = set()
    app_layout = providers._application_layout_selected()
    cell_uses_layout = providers._cell_manager_uses_layout()
    root = root if root is not None else providers._registered_manager_root()
    card = directory / "worktree-manager.json"
    canonical_uses_published_schema = False
    unknown_card = False

    def layout_manager(path: Path) -> providers._ControlPlaneProviderManifest:
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
        floor = providers._MANAGER_VERSION_FLOOR
        minimum = providers._parse_comparable_version(floor)
        assert minimum is not None
        return providers._ControlPlaneProviderManifest(
            provider="worktree-manager", command=(str(home / ".local" / "bin" / primary),),
            minimum_version=minimum, minimum_version_text=floor, provider_root=str(root),
            source_path=str(path), layout_bound=True,
        )

    for path in entries:
        try:
            data = _read(path)
            if data is None and path != card:
                raise RecoveryRefused(f"Manager provider registration disappeared: {path}")
            document = json.loads(data) if data is not None else None
        except (OSError, ValueError, RecursionError, RecoveryRefused) as error:
            if path != card:
                raise RecoveryRefused(f"Invalid control-plane registration: {path}") from error
            document = None
        if path == card and isinstance(document, dict):
            canonical_uses_published_schema = (
                type(document.get("schema_version")) is int
                and document.get("minimum_version") == providers._MANAGER_VERSION_FLOOR
            )
        declared = document.get("provider") if isinstance(document, dict) else None
        if not isinstance(declared, str) or not providers._CONTROL_PLANE_PROVIDER_TOKEN_RE.fullmatch(declared):
            declared = None
        if path == card and declared is None:
            unknown_card = True
            advisory.add(card)
            continue
        layout_bound = declared == "worktree-manager" and (
            app_layout or path == card and advisory_cards in ("canonical", "application")
        )
        if not layout_bound:
            try:
                manifest = providers._parse_control_plane_provider_manifest(
                    document, source_path=str(path), selected_root=root,
                )
            except (TypeError, ValueError) as error:
                if path != card or declared != "worktree-manager":
                    raise RecoveryRefused(f"Invalid control-plane registration: {path}") from error
                layout_bound = True
            else:
                incumbent = manifests.get(manifest.provider)
                if incumbent is not None:
                    prior_is_canonical = Path(incumbent.source_path) == card
                    canonical, alias = (incumbent, manifest) if prior_is_canonical else (manifest, incumbent)
                    if (
                        manifest.provider != "worktree-manager" or prior_is_canonical == (path == card)
                        or alias.layout_bound or not canonical_uses_published_schema
                        or not providers._is_generated_manager_card(canonical)
                    ):
                        raise RecoveryRefused(f"Duplicate control-plane registration: {manifest.provider}")
                    advisory.add(card)
                    manifest = alias
                manifests[manifest.provider] = manifest
                continue
        if layout_bound:
            # The built-in card is only an advertisement. Do not execute or
            # derive update authority from its contents; prove the selected
            # installation and stable binstub separately in adopted_manager.
            if "worktree-manager" in manifests and not app_layout:
                raise RecoveryRefused("Duplicate control-plane registration: worktree-manager")
            manifests["worktree-manager"] = layout_manager(card)
            advisory.add(path)
    if unknown_card and "worktree-manager" not in manifests:
        manifests["worktree-manager"] = layout_manager(card)
    registered_manager = manifests.get("worktree-manager")
    if registered_manager is not None and Path(registered_manager.source_path) == card:
        fallback = layout_manager(card)
        if (
            canonical_uses_published_schema
            and providers._is_generated_manager_card(registered_manager)
        ):
            manifests["worktree-manager"] = fallback
            advisory.add(card)
    selected = os.environ.get(manager_launch_cli._CONTROL_PLANE_PROVIDER_ENV, "").strip()
    if (
        (not manifests or app_layout and selected == "worktree-manager" and selected not in manifests)
        and _read(root / "current-version")
    ):
        fallback = layout_manager(card)
        launcher = Path(fallback.command[0])
        if (
            app_layout or advisory_cards in ("canonical", "application")
            or owns_launcher(launcher.name, _read(launcher))
        ):
            manifests["worktree-manager"] = fallback
    if cell_uses_layout and (manager := manifests.get("worktree-manager")) is not None:
        manifests["worktree-manager"] = replace(manager, provider_root=str(root))
    if not selected and (manager := manifests.get("worktree-manager")) is not None and manager.layout_bound:
        bound_root = Path(manager.provider_root)
        paths = (Path(manager.command[0]), bound_root / "current-version", bound_root / "last-known-good")
        if all(_read(path) is None for path in paths):
            del manifests["worktree-manager"]
    effective = tuple(path for path in entries if path not in advisory)
    if selected:
        if selected not in manifests:
            raise RecoveryRefused("Selected control-plane provider is not registered")
        return manifests[selected], effective
    if len(manifests) > 1:
        raise RecoveryRefused("Multiple control-plane providers are registered; select one explicitly")
    return next(iter(manifests.values()), None), effective


def adopted_manager(*, advisory_cards: str = "", expected_root: Path | None = None) -> Adoption | None:
    directory = providers._machine_control_plane_providers_dir()
    selected, entries = _registration(directory, root=expected_root, advisory_cards=advisory_cards)
    if selected is None:
        return None
    if selected.provider != "worktree-manager":
        return None
    root = Path(selected.provider_root)
    if expected_root is not None and root != expected_root:
        return None
    if not root.is_absolute() or root == Path(root.anchor):
        raise RecoveryRefused("Manager provider has no attributable installation root")
    _ordinary(root, directory=True)
    command = selected.command
    if len(command) != 1:
        raise RecoveryRefused("Manager registration does not name its owned binstub")
    stub = Path(command[0])
    local_bin = Path(os.environ.get("USERPROFILE") or Path.home()) / ".local" / "bin"
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    if stub.parent.resolve() != local_bin.resolve() or stub.name != primary:
        raise RecoveryRefused("Manager command is outside its registered local-bin ownership")
    paths = [
        *entries, stub, root / "current-version", root / "last-known-good", root / "config.toml",
    ]
    snapshots = {path: _read(path) for path in paths}
    slot = _slot(root, snapshots[root / "current-version"])
    package_evidence: list[tuple[Path, str | None]] = []
    if slot is not None:
        _source_bytes, package_evidence = _package(slot)
    stub_body = snapshots[stub]
    if stub_body is None and (not selected.layout_bound or slot is None):
        raise RecoveryRefused(f"Manager ownership path is missing: {stub}")
    if providers._cell_manager_uses_layout() and not owns_launcher(primary, stub_body):
        raise RecoveryRefused("Manager command is not a known launcher for the cell's legacy installation")
    if selected.layout_bound and stub_body is not None and not owns_launcher(primary, stub_body):
        if slot is None or slot / "application.json" not in dict(package_evidence):
            raise RecoveryRefused("Manager command has no attributable application or known launcher")
        if not owns_current_application_launcher(primary, stub_body, root):
            renderer = slot / "runtime_application_binstubs.py"
            _ordinary(renderer)
            with renderer.open("rb") as stream:
                renderer_bytes = stream.read((128 << 10) + 1)
            if len(renderer_bytes) > 128 << 10 or not owns_historical_application_launcher(
                primary, stub_body, root, renderer_bytes,
            ):
                raise RecoveryRefused("Manager command does not belong to the selected application")
            package_evidence.append((renderer, hashlib.sha256(renderer_bytes).hexdigest()))
    adoption = Adoption(
        root, command, (*(
            (path, hashlib.sha256(data).hexdigest() if data is not None else None)
            for path, data in snapshots.items()
        ), *package_evidence), directory,
        tuple(path.name for path in entries), selected.minimum_version,
        advisory_cards=(
            advisory_cards or ("application" if providers._application_layout_selected() else "canonical")
        ) if selected.layout_bound else (
            "legacy-alias" if Path(selected.source_path) != directory / "worktree-manager.json" else ""
        ),
    )
    adoption.verify()
    return adoption


def controller_selection() -> ControllerSelection:
    directory = providers._machine_control_plane_providers_dir()
    selected, registrations = _registration(directory)
    if selected is not None and selected.provider != "worktree-manager":
        raise RecoveryRefused("Selected control-plane provider is not the controller's Manager")
    adoption = adopted_manager() if selected is not None else None
    if selected is not None and (
        adoption is None or adoption.root != Path(selected.provider_root)
        or adoption.command != selected.command or adoption.minimum_version != selected.minimum_version
    ):
        raise RecoveryRefused("Manager provider selection changed during admission")
    result = ControllerSelection(directory, selected, registrations, adoption)
    result.verify()
    return result


def _runtime_api() -> ModuleType:
    prefix = Path(sys.prefix).resolve()
    if not Path(__file__).resolve().is_relative_to(prefix):
        raise RecoveryRefused("Manager recovery must execute from the installed updater runtime")
    path = prefix / ".runtime-bootstrap" / "versioned_runtime.py"
    _ordinary(path)
    spec = importlib.util.spec_from_file_location("_manager_recovery_runtime", path)
    if spec is None or spec.loader is None:
        raise RecoveryRefused("Installed updater has no retained runtime API")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _source_environment(
    adoption: Adoption, cwd: Path, env: dict[str, str],
) -> tuple[dict[str, str], Callable[[], None]]:
    from . import update_auth as auth, update_auth_context as context, update_events

    environment = auth.non_repository_environment(env, cwd)
    if context.mode() == "off":
        return environment, lambda: None
    source = auth.source("manager-recovery", adoption.repo, purpose="manager", cwd=cwd)
    if source is None:
        return environment, lambda: None  # Local/SSH sources retain configured Git authentication.
    report = auth.report([source], env=environment)
    overlay = auth.fallback(report, apply_fixes=context.mode() != "report-only")
    context.describe(report)
    for item in report.results:
        update_events.auth_result(
            item.summary(), applied=False,
            available=overlay is not None and item.source.id in overlay.applies_to,
        )
    if overlay is not None and overlay.denies:
        raise RecoveryRefused("Selected Manager source authentication is blocked")

    def used() -> None:
        for item in report.results:
            if overlay is not None and item.source.id in overlay.applies_to:
                update_events.auth_used(item.summary())

    return (overlay.environment(environment) if overlay is not None else environment), used


def _run(
    arguments: list[str], *, cwd: Path, env: dict[str, str], timeout: float = 120,
    durable_effects: bool = False,
) -> subprocess.CompletedProcess[str]:
    from .installer_run import run_installer

    if os.name == "nt":
        lines: list[str] = []
        result = run_installer(
            arguments, cwd=cwd, env=env, deadline_s=timeout,
            log=lines.append, require_tree_exit=not durable_effects,
        )
        text = "\n".join(lines)
        if result.rc is None:
            if not durable_effects and result.status.startswith("timed out ("):
                raise RecoveryTimeout(f"Manager recovery child failed: {result.status}")
            raise RecoveryRefused(f"Manager recovery child failed: {result.status}")
        return subprocess.CompletedProcess(arguments, result.rc, text, "")
    if durable_effects:
        return _await_durable_publication(arguments, cwd=cwd, env=env, timeout=timeout)
    return subprocess.run(
        arguments, cwd=cwd, env=env, capture_output=True, text=True,
        timeout=timeout, **no_window_kwargs(),
    )


def _health_probe(
    arguments: list[str], root: Path, env: dict[str, str],
) -> subprocess.CompletedProcess[str] | None:
    try:
        return _run(arguments, cwd=root, env=env, timeout=30)
    except (OSError, subprocess.TimeoutExpired, RecoveryTimeout) as error:
        if os.name == "nt" and not isinstance(error, (SyncProcessLaunchError, RecoveryTimeout)):
            raise
        output.warn(f"Adopted Manager health probe could not run: {error}")
        return None


def _healthy(adoption: Adoption, env: dict[str, str]) -> bool:
    stub = Path(adoption.command[0])
    stub_digest = dict(adoption.evidence).get(stub)
    if stub_digest is None:
        return False
    slot = _slot(adoption.root, _read(adoption.root / "current-version"))
    if slot is None:
        return False
    if adoption.selected_application(slot) and owns_launcher(stub.name, _read(stub)):
        return False
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    if python.is_file() and bootstrap.is_file() and (slot / ".install-complete.json").is_file():
        arguments = [
            str(python), "-I", "-S", "-B", "-X", "utf8", str(bootstrap),
            "-m", "worktree_manager", "--version",
        ]
    else:
        python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.is_file():
            return False
        probe = (
            "import importlib.metadata as m,pathlib as p,sys,worktree_manager as w;"
            "s=p.Path(sys.argv[1]).resolve();"
            "assert p.Path(sys.prefix).resolve()==s/'.venv';"
            "assert p.Path(w.__file__).resolve().is_relative_to(s);"
            "assert p.Path(m.distribution('copilot-extensions-worktree-manager').locate_file(''))"
            ".resolve().is_relative_to(s/'.venv');"
            "print('worktree-manager '+w.__version__)"
        )
        arguments = [str(python), "-I", "-B", "-c", probe, str(slot)]
    health_env = {**env, "UV_OFFLINE": "1", "UV_NO_SYNC": "1"}
    result = _health_probe(arguments, adoption.root, health_env)
    version = providers._parse_comparable_version(result.stdout) if result is not None and result.returncode == 0 else None
    if version is None or version < adoption.minimum_version:
        return False
    registered = _health_probe(
        [*adoption.command, "--version"], adoption.root, health_env,
    )
    return registered is not None and registered.returncode == 0 and providers._parse_comparable_version(registered.stdout) == version


def _verified_repaired_manager(adoption: Adoption, env: dict[str, str]) -> Adoption | None:
    repaired = adopted_manager(advisory_cards=adoption.advisory_cards, expected_root=adoption.root)
    if repaired is None or repaired.registry != adoption.registry or repaired.command != adoption.command:
        return None
    if adoption.advisory_cards == "legacy-alias" and (
        repaired.advisory_cards != adoption.advisory_cards or repaired.registrations != adoption.registrations
    ):
        return None
    repaired = replace(repaired, minimum_version=max(repaired.minimum_version, adoption.minimum_version))
    if not _healthy(repaired, env):
        return None
    repaired.verify()
    return repaired


class RecoveryResult(dict[str, str]):
    """Keep local adoption evidence separate from the recovery report."""

    def __init__(
        self, status: str, *, adoption: Adoption | None = None, source_commit: str | None = None,
    ) -> None:
        super().__init__(status=status)
        if source_commit is not None:
            self["source_commit"] = source_commit
        self.adoption = adoption


def recover() -> RecoveryResult:
    adoption = adopted_manager()
    if adoption is None:
        return RecoveryResult("not-adopted")
    env = dict(os.environ)
    for name in (
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
        "UV_PROJECT_ENVIRONMENT", "UV_INTERNAL__PYTHONHOME", "UV_PYTHON",
    ):
        env.pop(name, None)
    env["WORKTREE_MANAGER_ROOT"] = str(adoption.root)
    if _healthy(adoption, env):
        adoption.verify()
        return RecoveryResult("current", adoption=adoption)
    slot = _slot(adoption.root, _read(adoption.root / "current-version"))
    if slot is not None and adoption.selected_application(slot):
        adoption.verify()
        raise RecoveryRefused(
            "Manager application repair requires prepared application inputs; "
            "use the Manager application update owner instead of raw-payload recovery",
        )
    adoption = adoption.with_source()
    runtime = _runtime_api()
    with ExitStack() as custody:
        for name in ("current-version", "last-known-good"):
            path = adoption.root / name
            version = path.read_text(encoding="utf-8").strip() if path.exists() else ""
            if version:
                runtime._validate_dev_previous_version(version)
                if runtime.version_dir(adoption.root, version).is_dir():
                    custody.enter_context(runtime.retention_lease(adoption.root, version))
        adoption.verify()
        return _repair(adoption, env)


def _repair(adoption: Adoption, env: dict[str, str]) -> RecoveryResult:
    git = shutil.which("git")
    uv = shutil.which("uv")
    if not git or not uv:
        raise RecoveryRefused("Adopted Manager recovery requires the existing Git/uv tools")
    inputs = adoption.root / ".installer-inputs"
    inputs.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="manager-update-", dir=inputs) as temporary:
        snapshot = Path(temporary)
        env, auth_used = _source_environment(adoption, snapshot, env)
        from . import update_auth

        git_policy = [
            ("core.hooksPath", str(snapshot / "disabled-hooks")),
            ("core.fsmonitor", "false"),
        ]
        if os.name == "nt":
            git_policy.append(("core.longpaths", "true"))
        env.update(update_auth.command_scope(env, git_policy))
        for operation, arguments in (
            ("init", [git, "init", "--quiet", "--template=", str(snapshot)]),
            ("fetch", [git, "-C", str(snapshot), "fetch", "--quiet", "--depth=1", "--", adoption.repo, adoption.ref]),
            ("checkout", [git, "-C", str(snapshot), "checkout", "--quiet", "--detach", "FETCH_HEAD"]),
        ):
            from .installer_run import InstallerCleanupError

            try:
                acquired = _run(arguments, cwd=snapshot, env=env)
            except (subprocess.TimeoutExpired, RecoveryRefused, InstallerCleanupError):
                if operation == "fetch":
                    auth_used()
                raise
            if operation == "fetch":
                auth_used()
            if acquired.returncode:
                detail = update_events.bounded((acquired.stdout or "") + (acquired.stderr or ""), 1200)
                raise RecoveryRefused(
                    f"Selected Manager source {operation} failed (exit {acquired.returncode}): {detail}",
                )
        commit = _run([git, "-C", str(snapshot), "rev-parse", "--verify", "HEAD"], cwd=snapshot, env=env)
        if commit.returncode or not re.fullmatch(r"[0-9a-f]{40,64}", commit.stdout.strip()):
            raise RecoveryRefused("Selected Manager source did not resolve to one immutable commit")
        payload = snapshot / "worktree-manager"
        entry = payload / "scripts" / "runtime_install.py"
        if not entry.is_file():
            raise RecoveryRefused("Selected Manager source/pin does not provide canonical adopted recovery")
        _ordinary(entry)
        metadata = _read(payload / "pyproject.toml")
        project = tomllib.loads(metadata.decode("utf-8")).get("project", {}) if metadata else {}
        name, version = project.get("name"), project.get("version")
        comparable = providers._parse_comparable_version(version) if isinstance(version, str) else None
        if (
            not isinstance(name, str)
            or re.sub(r"[-_.]+", "-", name).lower() != "copilot-extensions-worktree-manager"
            or comparable is None or comparable < adoption.minimum_version
        ):
            raise RecoveryRefused("Selected Manager source does not satisfy its registered package/version contract")
        python = getattr(sys, "_base_executable", sys.executable)
        adoption = _negotiate_source_recovery(adoption, entry, snapshot, str(python), env)
        adoption.verify()
        evidence = snapshot / "adoption.json"
        _write_adoption_evidence(adoption, evidence, advisory_supported=bool(adoption.advisory_cards))
        result = _run([
            str(python), "-I", "-S", "-B", "-X", "utf8", str(entry),
            "--root", str(adoption.root), "--payload", str(payload),
            "--recover-adopted", str(evidence), "--", "--version",
        ], cwd=adoption.root, env=env, timeout=180, durable_effects=True)
        if result.returncode:
            detail = update_events.bounded((result.stdout or "") + (result.stderr or ""), 1600, tail=True)
            raise RecoveryRefused(f"Canonical Manager recovery failed (exit {result.returncode}): {detail}")
        repaired = _verified_repaired_manager(adoption, env)
        if repaired is None:
            raise RecoveryRefused("Recovered Manager failed installed-runtime verification")
        output.ok("Adopted Worktree Manager recovered through its selected canonical source")
        return RecoveryResult("recovered", source_commit=commit.stdout.strip(), adoption=repaired)
