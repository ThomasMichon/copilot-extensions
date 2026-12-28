"""Non-provisioning, quiescent Manager removal through the installer owner."""
from __future__ import annotations

import hashlib
import ctypes
import argparse
import importlib
import importlib.util
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, TypedDict, cast

from installer_dependency_config import native_retained_path
import versioned_runtime as runtime

SCRIPTS = Path(__file__).absolute().parent
INVENTORY = ".manager-artifacts.json"
FRONTDOOR_PROOF = ".manager-frontdoors.json"
LEGACY_FRONTDOORS = ("worktree-manager", "worktree-manager.cmd", "worktree-manager.ps1")
APPLICATION_COMMANDS = frozenset({"worktree-manager", "worktree-manager-install"})
OPTIONAL_FRONTDOORS = frozenset("worktree-manager-install" + suffix for suffix in ("", ".cmd", ".ps1", ".sh"))
FRONTDOOR_SCHEMA = "worktree-manager.frontdoor-publication"
FRONTDOOR_LIMIT = 64 * 1024
CONTRACT = {
    "schema": "copilot-extensions.manager-uninstall-contract",
    "version": 1, "identity": "worktree-manager.uninstall", "generation": 1,
    "supported_callers": [1], "target_inventory": 1, "service_policy": "quiescent-only",
}


class InstallationCustody(Protocol):
    def assert_owned(self) -> None: ...


class ArtifactState(TypedDict):
    kind: str
    device: int
    inode: int
    mode: int
    digest: str


def submit_uninstall(
    args: argparse.Namespace, execution_driver: Callable[[Path], ModuleType],
    installation_custody: Callable[[], AbstractContextManager[InstallationCustody | None]],
    source_digest: Callable[[Path], str],
) -> int:
    if validate_frontdoor(args.root, as_json=args.json):
        return 1
    if os.name != "nt" or not args.apply:
        return uninstall(args.root, apply=args.apply, as_json=args.json)
    absent = report_absent_target(args.root, as_json=args.json)
    if absent is not None:
        return absent
    sys.path.insert(0, str(args.payload / "src"))
    driver = execution_driver(args.payload)
    with installation_custody() as custody:
        if custody is not None:
            custody.assert_owned()
            return uninstall(args.root, apply=True, as_json=args.json)
        from worktree_manager.update_driver_cli import _CONTEXT_KEYS, request_context

        arguments = [
            sys.executable, "-I", "-S", "-B", "-X", "utf8",
            str(Path(__file__).resolve().with_name("runtime_install.py")),
            "--root", str(args.root.resolve()), "--uninstall", "--apply",
        ]
        if args.json:
            arguments.append("--json")
        request = driver.enqueue(
            driver.RequestSpec(
                "manager-uninstall", ("--apply", *(("--json",) if args.json else ())),
                project=str(args.root.resolve()), cwd=str(args.payload.resolve()),
                source=source_digest(args.payload),
                context=tuple({
                    **request_context(), "WORKTREE_MANAGER_ROOT": str(args.root.resolve()),
                }.items()),
            ),
            runner=driver.TrustedRunner(
                tuple(arguments), str(args.payload.resolve()), context_keys=_CONTEXT_KEYS,
            ),
        )
        driver.drain()
        result = driver.wait(request.id, output=sys.stdout)
        if result.state != "completed" or result.exit_code is None:
            raise RuntimeError(f"Manager removal did not complete: {result.state}")
        return cast(int, result.exit_code)


def _json(path: Path) -> dict[str, Any]:
    value = runtime._load_unique_json(path)
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object: {path}")
    return value


def _contract(path: Path) -> None:
    _plain(path)
    if json.dumps(_json(path), sort_keys=True) != json.dumps(CONTRACT, sort_keys=True):
        raise ValueError(f"Unsupported Manager uninstall declaration: {path}")


def _indirect(path: Path) -> bool:
    value = Path(native_retained_path(path)).lstat()
    return stat.S_ISLNK(value.st_mode) or bool(getattr(value, "st_file_attributes", 0) & 0x400)


