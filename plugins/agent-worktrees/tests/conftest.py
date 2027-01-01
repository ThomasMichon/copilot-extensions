"""Shared test fixtures for agent-worktrees tests."""

from __future__ import annotations

from typing import Any, cast
from collections.abc import Callable, Iterator
import subprocess


import json
import os
import re
import shutil
import textwrap
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_worktrees import tracking


@pytest.fixture
def payload_subprocess_double(monkeypatch: pytest.MonkeyPatch) -> None:
    """Classification tests retain their subprocess double; native Job tests opt out."""
    from agent_worktrees import update_acquisition

    monkeypatch.setattr(update_acquisition, "_WINDOWS", False)
    from agent_procutil import owned_process
    import subprocess

    def run(argv: list[str], *, on_settled: Callable[[], None] | None=None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        kwargs.pop("budget", None)
        try:
            return subprocess.run(argv, capture_output=True, text=True, **kwargs)
        finally:
            if on_settled is not None:
                on_settled()

    monkeypatch.setattr(owned_process, "run_owned", run)


@pytest.fixture(scope="session")
def native_bash() -> str:
    from native_shell_support import ShellUnavailable, resolve_native_bash

    try:
        return resolve_native_bash()
    except ShellUnavailable as exc:
        pytest.skip(str(exc))


@pytest.fixture(scope="session")
def native_powershell() -> str:
    from native_shell_support import ShellUnavailable, resolve_native_powershell

    try:
        return resolve_native_powershell()
    except ShellUnavailable as exc:
        pytest.skip(str(exc))


@pytest.fixture
def git_only_mux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git-only fixtures never own a mux or contact the host's mux service."""
    from agent_remote_driver.mux_observation_types import Observation
    from agent_worktrees import dead_pane_recovery, sessions

    monkeypatch.setattr(sessions, "has_mux_session", lambda _worktree, **_kwargs: False)
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_kwargs: {})
    monkeypatch.setattr(sessions, "kill_tmux_session", lambda _worktree: False)
    monkeypatch.setattr(
        dead_pane_recovery,
        "observe_psmux_many",
        lambda names, **_kwargs: {name: Observation("absent") for name in names},
    )


@pytest.fixture(autouse=True)
def _isolate_identity_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_IDENTITY_KEY", str(tmp_path / "absent-identity.key"))


