"""Execution observation for the explicitly admitted in-process unit packet."""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
from pathlib import Path
from collections.abc import Callable, Iterator, Sequence
from importlib.machinery import ModuleSpec
from types import CodeType, FrameType, ModuleType
from typing import Any, NoReturn, TYPE_CHECKING, cast

from coverage import CoveragePlugin

if TYPE_CHECKING:
    from coverage import Coverage
    import pytest

from promotion_unit_contract import UnitEvidenceError


def path_spelling(value: str, platform: str) -> str:
    if platform == "win32":
        if value.startswith("\\\\?\\UNC\\"):
            return "\\\\" + value[8:]
        if value.startswith("\\\\?\\") and len(value) > 6 and value[5:7] == ":\\":
            return value[4:]
    return value


def canonical_path(value: str | os.PathLike[str]) -> Path:
    return Path(path_spelling(str(Path(value).resolve()), sys.platform))


EXCLUSIONS = "PROMOTION_UNIT_EXCLUSIONS"

_REFUSED_PREFIXES = ("subprocess.", "socket.", "os.exec", "os.spawn", "os.fork")
_REFUSED_EXACT = frozenset({"os.system", "os.posix_spawn", "pty.spawn", "ctypes.dlopen"})
_MUTATIONS: dict[str, tuple[tuple[int, int | None], ...]] = {
    "os.mkdir": ((0, 2),), "os.remove": ((0, 1),), "os.rmdir": ((0, 1),),
    "os.rename": ((0, 2), (1, 3)), "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),), "os.truncate": ((0, None),), "os.utime": ((0, 3),),
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_IGNORED_EVENTS = frozenset({
    "object.__getattr__", "builtins.id", "compile", "exec",
    "os.putenv", "os.unsetenv", "os.scandir", "os.listdir",
    "import", "object.__setattr__", "shutil.copyfile", "shutil.copystat",
    "pathlib.Path.glob", "pathlib.Path.rglob", "gc.get_objects",
    "sys._getframe", "code.__new__", "function.__new__",
})


def in_file_exclusions(items: Sequence[pytest.Item]) -> set[str]:
    """Node IDs a packet file excludes in its own source, each with a reason.

    A packet module may set ``PROMOTION_UNIT_EXCLUSIONS`` to a mapping from a
    node name relative to the file (``Class::test[param]``) to the reason the
    case cannot run in-process. An entry that names no collected node fails.
    """
    import pytest

    collected = {item.nodeid for item in items}
    excluded: set[str] = set()
    seen: set[str] = set()
    for item in items:
        path = item.nodeid.partition("::")[0]
        module = item.getparent(pytest.Module)
        if path in seen or module is None:
            continue
        seen.add(path)
        declared: object = getattr(module.obj, EXCLUSIONS, None)
        if declared is None:
            continue
        if not isinstance(declared, dict) or not declared or any(
            not isinstance(name, str) or not name or not isinstance(reason, str) or not reason.strip()
            for name, reason in cast(dict[object, object], declared).items()
        ):
            raise UnitEvidenceError(f"{path}: {EXCLUSIONS} must map node names to reasons")
        for name in cast(dict[str, str], declared):
            node = f"{path}::{name}"
            if node not in collected:
                raise UnitEvidenceError(f"unit exclusion names no collected node: {node}")
            excluded.add(node)
    return excluded


class _OpenPaths(threading.local):
    def __init__(self) -> None:
        self.paths: list[tuple[str, Path]] = []


class UnitRun(CoveragePlugin):
    def __init__(
        self, coverage: Coverage, root: Path, sources: dict[str, Any] | None, temporary: Path,
        *, nodes: Sequence[str] = (), test_files: Sequence[str] = (),
    ) -> None:
        # sources=None selects derived evidence: every test file is collected
        # and every file read is recorded for policy admission after the run.
        if (sources is None) != bool(test_files) or (sources is None and nodes):
            raise UnitEvidenceError("unit observation needs either an admitted inventory or test files")
        self.coverage = coverage
        self.root = canonical_path(root)
        self.sources = sources
        self.temporary = canonical_path(temporary)
        self.nodes = tuple(nodes)
        self.test_files = tuple(test_files)
        self.opened_sources: set[str] = set()
        self.opened_files: set[str] = set()
        self.collected: list[str] = []
        self.reports: list[dict[str, str]] = []
        self.effects: list[str] = []
        self.active = False
        self.call_code: CodeType | None = None
        self.call_node: str | None = None
        self._os_open = os.open
        self._open_state = _OpenPaths()
        self._is_win = sys.platform == "win32"
        self._temp_disjoint = (
            not self.temporary.is_relative_to(self.root)
            and not self.root.is_relative_to(self.temporary)
        )
        temp_str = str(self.temporary)
        temp_norm = os.path.normcase(temp_str)
        self._temp_raw_prefix = temp_str if temp_str.endswith(os.sep) else temp_str + os.sep
        self._temp_norm_prefix = temp_norm if temp_norm.endswith(os.sep) else temp_norm + os.sep
        self._pytest_norm_prefix = self._temp_norm_prefix + "pytest" + os.sep
        self._global_temp_symlink = False
        self._symlink_buckets: set[str] = set()
        self._verified_root_reads: set[str] = set()

    def _temp_bucket(self, norm: str) -> str | None:
        if norm.startswith(self._pytest_norm_prefix):
            rest = norm[len(self._pytest_norm_prefix):]
            if not rest:
                return None
            sep_index = rest.find(os.sep)
            bucket = rest[:sep_index] if sep_index != -1 else rest
            return f"pytest:{bucket}" if bucket else None
        if norm.startswith(self._temp_norm_prefix):
            rest = norm[len(self._temp_norm_prefix):]
            sep_index = rest.find(os.sep)
            if sep_index > 0:
                return "sub:" + rest[:sep_index]
        return None

    def _fast_in_temp(self, name: str) -> bool:
        if not self._temp_disjoint or self._global_temp_symlink:
            return False
        candidate = name.replace("/", "\\") if self._is_win else name
        sep = os.sep
        if (
            ".." in candidate
            or (sep + sep) in candidate
            or (sep + "." + sep) in candidate
            or candidate.endswith(sep + ".")
        ):
            return False
        if candidate.startswith(self._temp_raw_prefix):
            if not self._symlink_buckets:
                return True
            norm = os.path.normcase(candidate) if self._is_win else candidate
            bucket = self._temp_bucket(norm)
            return bucket is not None and bucket not in self._symlink_buckets
        if self._is_win:
            norm = os.path.normcase(candidate)
            if norm.startswith(self._temp_norm_prefix):
                if not self._symlink_buckets:
                    return True
                bucket = self._temp_bucket(norm)
                return bucket is not None and bucket not in self._symlink_buckets
        return False

    def _mark_temp_symlink(self, destination: Path) -> None:
        bucket = self._temp_bucket(os.path.normcase(str(destination)))
        if bucket:
            self._symlink_buckets.add(bucket)
        else:
            self._global_temp_symlink = True

    @property
    def _open_paths(self) -> list[tuple[str, Path]]:
        return self._open_state.paths

    def refuse(self, effect: str) -> NoReturn:
        self.effects.append(effect)
        raise UnitEvidenceError(f"not an eligible unit effect: {effect}")

    def mutation_path(self, name: object, directory_fd: object = None) -> Path:
        if not isinstance(name, (str, bytes, os.PathLike)):
            self.refuse("unattributable filesystem mutation")
        path = Path(os.fsdecode(name))
        if not path.is_absolute() and directory_fd not in (None, -1):
            if type(directory_fd) is not int or directory_fd < 0 or sys.platform != "linux":
                self.refuse("unattributable directory-relative mutation")
            try:
                directory = Path(os.readlink(f"/proc/self/fd/{directory_fd}"))
            except OSError:
                self.refuse("unavailable directory-relative mutation identity")
            path = directory / path
        return canonical_path(path)

    def guarded_open(
        self, name: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int, mode: int = 0o777, *, dir_fd: int | None = None,
    ) -> int:
        if not self.active:
            return self._os_open(name, flags, mode, dir_fd=dir_fd)
        if not isinstance(name, (str, bytes, os.PathLike)):
            self.refuse("unattributable filesystem mutation")
        name = os.fspath(name)
        path = self.mutation_path(name, dir_fd)
        self._open_paths.append((os.fsdecode(name), path))
        try:
            self.audit("open", (name, None, flags))
            return self._os_open(name, flags, mode, dir_fd=dir_fd)
        finally:
            self._open_paths.pop()

    def guarded_extension(
        self, create: Callable[[Any, ModuleSpec], ModuleType],
    ) -> Callable[[Any, ModuleSpec], ModuleType]:
        """Refuse a repository extension module before its native code loads."""
        def create_module(loader: Any, spec: ModuleSpec) -> ModuleType:
            if self.active and spec.origin and canonical_path(spec.origin).is_relative_to(self.root):
                self.refuse("repository extension module load: " + spec.name)
            return create(loader, spec)

        return create_module

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.active or event in _IGNORED_EVENTS:
            return
        if event == "open":
            if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
                return
            name = os.fsdecode(args[0])
            mode, flags = args[1:3]
            if not self._open_paths:
                if self._fast_in_temp(name):
                    lowered = name.casefold()
                    if ".git" not in lowered and not lowered.endswith(".pyc"):
                        return
                writing_mode = (
                    isinstance(mode, str) and any(flag in mode for flag in "wax+")
                    or isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
                )
                if not writing_mode and isinstance(mode, str) and name in self._verified_root_reads:
                    return
            if self._open_paths and self._open_paths[-1][0] == name:
                path = self._open_paths[-1][1]
            else:
                path = Path(name)
                if not path.is_absolute() and mode is None:
                    self.refuse("unattributable descriptor-relative open")
                path = canonical_path(path)
            if ".git" in str(path).casefold() and ".git" in (part.casefold() for part in path.parts):
                self.refuse("actual Git storage access")
            writing = (
                isinstance(mode, str) and any(flag in mode for flag in "wax+")
                or isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
            )
            if writing and not path.is_relative_to(self.temporary):
                self.refuse("write outside synthetic unit temporary storage")
            is_pyc = path.suffix == ".pyc"
            if is_pyc:
                # A descriptor-relative open names its file through the descriptor, not the working directory.
                bytecode = path
                cached = name if Path(name).is_absolute() else str(bytecode)
                try:
                    cache_source = importlib.util.source_from_cache(cached)
                    if sys.platform == "win32" and sys.pycache_prefix and cache_source.startswith("\\?\\"):
                        restored = "\\" + cache_source
                        if (
                            not Path(restored).is_absolute()
                            or importlib.util.cache_from_source(restored) != cached
                        ):
                            raise ValueError("invalid extended-path cache spelling")
                        cache_source = restored
                    elif (
                        sys.platform == "win32" and sys.pycache_prefix
                        and Path(cache_source).root == "\\" and not Path(cache_source).drive
                    ):
                        restored = self.root.drive + cache_source
                        if importlib.util.cache_from_source(restored) != cached:
                            raise ValueError("invalid drive-relative cache spelling")
                        cache_source = restored
                    path = canonical_path(cache_source)
                except ValueError:
                    self.refuse("unattributable Python bytecode")
                if self.sources is None and bytecode.is_relative_to(self.root) and bytecode.is_file():
                    # Derived evidence binds sources, not the bytes a repository cache would run,
                    # even beside a matching source; runner caches live outside the checkout.
                    self.refuse("repository bytecode")
            if path.is_relative_to(self.root):
                relative = path.relative_to(self.root).as_posix()
                is_file = None
                # Failed or pseudo-path opens (for example "<unknown>") read nothing.
                if not writing:
                    if relative in self.opened_files:
                        is_file = True
                    else:
                        is_file = path.is_file()
                        if is_file:
                            self.opened_files.add(relative)
                if path.suffix == ".py":
                    if self.sources is not None:
                        self.opened_sources.add(relative)
                        if relative not in self.sources:
                            self.refuse("unadmitted source read: " + relative)
                    elif not writing and is_file:
                        # A caught failed open of an optional module read nothing.
                        self.opened_sources.add(relative)
                if (
                    self._temp_disjoint and not self._open_paths and not writing and not is_pyc
                    and is_file and isinstance(mode, str) and name == str(path)
                ):
                    self._verified_root_reads.add(name)
            return
        if event in _MUTATIONS:
            rename_taints_dest = False
            if event == "os.rename" and self._symlink_buckets and not self._global_temp_symlink:
                src_arg = args[0]
                src_fd = args[2] if len(args) > 2 else None
                if src_fd in (None, -1) and isinstance(src_arg, (str, bytes, os.PathLike)):
                    src_name = os.fsdecode(src_arg)
                    if not self._fast_in_temp(src_name):
                        rename_taints_dest = True
                else:
                    rename_taints_dest = True
            for index, directory_index in _MUTATIONS[event]:
                directory_fd = args[directory_index] if directory_index is not None and len(args) > directory_index else None
                arg = args[index]
                if directory_fd in (None, -1) and isinstance(arg, (str, bytes, os.PathLike)):
                    if self._fast_in_temp(os.fsdecode(arg)):
                        if rename_taints_dest and index == 1:
                            self._mark_temp_symlink(Path(os.fsdecode(arg)))
                        continue
                resolved = self.mutation_path(arg, directory_fd)
                if not resolved.is_relative_to(self.temporary):
                    self.refuse("mutation outside synthetic unit temporary storage")
                if rename_taints_dest and index == 1:
                    self._mark_temp_symlink(resolved)
            return
        if event in ("os.link", "os.symlink"):
            if event == "os.symlink":
                destination = self.mutation_path(args[1], args[2] if len(args) > 2 else None)
                source = Path(os.fsdecode(args[0]))
                if not source.is_absolute():
                    source = destination.parent / source
            else:
                source = self.mutation_path(args[0], args[2] if len(args) > 2 else None)
                destination = self.mutation_path(args[1], args[3] if len(args) > 3 else None)
            if not all(canonical_path(path).is_relative_to(self.temporary) for path in (source, destination)):
                self.refuse("filesystem indirection outside synthetic temporary storage")
            self._mark_temp_symlink(destination)
            return
        if event.startswith(_REFUSED_PREFIXES) or event in _REFUSED_EXACT:
            self.refuse(event)

    def pytest_collect_directory(self, path: Path, parent: pytest.Collector) -> pytest.Directory | None:
        if path != self.root / "tools/promotion_unit_tests":
            return None
        import pytest

        files = self.test_files or tuple(dict.fromkeys(node.partition("::")[0] for node in self.nodes))
        root = self.root

        class AdmittedDirectory(pytest.Directory):
            def collect(directory: pytest.Directory) -> Iterator[pytest.Collector]:
                for name in files:
                    yield from directory.ihook.pytest_collect_file(
                        file_path=root / name, parent=directory,
                    )

        return AdmittedDirectory.from_parent(parent, path=path)

    def pytest_collection_modifyitems(
        self, session: pytest.Session, config: pytest.Config, items: list[pytest.Item],
    ) -> None:
        if self.sources is None:
            excluded = in_file_exclusions(items)
            if excluded:
                config.hook.pytest_deselected(items=[item for item in items if item.nodeid in excluded])
                items[:] = [item for item in items if item.nodeid not in excluded]
            return
        ranks = {node: rank for rank, node in enumerate(self.nodes)}
        selected = [item for item in items if item.nodeid in ranks]
        observed = [item.nodeid for item in selected]
        if (
            not ranks or len(ranks) != len(self.nodes)
            or len(observed) != len(set(observed)) or set(observed) != set(ranks)
        ):
            raise UnitEvidenceError("collected unit nodes differ from the exact admitted inventory")
        deselected = [item for item in items if item.nodeid not in ranks]
        items[:] = sorted(selected, key=lambda item: ranks[item.nodeid])
        if deselected:
            config.hook.pytest_deselected(items=deselected)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected = [item.nodeid for item in session.items]

    def ask_for_contexts(self, enabled: bool) -> None:
        """Let the tracer consult dynamic_context only during a call phase.

        The tracer calls the switcher on every Python call while no context
        is active, and only the call-phase test frame can start one, so not
        asking outside pytest_runtest_call..teardown records the same
        contexts. An unrecognized collector keeps asking: same data, slower.
        """
        collector = getattr(self.coverage, "_collector", None)
        tracers = getattr(collector, "tracers", None)
        if not isinstance(tracers, list):
            return
        switcher = getattr(collector, "should_start_context", None) if enabled else None
        for tracer in cast(list[object], tracers):
            if hasattr(tracer, "should_start_context"):
                setattr(tracer, "should_start_context", switcher)

    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        self.call_code = None
        self.call_node = None
        self.ask_for_contexts(False)

    def pytest_runtest_call(self, item: pytest.Function) -> None:
        function = getattr(item.obj, "__func__", item.obj)
        self.call_code = getattr(function, "__code__", None)
        self.call_node = item.nodeid
        if self.call_code is None:
            self.refuse("unit case must be a direct Python test function")
        self.ask_for_contexts(True)

    def pytest_runtest_teardown(self, item: pytest.Item) -> None:
        self.call_code = None
        self.call_node = None
        self.ask_for_contexts(False)

    def dynamic_context(self, frame: FrameType) -> str | None:
        if frame.f_code is self.call_code:
            # Once the test frame starts its call context, post-call pytest frames need not ask again.
            self.ask_for_contexts(False)
            return cast(str, self.call_node) + "|call"
        return None

    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> None:
        if call.when == "call":
            self.ask_for_contexts(False)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if hasattr(report, "wasxfail"):
            self.effects.append("xfail/xpass outcome is not positive unit evidence")
        self.reports.append({
            "node": report.nodeid, "phase": report.when, "outcome": report.outcome,
        })
