"""First-touch native candidate staging, never activation or migration.

Uses the unchanged build-delivered versioned-runtime primitive. Inputs are
operator-owned: a pinned release descriptor, a platform-specific fully hashed
third-party lock and explicit uv TOML configuration. Receipts bind integrity,
not approval/signatures or store/queue rollback safety. Venvs are built at their
final paths; preexisting incomplete or conflicting slots are never repaired.
"""

from __future__ import annotations

import hashlib
import importlib as importlib
import json
import math
import os as os
import re
import shutil as shutil
import stat
import subprocess
import sys as sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path as Path
from typing import Any, IO, TypedDict, Protocol, TYPE_CHECKING, cast
from collections.abc import Iterator
from urllib.parse import urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from .config import load_config
from .release import verify_descriptor

_LIMIT = 1024 * 1024
_BUNDLED = {
    "agent-index-service", "agent-index", "agent-zdd", "agent-procutil", "agent-dropin-registry",
}
_RECEIPT = "candidate.json"
_OWNER = ".stage-owner.json"
_SCHEMA = "agent-index-service.candidate"


class CandidateError(ValueError):
    """Invalid inputs, unsafe slot mutation or failed candidate construction."""


class _CleanupUnconfirmed(CandidateError):
    """Preserve the owned slot when descendant termination cannot be proven."""


@dataclass(frozen=True)
class NativeBuildConfig:
    python: Path
    uv: Path
    third_party_lock: Path
    uv_config: Path
    timeout_seconds: float = 600.0

    def __post_init__(self) -> None:
        value = self.timeout_seconds
        if (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
        ):
            raise CandidateError("timeout_seconds must be finite and positive")


class RuntimeSlots(Protocol):
    def version_dir(self, root: Path, version: str) -> Path: ...
    def slot(self, root: Path, version: str, *, clean_incomplete: bool) -> Path: ...
    def slot_python(self, root: Path, version: str) -> Path | None: ...
    def read_marker(self, root: Path, version: str) -> dict[str, Any] | None: ...
    def is_complete(self, root: Path, version: str, *, expect_hash: str) -> bool: ...
    def mark_complete(self, root: Path, version: str, *, payload_hash: str) -> Path: ...


class OwnedJob(Protocol):
    def terminate_and_wait(self, timeout_seconds: float) -> None: ...


class OwnedProcess(Protocol):
    pid: int
    returncode: int | None
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def wait(self, timeout: float) -> int: ...


def _primitive() -> RuntimeSlots:
    try:
        return cast(RuntimeSlots, importlib.import_module("agent_index_service._versioned_runtime"))
    except ImportError as exc:
        raise CandidateError(
            "packaged versioned-runtime unavailable; build/install a wheel"
        ) from exc


@contextmanager
def _lease(root: Path) -> Iterator[None]:
    from zdd import CutoverLock, CutoverLockedError

    try:
        with CutoverLock(root):
            yield
    except CutoverLockedError as exc:
        raise CandidateError("candidate staging lease is held by another process") from exc


def _path(value: Path, *, file: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise CandidateError("paths must be absolute and must not contain parent traversal")
    for ancestor in (*reversed(path.parents), path):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        ):
            raise CandidateError("symlink/reparse ancestors are not allowed")
        if ancestor != path and not stat.S_ISDIR(info.st_mode):
            raise CandidateError("path ancestor must be a directory")
    if file and not path.is_file():
        raise CandidateError("required input must be an existing regular file")
    if not file and path.exists() and not path.is_dir():
        raise CandidateError("install root must be a directory")
    return path


def _overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _host_root(install_root: Path, host_config_path: Path) -> Path:
    root = _path(install_root)
    if root == Path(root.anchor):
        raise CandidateError("install root must be a dedicated directory, not a filesystem root")
    host_path = _path(host_config_path, file=True)
    host = load_config(host_path)
    for selected in (host.home, host.data, host.routing):
        _path(selected)
    if any(_overlap(root, selected) for selected in (
        host_path, host.home, host.data, host.routing,
    )):
        raise CandidateError("install root must not overlap host configuration/state/routing")
    return root