@pytest.fixture
def keyed_identity_payload(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from agent_worktrees import identity_marker

    captured = {}
    key = b"k" * identity_marker.KEY_BYTES
    monkeypatch.setattr(identity_marker, "load_identity_key", lambda: key)

    class Cipher:
        def encrypt(self, nonce: bytes, plaintext: bytes, associated_data: bytes | None) -> bytes:
            import json

            captured.update(json.loads(plaintext))
            return b"test-ciphertext"

    monkeypatch.setattr(identity_marker, "_aesgcm", lambda resolved: Cipher())
    return captured


def _load_full_command_surface_once() -> None:
    """Restore the pre-lazy-dispatch full eager module surface for tests.

    Tests exercise `agent_worktrees.__main__` module attributes directly
    (`m._some_helper`, `monkeypatch.setattr(m, "_x", ...)`) as white-box unit
    tests of internal implementation, not as simulated CLI invocations. The
    agent-cli-lazy-dispatch effort deferred that surface's construction
    behind `main()`'s own dispatch decision (see `_load_full_command_surface`
    / `_ensure_cluster_loaded` in `agent_worktrees/__main__.py`) so a real
    fast-tracked invocation never pays for it -- but that means it is no
    longer populated merely by `import agent_worktrees.__main__`. Force it
    once, session-wide, so every test keeps seeing the same fully-populated
    module it always has.
    """
    from agent_worktrees import __main__ as m

    m._load_full_command_surface()


_load_full_command_surface_once()


@pytest.fixture(autouse=True)
def _disable_resident_monitor_processes() -> Iterator[None]:
    """Unit tests opt in explicitly when resident monitor behavior is under test."""
    import os

    key = "AGENT_WORKTREES_STATUS_MONITOR"
    prior = os.environ.get(key)
    os.environ[key] = "0"
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prior


@pytest.fixture(autouse=True)
def _assume_interactive_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the non-interactive-bare-invocation guard to "interactive".

    Under pytest's default output capture, ``sys.stdin.isatty()`` is False
    (confirmed empirically), which would make every bare-invocation test
    that exercises the launch/Manager seam spuriously hit
    :func:`agent_worktrees.__main__.cmd_noninteractive_bare` instead of the
    behavior it actually means to test. Default the guard closed here, the
    same way this file already isolates the resident-monitor default above;
    a test of the guard itself opts back in explicitly.
    """
    from agent_worktrees import __main__ as m

    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: False)


@pytest.fixture(autouse=True)
def _isolate_hook_ancestry(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[int]]:
    """Do not inherit the process chain of the CLI running pytest."""
    from agent_worktrees import session_liveness

    probe = session_liveness._current_process_ancestors
    monkeypatch.setattr(session_liveness, "_current_process_ancestors", lambda: [])
    return probe


# ---------------------------------------------------------------------------
# Headless subprocess launches (Windows) -- keep the suite from flashing windows.
#
# Many tests shell out to REAL processes (git in the repo/anchor fixtures, bash
# in the installer tests, pwsh/psmux in the launch tests). On Windows, a console
# child spawned by a pytest process that has no console of its own allocates a
# NEW console window -- so a full-suite run flickers dozens of windows. Force
# ``CREATE_NO_WINDOW`` onto every real ``Popen`` for the duration of the session
# so the suite runs headless.
#
# This touches only REAL spawns: tests that mock ``subprocess.run`` / ``Popen``
# replace the attribute and never reach this ``__init__``. A deliberate
# ``CREATE_NEW_CONSOLE`` request (none in-tree today) is left alone -- the two
# flags are mutually exclusive. No-op off Windows.
# ---------------------------------------------------------------------------

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_CONSOLE = 0x00000010


def _headless_creationflags(flags: int) -> int:
    """OR ``CREATE_NO_WINDOW`` onto ``flags`` unless a new console was requested.

    Pure (no platform check) so it is unit-testable; the caller applies it only
    on Windows. ``CREATE_NO_WINDOW`` and ``CREATE_NEW_CONSOLE`` are mutually
    exclusive, so an explicit new-console request is passed through untouched.
    """
    if flags & _CREATE_NEW_CONSOLE:
        return flags
    return flags | _CREATE_NO_WINDOW


def pytest_configure(config: pytest.Config) -> None:
    import sys

    if sys.platform != "win32":
        return
    import subprocess

    orig_init = subprocess.Popen.__init__
    if getattr(orig_init, "_aw_headless", False):
        return

    def _headless_init(self: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
        kwargs["creationflags"] = _headless_creationflags(
            kwargs.get("creationflags", 0))
        return orig_init(self, *args, **kwargs)

    setattr(_headless_init, "_aw_headless", True)
    setattr(_headless_init, "_aw_orig", orig_init)
    setattr(subprocess.Popen, "__init__", _headless_init)


def pytest_unconfigure(config: pytest.Config) -> None:
    import sys

    if sys.platform != "win32":
        return
    import subprocess

    cur = subprocess.Popen.__init__
    orig = getattr(cur, "_aw_orig", None)
    if orig is not None:
        setattr(subprocess.Popen, "__init__", orig)

# ---------------------------------------------------------------------------
# Global HOME isolation -- the suite must NEVER touch real machine state.
#
# The agent-worktrees registries resolve from the home directory via two paths:
#   * ``config._home()``  -> ``USERPROFILE`` (Windows) / ``Path.home()``, which
#     backs ``config.install_dir()`` -> ``~/.agent-worktrees/projects.yaml``.
#   * ``repos.py`` resolves ``~/.agent-worktrees/repos.yaml`` via ``Path.home()``
#     directly.
# A test that reaches a real registry *writer* (e.g. ``reconcile_binstubs`` ->
# ``prune_reserved_projects`` -> ``write_projects_registry``) while patching only
# the *reader* would otherwise clobber the developer's real
# ``~/.agent-worktrees/projects.yaml`` -- observed live as a projects.yaml
# reduced to a stray ``realproj`` entry (test-chamber #4349). Redirect HOME to a
# throwaway per-test dir so NO test can reach real state regardless of what it
# patches, and running the suite (even concurrently with an install) can never
# mutate the host. Tests that need finer control still layer their own patches
# (e.g. ``monkeypatch_config``) on top of this safe default.
#
# This ALSO isolates ``copilot_launch_prefs.resolve_launch_pref_flags()`` from
# the real ``~/.copilot/settings.json`` plugin-wide, including in test modules
# that never import ``copilot_launch_prefs`` directly (e.g.
# ``test_profile_assignment.py``'s exact-command assertions). That module's
# ``from pathlib import Path`` is the identical ``pathlib.Path`` class patched
# below -- patching the classmethod once here therefore covers every caller,
# with no second patch of the same global attribute needed (a second autouse
# fixture doing so would instead *conflict* with this one, each overwriting
# the other's fake home for the duration of a test).
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_agent_worktrees_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    import os
    import pathlib

    # Use tmp_path_factory (a SEPARATE dir), never the test's own ``tmp_path`` --
    # otherwise this fake home would show up inside a test's tmp_path and break
    # tests that assert on ``tmp_path.iterdir()``.
    fake_home = tmp_path_factory.mktemp("aw-home")
    (fake_home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)

    # Uses os.environ + a manual attribute save/restore (NOT monkeypatch), so
    # this autouse fixture introduces no ``monkeypatch`` dependency that could
    # reorder fixture teardown -- the same discipline as ``_isolate_pivots``
    # below. (Requesting ``monkeypatch`` here pulled its teardown after
    # ``_reset_active_project``'s, which then called a still-patched
    # ``set_active_project`` and errored.)
    saved_agent_home = os.environ.get("AGENT_HOME")
    saved_userprofile = os.environ.get("USERPROFILE")
    saved_home = os.environ.get("HOME")
    saved_copilot_home = os.environ.get("COPILOT_HOME")
    saved_path_home = pathlib.Path.__dict__.get("home")

    os.environ["AGENT_HOME"] = str(fake_home)
    os.environ["USERPROFILE"] = str(fake_home)
    os.environ["HOME"] = str(fake_home)
    os.environ.pop("COPILOT_HOME", None)
    # ``repos.py`` and several helpers call ``Path.home()`` directly, so the env
    # vars alone are not enough -- patch the resolver on the class too.
    setattr(pathlib.Path, "home", classmethod(lambda cls: fake_home))
    uses_pwd = os.name != "nt"
    if uses_pwd:
        import pwd

        saved_getpwuid = cast(Callable[[int], tuple[Any, ...]], getattr(pwd, "getpwuid"))

        def isolated_getpwuid(uid: int) -> tuple[Any, ...]:
            account = saved_getpwuid(uid)
            if uid == getattr(os, "getuid")():
                fields = list(account)
                fields[5] = str(fake_home)
                return cast(Callable[[list[Any]], tuple[Any, ...]], getattr(pwd, "struct_passwd"))(fields)
            return account

        setattr(pwd, "getpwuid", isolated_getpwuid)
    try:
        yield fake_home
    finally:
        if uses_pwd:
            setattr(pwd, "getpwuid", saved_getpwuid)
        if saved_path_home is not None:
            setattr(pathlib.Path, "home", saved_path_home)
        else:  # pragma: no cover - defensive; home is defined on Path in CPython
            try:
                del pathlib.Path.home
            except AttributeError:
                pass
        for key, val in (
            ("AGENT_HOME", saved_agent_home),
            ("USERPROFILE", saved_userprofile),
            ("HOME", saved_home),
            ("COPILOT_HOME", saved_copilot_home),
        ):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


# ---------------------------------------------------------------------------
# Isolate the in-process active-project / assumed-CWD state between tests.
# These module globals are set by main() during CWD/--project resolution;
# without a reset a test that runs main() (or set_active_project) would leak
# its project into unrelated tests.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_active_project() -> Iterator[None]:
    import os

    from agent_worktrees import config as _cfg

    reset_active_project = _cfg.set_active_project
    _saved_handoff = os.environ.get("AGENT_WORKTREES_HANDOFF_TOKEN")
    reset_active_project(None)
    os.environ.pop("AGENT_WORKTREES_HANDOFF_TOKEN", None)
    yield
    reset_active_project(None)
    if _saved_handoff is None:
        os.environ.pop("AGENT_WORKTREES_HANDOFF_TOKEN", None)
    else:
        os.environ["AGENT_WORKTREES_HANDOFF_TOKEN"] = _saved_handoff

# ---------------------------------------------------------------------------
# Path fixtures — redirect config helpers to tmp dirs
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_pivots(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point the picker's pivot-manifest registry at an empty tmp dir so tests
    are hermetic regardless of what a dev machine has deployed under
    ``~/.agent-worktrees/pivots/`` (e.g. the agent-dispatch manifest). Tests
    that exercise discovery override this env var explicitly.

    Also isolates the marketplace plugin-install root that ``ensure_pivots``
    restores from (#2180): without it, the picker's self-heal would scan the
    real ``~/.copilot/installed-plugins`` and copy a contributed manifest back
    into the (otherwise empty) tmp pivots dir, re-introducing the very ambient
    pivot this fixture exists to suppress.

    Uses ``os.environ`` directly (not ``monkeypatch``) so this autouse fixture
    introduces no dependency that could reorder fixture teardown.
    """
    import os

    empty = tmp_path_factory.mktemp("empty-pivots")
    empty_plugins = tmp_path_factory.mktemp("empty-plugins")
    saved = os.environ.get("AGENT_WORKTREES_PIVOTS_DIR")
    saved_plugins = os.environ.get("AGENT_WORKTREES_PLUGINS_DIR")
    os.environ["AGENT_WORKTREES_PIVOTS_DIR"] = str(empty)
    os.environ["AGENT_WORKTREES_PLUGINS_DIR"] = str(empty_plugins)
    yield
    if saved is None:
        os.environ.pop("AGENT_WORKTREES_PIVOTS_DIR", None)
    else:
        os.environ["AGENT_WORKTREES_PIVOTS_DIR"] = saved
    if saved_plugins is None:
        os.environ.pop("AGENT_WORKTREES_PLUGINS_DIR", None)
    else:
        os.environ["AGENT_WORKTREES_PLUGINS_DIR"] = saved_plugins


@pytest.fixture(autouse=True)
def _assume_valid_claimant_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default ``pr_cli.require_claimant_worktree``'s underlying CWD->worktree
    resolution to "resolves cleanly" for every test.

    :func:`agent_worktrees.worktree_identity._infer_worktree_id_from_cwd`
    reads the REAL git worktree structure of wherever the test process's CWD
    happens to be (unaffected by ``_isolate_agent_worktrees_home`` above,
    which only isolates registries under HOME) -- so left unmocked, whether
    a ``pr-watch``/``pr-merge`` dispatcher test's claimant check passes would
    depend on the ambient checkout the suite happens to run from, not the
    test's own fixtures. Default it to a fixed, deterministic worktree id; a
    test of the claimant guard itself (or of CWD-identity resolution)
    overrides this explicitly.
    """
    from agent_worktrees import worktree_identity

    monkeypatch.setattr(
        worktree_identity, "_infer_worktree_id_from_cwd",
        lambda config=None: "test-claimant-worktree",
    )


@pytest.fixture
def tmp_tracking_dir(tmp_path: Path) -> Path:
    """Temporary tracking directory for worktree YAMLs."""
    d = tmp_path / "worktrees"
    d.mkdir()
    return d


@pytest.fixture
def tmp_session_state_dir(tmp_path: Path) -> Path:
    """Temporary ~/.copilot/session-state/ equivalent."""
    d = tmp_path / "session-state"
    d.mkdir()
    return d


@pytest.fixture
def monkeypatch_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_tracking_dir: Path) -> None:
    """Patch config helpers to use tmp dirs."""
    from agent_worktrees import config as _cfg

    _cfg.set_active_project("test-project")
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tmp_tracking_dir)
    monkeypatch.setattr(
        "agent_worktrees.config.project_dir",
        lambda name=None: tmp_path / f".{name or 'test-project'}",
    )
    monkeypatch.setattr(
        "agent_worktrees.config.install_dir", lambda: tmp_path / ".agent-worktrees"
    )

    # Fencing verbs (session_register/session_deregister/session_conclude/...)
    # resolve receiving-side project authority via
    # ``execution_spaces.require_project_record_mutation`` ->
    # ``config.load_project_config(record.repo)`` before any mutation. The
    # isolated test HOME has no real registered project, so without this a
    # record naming any repo not explicitly pre-registered would raise
    # ``ExecutionSpaceError`` before reaching the behavior under test. Return
    # a minimal single-repo ``Config`` for whatever project name is actually
    # requested, with a REAL (empty) canonical ``machines.yaml`` at its
    # anchor: ``registry_for_config`` -> ``load_machines_yaml`` then finds the
    # canonical path directly and never falls through to its own
    # ``_overlay_machines_yaml_path`` probe (which calls the bare,
    # un-namespaced ``load_config()`` as a side effect) -- avoiding a spurious
    # extra ``load_config()`` call a caller-side test might assert against.
    # No ``execution_platform`` entries -> the authority check stays a no-op
    # (the same fail-open behavior a real non-multi-platform deployment gets).
    fake_anchor = tmp_path / ".aw-authority-fence-anchor"
    (fake_anchor / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    (fake_anchor / ".agent-worktrees" / "machines.yaml").write_text(
        "machines: {}\n", encoding="utf-8",
    )

    def _fake_load_project_config(name: str, **_kwargs: Any) -> cfg.Config:
        return _cfg.Config(
            srcroot=str(tmp_path), machine="test", platform=cast(Callable[[], str], getattr(_cfg, "detect_platform"))(), repo_name=name,
            repos={name: _cfg.RepoConfig(
                anchor=str(fake_anchor), worktree_root=str(tmp_tracking_dir),
            )},
        )

    monkeypatch.setattr(_cfg, "load_project_config", _fake_load_project_config)
    monkeypatch.setattr(
        "agent_worktrees.config_authority.load_project_authority_config",
        lambda name, **_kwargs: _fake_load_project_config(name),
    )


@pytest.fixture
def overwrite_record_nonce() -> Callable[[Path, str | None], tracking.WorktreeRecord]:
    """Model persisted replacement/legacy damage outside the guarded writer."""
    import yaml

    def overwrite(path: Path, nonce: str | None) -> tracking.WorktreeRecord:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if nonce is None:
            raw.pop("creation_nonce", None)
        else:
            raw["creation_nonce"] = nonce
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        record = cast(Callable[[Path], tracking.WorktreeRecord], getattr(tracking, "_load_record_uncached"))(path)
        assert record.creation_nonce == (nonce or "")
        return record

    return overwrite


@pytest.fixture
def sample_record(tmp_tracking_dir: Path) -> tracking.WorktreeRecord:
    """A pre-built WorktreeRecord saved to the tracking dir."""
    rec = tracking.WorktreeRecord(
        worktree_id="test-wt-001",
        branch="worktree/test-wt-001",
        worktree_path="/tmp/test-worktree",
        repo="test-repo",
        machine="test-machine",
        platform="wsl",
        started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[],
    )
    tracking.save_record(rec, tmp_tracking_dir / f"{rec.worktree_id}.yaml")
    return rec


def make_session_dir(
    session_state_dir: Path,
    session_id: str,
    cwd: str,
    *,
    summary: str = "",
    updated_at: str = "2026-06-01T10:00:00.000Z",
    events_lines: list[str] | None = None,
    lock_pid: int | None = None,
    has_events_file: bool = True,
    context_pct: int | None = None,
    substatus: dict[str, Any] | None = None,
) -> Path:
    """Create a mock session directory with workspace.yaml and optional files."""
    sdir = session_state_dir / session_id
    sdir.mkdir(parents=True, exist_ok=True)

    ws_content = textwrap.dedent(f"""\
        id: {session_id}
        cwd: {cwd}
        git_root: {cwd}
        branch: main
        name: Test Session
        summary: {summary or 'Test Session'}
        created_at: {updated_at}
        updated_at: {updated_at}
    """)
    (sdir / "workspace.yaml").write_text(ws_content)

    if has_events_file:
        lines = events_lines or []
        (sdir / "events.jsonl").write_text("\n".join(lines) + "\n" if lines else "")

    if lock_pid is not None:
        (sdir / f"inuse.{lock_pid}.lock").write_text("")

    if context_pct is not None:
        import json
        (sdir / "context.json").write_text(json.dumps({
            "sessionId": session_id,
            "utilizationPct": context_pct,
            "updatedAt": updated_at,
        }))

    if substatus is not None:
        import json
        (sdir / "substatus.json").write_text(json.dumps(substatus))

    return sdir


# ---------------------------------------------------------------------------
# PR-mode repo fixture (shared by test_pr_ops + test_providers)
# ---------------------------------------------------------------------------

from agent_worktrees import config as cfg  # noqa: E402
from agent_worktrees import git_ops  # noqa: E402


def _pr_git(*args: str, cwd: str | Path) -> str:
    return git_ops.git(*args, cwd=str(cwd)).stdout.strip()


@contextmanager
def _seed_directory(tmp_path_factory: pytest.TempPathFactory, key: str) -> Iterator[tuple[Path, bool]]:
    """Publish one immutable seed within the runner-owned plugin sandbox."""
    if not re.fullmatch(r"[a-z0-9-]+", key):
        raise ValueError(f"invalid fixture seed key: {key!r}")
    sandbox = os.environ.get("COPILOT_EXTENSIONS_TEST_SANDBOX")
    if os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1" or not sandbox:
        yield tmp_path_factory.mktemp(key), True
        return
    parent = Path(sandbox)
    if not parent.is_absolute() or not parent.is_dir() or parent.is_symlink():
        raise ValueError("fixture seeds require an existing real absolute test sandbox")
    root = parent / "s"
    if root.is_symlink():
        raise ValueError("fixture seed cache cannot be a symlink")
    root.mkdir(exist_ok=True)
    seed = root / key
    ready = root / f"{key}.ready"
    if ready.is_symlink() or ready.with_suffix(".lock").is_symlink():
        raise ValueError("fixture seed control files cannot be symlinks")
    expected = {"version": 1, "key": key, "path": str(seed)}
    with tracking._RecordLock(ready, timeout=30, require_sidecar=True):
        if ready.exists():
            readiness = json.loads(ready.read_text("utf-8"))
            if (
                not seed.is_dir()
                or seed.is_symlink()
                or readiness != expected
                or type(readiness["version"]) is not int
            ):
                raise ValueError(f"invalid fixture seed readiness: {key}")
            yield seed, False
            return
        if seed.exists() or seed.is_symlink():
            raise RuntimeError(f"incomplete fixture seed: {key}")
        seed.mkdir()
        yield seed, True
        tracking._atomic_write(ready, json.dumps(expected))


@pytest.fixture
def record_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[cfg.Config, str, Path, Path]:
    """Private persisted-record inputs without native Git setup."""
    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()
    worktree_id = "test-wt-20260618-aaaa"
    wt_root = tmp_path / "worktrees"
    wt_path = wt_root / worktree_id
    wt_path.mkdir(parents=True)
    config = cfg.Config(
        srcroot=str(tmp_path), machine="test", platform="linux",
        repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor=str(tmp_path / "anchor"), worktree_root=str(wt_root),
            default_branch="master", remote="origin",
            pr=cfg.PRConfig(
                enabled=True, provider="gitea", branch_prefix="feature",
                head_scheme="snapshot", auto_open=False,
            ),
        )},
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_d)
    monkeypatch.setattr(cfg, "load_config", lambda *args, **kwargs: config)
    cast(Callable[..., tracking.WorktreeRecord], getattr(tracking, "create_new_record"))(
        worktree_id, f"worktree/{worktree_id}", str(wt_path),
        "ext", "test", "linux", tracking_d,
    )
    return config, worktree_id, wt_path, tmp_path / "remote.git"


def _build_pr_repo_seed(tmp_path: Path) -> Path:
    remote_dir = tmp_path / "remote.git"
    anchor = tmp_path / "anchor"
    wt_root = tmp_path / "worktrees"
    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()

    git_ops.git("init", "--template=", "--bare", "-b", "master", str(remote_dir))
    (remote_dir / "hooks").mkdir()
    _pr_git("--git-dir", str(remote_dir), "config", "maintenance.auto", "false",
            cwd=remote_dir)

    git_ops.git("init", "--template=", "-b", "master", str(anchor))
    (anchor / ".git" / "hooks").mkdir()
    _pr_git("config", "maintenance.auto", "false", cwd=anchor)
    _pr_git("config", "core.autocrlf", "false", cwd=anchor)
    _pr_git("config", "user.email", "t@example.com", cwd=anchor)
    _pr_git("config", "user.name", "Test", cwd=anchor)
    (anchor / "README.md").write_text("base\n")
    _pr_git("add", "-A", cwd=anchor)
    _pr_git("commit", "-m", "initial", cwd=anchor)
    _pr_git("remote", "add", "origin", str(remote_dir), cwd=anchor)
    _pr_git("push", "-u", "origin", "master", cwd=anchor)

    worktree_id = "test-wt-20260618-aaaa"
    wt_path = wt_root / worktree_id
    wt_root.mkdir(parents=True, exist_ok=True)
    git_ops.git(
        "worktree", "add", str(wt_path), "-b", f"worktree/{worktree_id}",
        "origin/master", cwd=str(anchor),
    )
    _pr_git("config", "user.email", "t@example.com", cwd=wt_path)
    _pr_git("config", "user.name", "Test", cwd=wt_path)
    (wt_path / "a.txt").write_text("one\n")
    _pr_git("add", "-A", cwd=wt_path)
    _pr_git("commit", "-m", "work 1", cwd=wt_path)
    (wt_path / "b.txt").write_text("two\n")
    _pr_git("add", "-A", cwd=wt_path)
    _pr_git("commit", "-m", "work 2", cwd=wt_path)

    return tmp_path


@pytest.fixture(scope="session")
def _pr_repo_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build immutable topology once per contained run; copy mutable test state."""
    with _seed_directory(tmp_path_factory, "base") as (seed, build):
        if build:
            # Session fixtures precede the function-scoped HOME isolation.
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
                patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
                _build_pr_repo_seed(seed)
        return seed


def _repair_copied_worktree(seed_anchor: Path, seed_checkout: Path, anchor: Path, checkout: Path) -> None:
    """Keep copied linked checkouts in their private store before native repair."""
    git_file = checkout / ".git"
    original_admin = Path(git_file.read_text(encoding="utf-8").removeprefix("gitdir: ").strip())
    if not original_admin.is_absolute():
        original_admin = seed_checkout / original_admin
    relative_admin = original_admin.resolve().relative_to((seed_anchor / ".git").resolve())
    copied_admin = anchor / ".git" / relative_admin
    assert copied_admin.is_dir()
    # Older Git repair keeps a valid seed pointer when both copies still exist.
    # Retarget this private copy before Git repairs its remaining linked paths.
    git_file.write_text(f"gitdir: {copied_admin.as_posix()}\n", encoding="utf-8", newline="\n")
    _pr_git("worktree", "repair", str(checkout), cwd=anchor)
    common = _pr_git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=checkout)
    assert Path(common).resolve() == (anchor / ".git").resolve()


