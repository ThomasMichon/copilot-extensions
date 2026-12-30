"""Select the packaged builder or a separately admitted release toolkit."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from collections.abc import Iterator

from agent_procutil._daemon_instance_owner import PrivateTemporaryDirectory

from . import promoted_footprint, source_config
from .runtime_source import ResolvedSource, SourceAcquisitionError, _git, _ordinary, acquire
from .runtime_source_config import RuntimeSource


_HELPER = "libs/versioned-runtime/standalone_build.py"
MANAGER_WHEEL_BUILDERS = (_HELPER, "worktree-manager/setup.py")
# These are the trusted counterparts of executable hooks, not candidate mirrors.
_BUILDERS = (
    *MANAGER_WHEEL_BUILDERS,
    "libs/agent-procutil/setup.py",
    "fleet-manager/setup.py",
    "services/chat/setup.py",
    "services/index/setup.py",
    "services/index/_build_runtime_resource.py",
    "plugins/agent-worktrees/setup.py",
    "plugins/agent-containers/setup.py",
    "plugins/agent-remote-driver/setup.py",
)
_PR_BUILDERS = ("services/pr/setup.py", "services/pr/_build_runtime_resource.py")


def application_builders(applications: tuple[str, ...]) -> tuple[str, ...]:
    # Keep optional PR service build hooks out of the Manager wheel.
    return (*_BUILDERS, *_PR_BUILDERS) if "agent-pull-requests-service" in applications else _BUILDERS


def _blob(data: bytes, *, length: int) -> str:
    # Git object identity, with no working-tree filters.
    digest = hashlib.sha256() if length == 64 else hashlib.sha1(usedforsecurity=False)
    digest.update(f"blob {len(data)}\0".encode("ascii"))
    digest.update(data)
    return digest.hexdigest()


def _builder_objects(source: ResolvedSource, deadline: float, owners: tuple[str, ...]) -> dict[str, str]:
    listing = _git(
        source.checkout, "ls-tree", "-z", source.commit, "--", *owners,
        deadline=deadline, environment=_public_acquisition_environment(),
    )
    objects = {}
    for row in listing.split("\0"):
        if not row:
            continue
        meta, name = row.split("\t", 1)
        mode, kind, oid = meta.split(" ")
        if mode not in {"100644", "100755"} or kind != "blob" or name not in owners:
            raise SourceAcquisitionError("Release build owner is not an ordinary Git blob")
        objects[name] = oid
    return objects


def _matches(root: Path, source: ResolvedSource, deadline: float, owners: tuple[str, ...]) -> bool:
    objects = _builder_objects(source, deadline, owners)
    for name in owners:
        path = root / name
        _ordinary(path)
        try:
            contents = path.read_bytes()
        except FileNotFoundError:
            if name in objects:
                return False
        else:
            if _blob(contents, length=len(source.commit)) != objects.get(name):
                return False
    return True


def _public_acquisition_environment() -> dict[str, str]:
    keep = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
        "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
    }
    return {
        **{key: value for key, value in os.environ.items() if key.upper() in keep},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "Never",
    }


@contextmanager
def release_preparer(
    tool: Path, source: ResolvedSource, staging_parent: Path, *, deadline: float,
    owners: tuple[str, ...] = _BUILDERS,
) -> Iterator[Path]:
    """Keep the original validation; only change who supplies the trusted toolkit."""
    bundled = tool.parent.parent
    # Incomplete providers still report their existing missing-input diagnostic.
    if not (bundled / _HELPER).is_file() or _matches(bundled, source, deadline, owners):
        yield tool
        return
    if source.selection.branch != "main":
        raise SourceAcquisitionError("A fresh builder requires an independently published Main selection")
    from .runtime_source_prepare import _ensure_private_parent

    _ensure_private_parent(staging_parent)
    environment = _public_acquisition_environment()
    selection = RuntimeSource("exact", repo=source_config.DEFAULT_REPO, ref=source.commit)
    with PrivateTemporaryDirectory(prefix=".builder-", dir=staging_parent) as temporary:
        root = Path(temporary)
        with acquire(
            selection, root=root, deadline=deadline, environment=environment, compact=os.name == "nt",
        ) as admitted:
            if (admitted.commit, admitted.tree) != (source.commit, source.tree):
                raise SourceAcquisitionError("Independent release toolkit selects different source bytes")
            promoted_footprint.validate_promoted_commit(
                admitted.checkout, admitted.commit, deadline=deadline,
                git=lambda checkout, *args: _git(
                    checkout, *args, deadline=deadline, environment=environment,
                ),
            )
            checkout = root / "toolkit"
            _git(
                admitted.checkout, "worktree", "add", "--detach", str(checkout), admitted.commit,
                deadline=deadline, environment=environment,
            )
            if not _matches(checkout, source, deadline, owners):
                raise SourceAcquisitionError("Fresh release toolkit differs from admitted build owners")
            selected = checkout / "tools" / tool.name
            _ordinary(selected)
            if not selected.is_file():
                raise SourceAcquisitionError("Fresh release toolkit has no source preparation entry")
            yield selected