@lru_cache(maxsize=1)
def _windows_file_attributes() -> Callable[[str], int]:
    if sys.platform != "win32":
        raise RuntimeError("Windows artifact attributes require their native platform")
    attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
    attributes.argtypes = [ctypes.c_wchar_p]
    attributes.restype = ctypes.c_uint32
    return cast(Callable[[str], int], attributes)


def _plain(path: Path) -> Path:
    path = path.absolute()
    if sys.platform == "win32":
        return _plain_windows(path)
    for entry in reversed((path, *path.parents)):
        if os.path.lexists(native_retained_path(entry)) and _indirect(entry):
            raise ValueError(f"Indirect removal path refused: {entry}")
    return path


def _plain_windows(path: Path) -> Path:
    if sys.platform != "win32":
        raise RuntimeError("Windows artifact attributes require their native platform")
    attributes = _windows_file_attributes()
    for entry in reversed((path, *path.parents)):
        value = attributes(native_retained_path(entry))
        if value == 0xFFFFFFFF:
            error = ctypes.get_last_error()
            if error in (2, 3):
                continue
            raise ctypes.WinError(error)
        if value & 0x400:
            raise ValueError(f"Indirect removal path refused: {entry}")
    return path


def _state(path: Path) -> ArtifactState:
    _plain(path.parent)
    native = Path(native_retained_path(path))
    before = native.lstat()
    if _indirect(path):
        # CPython's copied POSIX venv may still create this local library alias.
        if path.name != "lib64" or os.readlink(native) != "lib":
            raise ValueError(f"Unsupported linked artifact: {path}")
        kind, digest = "link", hashlib.sha256(os.readlink(native).encode()).hexdigest()
    elif stat.S_ISDIR(before.st_mode):
        kind, digest = "directory", ""
    elif stat.S_ISREG(before.st_mode):
        kind, digest = "file", hashlib.sha256(native.read_bytes()).hexdigest()
    else:
        raise ValueError(f"Unsupported artifact type: {path}")
    after = native.lstat()
    fields = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns")
    if any(getattr(before, key) != getattr(after, key) for key in fields):
        raise ValueError(f"Artifact changed during inspection: {path}")
    return {"kind": kind, "device": after.st_dev, "inode": after.st_ino,
            "mode": after.st_mode, "digest": digest}


def _tree(
    slot: Path, *, on_progress: Callable[[], None] | None = None,
) -> dict[str, ArtifactState]:
    result: dict[str, ArtifactState] = {}

    def walk(directory: Path) -> None:
        for name in sorted(os.listdir(native_retained_path(directory))):
            path = directory / name
            if path.parent == slot and path.name in (INVENTORY, runtime.COMPLETE_MARKER):
                continue
            value = _state(path)
            if on_progress is not None:
                on_progress()
            result[path.relative_to(slot).as_posix()] = value
            if value["kind"] == "directory":
                walk(path)

    walk(slot)
    return result