def _copy_pr_repo(seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[cfg.Config, str, Path, Path]:
    """Copy private Git stores and repair the relocated administrative links."""
    shutil.copytree(
        seed, tmp_path, dirs_exist_ok=True, copy_function=shutil.copyfile
    )
    remote_dir = tmp_path / "remote.git"
    anchor = tmp_path / "anchor"
    wt_root = tmp_path / "worktrees"
    tracking_d = tmp_path / "tracking"
    worktree_id = "test-wt-20260618-aaaa"
    wt_path = wt_root / worktree_id
    _repair_copied_worktree(seed / "anchor", seed / "worktrees" / worktree_id, anchor, wt_path)
    _pr_git("remote", "set-url", "origin", str(remote_dir), cwd=anchor)
    if (tmp_path / "fork.git").is_dir():
        _pr_git("remote", "set-url", "fork", str(tmp_path / "fork.git"), cwd=anchor)

    config = cfg.Config(
        srcroot=str(tmp_path), machine="test", platform="linux",
        repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor=str(anchor), worktree_root=str(wt_root),
            default_branch="master", remote="origin",
            # Pin the legacy ``snapshot`` scheme here so the base fixture keeps
            # exercising it explicitly. The default is now ``refspec`` (#1815);
            # refspec is covered by the ``_refspec_config`` tests + the config
            # default tests, which override/assert the scheme directly.
            pr=cfg.PRConfig(enabled=True, provider="gitea", branch_prefix="feature",
                            head_scheme="snapshot", auto_open=False),
        )},
    )

    monkeypatch.setattr(
        "agent_worktrees.config.tracking_dir", lambda name=None: tracking_d
    )
    # pr_ops helpers that are called without an explicit ``config`` fall back to
    # ``cfg.load_config()``, which resolves the on-disk config for the active
    # project. In tests there is no active project, so pin load_config to this
    # fixture's config -- otherwise the call raises (no project) or, worse,
    # silently reads a real ~/.<project>/config.yaml when the launching shell
    # leaked WORKTREE_PROJECT, making these tests order/environment dependent.
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: config)

    record_path = tracking_d / f"{worktree_id}.yaml"
    if record_path.exists():
        record = tracking.load_record(record_path)
        record.worktree_path = str(wt_path)
        source_slug = git_ops.slug_from_url(str(seed / "remote.git"))
        target_slug = git_ops.slug_from_url(str(remote_dir))
        from agent_worktrees import pr_publish

        target_identity = (
            pr_publish._identity(str(remote_dir), str(wt_path))
            if any(pr.rewrite_identity for pr in record.prs) else ""
        )
        assert source_slug is not None and target_slug is not None
        for pr in record.prs:
            if pr.repo == source_slug:
                pr.repo = target_slug
                if pr.rewrite_identity:
                    assert target_identity
                    pr.rewrite_identity = target_identity
                pr.pr_revision += 1
        tracking.save_record(record, record_path)
    else:
        cast(Callable[..., tracking.WorktreeRecord], getattr(tracking, "create_new_record"))(
            worktree_id, f"worktree/{worktree_id}", str(wt_path),
            "ext", "test", "linux", tracking_d,
        )

    return config, worktree_id, wt_path, remote_dir