def _bytes(path: Path, *, label: str = "policy/receipt") -> bytes:
    with path.open("rb") as stream:
        value = stream.read(_LIMIT + 1)
    if len(value) > _LIMIT:
        raise CandidateError(f"{label} exceeds the 1 MiB limit")
    return value


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _file_hash(path: Path) -> str:
    _path(path, file=True)
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(block)
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino, after.st_size, after.st_mtime_ns,
    ):
        raise CandidateError("build tool changed while reading")
    return digest.hexdigest()


def _json(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise CandidateError("duplicate receipt key")
        value[key] = item
    return value


def _read_json(path: Path) -> Any:
    _path(path, file=True)
    return json.loads(_bytes(path), object_pairs_hook=_unique)


def _write(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class HashedRequirement(TypedDict):
    version: str
    extras: list[str]
    sha256: list[str]


def hashed_requirements(data: bytes) -> dict[str, HashedRequirement]:
    """Accept a resolved per-platform pip-style lock, no includes/options/markers."""
    try:
        text = data.decode("utf-8").replace("\\\r\n", " ").replace("\\\n", " ")
    except UnicodeDecodeError as exc:
        raise CandidateError("third-party lock must be UTF-8") from exc
    pins: dict[str, HashedRequirement] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s+--hash=", line)
        if len(parts) < 2 or any(
            re.fullmatch(r"sha256:[0-9a-f]{64}", part.strip()) is None for part in parts[1:]
        ):
            raise CandidateError("third-party lock requires sha256 hashes for every pin")
        try:
            requirement = Requirement(parts[0].strip())
        except InvalidRequirement as exc:
            raise CandidateError("invalid third-party requirement") from exc
        specs = list(requirement.specifier)
        name = canonicalize_name(requirement.name)
        if (
            requirement.url or requirement.marker is not None or len(specs) != 1
            or specs[0].operator != "==" or "*" in specs[0].version
            or name in _BUNDLED or name in pins
        ):
            raise CandidateError("lock must use unique exact third-party pins, no URLs or markers")
        pins[name] = {
            "version": str(Version(specs[0].version)),
            "extras": sorted(canonicalize_name(extra) for extra in requirement.extras),
            "sha256": sorted({part.strip().removeprefix("sha256:") for part in parts[1:]}),
        }
    if not pins:
        raise CandidateError("third-party lock must not be empty")
    return pins


def _lock_requirements(data: bytes) -> dict[str, str]:
    return {name: item["version"] for name, item in hashed_requirements(data).items()}


def _uv_policy(data: bytes) -> None:
    if TYPE_CHECKING:
        import tomli as tomllib
    else:
        try:
            import tomllib
        except ImportError:
            try:
                import tomli as tomllib
            except ImportError as exc:
                raise CandidateError("uv policy validation requires Python 3.11+ or tomli") from exc
    try:
        policy = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise CandidateError("uv configuration must be UTF-8") from exc
    except ValueError as exc:
        raise CandidateError("invalid explicit uv TOML configuration") from exc
    if not policy:
        raise CandidateError("explicit uv configuration must not be empty")
    pip = policy.get("pip", {})
    if not isinstance(pip, dict):
        raise CandidateError("uv pip policy must be a table")
    if any(section.get(key) is True for section in (policy, pip)
           for key in ("offline", "no-index")):
        return

    def explicit_index(value: Any) -> bool:
        if not isinstance(value, str) or not value or value != value.strip():
            return False
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        return (
            parsed.scheme in {"http", "https"} and bool(parsed.hostname)
        ) or (parsed.scheme == "file" and bool(parsed.path))

    if any(explicit_index(section.get(key)) for section in (policy, pip)
           for key in ("default-index", "index-url")):
        return
    indexes = policy.get("index", [])
    if isinstance(indexes, list) and any(
        isinstance(index, dict) and index.get("default") is True
        and explicit_index(index.get("url")) for index in indexes
    ):
        return
    raise CandidateError(
        "uv policy must explicitly select a default index or offline/no-index mode"
    )


def _platform_environment() -> dict[str, str]:
    """Only Windows OS execution prerequisites; no credentials/proxies/loaders."""
    if os.name != "nt":
        return {}
    return {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
    }


def _environment(
    scratch: Path, *, tool_paths: tuple[Path, ...] = (),
    platform: dict[str, str] | None = None,
) -> dict[str, str]:
    """No ambient credential/proxy/CA support: explicitly configured policy must suffice.

    Hosts needing additional authenticated/proxy/CA environment injection are not
    supported by this API; fail rather than inheriting unbound host authority.
    """
    env = dict(_platform_environment() if platform is None else platform)
    env["PATH"] = os.pathsep.join(dict.fromkeys(str(path) for path in tool_paths))
    env.update({
        "HOME": str(scratch), "USERPROFILE": str(scratch),
        "XDG_CONFIG_HOME": str(scratch / "config"), "XDG_CACHE_HOME": str(scratch / "cache"),
        "APPDATA": str(scratch / "config"), "LOCALAPPDATA": str(scratch / "cache"),
        "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch),
        "PYTHONDONTWRITEBYTECODE": "1", "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONUTF8": "1", "LANG": "C", "LC_ALL": "C",
        "AGENT_INDEX_HOME": str(scratch / "index"),
        "AGENT_INDEX_DATA_DIR": str(scratch / "index" / "data"),
        "AGENT_INDEX_ROUTING_DIR": str(scratch / "index" / "routing"),
        "AGENT_INDEX_CONFIG": str(scratch / "absent-config.yaml"),
        "AGENT_INDEX_DEVICE": "cpu", "AGENT_INDEX_ENGINE_MODE": "external",
        "AGENT_INDEX_SEARCH_IN_PROCESS": "0",
    })
    if os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") == "1":
        env["COPILOT_EXTENSIONS_TEST_CONTAINED"] = "1"
    return env


_CONTAINED_SUPERVISOR = """
import ctypes, os, signal, subprocess, sys, time
from pathlib import Path
# A subreaper retains double-forked/orphaned descendants without a new group.
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
    raise SystemExit(125)
def interrupted(signum, frame):
    raise TimeoutError()
signal.signal(signal.SIGTERM, interrupted)
signal.signal(signal.SIGINT, interrupted)
def descendants():
    table = {}
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / 'stat').read_text()
            fields = text[text.rfind(')') + 2:].split()
            table[int(entry.name)] = (int(fields[1]), fields[19], fields[0])
        except (OSError, ValueError, IndexError):
            continue
    owned, parents = {}, {os.getpid()}
    while True:
        added = {pid for pid, value in table.items()
                 if value[0] in parents and pid not in parents}
        if not added:
            return {pid: table[pid] for pid in owned}
        owned.update({pid: table[pid] for pid in added})
        parents.update(added)
code = 125
try:
    child = subprocess.Popen(sys.argv[2:], stdin=sys.stdin)
    try:
        code = child.wait(timeout=float(sys.argv[1]))
    except (subprocess.TimeoutExpired, TimeoutError):
        code = 124
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    until = time.monotonic() + 10
    while True:
        owned = descendants()
        for pid, identity in owned.items():
            try:
                text = Path(f'/proc/{pid}/stat').read_text()
                fields = text[text.rfind(')') + 2:].split()
                current = (int(fields[1]), fields[19], fields[0])
            except (OSError, ValueError, IndexError):
                continue
            if identity[2] != 'Z' and current == identity:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
            except ChildProcessError:
                break
        if not descendants():
            break
        if time.monotonic() >= until:
            code = 125
            break
        time.sleep(.02)
raise SystemExit(code if 0 <= code <= 255 else 1)
"""


def _operation(argv: list[str]) -> str:
    if "venv" in argv:
        return "venv creation"
    if "pip" in argv and "install" in argv:
        return "dependency installation"
    if "-c" in argv:
        return "isolated runtime probe"
    return "build operation"


def _start_token(pid: int) -> str | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        return text[text.rfind(")") + 2:].split()[19]
    except (OSError, IndexError):
        return None


def _terminate_supervisor(
    process: OwnedProcess, token: str | None, operation: str,
) -> None:
    if process.poll() is not None:
        code = cast(int, process.returncode)
        if code < 0 or code == 125:
            raise _CleanupUnconfirmed(f"{operation}: supervisor cleanup not confirmed")
        return
    if token is None or _start_token(process.pid) != token:
        raise _CleanupUnconfirmed(f"{operation}: supervisor identity lost; refusing signal")
    process.terminate()
    try:
        code = process.wait(timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise _CleanupUnconfirmed(
            f"{operation}: descendant cleanup could not be confirmed"
        ) from exc
    if code < 0 or code == 125:
        raise _CleanupUnconfirmed(f"{operation}: supervisor cleanup not confirmed")


def _teardown(
    process: OwnedProcess | None, job: OwnedJob | None,
    token: str | None, supervised: bool, operation: str,
) -> None:
    """Only a fully completed teardown authorizes removal of candidate files."""
    try:
        if job is not None:
            job.terminate_and_wait(15.0)
        elif process is not None and supervised:
            _terminate_supervisor(process, token, operation)
        elif process is not None:
            raise _CleanupUnconfirmed(f"{operation}: Windows Job containment unavailable")
        if process is not None:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired as exc:
                raise _CleanupUnconfirmed(
                    f"{operation}: direct process exit could not be confirmed"
                ) from exc
    except BaseException as exc:
        if isinstance(exc, _CleanupUnconfirmed):
            raise
        raise _CleanupUnconfirmed(
            f"{operation}: descendant cleanup could not be confirmed ({type(exc).__name__})"
        ) from exc


def _run(
    argv: list[str], *, cwd: Path, env: dict[str, str], deadline: float,
    input_stream: IO[bytes] | None = None,
    operation_label: str | None = None,
) -> str:
    from agent_procutil import (
        contained_test_mode,
        no_window_kwargs,
        spawn_sync_in_kill_on_close_job,
    )

    operation = operation_label or _operation(argv)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CandidateError(f"{operation}: timeout before spawn")
    kwargs = no_window_kwargs()
    contained = contained_test_mode()  # Parent authority, not a caller-supplied child env.
    private_group = os.name != "nt" and not contained
    supervised = os.name != "nt"
    if supervised and (sys.platform != "linux" or not Path("/proc/self/stat").is_file()):
        raise CandidateError(
            f"{operation}: staging supports Windows and Linux only; "
            "owned descendant supervision is unavailable on this platform"
        )
    if private_group:
        kwargs["start_new_session"] = True
    command = ([sys.executable, "-I", "-B", "-c", _CONTAINED_SUPERVISOR,
                str(remaining), *argv] if supervised else argv)
    # Output is bounded on disk/read and never relayed as an error: uv may print credentials.
    output = cwd / f".build-output-{uuid.uuid4().hex}"
    process = job = token = None
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            try:
                process, job = spawn_sync_in_kill_on_close_job(
                    command, cwd=cwd, env=env,
                    stdin=input_stream if input_stream is not None else subprocess.DEVNULL,
                    stdout=stream, stderr=subprocess.DEVNULL,
                    require_job=True, allow_breakaway=False, **kwargs,
                )
            except BaseException as exc:
                # A shared spawn helper can raise after creating a suspended child.
                raise _CleanupUnconfirmed(
                    f"{operation}: child creation/ownership could not be confirmed"
                ) from exc
            if supervised:
                token = _start_token(process.pid)
            if os.name == "nt" and job is None:
                raise _CleanupUnconfirmed(f"{operation}: Windows Job containment unavailable")
            while process.poll() is None:
                if time.monotonic() >= deadline:
                    raise CandidateError(f"{operation}: timeout")
                if output.stat().st_size > _LIMIT:
                    raise CandidateError(f"{operation}: output limit exceeded")
                time.sleep(0.05)
            code = process.returncode
            if code:
                if supervised and (code == 125 or code < 0):
                    raise _CleanupUnconfirmed(f"{operation}: descendant supervision failure")
                classification = (
                    " (timeout)" if supervised and code == 124 else
                    " (descendant supervision failure)" if supervised and code == 125 else ""
                )
                raise CandidateError(f"{operation}: exit status {code}{classification}")
        return _bytes(output, label=f"{operation} output").decode("utf-8")
    finally:
        try:
            _teardown(process, job, token, supervised, operation)
        finally:
            # Even unconfirmed descendant teardown cannot leave removable secret output behind.
            try:
                cleanup_deadline = time.monotonic() + 5
                while True:
                    try:
                        output.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        if time.monotonic() >= cleanup_deadline:
                            raise _CleanupUnconfirmed(
                                f"{operation}: output handles remained open after cleanup"
                            ) from None
                        time.sleep(0.05)
            except BaseException as exc:
                raise _CleanupUnconfirmed(f"{operation}: output cleanup unconfirmed") from exc


def _long_path(path: Path) -> str:
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


def _remove_owned_tree(
    target: Path, *, slot: Path, owner: dict[str, Any], primitive: RuntimeSlots,
    root: Path, version: str,
) -> None:
    """Delete only this transaction's scratch or incomplete slot, retaining its fence."""
    if target not in {slot, slot / "build-state"}:
        raise _CleanupUnconfirmed("cleanup target is outside owned staging paths")
    until = time.monotonic() + 5
    owner_removed = False
    while True:
        try:
            _path(slot)
            _path(target)
            if primitive.read_marker(root, version) is not None:
                raise _CleanupUnconfirmed("refusing cleanup of completed candidate")
            if not owner_removed and _read_json(slot / _OWNER) != owner:
                raise _CleanupUnconfirmed("cleanup ownership mismatch")
        except (OSError, CandidateError) as exc:
            raise _CleanupUnconfirmed("owned cleanup safety revalidation failed") from exc
        try:
            if target == slot:
                # Keep the ownership receipt until every other member is gone.
                if not owner_removed:
                    for entry in slot.iterdir():
                        if entry.name == _OWNER:
                            continue
                        if (
                            os.name != "nt" and entry == slot / "lib64"
                            and stat.S_ISLNK(entry.lstat().st_mode)
                            and os.readlink(entry) == "lib"
                        ):
                            _path(slot / "lib")  # Target stays within the owned slot.
                            os.unlink(entry)  # Do not traverse the standard venv alias.
                            continue
                        _path(entry, file=entry.is_file())
                        if entry.is_dir():
                            shutil.rmtree(_long_path(entry))
                        else:
                            os.unlink(_long_path(entry))
                    os.unlink(_long_path(slot / _OWNER))
                    owner_removed = True
                os.rmdir(_long_path(slot))
            elif target.exists():
                shutil.rmtree(_long_path(target))
            return
        except OSError as exc:
            if (
                getattr(exc, "winerror", None) not in {5, 32, 145}
                or time.monotonic() >= until
            ):
                raise _CleanupUnconfirmed(
                    "owned staging cleanup failed; completion withheld"
                ) from exc
            time.sleep(0.05)


_PROBE = """
import importlib, json, os
from importlib.metadata import distributions
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
installed = {canonicalize_name(d.metadata['Name']): d for d in distributions()}
pins = json.loads(os.environ['STAGING_EXPECTED_PINS'])
extra_pins = json.loads(os.environ['STAGING_EXPECTED_EXTRAS'])
for name, version in pins.items():
    assert name in installed and Version(installed[name].version) == Version(version), name
for name, dist in installed.items():
    extras = ['', *extra_pins.get(name, [])]
    if name == 'agent-index-service': extras += ['native']
    if name == 'agent-index': extras += ['store', 'server']
    for raw in dist.requires or []:
        req = Requirement(raw)
        if req.marker is not None and not any(req.marker.evaluate({'extra': e}) for e in extras):
            continue
        target = canonicalize_name(req.name)
        assert req.url is None and target in installed, target
        assert req.specifier.contains(installed[target].version, prereleases=True), target
        provided = {canonicalize_name(e) for e in
                    installed[target].metadata.get_all('Provides-Extra', [])}
        assert {canonicalize_name(e) for e in req.extras} <= provided, target
for module in ('fastapi','uvicorn','pydantic','numpy','pyarrow','lancedb','tree_sitter',
               'agent_index_service','agent_index.config','agent_index.indexing.task_store',
               'agent_index.indexing.runner','zdd','agent_procutil','dropin_registry',
               'agent_index_service._versioned_runtime'):
    importlib.import_module(module)
from agent_index.config import SOURCE_MODE_ENV
assert SOURCE_MODE_ENV == 'AGENT_INDEX_SOURCE_MODE'
import agent_index_service
assert Version(agent_index_service.__version__) == Version(pins['agent-index-service'])
if 'fleet' in extra_pins.get('agent-index-service', []):
    for module in ('agent_index.fleet_backend', 'agent_index.fleet_http',
                   'agent_index.fleet_tls', 'fleet_manager.gateway_auth'):
        importlib.import_module(module)
print(json.dumps({'validated': True, 'versions': {n: installed[n].version for n in pins}}))
"""

_CPU_QUERY_PROBE = """
import torch
if torch.version.cuda is not None or torch.version.hip is not None:
    raise RuntimeError('CPU query staging requires a CPU-only torch build')
importlib.import_module('sentence_transformers')
from agent_index_engine.query_embedder import InProcessQueryEmbedder
assert callable(InProcessQueryEmbedder)
"""


def _copy(source: Path, target: Path, expected: str) -> None:
    _path(source, file=True)
    before = source.stat()
    digest = hashlib.sha256()
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        for block in iter(lambda: incoming.read(256 * 1024), b""):
            digest.update(block)
            outgoing.write(block)
    after = source.stat()
    if (
        digest.hexdigest() != expected
        or (before.st_ino, before.st_size, before.st_mtime_ns)
        != (after.st_ino, after.st_size, after.st_mtime_ns)
    ):
        raise CandidateError("release source changed while snapshotting")
    try:
        _path(source, file=True)
    except (OSError, CandidateError) as exc:
        raise CandidateError("release source changed while snapshotting") from exc


def _receipt(
    slot: Path, primitive: RuntimeSlots, root: Path, version: str,
) -> dict[str, Any] | None:
    value = _read_json(slot / _RECEIPT)
    keys = {
        "schema", "schema_version", "version", "source_commit", "identity",
        "descriptor_sha256", "lock_sha256", "build_policy_sha256",
    }
    if (
        not isinstance(value, dict) or set(value) not in (keys, keys | {"profile"})
        or value.get("profile", "native") not in ("native", "cpu-query")
        or value["schema"] != _SCHEMA
        or type(value["schema_version"]) is not int or value["schema_version"] != 1
        or value["version"] != version
        or re.fullmatch(r"[0-9a-f]{40}", str(value["source_commit"])) is None
        or any(re.fullmatch(r"[0-9a-f]{64}", str(value[key])) is None for key in (
            "identity", "descriptor_sha256", "lock_sha256", "build_policy_sha256",
        ))
        or not primitive.is_complete(root, version, expect_hash=value["identity"])
        or primitive.slot_python(root, version) is None
    ):
        return None
    identity_input = {key: item for key, item in value.items() if key != "identity"}
    if _hash(_json(identity_input)) != value["identity"]:
        return None
    descriptor = verify_descriptor(
        slot / "artifacts" / "release.json", expected_source_commit=value["source_commit"],
        profile=value.get("profile", "native"),
    )
    if (
        _hash(_json(descriptor)) != value["descriptor_sha256"]
        or _hash(_bytes(slot / "artifacts" / "third-party.txt")) != value["lock_sha256"]
    ):
        return None
    return value


def _result(
    root: Path, version: str, primitive: RuntimeSlots, state: str, receipt: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": _SCHEMA, "schema_version": 1, "state": state,
        "version": version, "source_commit": receipt["source_commit"],
        "identity": receipt["identity"], "slot": str(primitive.version_dir(root, version)),
        "python": str(primitive.slot_python(root, version)),
    }


def stage_candidate(
    descriptor_path: Path, *, expected_source_commit: str, install_root: Path,
    host_config_path: Path, build: NativeBuildConfig, profile: str = "native",
) -> dict[str, Any]:
    """Build a new final-path runtime; never activate or repair an existing slot."""
    try:
        if profile not in ("native", "cpu-query"):
            raise CandidateError("native staging profile must be native or cpu-query")
        root = _host_root(install_root, host_config_path)
        inputs = [_path(path, file=True) for path in (
            descriptor_path, build.python, build.uv, build.third_party_lock, build.uv_config,
        )]
        descriptor_path, python, uv, lock_path, config_path = inputs
        if any(_overlap(root, path) for path in (*inputs, descriptor_path.parent)):
            raise CandidateError("install root overlaps bundle/tool/build-policy inputs")
        descriptor = verify_descriptor(
            descriptor_path, expected_source_commit=expected_source_commit, profile=profile,
        )
        lock_bytes, config_bytes = _bytes(lock_path), _bytes(config_path)
        pins = _lock_requirements(lock_bytes)
        if profile == "cpu-query" and (
            set(pins) & {item["distribution"] for item in descriptor["artifacts"]}
            or not {"torch", "sentence-transformers"} <= pins.keys()
        ):
            raise CandidateError("CPU query lock must pin inference dependencies without first-party overrides")
        _uv_policy(config_bytes)
        platform = _platform_environment()
        policy = {
            "python": str(python), "uv": str(uv), "uv_config_sha256": _hash(config_bytes),
            "python_sha256": _file_hash(python), "uv_sha256": _file_hash(uv),
            "native_extras": ["native", "server", "store"],
            "platform_environment": platform, "locale": "C",
        }
        receipt = {
            "schema": _SCHEMA, "schema_version": 1, "version": descriptor["service_version"],
            **({"profile": profile} if profile != "native" else {}),
            "source_commit": descriptor["source_commit"],
            "descriptor_sha256": _hash(_json(descriptor)), "lock_sha256": _hash(lock_bytes),
            "build_policy_sha256": _hash(_json(policy)),
        }
        identity_input = dict(receipt)
        receipt["identity"] = _hash(_json(identity_input))
        primitive = _primitive()
        version = descriptor["service_version"]
        deadline = time.monotonic() + build.timeout_seconds
        root.mkdir(parents=True, exist_ok=True)
        _path(root)
        with _lease(root):
            _path(root)
            slot = primitive.version_dir(root, version)
            _path(slot)
            if slot.exists():
                context = f"candidate {version} at {slot}"
                marker = primitive.read_marker(root, version)
                if marker is None:
                    raise CandidateError(f"{context}: preexisting incomplete candidate preserved")
                if not (slot / _RECEIPT).exists():
                    raise CandidateError(f"{context}: missing candidate receipt; slot preserved")
                try:
                    existing = _receipt(slot, primitive, root, version)
                except (OSError, ValueError) as exc:
                    raise CandidateError(
                        f"{context}: invalid candidate receipt/integrity; slot preserved"
                    ) from exc
                if existing is None:
                    raise CandidateError(
                        f"{context}: invalid candidate receipt/completeness; slot preserved"
                    )
                if existing != receipt:
                    raise CandidateError(f"{context}: candidate identity conflict; slot preserved")
                return _result(root, version, primitive, "already_staged", receipt)
            slot.parent.mkdir(parents=True, exist_ok=True)
            _path(slot.parent)
            slot.mkdir()  # Exclusive reservation at the venv's permanent location.
            owner = {
                "token": uuid.uuid4().hex, "pid": os.getpid(), "identity": receipt["identity"],
            }
            try:
                _write(slot / _OWNER, owner)
            except BaseException:
                slot.rmdir()  # Only remove the empty, newly reserved directory.
                raise
            try:
                if primitive.slot(root, version, clean_incomplete=False) != slot:
                    raise CandidateError("canonical primitive returned an unexpected slot")
                artifacts = slot / "artifacts"
                artifacts.mkdir()
                for artifact in descriptor["artifacts"]:
                    _copy(descriptor_path.parent / artifact["file"],
                          artifacts / artifact["file"], artifact["sha256"])
                snapshot = artifacts / "release.json"
                _write(snapshot, descriptor)
                if verify_descriptor(
                    snapshot, expected_source_commit=expected_source_commit, profile=profile,
                ) != descriptor:
                    raise CandidateError("snapshotted release differs from verified input")
                (artifacts / "third-party.txt").write_bytes(lock_bytes)
                scratch = slot / "build-state"
                scratch.mkdir()
                env = _environment(
                    scratch, tool_paths=(python.parent, uv.parent), platform=platform,
                )
                if time.monotonic() >= deadline:
                    raise CandidateError("candidate build timeout")
                base = [str(uv), "--config-file", str(config_path),
                        "--cache-dir", str(scratch / "cache")]
                if _hash(_bytes(config_path)) != policy["uv_config_sha256"]:
                    raise CandidateError("uv policy changed before build")
                if (
                    _file_hash(python) != policy["python_sha256"]
                    or _file_hash(uv) != policy["uv_sha256"]
                ):
                    raise CandidateError("build tool changed before execution")
                # This exclusive new reservation contains receipts/artifacts, not a prior venv.
                _run([*base, "venv", "--python", str(python), "--no-python-downloads",
                      "--allow-existing", str(slot)],
                     cwd=slot, env=env, deadline=deadline)
                interpreter = primitive.slot_python(root, version)
                if interpreter is None:
                    raise CandidateError("venv did not create a slot interpreter")
                env["PATH"] = os.pathsep.join(dict.fromkeys((
                    str(interpreter.parent), str(python.parent), str(uv.parent),
                )))
                pip = [*base, "pip", "install", "--python", str(interpreter), "--no-deps",
                       "--only-binary", ":all:"]
                _run([*pip, "--require-hashes", "-r", str(artifacts / "third-party.txt")],
                     cwd=slot, env=env, deadline=deadline)
                wheels = [str(artifacts / item["file"]) + (
                    "[native]" if item["distribution"] == "agent-index-service" else ""
                ) for item in descriptor["artifacts"]]
                _run([*pip, "--no-index", *wheels], cwd=slot, env=env, deadline=deadline)
                pins.update({item["distribution"]: item["version"]
                             for item in descriptor["artifacts"]})
                env["STAGING_EXPECTED_PINS"] = json.dumps(pins)
                extras = {}
                lock_text = lock_bytes.decode().replace("\\\r\n", " ").replace("\\\n", " ")
                for line in lock_text.splitlines():
                    if line.strip() and not line.strip().startswith("#"):
                        req = Requirement(re.split(r"\s+--hash=", line.strip())[0])
                        extras[canonicalize_name(req.name)] = sorted(req.extras)
                env["STAGING_EXPECTED_EXTRAS"] = json.dumps(extras)
                probe_code = _PROBE + (_CPU_QUERY_PROBE if profile == "cpu-query" else "")
                output = _run([str(interpreter), "-I", "-B", "-c", probe_code],
                              cwd=slot, env=env, deadline=deadline)
                probe = json.loads(output, object_pairs_hook=_unique)
                if (
                    not isinstance(probe, dict) or probe.get("validated") is not True
                    or not isinstance(probe.get("versions"), dict)
                    or set(probe["versions"]) != set(pins)
                    or any(Version(probe["versions"][key]) != Version(value)
                           for key, value in pins.items())
                ):
                    raise CandidateError("isolated native/dependency/version probe failed")
                if _hash(_bytes(config_path)) != policy["uv_config_sha256"]:
                    raise CandidateError("uv policy changed during build")
                _remove_owned_tree(
                    scratch, slot=slot, owner=owner, primitive=primitive,
                    root=root, version=version,
                )
                if (
                    _file_hash(python) != policy["python_sha256"]
                    or _file_hash(uv) != policy["uv_sha256"]
                ):
                    raise CandidateError("build tool changed during build")
                if time.monotonic() >= deadline:
                    raise CandidateError("candidate build timeout before completion")
                _write(slot / _RECEIPT, receipt)
                primitive.mark_complete(root, version, payload_hash=receipt["identity"])
                return _result(root, version, primitive, "staged", receipt)
            except BaseException as exc:
                # A failed call may remove only its own freshly reserved incomplete slot.
                _path(slot)
                if (
                    not isinstance(exc, _CleanupUnconfirmed)
                    and primitive.read_marker(root, version) is None
                    and _read_json(slot / _OWNER) == owner
                ):
                    _remove_owned_tree(
                        slot, slot=slot, owner=owner, primitive=primitive,
                        root=root, version=version,
                    )
                raise
    except CandidateError:
        raise
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        raise CandidateError(f"candidate staging failed ({type(exc).__name__})") from exc


def inspect_candidates(install_root: Path, *, host_config_path: Path) -> dict[str, Any]:
    """Read candidate receipts/completeness without selecting a runtime or creating files."""
    try:
        root = _host_root(install_root, host_config_path)
        candidates = []
        if root.exists():
            primitive = None
            versions = root / "versions"
            _path(versions)
            if versions.exists():
                for slot in sorted(versions.iterdir()):
                    _path(slot)
                    version = slot.name
                    try:
                        if not (slot / ".install-complete.json").exists():
                            value, state = None, "incomplete"
                        else:
                            if primitive is None:
                                primitive = _primitive()
                            value = (
                                _receipt(slot, primitive, root, version)
                                if primitive.read_marker(root, version) is not None else None
                            )
                            state = "staged" if value else "invalid"
                    except FileNotFoundError:
                        value, state = None, "invalid"
                    except (CandidateError, ValueError):
                        value, state = None, "invalid"
                    candidates.append({
                        "version": version, "state": state, "slot": str(slot),
                        "identity": value["identity"] if value else None,
                        "source_commit": value["source_commit"] if value else None,
                    })
        return {"schema": _SCHEMA, "schema_version": 1,
                "install_root": str(root), "candidates": candidates}
    except CandidateError:
        raise
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        raise CandidateError(f"candidate inspection failed ({type(exc).__name__})") from exc