def _manager_layout(slot: Path) -> tuple[dict[str, Any], Path, Path]:
    if not (slot / "application.json").is_file():
        tomllib = importlib.import_module("tomllib")

        payload = slot / "payload"
        project = tomllib.loads((payload / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        return project, payload / "references" / "uninstall-contract.json", payload
    from importlib.metadata import distributions

    environment = slot / ".venv"
    libraries = (
        [environment / "Lib" / "site-packages"] if os.name == "nt"
        else list((environment / "lib").glob("python*/site-packages"))
    )
    if len(libraries) != 1:
        raise ValueError("Manager application has no unique installed library")
    _plain(libraries[0])
    installed = [
        item for item in distributions(path=[str(libraries[0])])
        if item.metadata["Name"] == "copilot-extensions-worktree-manager"
    ]
    if len(installed) != 1:
        raise ValueError("Manager application has no unique installed distribution")
    project = {"name": installed[0].metadata["Name"], "version": installed[0].version}
    contract = Path(cast("os.PathLike[str]", installed[0].locate_file(
        "worktree_manager/_runtime_assets/references/uninstall-contract.json",
    )))
    return project, contract, slot


def _shared_frontdoor_names(slot: Path) -> frozenset[str]:
    declaration = slot / "application.json"
    if not os.path.lexists(declaration):
        return frozenset(LEGACY_FRONTDOORS if os.name == "nt" else LEGACY_FRONTDOORS[:1])
    _plain(declaration)
    if not declaration.is_file():
        raise ValueError("Manager application declaration is not a regular file")
    commands = _json(declaration).get("commands", ["worktree-manager"])
    if (
        not isinstance(commands, list) or "worktree-manager" not in commands
        or any(not isinstance(command, str) or command not in APPLICATION_COMMANDS for command in commands)
        or len(set(commands)) != len(commands)
    ):
        raise ValueError("Manager application declaration names unsupported shared commands")
    return frozenset(command + suffix for command in commands for suffix in ("", ".sh", ".cmd", ".ps1"))


def seal_inventory(
    slot: Path, *, frontdoors: dict[str, str], provider: dict[str, Any],
    on_progress: Callable[[], None] | None = None,
) -> None:
    """Called only by installed Manager preparation, before slot completion."""
    _plain(slot)
    if os.path.lexists(slot / INVENTORY) or os.path.lexists(slot / runtime.COMPLETE_MARKER):
        raise ValueError("Manager inventory requires an unfinished, unsealed candidate")
    _project, contract, _source = _manager_layout(slot)
    _contract(contract)
    if frontdoors and set(frontdoors) != _shared_frontdoor_names(slot):
        raise ValueError("Manager construction inventory names unexpected shared commands")
    record = {
        "schema": "worktree-manager.artifact-inventory", "version": 1,
        "generation": slot.name, "slot": _state(slot),
        "entries": _tree(slot, on_progress=on_progress),
        "frontdoors": {name: hashlib.sha256(body.encode("utf-8")).hexdigest()
                      for name, body in frontdoors.items()},
        "provider": provider,
    }
    descriptor = os.open(slot / INVENTORY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(record, stream, sort_keys=True)
        stream.write("\n")


def _generated_bytecode(
    slot: Path, sealed: dict[str, ArtifactState], current: dict[str, ArtifactState],
) -> dict[str, ArtifactState]:
    """Attribute only added CPython caches to unchanged construction-owned sources."""
    import _imp

    extras = {name: state for name, state in current.items() if name not in sealed}
    directories = set()
    for name, state in extras.items():
        path = Path(name)
        if state["kind"] == "directory":
            continue
        match = re.fullmatch(r"(.+)\.cpython-[0-9]+(?:\.opt-[12])?\.pyc", path.name)
        if state["kind"] != "file" or path.parent.name != "__pycache__" or not match:
            raise ValueError(f"Unattributed Manager artifact: {slot / path}")
        source = path.parent.parent / (match[1] + ".py")
        source_name = source.as_posix()
        source_state = sealed.get(source_name)
        if source_state is None or source_state["kind"] != "file":
            raise ValueError(f"Manager bytecode has no sealed source: {slot / path}")
        content = Path(native_retained_path(slot / path)).read_bytes()
        if len(content) <= 16 or hashlib.sha256(content).hexdigest() != state["digest"]:
            raise ValueError(f"Manager bytecode changed or is malformed: {slot / path}")
        magic, flags = content[:4], int.from_bytes(content[4:8], "little")
        if magic[2:] != b"\r\n" or flags not in (0, 1, 3):
            raise ValueError(f"Unsupported Manager bytecode header: {slot / path}")
        source_path = Path(native_retained_path(slot / source))
        if flags:
            valid = content[8:16] == _imp.source_hash(
                int.from_bytes(magic, "little"), source_path.read_bytes(),
            )
        else:
            info = source_path.stat()
            valid = (
                int.from_bytes(content[8:12], "little") == int(info.st_mtime) & 0xFFFFFFFF
                and int.from_bytes(content[12:16], "little") == info.st_size & 0xFFFFFFFF
            )
        if not valid:
            raise ValueError(f"Manager bytecode source binding changed: {slot / path}")
        directories.add(path.parent.as_posix())
    for name, state in extras.items():
        if state["kind"] == "directory" and name not in directories:
            raise ValueError(f"Unattributed Manager directory: {slot / name}")
    return extras


def _validate_inventory(slot: Path) -> dict[str, Any]:
    _plain(slot)
    inventory = slot / INVENTORY
    publication = runtime._runtime_component("versioned_runtime_publication")
    if publication.state_path(inventory, private=True) is None:
        raise ValueError(f"Unsupported Manager target: missing construction inventory in {slot}")
    record = _json(inventory)
    current = _tree(slot)
    if (
        set(record) != {"schema", "version", "generation", "slot", "entries", "frontdoors", "provider"}
        or record["schema"] != "worktree-manager.artifact-inventory"
        or type(record["version"]) is not int or record["version"] != 1
        or record["generation"] != slot.name or record["slot"] != _state(slot)
        or not isinstance(record["entries"], dict)
        or any(name not in current or current[name] != state for name, state in record["entries"].items())
    ):
        raise ValueError(f"Manager construction inventory changed or is unsupported: {slot}")
    extras = _generated_bytecode(slot, record["entries"], current)
    project, contract, payload = _manager_layout(slot)
    if (
        project["name"] != "copilot-extensions-worktree-manager"
        or runtime.package_version(slot.name) != project["version"]
    ):
        raise ValueError("Removal target belongs to another package")
    _contract(contract)
    if not runtime.is_complete(slot.parent.parent, slot.name):
        raise ValueError("Removal target is not a completed canonical Manager runtime")
    if runtime.slot_python(slot.parent.parent, slot.name) is None:
        raise ValueError("Removal target has no canonical interpreter")
    source = runtime._runtime_component("versioned_runtime_source")
    source.read_source_identity(payload, project["version"], plugin="worktree-manager")
    if not isinstance(record["frontdoors"], dict) or not isinstance(record["provider"], dict):
        raise ValueError("Malformed Manager integration ownership")
    return dict(record, entries={**record["entries"], **extras})


def record_frontdoor_publication(
    root: Path, generation: str, created: dict[Path, Any], *, previous: str | None = None,
) -> None:
    """Persist the created shared commands while their publication leases are held."""
    publication = runtime._runtime_component("versioned_runtime_publication")
    names = {path.name for path in created}
    if len(names) != len(created) or names != _shared_frontdoor_names(root / "versions" / generation):
        raise ValueError("Manager publication names unexpected shared commands")
    # Application qualification can load a separate copy of the proof class.
    proofs = {command: asdict(state) for command, state in created.items()}
    if any(publication.state_path(command) != publication.PhysicalState.parse(proof)
           for command, proof in proofs.items()):
        raise ValueError("Manager frontdoor changed before ownership was recorded")
    record: dict[str, Any] = {
        "schema": FRONTDOOR_SCHEMA, "version": 1, "root": str(root.resolve()),
        "generation": generation, "frontdoors": {command.name: proof for command, proof in proofs.items()},
    }
    try:
        _, prior = _read_frontdoor_proof(root.resolve(), publication)
        if prior and prior["generation"] in (previous, generation):
            older = {**prior.get("omitted", {}), **prior["frontdoors"]}
            omitted = {name: asdict(publication.PhysicalState.parse(older[name]))
                       for name in (OPTIONAL_FRONTDOORS - names) & older.keys()}
            if omitted:
                record["omitted"] = omitted
    except (OSError, ValueError, TypeError):
        pass
    try:
        _store_frontdoor_proof(root / FRONTDOOR_PROOF, publication, record)
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).warning(
            "Manager activated; could not record launcher ownership for uninstall: %s", error,
        )


def _store_frontdoor_proof(path: Path, publication: ModuleType, record: dict[str, Any]) -> None:
    before = publication.state_path(path, private=True, max_bytes=FRONTDOOR_LIMIT)
    fd, temporary = publication._temporary_file(path.parent, ".manager-frontdoors-")
    stage = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if publication.state_path(path, private=True, max_bytes=FRONTDOOR_LIMIT) != before:
            raise ValueError("Manager frontdoor proof changed before publication")
        publication.replace_selector(stage, path)
        if sys.platform != "win32":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        stage.unlink(missing_ok=True)


def _strip_windows_extended_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    value = str(path)
    if not value.startswith("\\\\?\\"):
        return path
    if value[:8].casefold() == "\\\\?\\unc\\":
        rest = value[8:]
        return Path("\\\\" + rest) if rest and not rest.startswith("\\") else path
    if len(value) >= 7 and value[4].isalpha() and value[5] == ":" and value[6] == "\\":
        return Path(value[4:])
    return path


def _same_root_path(recorded: object, expected: Path) -> bool:
    if not isinstance(recorded, str) or not recorded or "\x00" in recorded:
        return False
    candidate = Path(recorded)
    if str(candidate) == str(expected):
        return True
    if os.name != "nt":
        return False
    return str(_strip_windows_extended_path(candidate)) == str(_strip_windows_extended_path(expected))


def _read_frontdoor_proof(root: Path, publication: ModuleType) -> tuple[Any, dict[str, Any]]:
    path = root / FRONTDOOR_PROOF
    state = publication.state_path(path, private=True, max_bytes=FRONTDOOR_LIMIT)
    if state is None:
        return None, {}
    try:
        data = json.loads(publication.CopyPublication._bytes(path, state),
                          object_pairs_hook=publication._pairs)
    except RecursionError as error:
        raise ValueError("Invalid Manager frontdoor publication proof") from error
    if (
        not isinstance(data, dict)
        or set(data) - {"omitted"} != {"schema", "version", "root", "generation", "frontdoors"}
        or data["schema"] != FRONTDOOR_SCHEMA or type(data["version"]) is not int or data["version"] != 1
        or not _same_root_path(data["root"], root) or not isinstance(data["generation"], str)
        or not isinstance(data["frontdoors"], dict)
        or not isinstance(omitted := data.get("omitted", {}), dict)
        or set(omitted) - OPTIONAL_FRONTDOORS or set(omitted) & data["frontdoors"].keys()
    ):
        raise ValueError("Invalid Manager frontdoor publication proof")
    return state, data


def _frontdoor_proof(
    root: Path, record: dict[str, Any], publication: ModuleType,
) -> tuple[Any, dict[str, Any]]:
    state, data = _read_frontdoor_proof(root, publication)
    if not data:
        return state, {}
    if data["generation"] != record["generation"] or set(data["frontdoors"]) != set(record["frontdoors"]):
        raise ValueError("Invalid Manager frontdoor publication proof")
    return state, {name: publication.PhysicalState.parse(value)
                   for name, value in {**data.get("omitted", {}), **data["frontdoors"]}.items()}


def _owned_provider_registration(
    home: Path, expected: dict[str, Any], publication: ModuleType,
) -> tuple[Path, Any] | None:
    provider = Path(os.environ.get("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR")
                    or home / ".agent-worktrees" / "control-plane-providers.d").expanduser()
    provider /= "worktree-manager.json"
    try:
        state = publication.state_path(provider, max_bytes=FRONTDOOR_LIMIT)
        if state is not None:
            data = json.loads(publication.CopyPublication._bytes(provider, state),
                              object_pairs_hook=publication._pairs)
            if json.dumps(data, sort_keys=True) == json.dumps(expected, sort_keys=True):
                return provider, state
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _sealed_frontdoor_digest(root: Path, path: Path, state: Any, digest: str | None, publication: ModuleType) -> bool:
    if state.digest == digest:
        return True
    if path.name not in LEGACY_FRONTDOORS or state.size > FRONTDOOR_LIMIT:
        return False
    identity = hashlib.sha256(os.fsencode(os.path.normcase(os.path.abspath(root)))).hexdigest()
    tag = (f"rem manager-installation: {identity}\r\n" if path.suffix == ".cmd"
           else f"# manager-installation: {identity}\n").encode()
    stock, separator, remainder = publication.CopyPublication._bytes(path, state).rpartition(b"\n" + tag)
    return bool(separator) and not remainder and hashlib.sha256(stock + b"\n").hexdigest() == digest


def _integration(root: Path, record: dict[str, Any]) -> tuple[dict[Path, Any], Any]:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    local_bin = _plain(home / ".local" / "bin")
    expected = record["provider"]
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    if (
        expected.get("provider") != "worktree-manager"
        or type(expected.get("schema_version")) is not int or expected["schema_version"] != 1
        or expected.get("provider_root") != str(root)
        or expected.get("command") != [str(local_bin / primary)]
    ):
        raise ValueError("Inventory names another Manager registration")
    selected = os.environ.get("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "").strip()
    if selected and selected != "worktree-manager":
        raise ValueError("Another control-plane provider is selected")
    publication = runtime._runtime_component("versioned_runtime_publication")
    slot = root / "versions" / record["generation"]
    shareable = _shared_frontdoor_names(slot)
    if set(record["frontdoors"]) - shareable:
        raise ValueError("Inventory names an unknown frontdoor")
    try:
        directory = local_bin.lstat()
    except FileNotFoundError:
        directory = None
    if directory is not None and not stat.S_ISDIR(directory.st_mode):
        raise ValueError(f"Manager shared bin path is not a directory: {local_bin}")
    owned = {
        path: state for name in sorted(shareable | set(LEGACY_FRONTDOORS))
        if directory is not None and (state := publication.state_path(path := local_bin / name)) is not None
    }
    try:
        proof, states = _frontdoor_proof(root, record, publication)
    except (OSError, ValueError, RuntimeError, TypeError):
        if owned:
            raise
        proof, states = None, {}
    for path, state in owned.items():
        if proof is None:
            raise ValueError("Missing Manager frontdoor publication proof; republish before removal")
        digest = record["frontdoors"].get(path.name)
        if state != states.get(path.name) or (
            state.digest != digest and (
                (slot / "application.json").is_file() or not _sealed_frontdoor_digest(root, path, state, digest, publication)
            )
        ):
            raise ValueError(f"Changed or foreign Manager frontdoor preserved: {path}")
    if directory is not None:
        for name in (OPTIONAL_FRONTDOORS - shareable) & states.keys():
            path = local_bin / name
            try:
                live = publication.state_path(path)
            except (OSError, ValueError):
                continue
            if live is not None and live == states[name]:
                owned[path] = live
    return owned, proof


@contextmanager
def _daemon_custody(root: Path, *, create: bool) -> Iterator[None]:
    path = _plain(root / "mux-daemon.spawn.lock")
    publication = runtime._runtime_component("versioned_runtime_publication")
    before = publication.state_path(path)
    if before is None and not create:
        if os.path.lexists(root / "mux-daemon-routing"):
            raise ValueError("Manager routing history has no attributable daemon spawn lease")
        yield
        return
    if before is not None and os.name == "nt" and before.size == 0 and not create:
        raise ValueError("An empty Manager daemon lease needs its owner to settle first")
    owner = SCRIPTS.parent
    if owner.name == "_runtime_assets" and owner.parent.name == "worktree_manager":
        owner = owner.parent
    else:
        owner = owner / "src" / "worktree_manager"
    source = _plain(owner / "mux_file_lock.py")
    spec = importlib.util.spec_from_file_location("_manager_uninstall_lock", source)
    if spec is None or spec.loader is None:
        raise ValueError("Manager daemon lease owner is unavailable")
    lock_owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lock_owner)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if before is None:
        flags |= os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as stream:
        opened, named = os.fstat(stream.fileno()), path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
            or before is not None and (opened.st_dev, opened.st_ino) != (before.device, before.inode)
        ):
            raise ValueError("Manager daemon spawn lease changed")
        if not lock_owner._try_lock_file_once(stream):
            raise ValueError("Manager daemon is in use; no process was stopped")
        try:
            yield
        finally:
            lock_owner._unlock_file(stream)


def _quiescent(root: Path) -> None:
    if not runtime._reliable_process_enumeration():
        raise ValueError("Reliable process enumeration is unavailable; removal cannot prove quiescence")
    for name in ("dev-claim.json", "mux-daemon.lock"):
        if os.path.lexists(root / name):
            raise ValueError(f"Manager lifecycle evidence requires its owner to settle first: {name}")
    if runtime._versions_with_live_process(root) or runtime._running_pids(root):
        raise ValueError("Manager runtime is in use; no process was stopped")


def _plan(root: Path, *, daemon_held: bool = False) -> dict[str, Any]:
    _plain(root)
    if not root.exists():
        return {"versions": [], "selectors": {}, "integrations": [], "inventories": {}}
    publication = runtime._runtime_component("versioned_runtime_publication")
    selectors = {root / name: publication.state_path(root / name)
                 for name in ("current-version", "last-known-good")}
    versions_dir = _plain(root / "versions")
    versions = sorted(path.name for path in versions_dir.iterdir()) if versions_dir.exists() else []
    if not versions:
        if any(value is not None for value in selectors.values()):
            raise ValueError("Unsupported target: selectors without owned runtime slots")
        return {"versions": [], "selectors": selectors, "integrations": [], "inventories": {}}
    records = {}
    for version in versions:
        runtime._validate_dev_previous_version(version)
        if runtime.is_dev_generation(version):
            raise ValueError("Development runtime custody must be settled by its owner")
        records[version] = _validate_inventory(versions_dir / version)
    selected = {}
    for path, state in selectors.items():
        if state is None:
            raise ValueError("Supported removal requires both canonical selectors")
        version = publication.CopyPublication._bytes(path, state).decode("utf-8").strip()
        if version not in records:
            raise ValueError("Selector names an unowned Manager generation")
        selected[path.name] = version
    integrations, frontdoor_proof = _integration(root, records[selected["current-version"]])
    if daemon_held:
        _quiescent(root)
    else:
        with _daemon_custody(root, create=False):
            _quiescent(root)
    return {"versions": versions, "selectors": selectors, "integrations": list(integrations),
            "provider": records[selected["current-version"]]["provider"],
            "frontdoor_proof": frontdoor_proof,
            "inventories": records,
            "control_states": {
                path: publication.state_path(path, private=True)
                for version in versions for path in (
                    versions_dir / version / INVENTORY,
                    versions_dir / version / runtime.COMPLETE_MARKER,
                )
            },
            "integration_states": integrations}


def _remove_broker(root: Path, removed: list[str]) -> None:
    config = root / "windows-launch-broker.json"
    if os.path.lexists(config.with_suffix(".pending.json")):
        raise ValueError("Manager broker publication requires its installer recovery before removal")
    if not os.path.lexists(config):
        return
    if os.name != "nt":
        raise ValueError("Manager broker removal requires its native Windows owner")
    from runtime_install import _execution_driver

    _execution_driver(SCRIPTS.parent)
    from agent_procutil.windows_broker_installation import load
    from agent_procutil.windows_broker_retention import runtime_component
    from agent_procutil.windows_task_broker import uninstall as remove_component

    adopted = load(root)
    retained = runtime_component(adopted, "versioned_runtime")
    generation = Path(adopted.entrypoint).relative_to(root).parts[1]
    with retained.retention_lease(root, generation):
        remove_component(adopted)
    removed.append(str(config))


def _remove(root: Path, plan: dict[str, Any], removed: list[str]) -> None:
    publication = runtime._runtime_component("versioned_runtime_publication")
    leases = runtime._runtime_component("versioned_runtime_leases")
    with _daemon_custody(root, create=True):
        if _plan(root, daemon_held=True) != plan:
            raise ValueError("Manager selection or artifacts changed before broker removal")
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        registration = _owned_provider_registration(home, plan["provider"], publication)
        _remove_broker(root, removed)
        with leases.batch_removal_custody(root, plan["versions"]):
            with publication.target_leases(root, plan["integrations"]):
                _remove_locked(root, plan, removed, publication)
            if registration is not None:
                _remove_provider_registration(root, registration, removed, publication)


def _remove_provider_registration(
    root: Path, registration: tuple[Path, Any], removed: list[str], publication: ModuleType,
) -> None:
    path, expected = registration
    try:
        canonical = publication.absolute(path)
        with publication.lease_component()._kernel_lease(
            canonical.parent, publication.group(root, canonical), kind="publication", shared=False, timeout=0.1,
        ):
            if publication.state_path(path, max_bytes=FRONTDOOR_LIMIT) != expected:
                raise ValueError("provider card identity changed")
            path.unlink()
            removed.append(str(path))
    except (OSError, RuntimeError, ValueError) as error:
        logging.getLogger(__name__).warning("Manager removed; could not clean up provider registration: %s", error)


def _remove_locked(
    root: Path, plan: dict[str, Any], removed: list[str], publication: ModuleType,
) -> None:
    if _plan(root, daemon_held=True) != plan:
        raise ValueError("Manager selection or artifacts changed before removal")
    for path in [*plan["integrations"], *plan["selectors"]]:
        expected = plan["selectors"].get(path, plan["integration_states"].get(path))
        if publication.state_path(path) != expected:
            raise ValueError(f"Manager publication changed before withdrawal: {path}")
        path.unlink()
        removed.append(str(path))
    for version in plan["versions"]:
        slot = root / "versions" / version
        record = plan["inventories"][version]
        for relative in sorted(record["entries"], key=lambda value: (-value.count("/"), value)):
            path = slot / relative
            if _state(path) != record["entries"][relative]:
                raise ValueError(f"Manager artifact changed during removal: {path}")
            if record["entries"][relative]["kind"] == "directory":
                path.rmdir()
            else:
                path.unlink()
            removed.append(str(path))
        for name in (runtime.COMPLETE_MARKER, INVENTORY):
            path = slot / name
            if publication.state_path(path, private=True) != plan["control_states"][path]:
                raise ValueError(f"Manager completion/inventory changed: {path}")
            path.unlink()
        slot.rmdir()
        removed.append(str(slot))
    if list((root / "versions").iterdir()):
        raise ValueError("Concurrent runtime construction remains; removal is incomplete")
    if proof := plan["frontdoor_proof"]:
        path = root / FRONTDOOR_PROOF
        if publication.state_path(path, private=True, max_bytes=FRONTDOOR_LIMIT) != proof:
            raise ValueError("Manager frontdoor proof changed during removal")
        path.unlink()
        removed.append(str(path))


def _result(root: Path) -> dict[str, Any]:
    return {"schema": "worktree-manager.uninstall-result", "version": 1,
            "contract": "worktree-manager.uninstall", "generation": 1,
            "root": str(root.absolute()), "removed": []}


def _report(result: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result))
    else:
        print(f"Manager uninstall: {result['status']}" + (
            f": {result['reason']}" if "reason" in result else ""
        ))
    return 1 if result["status"] in ("refused", "incomplete") else 0