@pytest.fixture
def pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _pr_repo_seed: Path) -> tuple[cfg.Config, str, Path, Path]:
    """Private mutable Git topology and fresh tracking/config bindings per case."""
    return _copy_pr_repo(_pr_repo_seed, tmp_path, monkeypatch)


@contextmanager
def _published_seed_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[pytest.MonkeyPatch]:
    """Session setup must not use the host HOME, Git config, or identity key."""
    isolate_home = contextmanager(cast(
        Callable[[pytest.TempPathFactory], Iterator[Path]],
        getattr(_isolate_agent_worktrees_home, "__wrapped__"),
    ))
    with isolate_home(tmp_path_factory) as home, pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        patch.setenv("AGENT_WORKTREES_STATUS_MONITOR", "0")
        patch.setenv("AGENT_WORKTREES_IDENTITY_KEY", str(home / "absent-identity.key"))
        yield patch


@pytest.fixture(scope="session")
def _published_pr_seed(tmp_path_factory: pytest.TempPathFactory, _pr_repo_seed: Path) -> Path:
    from agent_worktrees import pr_ops

    with _seed_directory(tmp_path_factory, "published") as (seed, build):
        if build:
            with _published_seed_environment(tmp_path_factory) as patch:
                config, worktree_id, _, _ = _copy_pr_repo(_pr_repo_seed, seed, patch)
                result = pr_ops.create_pr(worktree_id, config, title="Add feature")
                assert result["success"], result
        return seed


