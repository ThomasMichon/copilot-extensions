"""Fixed native installation and broker handoffs under the suite driver."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import shutil
import stat
from pathlib import Path
import subprocess
import sys
from contextlib import contextmanager
from functools import wraps
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar, TypedDict, cast

if TYPE_CHECKING:
    from installer_wheel_snapshot import WheelInstallInputs
    from runtime_install_governance import Governance
    from versioned_runtime_source import SourceIdentity
    from update_driver.core import Request
    from update_driver.participant import BorrowedCustody

P = ParamSpec("P")
T = TypeVar("T")


class ConstructionOptions(TypedDict, total=False):
    wheel_inputs: WheelInstallInputs
    local_packages: tuple[str, ...]
    extras: tuple[str, ...]


class ValidationOptions(TypedDict, total=False):
    validate_candidate: Callable[[Path], None]

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
NATIVE_ENV = "AGENT_WORKTREES_NATIVE_INSTALLATION"
CONTEXT_KEYS = (
    "AGENT_HOME", "AGENT_WORKTREES_UPDATE_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT",
    "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT", "WORKTREE_MANAGER_ROOT",
    "WORKTREE_MANAGER_ENGINE_ARGV", "WORKTREE_MANAGER_ENGINE_CMD", "CE_UPDATE_AUTH",
    "COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT", "COPILOT_PROJECT_DIR",
    "COPILOT_EXTENSIONS_NATIVE_WHEEL_SELECTION",
)
TRANSIENT_KEYS = (
    "COPILOT_EXTENSIONS_COMMAND_LIFECYCLE", "COPILOT_PLUGIN_INSTALL_STAGED",
    "COPILOT_PLUGIN_STAGED_FROM", "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION",
    "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE", NATIVE_ENV,
    "AGENT_WORKTREES_FIRST_USE_NO_WAIT", "AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT",
)


def native_construction_options(plugin: Path, inputs: WheelInstallInputs) -> tuple[str, ConstructionOptions]:
    from install_source import wheel_selection

    selection = wheel_selection(plugin, "agent-worktrees", inputs)
    return selection["runtime_version"], {
        "wheel_inputs": inputs,
        "local_packages": tuple(selection["local_packages"]),
        "extras": tuple(selection["extras"]),
    }


def source_provenance(
    payload: Path, version: str, source_identity: SourceIdentity | None = None,
    *, runtime_source: ModuleType, refusal: type[Exception],
) -> dict[str, str]:
    def git(*arguments: str) -> str | None:
        result = subprocess.run(
            ["git", "-C", str(payload), *arguments],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
        )
        if result.returncode != 0:
            if not any(text in result.stderr for text in ("not a git repository", "cannot use bare repository")):
                raise refusal(f"Source provenance lookup failed: {result.stderr}")
            return None
        return result.stdout.strip()

    provenance = {"version": version, "source": payload.as_posix(), "commit": "unknown", "branch": "unknown"}
    kind = "marketplace" if "/.copilot/installed-plugins/" in payload.as_posix() else "local"
    dirty = None
    if source_identity is not None:
        provenance["commit"] = source_identity.source_commit
    # A payload staged inside a .git directory or a bare repository has no work
    # tree of its own; reporting the enclosing repository's HEAD would be wrong.
    elif shutil.which("git") is not None and git("rev-parse", "--is-inside-work-tree") == "true":
        provenance["commit"] = git("rev-parse", "HEAD") or "unknown"
        provenance["branch"] = git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
        if kind == "local" and provenance["commit"] != "unknown":
            status = git("status", "--porcelain", "--", str(payload))
            dirty = None if status is None else bool(status)
    provenance["deployment_source"] = json.dumps({
        "kind": kind, "path": payload.as_posix(), "repo": "copilot-extensions",
        "plugin": "agent-worktrees", "version": version,
        "commit": provenance["commit"] if kind == "local" else None,
        "branch": provenance["branch"] if kind == "local" else None, "dirty": dirty,
        **runtime_source.manifest_fields(source_identity),
    })
    return provenance


def selected_version(root: Path, runtime: ModuleType) -> str | None:
    python = cast(Path | None, runtime.resolve_python(root))
    if python is None or not python.is_absolute() or ".." in python.parts:
        return None
    environment = python.parent.parent
    version = environment.parent.name if environment.name == ".venv" else environment.name
    return version if runtime.slot_python(root, version) == python else None


def selector_snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for name in ("current-version", "last-known-good"):
        try:
            result[name] = (root / name).read_bytes()
        except FileNotFoundError:
            result[name] = None
    return result


def installed_identity(slot: Path, runtime: ModuleType, refusal: type[Exception]) -> dict[str, Any]:
    python = runtime.slot_python(slot.parent.parent, slot.name)
    if python is None:
        raise refusal("Retained runtime has no interpreter for deployment evidence")
    probe = (
        "import json,pathlib,sys; from importlib.metadata import version; "
        "from agent_worktrees import _build_info; "
        "assert pathlib.Path(_build_info.__file__).resolve().is_relative_to("
        "pathlib.Path(sys.prefix).resolve()); "
        "print(json.dumps({'package_version':version('agent-worktrees'),"
        "'build_info':_build_info.BUILD_INFO}))"
    )
    result = subprocess.run(
        [str(python), "-I", "-B", "-c", probe],
        executable=str(python) if os.name == "nt" else None,
        capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
    )
    return cast(dict[str, Any], json.loads(result.stdout))


def selected_repair(
    root: Path, version: str, previous: str | None,
    source_identity: SourceIdentity | None, governance: Governance,
) -> str:
    """Choose the selected repair; the constructor still admits its exact inputs."""
    import re
    import versioned_runtime as runtime

    if not previous or re.fullmatch(
        re.escape(version) + r"(?:[.+]repair\.[0-9a-f]{32})?", previous,
    ) is None:
        return version
    manifest = governance.helper.read_deployment_manifest(root / "deploy-manifest.json")
    if (
        manifest.get("runtime_source") == (source_identity.document() if source_identity is not None else None)
        and manifest.get("runtime_version") == previous
        and isinstance(manifest.get("venv"), str)
        and Path(manifest["venv"]) == runtime.version_dir(root, previous)
        and runtime.is_complete(root, previous)
    ):
        return previous
    return version


def positive_input_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("input timeout must be positive and finite")
    return seconds


def bootstrap(payload: Path, *, stamp: bool = False) -> ModuleType:
    required = {"agent-update-driver", "agent-single-instance-lease", "agent-procutil", "agent-zdd"}
    if stamp:
        toolkit = payload / "_runtime_admission"
        if not toolkit.is_dir():
            toolkit = payload / "scripts" / "_runtime_admission"
        base = toolkit / "libs"
        paths = [base / name / "src" for name in (
            "update-driver", "single-instance-lease", "agent-procutil", "zdd",
        )]
        for path in paths:
            try:
                info = path.lstat()
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise RuntimeError("Worktrees stamp requires ordinary admission sources") from error
            if (
                not stat.S_ISDIR(info.st_mode) or resolved != path
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                raise RuntimeError("Worktrees stamp requires ordinary admission sources")
    else:
        import installer_engine as engine

        packages = {
            engine._package_name(package): package for package in engine._package_roots(payload)
            if engine._package_name(package) in required
        }
        if packages.keys() != required:
            raise RuntimeError("Worktrees installation requires its complete execution-driver source closure")
        paths = [packages[name] / "src" for name in sorted(required)]
    sys.path[:0] = [str(path) for path in paths]
    from update_driver import core

    return core


@contextmanager
def custody(*, required: bool = False) -> Iterator[BorrowedCustody | None]:
    from update_driver import core, borrowed_custody, participant, participant_environment
    from update_driver.participant import ENVIRONMENT_KEY

    owner = borrowed_custody(root=core.default_root())
    if owner is None:
        inherited = participant_environment()
        if inherited:
            owner = participant(root=core.default_root(), witness=inherited[ENVIRONMENT_KEY])
    if owner is None:
        if required:
            raise RuntimeError("Worktrees installation requires live driver custody")
        yield None
    else:
        with owner, owner.execution_scope():
            yield owner


@contextmanager
def required_custody() -> Iterator[BorrowedCustody | None]:
    if os.name != "nt" or os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") == "1":
        yield None
    else:
        if (SCRIPTS.parent / "pyproject.toml").is_file():
            bootstrap(SCRIPTS.parent)
        with custody(required=True) as owner:
            yield owner


def owned(function: Callable[P, T]) -> Callable[P, T]:
    @wraps(function)
    def execute(*args: P.args, **kwargs: P.kwargs) -> T:
        with required_custody():
            return function(*args, **kwargs)

    return execute


def child_environment() -> dict[str, str]:
    driver = sys.modules.get("update_driver")
    inherited = driver.participant_environment() if driver is not None else {}
    return {**os.environ, **inherited}


def refusal_result(version: str, error: Exception, *, committed: bool) -> dict[str, Any]:
    return {
        "runtime_version": version,
        "installation_refused": {
            "version": 1, "settled": True, "publication_committed": committed, "error": str(error),
        },
    }


def result_exit_code(result: dict[str, Any]) -> int:
    refusal = result.get("installation_refused")
    if "installation_refused" not in result:
        return 0
    if (
        not isinstance(refusal, dict)
        or set(refusal) != {"version", "settled", "publication_committed", "error"}
        or type(refusal["version"]) is not int or refusal["version"] != 1
        or refusal["settled"] is not True
        or type(refusal["publication_committed"]) is not bool
        or not isinstance(refusal["error"], str) or not refusal["error"]
        or not isinstance(result.get("runtime_version"), str) or not result["runtime_version"]
    ):
        raise ValueError("Invalid settled installation refusal")
    return 1


def read_result(path: Path, code: int, argv: list[str]) -> dict[str, Any]:
    if code not in (0, 1) or not path.is_file():
        raise subprocess.CalledProcessError(code or 1, argv)
    result = json.loads(path.read_text(encoding="utf-8"))
    if result_exit_code(result) != code:
        raise subprocess.CalledProcessError(code or 1, argv)
    return cast(dict[str, Any], result)


def ordinary_install(args: argparse.Namespace, install: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    from runtime_install_governance import ordinary_profile_route

    options = {
        "uv": args.uv, "base_python": args.base_python,
        "wait_timeout": args.wait_timeout, "child_timeout": args.child_timeout,
        "expected_source_identity": args.expected_source_identity, "frontend": args.frontend,
        "recover_adopted_manager": args.recover_adopted_manager,
    }
    route = ordinary_profile_route(args.root, args.payload)
    if route is None:
        return install(args.root, args.plugin, payload=args.payload, **options)
    from runtime_install_admission import install_ordinary_profile
    from runtime_install_governance import InstallationRefused
    import versioned_runtime_source as source

    package_version = source.payload_package_version(args.plugin, "agent-worktrees")
    frontend_source = source.read_source_identity(args.plugin, package_version, plugin="agent-worktrees")
    if frontend_source is None or source.manifest_fields(frontend_source) != args.expected_source_identity:
        raise InstallationRefused("Profile installation requires the exact attributed frontend source")
    installation, policy = route
    return install_ordinary_profile(installation=installation, policy=policy, **options)


def adopt_broker(root: Path, slot: Path) -> None:
    """Adopt before publication or callbacks, with the complete slot retained."""
    if os.name != "nt" or os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") == "1":
        return
    import versioned_runtime as runtime
    from update_driver import core

    with custody(required=True) as owner:
        owner = cast("BorrowedCustody", owner)
        owner.assert_owned()
        python = runtime.slot_python(root, slot.name)
        if python is None:
            raise RuntimeError("Constructed Worktrees has no broker adoption interpreter")
        command = [
            str(python), "-I", "-m", "update_driver.windows_broker",
            "--runtime-root", str(root), "--slot", str(slot),
            "--execution-root", str(core.default_root()),
        ]
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW"),
            env=child_environment(),
        )
        try:
            stdout, stderr = process.communicate()
        except BaseException:
            _settle(process.communicate)
            raise
        if process.returncode:
            if stderr:
                print(stderr, end="", file=sys.stderr, flush=True)
            raise RuntimeError(f"Constructed Worktrees broker adoption failed ({process.returncode})")
        receipt = json.loads(stdout)
        if not isinstance(receipt, dict) or set(receipt) != {"adopted"} or receipt["adopted"] is not True:
            raise RuntimeError("Constructed Worktrees returned no broker adoption receipt")
        owner.assert_owned()


def _settle(wait: Callable[[], T]) -> T:
    while True:
        try:
            return wait()
        except (KeyboardInterrupt, SystemExit):
            continue


def _source_digest(payload: Path) -> str:
    import installer_engine as engine
    import versioned_runtime as runtime

    return runtime.fingerprint_source(engine._source_files(engine._package_roots(payload)))


def _admission_digest(args: argparse.Namespace) -> str:
    if args.action != "stamp":
        return _source_digest(args.payload)
    import versioned_runtime_source as source

    for name in (source.SOURCE_FILE, "snapshot-provenance.json"):
        path = args.payload / name
        if not os.path.lexists(path):
            continue
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            raise RuntimeError("Worktrees stamp source metadata is not an ordinary file")
    qualified = os.path.lexists(args.payload / source.SOURCE_FILE)
    excluded = {".git", "__pycache__", ".venv", "node_modules", "build", "dist",
                ".pytest_cache", ".mypy_cache", "tests"}
    files = []

    def scan_error(error: OSError) -> None:
        raise error

    def require_ordinary(path: Path, *, directory: bool) -> None:
        info = path.lstat()
        if (
            not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            raise RuntimeError("Worktrees stamp source contains a nonordinary entry")

    require_ordinary(args.payload, directory=True)
    for current, directories, names in os.walk(args.payload, onerror=scan_error, followlinks=False):
        parent = Path(current)
        # Match the ordinary stamp copier; source-qualified snapshots copy the entire tree.
        if not qualified:
            directories[:] = [
                name for name in directories
                if name.casefold() != "__pycache__"
                and not (parent == args.payload and name.casefold() in excluded)
            ]
            if parent == args.payload:
                names = [name for name in names if name.casefold() not in excluded]
        for name in directories:
            require_ordinary(parent / name, directory=True)
        for name in names:
            path = parent / name
            require_ordinary(path, directory=False)
            files.append(path)
    if not files:
        raise RuntimeError("Worktrees stamp source is empty")
    return cast(str, source._runtime().fingerprint_source(files))


def _native_arguments(args: argparse.Namespace) -> list[str]:
    values = ["-Action", args.action, "-InstallDir", str(args.root.resolve())]
    for option in (
        "project_name", "bootstrap_python", "owner", "install_source", "input_timeout",
        "wheel_profile", "wheel_directory", "wheel_python", "wheel_uv",
    ):
        value = getattr(args, option, None)
        if value is not None:
            values.extend(["-" + "".join(word.title() for word in option.split("_")), str(value)])
    for option in ("force", "zero_downtime", "provision_missing_runtime", "remove_config", "runtime_only"):
        if getattr(args, option, False):
            values.append("-" + "".join(word.title() for word in option.split("_")))
    if getattr(args, "source_descriptor", None) is not None:
        values.extend(["-RuntimeSourceDescriptor", json.dumps(args.source_descriptor, sort_keys=True)])
    return values


def _uninstall_policy() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_worktrees_uninstall_policy", SCRIPTS / "uninstall-state.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Worktrees uninstall policy is unavailable")
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    return policy


def _uninstall_runtime(args: argparse.Namespace, owner: BorrowedCustody) -> int:
    from update_driver.windows_broker import remove

    if args.action != "uninstall":
        raise RuntimeError("Runtime removal requires the owning uninstall action")
    policy = _uninstall_policy()
    arguments = dict(
        payload_root=args.payload, plugin_id="agent-worktrees", root=args.root,
        shell=str(args.shell), profile=args.payload / "scripts" / "uninstall-profile.json",
        controller_custody=owner, purge=args.remove_config,
        project_name=args.project_name if args.project_name != "agent-worktrees" else None,
    )
    owner.assert_owned()
    admitted = policy.cleanup(**arguments, check_consumers=True)
    if args.check_removal:
        print(json.dumps(admitted), flush=True)
        return 0
    owner.assert_owned()
    remove(args.root)
    owner.assert_owned()
    result = policy.cleanup(**arguments, remove_runtime=True)
    owner.assert_owned()
    print(json.dumps(result), flush=True)
    return 0


def _selected_snapshot_current(args: argparse.Namespace) -> bool:
    selected = cast(Path | None, getattr(args, "selected_snapshot", None))
    absent = cast(bool, getattr(args, "expect_no_snapshot", False))
    if selected is None and not absent:
        return True
    pointer = args.root / "payload-dir"
    try:
        info = pointer.lstat()
    except FileNotFoundError:
        return absent
    except OSError:
        return False
    if absent:
        return False
    assert selected is not None
    try:
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            return False
        current = Path(pointer.read_text(encoding="utf-8-sig").strip())
        if not current.is_absolute() or not selected.is_absolute():
            return False
        return current.resolve(strict=True) == selected.resolve(strict=True) == cast(Path, args.payload).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False


def _execute(args: argparse.Namespace) -> int:
    from update_driver import ParticipantError, core

    with custody(required=True) as owner:
        owner = cast("BorrowedCustody", owner)
        request = cast("Request", core.status(owner.request_id, root=owner.root))
        arguments = _native_arguments(args)
        if request.state != "running":
            raise RuntimeError("Native installer has no running execution owner")
        if request.spec.backend == "engine-native-install":
            if (
                request.spec.argv != tuple(arguments)
                or request.spec.source != _admission_digest(args)
                or request.spec.project != str(args.root.resolve())
            ):
                raise RuntimeError("Native installation changed after driver admission")
        elif request.spec.backend == "source-recovery":
            argv = request.spec.argv
            if (
                len(argv) != 3 or argv[0] != "install"
                or not all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) for oid in argv[1:])
                or args.action not in {"install", "update", "repair"}
                or any(getattr(args, option, False) for option in ("remove_config", "check_removal", "remove_runtime"))
            ):
                raise RuntimeError("Execution owner (source-recovery) does not authorize this native Worktrees action")
        elif request.spec.backend not in {
            "manager", "engine", "engine-stage-update", "engine-reconcile-plugins",
            "engine-launch-update",
        }:
            raise RuntimeError(f"Execution owner does not authorize native Worktrees installation (backend={request.spec.backend!r})")
        owner.assert_owned()
        if not _selected_snapshot_current(args):
            print("::agent-worktrees-driver-reselect::", file=sys.stderr, flush=True)
            return 75
        if args.check_native:
            return 0
        if getattr(args, "check_removal", False) or getattr(args, "remove_runtime", False):
            return _uninstall_runtime(args, owner)
        environment = child_environment()
        environment.pop("AGENT_WORKTREES_FIRST_USE_NO_WAIT", None)
        environment.pop("AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT", None)
        environment[NATIVE_ENV] = "1"
        process = subprocess.Popen(
            [str(args.shell), "-NoLogo", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-File", str(args.payload / "scripts" / "install.ps1"),
             *arguments],
            env=environment, stdout=sys.stdout, stderr=sys.stderr,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW"),
        )
        try:
            code = process.wait()
        except BaseException:
            _settle(process.wait)
            raise
        try:
            owner.assert_owned()
        except ParticipantError as error:
            note = f"Native Worktrees installer child exited {code}; transaction custody is unconfirmed"
            add_note = getattr(error, "add_note", None)
            if callable(add_note):
                add_note(note)
            else:
                print(note, file=sys.stderr, flush=True)
            raise
        if code:
            print(f"Native Worktrees installer failed (exit {code})", file=sys.stderr, flush=True)
        return code


def _foreground(args: argparse.Namespace, driver: ModuleType) -> int:
    if any(os.environ.get(key) for key in (
        "COPILOT_EXTENSIONS_COMMAND_LIFECYCLE", "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION",
    )):
        raise RuntimeError("Native driver admission must precede publication custody")
    arguments = _native_arguments(args)
    digest = _admission_digest(args)
    command = [
        sys.executable, "-I", "-S", "-B", "-X", "utf8", str(SCRIPTS / "runtime_install_driver.py"),
        "--payload", str(args.payload), "--root", str(args.root),
        "--shell", str(args.shell), "--action", args.action, "--participant",
    ]
    for option in (
        "project_name", "bootstrap_python", "owner", "install_source", "input_timeout",
        "wheel_profile", "wheel_directory", "wheel_python", "wheel_uv",
    ):
        value = getattr(args, option, None)
        if value is not None:
            command.extend(["--" + option.replace("_", "-"), str(value)])
    if getattr(args, "selected_snapshot", None) is not None:
        command.extend(["--selected-snapshot", str(args.selected_snapshot)])
    if getattr(args, "expect_no_snapshot", False):
        command.append("--expect-no-snapshot")
    for option in ("force", "zero_downtime", "provision_missing_runtime", "remove_config", "runtime_only"):
        if getattr(args, option, False):
            command.append("--" + option.replace("_", "-"))
    if getattr(args, "source_descriptor", None) is not None:
        command.extend(["--source-descriptor", json.dumps(args.source_descriptor, sort_keys=True)])
    context = {key: os.environ[key] for key in CONTEXT_KEYS if key in os.environ}
    spec = driver.RequestSpec(
        "engine-native-install", tuple(arguments), project=str(args.root.resolve()),
        cwd=str(Path.cwd().resolve()), source=digest, context=tuple(context.items()),
    )
    runner = driver.TrustedRunner(
        tuple(command), str(Path.cwd().resolve()), context_keys=(*CONTEXT_KEYS, *TRANSIENT_KEYS),
    )
    if getattr(args, "fail_if_busy", False):
        try:
            request = driver.run_explicit(spec, runner=runner)
        except driver.StateError as error:
            reason = str(error)
            if reason not in {
                "request-local execution is busy; no request admitted",
                "request-local execution requires an idle queue; nothing replayed",
                "request-local execution requires an idle, unfenced queue; nothing replayed",
            }:
                raise
            if reason.startswith("request-local execution requires") and any(
                item.state in {"pending", "interrupted", "blocked"} and item.unresolved
                for item in driver.status()
            ):
                raise driver.InterruptedError(
                    "first-use installation is fenced by unsettled prior work",
                ) from error
            print("::agent-worktrees-driver-busy::", file=sys.stderr, flush=True)
            return 75
    else:
        request = driver.enqueue(spec, runner=runner)
        driver.drain()
    if hasattr(sys.stderr, "reconfigure"):
        # The durable log already contains native Windows line endings.
        sys.stderr.reconfigure(newline="")
    result = cast("Request", driver.wait(request.id, output=sys.stderr))
    if result.state != "completed" or result.exit_code is None:
        raise RuntimeError(f"Native Worktrees installation did not complete: {result.state}")
    return result.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--shell", required=True, type=Path)
    parser.add_argument("--action", required=True, choices=(
        "install", "update", "provision", "stamp", "repair", "dev", "dev-release", "uninstall",
    ))
    parser.add_argument("--project-name")
    parser.add_argument("--runtime-only", action="store_true")
    parser.add_argument("--bootstrap-python", type=Path)
    parser.add_argument("--owner", type=Path)
    parser.add_argument("--install-source", type=Path)
    for name in ("wheel-profile", "wheel-directory", "wheel-python", "wheel-uv"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--input-timeout", type=positive_input_timeout)
    parser.add_argument("--source-descriptor", type=json.loads, help=argparse.SUPPRESS)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--zero-downtime", action="store_true")
    parser.add_argument("--provision-missing-runtime", action="store_true")
    parser.add_argument("--remove-config", action="store_true")
    parser.add_argument("--participant", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fail-if-busy", action="store_true", help=argparse.SUPPRESS)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--selected-snapshot", type=Path, help=argparse.SUPPRESS)
    selection.add_argument("--expect-no-snapshot", action="store_true", help=argparse.SUPPRESS)
    inspection = parser.add_mutually_exclusive_group()
    inspection.add_argument("--check-native", action="store_true", help=argparse.SUPPRESS)
    inspection.add_argument("--check-removal", action="store_true", help=argparse.SUPPRESS)
    inspection.add_argument("--remove-runtime", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.runtime_only and (
        args.action not in ("install", "update") or args.project_name is not None
    ):
        parser.error("--runtime-only requires install/update without --project-name")
    if args.fail_if_busy and args.action not in ("stamp", "provision", "install"):
        parser.error("--fail-if-busy requires a first-use installation action")
    if (args.expect_no_snapshot or args.selected_snapshot is not None) and (
        args.action != "provision"
        or (args.selected_snapshot is not None and not args.selected_snapshot.is_absolute())
    ):
        parser.error("--selected-snapshot requires an absolute first-use provision source")
    if args.input_timeout is not None and not (args.install_source or args.wheel_profile):
        parser.error("--input-timeout requires an explicit installation input")
    if args.install_source and args.action not in ("install", "update", "provision", "repair"):
        parser.error("--install-source selects only installation, update, provisioning or independent repair")
    if args.install_source and not args.install_source.is_absolute():
        parser.error("--install-source requires an absolute snapshot")
    if args.source_descriptor is not None and not args.install_source:
        parser.error("--source-descriptor requires --install-source")
    if os.name != "nt":
        parser.error("Native Worktrees driver entry requires Windows")
    args.payload = args.payload.resolve(strict=True)
    args.root = args.root.resolve()
    if args.action == "uninstall":
        if sys.version_info < (3, 11):
            parser.error("Native Worktrees uninstall requires an external Python 3.11+ interpreter")
        _uninstall_policy().external_python(args.root)
        for value in (
            sys.executable, sys.prefix, sys.base_prefix,
            getattr(sys, "_base_executable", sys.executable), args.bootstrap_python,
        ):
            if value is not None and any(
                candidate.is_relative_to(args.root)
                for candidate in (Path(value).absolute(), Path(value).resolve(strict=True))
            ):
                parser.error("Native Worktrees uninstall interpreter must be outside the removable runtime")
    args.shell = args.shell.resolve(strict=True)
    if args.shell.name.lower() not in {"pwsh.exe", "powershell.exe"}:
        parser.error("Native Worktrees installation requires an exact PowerShell executable")
    if args.payload != SCRIPTS.parent:
        parser.error("Native installation uses only this executing payload")
    wheel_values = (args.wheel_profile, args.wheel_directory, args.wheel_python, args.wheel_uv)
    if any(value is not None for value in wheel_values):
        if (
            not all(wheel_values) or args.install_source is not None
            or args.action not in ("install", "update", "provision", "repair")
            or any(not value.is_absolute() for value in wheel_values)
            or args.wheel_python.resolve(strict=True) != Path(sys.executable).resolve(strict=True)
        ):
            parser.error("closed wheels require complete independent native inputs")
        from install_source import wheel_inputs, wheel_selection

        with wheel_inputs(args.wheel_profile, args.wheel_directory) as inputs:
            selected_wheels = json.dumps(
                wheel_selection(args.payload, "agent-worktrees", inputs),
                sort_keys=True, separators=(",", ":"),
            )
        key = "COPILOT_EXTENSIONS_NATIVE_WHEEL_SELECTION"
        if key in os.environ and os.environ[key] != selected_wheels:
            raise RuntimeError("Native wheel selection changed after driver admission")
        os.environ[key] = selected_wheels
    if args.install_source:
        from install_source import select_project
        import versioned_runtime_source as sources

        selected = select_project(args.install_source, "agent-worktrees")
        if selected.source_descriptor is None:
            parser.error("--install-source requires portable repository source provenance")
        if args.source_descriptor is not None and args.source_descriptor != selected.source_descriptor:
            parser.error("installation source repository changed after driver admission")
        if sources.read_source_identity(
            args.payload, selected.identity.package_version, plugin="agent-worktrees",
        ) != selected.identity:
            parser.error("invocation payload differs from selected installation source")
        args.source_descriptor = selected.source_descriptor
    driver = bootstrap(args.payload, stamp=args.action == "stamp")
    with custody() as owner:
        if owner is None:
            if args.participant or args.check_native or args.check_removal or args.remove_runtime:
                raise RuntimeError("Native installation participant requires live driver custody")
            return _foreground(args, driver)
        return _execute(args)


if __name__ == "__main__":
    raise SystemExit(main())