def validate_frontdoor(root: Path, *, as_json: bool) -> int:
    """Refuse an unsupported declaration before importing execution machinery."""
    try:
        _contract(SCRIPTS.parent / "references" / "uninstall-contract.json")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        return _report(dict(_result(root), status="refused", reason=str(error)), as_json=as_json)
    return 0


def _validated_target(root: Path, *, apply: bool) -> Path:
    root = _plain(root).resolve()
    _contract(SCRIPTS.parent / "references" / "uninstall-contract.json")
    if apply and (
        Path(sys.executable).resolve().is_relative_to(root)
        or Path(sys.prefix).resolve().is_relative_to(root)
        or SCRIPTS.resolve().is_relative_to(root)
    ):
        raise ValueError(
            "Uninstall requires a base Python and installer payload outside the target. "
            f"Base interpreter: {getattr(sys, '_base_executable', sys.executable)}; "
            f"installer: {SCRIPTS / 'runtime_install.py'}. "
            "If that installer is inside the target, use an extracted supported release "
            "outside the target; run its scripts/runtime_install.py with "
            f"--root {str(root)!r} --uninstall --apply."
        )
    return root


def report_absent_target(root: Path, *, as_json: bool) -> int | None:
    """Observe a missing target without entering removal or provisioning custody."""
    result = _result(root)
    try:
        root = _validated_target(root, apply=True)
        result["root"] = str(root)
        try:
            Path(native_retained_path(root)).lstat()
        except FileNotFoundError:
            return _report(dict(result, status="absent"), as_json=as_json)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        return _report(dict(result, status="refused", reason=str(error)), as_json=as_json)
    return None


def uninstall(root: Path, *, apply: bool, as_json: bool) -> int:
    root = root.absolute()
    result = _result(root)
    removed = result["removed"]
    try:
        root = _validated_target(root, apply=apply)
        result["root"] = str(root)
        plan = _plan(root)
        if not plan["versions"]:
            result["status"] = "absent"
        elif not apply:
            result.update(status="planned", versions=plan["versions"],
                          frontdoors=[str(path) for path in plan["integrations"]])
        else:
            _remove(root, plan, removed)
            result["status"] = "removed"
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        result.update(status="incomplete" if removed else "refused", reason=str(error))
    return _report(result, as_json=as_json)