@pytest.fixture
def published_pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _published_pr_seed: Path) -> tuple[cfg.Config, str, Path, Path]:
    """Independent real-Git published state for post-publication behavior."""
    return _copy_pr_repo(_published_pr_seed, tmp_path, monkeypatch)


@pytest.fixture(scope="session")
def _published_refspec_pr_seed(tmp_path_factory: pytest.TempPathFactory, _pr_repo_seed: Path) -> Path:
    from agent_worktrees import pr_ops

    with _seed_directory(tmp_path_factory, "published-refspec") as (seed, build):
        if build:
            with _published_seed_environment(tmp_path_factory) as patch:
                config, worktree_id, _, _ = _copy_pr_repo(_pr_repo_seed, seed, patch)
                config = replace(config, repos={"ext": replace(
                    config.default_repo,
                    pr=replace(config.default_repo.pr, head_scheme="refspec"),
                )})
                patch.setattr(cfg, "load_config", lambda *a, **k: config)
                result = pr_ops.create_pr(worktree_id, config, title="Own change")
                assert result["success"], result
        return seed


@pytest.fixture
def published_refspec_pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _published_refspec_pr_seed: Path) -> tuple[cfg.Config, str, Path, Path]:
    config, wid, worktree, remote = _copy_pr_repo(
        _published_refspec_pr_seed, tmp_path, monkeypatch,
    )
    config = replace(config, repos={"ext": replace(
        config.default_repo,
        pr=replace(config.default_repo.pr, head_scheme="refspec"),
    )})
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    return config, wid, worktree, remote


@pytest.fixture(scope="session")
def _rebased_refspec_pr_seed(tmp_path_factory: pytest.TempPathFactory, _pr_repo_seed: Path) -> Path:
    from test_pr_rewrite import publish_and_rebase

    with _seed_directory(tmp_path_factory, "rebased-refspec") as (seed, build):
        if build:
            with _published_seed_environment(tmp_path_factory) as patch:
                cast(Callable[..., None], publish_and_rebase)(_copy_pr_repo(_pr_repo_seed, seed, patch), "refspec")
        return seed


def _copy_rebased_pr_repo(seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheme: str) -> tuple[cfg.Config, str, Path, Path, str]:
    config, wid, worktree, remote = _copy_pr_repo(seed, tmp_path, monkeypatch)
    config = replace(config, repos={
        config.repo_name: replace(config.default_repo, pr=replace(
            config.default_repo.pr, head_scheme=scheme,
        )),
    })
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    record = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
    assert record.pr is not None
    return config, wid, worktree, remote, record.pr.head_sha


@pytest.fixture
def rebased_refspec_pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _rebased_refspec_pr_seed: Path) -> tuple[cfg.Config, str, Path, Path, str]:
    """Independent real post-rebase state for rewrite, not rebase, contracts."""
    return _copy_rebased_pr_repo(_rebased_refspec_pr_seed, tmp_path, monkeypatch, "refspec")


@pytest.fixture(scope="session")
def _rebased_snapshot_pr_seed(tmp_path_factory: pytest.TempPathFactory, _pr_repo_seed: Path) -> Path:
    from test_pr_rewrite import publish_and_rebase

    with _seed_directory(tmp_path_factory, "rebased-snapshot") as (seed, build):
        if build:
            with _published_seed_environment(tmp_path_factory) as patch:
                cast(Callable[..., None], publish_and_rebase)(_copy_pr_repo(_pr_repo_seed, seed, patch), "snapshot")
        return seed


@pytest.fixture
def rebased_snapshot_pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _rebased_snapshot_pr_seed: Path) -> tuple[cfg.Config, str, Path, Path, str]:
    return _copy_rebased_pr_repo(_rebased_snapshot_pr_seed, tmp_path, monkeypatch, "snapshot")


@pytest.fixture
def rebased_pr_repo(scheme: str, request: pytest.FixtureRequest) -> tuple[cfg.Config, str, Path, Path, str]:
    return cast(tuple[cfg.Config, str, Path, Path, str], request.getfixturevalue(f"rebased_{scheme}_pr_repo"))


@pytest.fixture(scope="session")
def _fork_pr_seed(tmp_path_factory: pytest.TempPathFactory, _published_pr_seed: Path) -> Path:
    with _seed_directory(tmp_path_factory, "fork") as (seed, build):
        if build:
            with _published_seed_environment(tmp_path_factory) as patch:
                config, wid, worktree, remote = _copy_pr_repo(_published_pr_seed, seed, patch)
                record = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
                assert record.pr is not None
                fork = seed / "fork.git"
                shutil.copytree(remote, fork, copy_function=shutil.copyfile)
                _pr_git("--git-dir", str(fork), "update-ref", "-d", "refs/heads/master", cwd=fork)
                _pr_git("remote", "add", "fork", str(fork), cwd=worktree)
                _pr_git("--git-dir", str(remote), "update-ref", "-d",
                        f"refs/heads/{record.pr.branch}", cwd=remote)
                record.pr.remote = "fork"
                record.pr.rewrite_owner = record.pr.rewrite_identity = ""
                record.pr.pr_revision += 1
                tracking.save_record(record)
                (worktree / "c.txt").write_text("feedback\n")
                _pr_git("add", "c.txt", cwd=worktree)
                _pr_git("commit", "-m", "address feedback", cwd=worktree)
        return seed


@pytest.fixture
def fork_pr_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fork_pr_seed: Path) -> tuple[cfg.Config, str, Path, Path]:
    """Private fork-only published head with independent feedback history."""
    return _copy_pr_repo(_fork_pr_seed, tmp_path, monkeypatch)


class _SubprocessRunInstaller:
    """``installer_run`` process stand-in that delegates to ``subprocess.run``.

    Many update tests fake an installer by patching ``subprocess.run`` (its
    exit code, a ``TimeoutExpired``, the argv/env/cwd it receives). This keeps
    those fakes meaningful now that installers run through
    :func:`agent_worktrees.installer_run.run_installer`; tests of the real
    process-tree behavior opt out with ``@pytest.mark.real_installer_processes``.
    """

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str] | None, capture: bool, output_fd: int | None=None) -> None:
        self._call = (list(argv), cwd, env, capture, output_fd)
        self.returncode: int | None = None
        self.pid = 0

    def communicate(self, timeout: float | None=None) -> tuple[str | bytes | None, None]:
        import subprocess

        argv, cwd, env, capture, output_fd = self._call
        stdio: dict[str, Any] = (
            {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
            if capture else {}
        )
        if output_fd is not None:
            stdio = {"stdout": output_fd, "stderr": output_fd}
        result = subprocess.run(argv, cwd=cwd, timeout=timeout, env=env, **stdio)
        self.returncode = result.returncode
        return (getattr(result, "stdout", None) if capture else None), None


class _SubprocessRunOutput:
    def __init__(self, process: _SubprocessRunInstaller, *, on_output: Callable[[str, bytes], None] | None=None, output_fds: dict[str, int] | None=None, capture: bool=True) -> None:
        self.process = process
        self.on_output = on_output
        self.output_fds = output_fds or {}
        self.output: tuple[str | bytes | None, None] = ("", None)

    def wait(self, timeout: float | None, **kwargs: Any) -> None:
        self.output = self.process.communicate(timeout=timeout)
        if self.output[0] and "stdout" in self.output_fds:
            content = self.output[0]
            os.write(
                self.output_fds["stdout"],
                content.encode("utf-8") if isinstance(content, str) else content,
            )

    def deliver(self) -> None:
        if self.output[0] and self.on_output is not None:
            content = self.output[0]
            self.on_output("stdout", content.encode("utf-8") if isinstance(content, str) else content)

    def finish(self, timeout: float | None, **kwargs: Any) -> tuple[str | bytes | None, None]:
        return self.output


@pytest.fixture(autouse=True)
def _installer_processes_through_subprocess_run(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("real_installer_processes"):
        return
    from agent_worktrees import installer_run

    monkeypatch.setattr(
        installer_run, "_spawn",
        lambda argv, cwd, env, capture, output_fd=None: (
            _SubprocessRunInstaller(argv, cwd, env, capture, output_fd), None,
        ),
    )
    monkeypatch.setattr(installer_run, "SyncProcessOutput", _SubprocessRunOutput)
    monkeypatch.setattr(
        installer_run, "_kill_tree",
        lambda proc, job, capture=None: (capture.finish(0)[0] or "") if capture is not None else "",
    )
    if request.node.get_closest_marker("installer_receipts"):
        return
    # These fakes model an installer by its exit code alone: one that exits 0
    # is taken to have published its target receipt. Receipt judgment itself is
    # covered by tests marked ``installer_receipts`` / ``real_installer_processes``.
    judge = installer_run._judge
    monkeypatch.setattr(
        installer_run, "_judge",
        lambda rc, expired, target, deployed: judge(
            rc, expired, target, target if rc == 0 and not expired else deployed),
    )
