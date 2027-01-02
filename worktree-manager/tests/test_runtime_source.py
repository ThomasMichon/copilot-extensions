"""Real standalone source acquisition, with no runtime or marketplace mutation."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from collections.abc import Callable
from types import ModuleType, TracebackType
from typing import Any, cast

import pytest
from agent_procutil import no_window_kwargs

from worktree_manager import runtime_source as source
from worktree_manager import runtime_source_config as config
from worktree_manager import source_config
from worktree_manager.__main__ import main


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("src")


def test_acquisition_lease_and_refusal_need_no_manager_installer(tmp_path: Path) -> None:
    script = """
import importlib.abc, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path[:0] = [
    str(root / "worktree-manager" / "src"),
    str(root / "libs" / "agent-procutil" / "src"),
]
class RejectInstaller(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"worktree_manager.self_install", "worktree_manager.__main__"}:
            raise AssertionError("acquisition imported the Manager installer")
sys.meta_path.insert(0, RejectInstaller())
from worktree_manager.runtime_source import acquire, SourceAcquisitionError
from worktree_manager.runtime_source_config import RuntimeSource
try:
    with acquire(RuntimeSource("marketplace"), root=pathlib.Path(sys.argv[2])):
        raise AssertionError("marketplace source acquired an independent checkout")
except SourceAcquisitionError:
    pass
assert "versioned_runtime" in sys.modules
assert "worktree_manager.self_install" not in sys.modules
print("acquisition-lease-without-installer-ok")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script,
         str(Path(__file__).resolve().parents[2]), str(tmp_path / "owner")],
        capture_output=True, text=True, timeout=20, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "acquisition-lease-without-installer-ok"


@pytest.mark.parametrize("layout", ["retained-payload", "wheel-resources"])
def test_installed_source_acquisition_uses_its_own_runtime_resources(
    repository: tuple[Path, str, str], tmp_path: Path, layout: str,
) -> None:
    repo, release, _development = repository
    root = Path(__file__).resolve().parents[2]
    slot = tmp_path / "installation" / "versions" / "1"
    prefix = slot / ".venv"
    site = prefix / "site-packages"
    package = site / "worktree_manager"
    shutil.copytree(
        root / "worktree-manager" / "src" / "worktree_manager", package,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        root / "libs" / "agent-procutil" / "src" / "agent_procutil",
        site / "agent_procutil", ignore=shutil.ignore_patterns("__pycache__"),
    )
    scripts = (
        slot / "payload" / "scripts" if layout == "retained-payload"
        else package / "_runtime_assets" / "scripts"
    )
    shutil.copytree(root / "worktree-manager" / "scripts", scripts)
    if layout == "retained-payload":
        shutil.copy(root / "worktree-manager" / "pyproject.toml", scripts.parent)
    script = """
import importlib.abc, importlib.util, pathlib, sys, time
prefix, site, scripts, repo, owner, expected = sys.argv[1:]
sys.prefix = prefix
sys.path.insert(0, site)
class RejectInstaller(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"worktree_manager.self_install", "worktree_manager.__main__"}:
            raise AssertionError("acquisition imported the Manager installer")
sys.meta_path.insert(0, RejectInstaller())
spec = importlib.util.spec_from_file_location(
    "_retained_versioned_runtime", pathlib.Path(scripts) / "versioned_runtime.py",
)
retained = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = retained
spec.loader.exec_module(retained)
assert "versioned_runtime" not in sys.modules
from worktree_manager.runtime_source import acquire
from worktree_manager.runtime_source_config import RuntimeSource
with acquire(
    RuntimeSource("main", repo), root=pathlib.Path(owner),
    deadline=time.monotonic() + 30,
) as resolved:
    assert resolved.commit == expected
    assert resolved.checkout != pathlib.Path(repo)
    assert (resolved.checkout / "payload.txt").read_text() == "release one"
assert pathlib.Path(sys.modules["versioned_runtime"].__file__).resolve() == (
    pathlib.Path(scripts) / "versioned_runtime.py"
).resolve()
assert "worktree_manager.self_install" not in sys.modules
assert "worktree_manager.__main__" not in sys.modules
print("installed-source-acquisition-without-installer-ok")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(prefix), str(site),
         str(scripts), str(repo), str(tmp_path / "owner"), release],
        capture_output=True, text=True, timeout=60, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "installed-source-acquisition-without-installer-ok"


def git(path: Path, *arguments: str) -> str:
    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
    }
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "core.longpaths=true",
         "-C", str(path), *arguments],
        capture_output=True, text=True, check=False, env=environment, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    return cast(str, result.stdout.strip())


def commit(path: Path, text: str) -> str:
    (path / "payload.txt").write_text(text, encoding="utf-8")
    git(path, "add", ".")
    git(path, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
        "commit", "-qm", text)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    first = commit(repo, "release one")
    git(repo, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
        "tag", "-a", "v1.0", "-m", "release", first, "--no-sign")
    git(repo, "switch", "-qc", "dev")
    development = commit(repo, "merged development")
    git(repo, "switch", "-q", "main")
    return repo, first, development


@pytest.mark.parametrize("after_denial", ["released", "changed", "destination"])
def test_checkout_publication_retries_only_unchanged_owned_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, str, str], after_denial: str,
) -> None:
    from types import SimpleNamespace

    # Emulate the retry gate without changing pathlib or the native Git platform.
    monkeypatch.setattr(source, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    repo, first, _ = repository
    selection = config.RuntimeSource("main", str(repo))
    original = Path.rename
    attempts = []
    destination: list[Path] = []

    def denied_once(path: Path, target: Path) -> Path:
        if path.name == "checkout" and path.parent.name.startswith(".acquire-"):
            attempts.append(path)
            destination[:] = [target]
            if len(attempts) == 1:
                if after_denial == "changed":
                    (path / "payload.txt").write_text("changed during publication", encoding="utf-8")
                elif after_denial == "destination":
                    target.mkdir()
                    (target / "foreign.txt").write_text("preserve", encoding="utf-8")
                error = PermissionError("synthetic Windows directory share lock")
                setattr(error, "winerror", 5)
                raise error
        return original(path, target)

    monkeypatch.setattr(Path, "rename", denied_once)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    if after_denial == "released":
        with source.acquire(selection, root=tmp_path / "manager") as resolved:
            assert resolved.commit == first
            assert (resolved.checkout / "payload.txt").read_text(encoding="utf-8") == "release one"
        assert len(attempts) == 2
    else:
        with pytest.raises(source.SourceAcquisitionError, match="modified|appeared"):
            with source.acquire(selection, root=tmp_path / "manager"):
                pytest.fail("changed publication must not become an acquired source")
        assert len(attempts) == 1
        if after_denial == "destination":
            assert (destination[0] / "foreign.txt").read_text(encoding="utf-8") == "preserve"
    assert not git(repo, "status", "--porcelain")


def test_policy_defaults_do_not_inherit_manager_source(tmp_path: Path) -> None:
    root = tmp_path / "manager"
    source_config.set_source(repo="https://example.invalid/manager.git", ref="canary", root=root)
    assert config.configured_source(root) == config.RuntimeSource()
    config.set_source(config.RuntimeSource("dev", allow_dev=True), root=root)
    assert config.configured_source(root).channel == "dev"
    assert source_config.configured_source(root) == ("https://example.invalid/manager.git", "canary")
    source_config.reset_source(root=root)
    assert config.configured_source(root).channel == "dev"


def test_policy_roundtrip_preserves_other_manager_tables(tmp_path: Path) -> None:
    root = tmp_path / "manager"
    root.mkdir()
    path = root / "config.toml"
    path.write_text('[maintenance]\nenabled = false\n', encoding="utf-8")
    selection = config.RuntimeSource("stable", "https://example.invalid/source.git", "v1.0")
    config.set_source(selection, root=root)
    assert config.configured_source(root) == selection
    config.set_source(config.RuntimeSource(), root=root)
    assert config.configured_source(root).channel == "marketplace"
    assert getattr(source_config, "tomllib").loads(path.read_text(encoding="utf-8"))["maintenance"] == {
        "enabled": False,
    }
    assert not list(root.glob(".runtime-source-*.toml"))


@pytest.mark.parametrize("arguments", [
    {"channel": "dev"}, {"channel": "main", "allow_dev": True},
    {"channel": "exact", "ref": "main"},
    {"channel": "stable", "ref": "../tag"},
    {"channel": "stable", "ref": "v1.lock/name"},
    {"channel": "main", "ref": "dev"},
    {"channel": []}, {"allow_dev": "true"},
    {"repo": "https://user:synthetic@example.invalid/source.git"},
    {"repo": "ext::arbitrary-helper"},
    {"repo": "../ambient-checkout"},
])
def test_invalid_policy_is_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        config.RuntimeSource(**arguments)


@pytest.mark.parametrize("repo", [
    "https://[2001:db8::1]/tools.git",
    "ssh://git@[2001:db8::1]/tools.git",
])
def test_ipv6_source_locator_is_not_a_git_remote_helper(repo: str) -> None:
    assert config.RuntimeSource("main", repo).repo == repo


def test_credential_refusal_uses_real_url_password_not_a_masked_placeholder() -> None:
    from urllib.parse import urlsplit

    credentials = "sample-user" + ":" + "sample-password"
    repo = "https" + "://" + credentials + "@example.invalid/source.git"
    assert urlsplit(repo).password == "sample-password"
    with pytest.raises(ValueError, match="credential-free"):
        config.RuntimeSource(repo=repo)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative locator")
def test_windows_drive_relative_source_is_not_an_absolute_local_repository() -> None:
    with pytest.raises(ValueError, match="absolute path"):
        config.RuntimeSource(repo="C:relative")


@pytest.mark.parametrize("body", [
    "malformed = [", 'runtime_source = "dev"',
    '[runtime_source]\nchannel = "dev"\n',
    '[runtime_source]\nunknown = true\n',
])
def test_bad_config_is_not_silently_replaced_with_marketplace(tmp_path: Path, body: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        config.configured_source(tmp_path)
    assert path.read_text(encoding="utf-8") == body


def test_main_dev_exact_and_tag_resolve_without_moving_source_files(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, release, development = repository
    root = tmp_path / "manager"
    baseline = None
    for selection, expected in [
        (config.RuntimeSource("main", str(repo)), release),
        (config.RuntimeSource("dev", str(repo), allow_dev=True), development),
        (config.RuntimeSource("stable", str(repo), "v1.0"), release),
        (config.RuntimeSource("exact", str(repo), release), release),
    ]:
        with source.acquire(selection, root=root) as resolved:
            assert resolved.commit == expected
            assert resolved.tree == git(repo, "rev-parse", f"{expected}^{{tree}}")
            assert resolved.main_head == release
            assert resolved.checkout != repo
            assert (resolved.checkout / ".git").is_dir()
            snapshot = (resolved.checkout, git(resolved.checkout, "rev-parse", "HEAD"),
                        (resolved.checkout / "payload.txt").read_bytes())
            baseline = baseline or snapshot
            assert snapshot == baseline
            assert not git(resolved.checkout, "status", "--porcelain=v1", "--ignored")
    assert git(repo, "rev-parse", "HEAD") == release
    assert not (root / "versions").exists()
    assert not (root / "current-version").exists()
    assert not (root / "config.toml").exists()


def test_advancing_branch_is_resolved_once_and_source_head_stays_fixed(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, release, _development = repository
    selection = config.RuntimeSource("main", str(repo))
    with source.acquire(selection, root=tmp_path / "manager") as first:
        advanced = commit(repo, "release two")
        assert first.commit == release
    with source.acquire(selection, root=tmp_path / "manager") as second:
        assert second.commit == advanced
        assert git(second.checkout, "rev-parse", "HEAD") == release
        assert first.document()["commit"] == release


def test_reused_main_refreshes_disconnected_promotion_source_history(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, release, _development = repository
    selection = config.RuntimeSource("main", str(repo))
    root = tmp_path / "manager"
    with source.acquire(selection, root=root) as first:
        checkout = first.checkout
        retained = (checkout / "payload.txt").read_bytes()
    git(repo, "switch", "-q", "dev")
    promoted = commit(repo, "new frozen development")
    git(repo, "switch", "-q", "main")
    advanced = commit(repo, "new promotion")
    assert git(repo, "merge-base", promoted, advanced) != promoted

    with source.acquire(selection, root=root) as second:
        assert second.commit == advanced
        assert git(second.checkout, "cat-file", "-t", promoted) == "commit"
        assert git(second.checkout, "rev-parse", "refs/remotes/origin/dev") == promoted
        assert git(second.checkout, "rev-parse", "HEAD") == release
        assert (second.checkout / "payload.txt").read_bytes() == retained
        assert not git(second.checkout, "status", "--porcelain=v1", "--ignored")


def test_unchanged_dev_keeps_frozen_main_seed_and_acquires_fresh_main_without_checkout_changes(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, release, development = repository
    root = tmp_path / "manager"
    selection = config.RuntimeSource("dev", str(repo), allow_dev=True)
    with source.acquire(selection, root=root) as first:
        assert first.main_head == release
        frozen = first.document()
        baseline = (
            first.checkout, git(first.checkout, "rev-parse", "HEAD"),
            (first.checkout / "payload.txt").read_bytes(),
        )
        advanced = commit(repo, "release two")
        assert first.document() == frozen
        assert git(first.checkout, "rev-parse", "refs/remotes/origin/main") == release
    with source.acquire(selection, root=root) as second:
        assert second.commit == first.commit == development
        assert second.tree == first.tree
        assert second.main_head == advanced
        assert second.document()["main_head"] == advanced
        assert first.document() == frozen
        assert (
            second.checkout, git(second.checkout, "rev-parse", "HEAD"),
            (second.checkout / "payload.txt").read_bytes(),
        ) == baseline
        assert not git(second.checkout, "status", "--porcelain=v1", "--ignored")
        legacy = source.ResolvedSource(
            selection, second.checkout, second.commit, second.tree, second.branch_tip,
        )
        assert legacy.document() == {
            key: value for key, value in second.document().items() if key != "main_head"
        }
    assert git(repo, "rev-parse", "HEAD") == advanced
    assert not (root / "versions").exists()
    assert not (root / "current-version").exists()
    assert not (root / "config.toml").exists()


def test_dev_acquisition_refuses_unavailable_main_instead_of_reusing_stale_seed(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, release, _development = repository
    selection = config.RuntimeSource("dev", str(repo), allow_dev=True)
    with source.acquire(selection, root=tmp_path / "manager") as first:
        checkout = first.checkout
        baseline = (git(checkout, "rev-parse", "HEAD"), (checkout / "payload.txt").read_bytes())
    git(repo, "switch", "-q", "dev")
    git(repo, "branch", "-D", "main")
    with pytest.raises(source.SourceAcquisitionError, match="Git operation failed"):
        with source.acquire(selection, root=tmp_path / "manager"):
            pytest.fail("an old Main ref cannot substitute for the unavailable fresh seed")
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") == release
    assert (git(checkout, "rev-parse", "HEAD"), (checkout / "payload.txt").read_bytes()) == baseline
    assert not git(checkout, "status", "--porcelain=v1", "--ignored")


@pytest.fixture
def owned_checkout(repository: tuple[Path, str, str]) -> tuple[Path, str, dict[str, str]]:
    repo, release, _ = repository
    owner = {"schema": "worktree-manager.runtime-source", "repo": str(repo.parent / "origin")}
    git(repo, "remote", "add", "origin", owner["repo"])
    (repo / ".git" / "runtime-source-owner.json").write_text(json.dumps(owner), encoding="utf-8")
    return repo, release, owner


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length checkout paths")
def test_extended_manager_root_accepts_git_toplevel(
    owned_checkout: tuple[Path, str, dict[str, str]],
) -> None:
    repo, release, owner = owned_checkout
    extended = Path("\\\\?\\" + str(repo.resolve()).removeprefix("\\\\?\\"))
    assert source._validate(extended, owner) == release


def test_refuse_different_git_toplevel(
    owned_checkout: tuple[Path, str, dict[str, str]],
) -> None:
    repo, _, owner = owned_checkout
    git(repo, "config", "core.worktree", str(repo.parent))
    with pytest.raises(source.SourceAcquisitionError, match="exact standalone root"):
        source._validate(repo, owner)


@pytest.mark.parametrize("kind", ["tracked", "untracked", "ignored", "origin", "owner"])
def test_invalid_incumbent_source_is_refused_without_repair(
    repository: tuple[Path, str, str], tmp_path: Path, kind: str,
) -> None:
    repo, _release, _development = repository
    selection = config.RuntimeSource("main", str(repo))
    with source.acquire(selection, root=tmp_path / "manager") as resolved:
        checkout = resolved.checkout
    if kind == "tracked":
        (checkout / "payload.txt").write_text("local edit", encoding="utf-8")
    elif kind in {"untracked", "ignored"}:
        (checkout / "extra.txt").write_text("local file", encoding="utf-8")
        if kind == "ignored":
            (checkout / ".git" / "info" / "exclude").write_text("extra.txt\n", encoding="utf-8")
    elif kind == "origin":
        git(checkout, "remote", "set-url", "origin", str(tmp_path / "different-repository"))
    else:
        (checkout / ".git" / "runtime-source-owner.json").write_text("{}", encoding="utf-8")
    with pytest.raises(source.SourceAcquisitionError):
        with source.acquire(selection, root=tmp_path / "manager"):
            pytest.fail("invalid source must not be admitted")
    assert not (tmp_path / "manager" / "current-version").exists()


def test_exact_unmerged_commit_has_no_main_fallback(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, _release, development = repository
    selection = config.RuntimeSource("exact", str(repo), development)
    with pytest.raises(source.SourceAcquisitionError, match="not merged"):
        with source.acquire(selection, root=tmp_path / "manager"):
            pytest.fail("unmerged commit must not be admitted")


def test_consumer_mutation_is_reported(
    repository: tuple[Path, str, str], tmp_path: Path,
) -> None:
    repo, _release, _development = repository
    with pytest.raises(source.SourceAcquisitionError, match="modified"):
        with source.acquire(config.RuntimeSource("main", str(repo)), root=tmp_path / "manager") as resolved:
            (resolved.checkout / "payload.txt").write_text("changed", encoding="utf-8")


def test_marketplace_never_acquires_or_creates_source_state(tmp_path: Path) -> None:
    with pytest.raises(source.SourceAcquisitionError, match="Marketplace"):
        with source.acquire(config.RuntimeSource(), root=tmp_path / "manager"):
            pytest.fail("marketplace has no source checkout")
    assert not (tmp_path / "manager").exists()


@pytest.mark.parametrize("deadline", [True, 0, float("nan"), float("inf")])
def test_source_deadline_refuses_before_git_or_state_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deadline: float,
) -> None:
    monkeypatch.setattr(source, "_git", lambda *args, **options: pytest.fail("invalid deadline ran Git"))
    with pytest.raises(source.SourceAcquisitionError, match="deadline"):
        with source.acquire(
            config.RuntimeSource("main", str(tmp_path / "upstream")),
            root=tmp_path / "manager", deadline=deadline,
        ):
            pytest.fail("invalid deadline reached consumption")
    assert not (tmp_path / "manager").exists()


def test_source_git_child_uses_original_shared_deadline(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = subprocess.run
    deadline = time.monotonic() + 5
    timeouts = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append(options["timeout"])
        return cast(subprocess.CompletedProcess[str], actual(command, **options))

    monkeypatch.setattr(subprocess, "run", run)
    assert source._git(repository[0], "rev-parse", "HEAD", deadline=deadline) == repository[1]
    assert len(timeouts) == 1 and 0 < timeouts[0] <= 5


def test_acquisition_threads_child_auth_environment_and_scrubs_routing(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _release, development = repository
    environment = dict(os.environ, GIT_DIR=str(tmp_path / "hostile"), APPROVED_AUTH="fixture")
    original = subprocess.run
    observed = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        child = options["env"]
        assert child["APPROVED_AUTH"] == "fixture" and "GIT_DIR" not in child
        assert child["GIT_TERMINAL_PROMPT"] == "0"
        observed.append(command)
        return cast(subprocess.CompletedProcess[str], original(command, **options))

    monkeypatch.setattr(subprocess, "run", run)
    with source.acquire(
        config.RuntimeSource("dev", str(repo), allow_dev=True),
        root=tmp_path / "manager", environment=environment,
    ) as resolved:
        assert resolved.commit == development
    assert observed and environment["GIT_DIR"] == str(tmp_path / "hostile")
    assert os.environ.get("APPROVED_AUTH") != "fixture"
def test_unavailable_configured_source_does_not_fall_back_to_cwd(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _release, _development = repository
    monkeypatch.chdir(repo)
    with pytest.raises(source.SourceAcquisitionError, match="Git operation failed"):
        with source.acquire(
            config.RuntimeSource("main", str(tmp_path / "missing")), root=tmp_path / "manager",
        ):
            pytest.fail("a valid ambient checkout is not a fallback")


@pytest.mark.skipif(os.name != "nt", reason="Windows source-acquisition sharing retry")
@pytest.mark.parametrize("change", ["head", "owner", "appeared", "unsafe", "cap", "deadline"])
def test_acquisition_retry_refuses_drift_and_expiry(
    repository: tuple[Path, str, str], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    repo, _release, development = repository
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    rename, is_symlink = Path.rename, Path.is_symlink
    calls = []
    target: list[Path] = []

    def linked(path: Path) -> bool:
        return bool(target and change == "unsafe" and path == target[0]) or is_symlink(path)

    def blocked(path: Path, destination: Path) -> Path:
        if not path.parent.name.startswith(".acquire-"):
            return rename(path, destination)
        calls.append(path)
        if len(calls) != 1:
            pytest.fail("rename retried after source/path/deadline refusal")
        target.append(destination)
        if change == "head":
            git(path, "checkout", "--detach", development)
        elif change == "owner":
            marker = path / ".git" / "runtime-source-owner.json"
            owner = json.loads(marker.read_text(encoding="utf-8"))
            owner["repo"] += "-foreign"
            marker.write_text(json.dumps(owner), encoding="utf-8")
        elif change == "appeared":
            destination.mkdir()
            (destination / "foreign").write_text("preserved", encoding="utf-8")
        elif change == "cap":
            clock[0] += 15
        elif change == "deadline":
            clock[0] += 6
        error = PermissionError("controlled sharing failure")
        setattr(error, "winerror", 32)
        raise error

    monkeypatch.setattr(Path, "rename", blocked)
    monkeypatch.setattr(Path, "is_symlink", linked)
    expected = {
        "head": "moved during initialization", "owner": "different selection owner",
        "appeared": "appeared during initialization", "unsafe": "must not be linked",
        "cap": "retry deadline", "deadline": "deadline exceeded",
    }
    deadline = clock[0] + 5 if change == "deadline" else None
    with pytest.raises(source.SourceAcquisitionError, match=expected[change]):
        with source.acquire(
            config.RuntimeSource("main", str(repo)), root=tmp_path / "manager", deadline=deadline,
        ):
            pytest.fail("refused acquisition reached source consumption")
    assert len(calls) == 1
    if change == "appeared":
        assert (target[0] / "foreign").read_text(encoding="utf-8") == "preserved"
    else:
        assert not target[0].exists()


def test_worktree_cannot_replace_owned_checkout(repository: tuple[Path, str, str]) -> None:
    repo, _release, _development = repository
    selection = config.RuntimeSource("main", str(repo))
    # Git for Windows' worktree creator has a separate fixed-size GIT_DIR limit.
    # Keep this refusal fixture short; the ordinary clone tests exercise long paths.
    with tempfile.TemporaryDirectory(prefix="rs-wt-") as temporary:
        root = Path(temporary) / "manager"
        with source.acquire(selection, root=root) as resolved:
            location = resolved.checkout
        location.rename(location.with_name("retained"))
        git(repo, "worktree", "add", "--detach", str(location), "main")
        with pytest.raises(source.SourceAcquisitionError, match="standalone"):
            with source.acquire(selection, root=root):
                pytest.fail("a developer worktree cannot become the maintained source")


def test_cli_resolve_reports_exact_source_without_installing(
    repository: tuple[Path, str, str], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, release, development = repository
    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    assert main(["runtime-source", "set", "dev", "--allow-dev", "--repo", str(repo)]) == 0
    capsys.readouterr()
    assert main(["runtime-source", "resolve"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["commit"] == development
    assert document["main_head"] == release
    assert document["branch"] == "dev"
    assert document["selection"]["allow_dev"] is True
    assert not (root / "current-version").exists()


def test_cli_is_default_off_and_dev_requires_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    assert main(["runtime-source"]) == 0
    assert json.loads(capsys.readouterr().out)["channel"] == "marketplace"
    assert not root.exists()
    assert main(["runtime-source", "set", "dev"]) == 1
    assert "explicit --allow-dev" in capsys.readouterr().err
    assert not root.exists()
    assert main(["runtime-source", "set", "dev", "--allow-dev"]) == 0
    assert config.configured_source(root).channel == "dev"
    assert main(["runtime-source", "reset"]) == 0
    assert config.configured_source(root).channel == "marketplace"


def test_invalid_update_policy_precedes_engine_repair_without_aggregate_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import __main__ as manager
    from worktree_manager import update_bootstrap, update_events

    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    root.mkdir()
    (root / "config.toml").write_text('[runtime_source]\nchannel = "unsupported"\n')
    monkeypatch.setattr(
        update_events, "UpdateRun",
        lambda: pytest.fail("pre-bootstrap policy refusal must not open aggregate telemetry"),
    )
    monkeypatch.setattr(
        update_bootstrap, "prepare_update",
        lambda _rest: pytest.fail("runtime source preflight must precede engine repair"),
    )
    rest = ["--repair-engine", str(tmp_path / "fresh")]
    assert manager._cmd_update(rest) == 1
    assert "runtime source channel must be" in capsys.readouterr().err


@pytest.mark.parametrize("target", [[], ["--target", "agent-worktrees"]])
def test_nonrepair_bootstrap_update_policy_precedes_manager_self_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], target: list[str],
) -> None:
    import sys
    from types import SimpleNamespace

    from worktree_manager import self_install

    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    config.set_source(config.RuntimeSource("dev", allow_dev=True), root=root)
    installer = cast(Callable[[], ModuleType], self_install._runtime_installer)()
    payload = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(installer, "SCRIPTS", payload / "scripts")
    monkeypatch.syspath_prepend(str(payload / "scripts"))
    monkeypatch.setattr(
        self_install, "self_install",
        lambda *args, **kwargs: pytest.fail("source preflight must precede Manager installation"),
    )
    monkeypatch.setitem(sys.modules, "update_entry", SimpleNamespace(
        validate_manager_ownership=lambda *args, **kwargs: pytest.fail(
            "source preflight must precede bootstrap ownership/repair",
        ),
    ))
    arguments = ["--root", str(root), "--payload", str(payload)]
    assert installer.main([*arguments, "--", "update", *target]) == 1
    assert "No update was run" in capsys.readouterr().err


def test_real_update_error_record_requires_explicit_missing_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import update_events, update_orchestration

    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    config.set_source(config.RuntimeSource("dev", allow_dev=True), root=root)
    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(update_events, "HumanOperation", None)
    run = update_events.UpdateRun()
    assert update_orchestration.run_update_steps([], run, version="1.0") == 1
    assert run.finish(1) == 1


def test_git_keeps_approved_global_and_scoped_auth_without_repository_override(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, release, _development = repository
    global_config = tmp_path / "gitconfig"
    global_config.write_text('[credential]\nhelper = approved-global-helper\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "approved-scoped-helper")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "foreign-worktree"))
    assert source._git(repo, "config", "--get-all", "credential.helper") == (
        "approved-global-helper\napproved-scoped-helper"
    )
    assert source._git(repo, "rev-parse", "HEAD") == release


def test_clone_pins_origin_despite_user_default_remote(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, release, _development = repository
    global_config = tmp_path / "gitconfig"
    global_config.write_text('[clone]\ndefaultRemoteName = upstream\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    with source.acquire(config.RuntimeSource("main", str(repo)), root=tmp_path / "manager") as selected:
        assert selected.commit == release
        assert source._git(selected.checkout, "remote") == "origin"


def test_failed_initial_checkout_does_not_poison_retry(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, release, _development = repository
    selection = config.RuntimeSource("main", str(repo))
    original = source._git

    def failed_checkout(path: Path, *arguments: str) -> str:
        if arguments[:1] == ("checkout",):
            raise source.SourceAcquisitionError("synthetic checkout interruption")
        return original(path, *arguments)

    monkeypatch.setattr(source, "_git", failed_checkout)
    with pytest.raises(source.SourceAcquisitionError, match="synthetic checkout interruption"):
        with source.acquire(selection, root=tmp_path / "manager"):
            pytest.fail("interrupted initialization cannot be admitted")
    monkeypatch.setattr(source, "_git", original)
    with source.acquire(selection, root=tmp_path / "manager") as selected:
        assert selected.commit == release
        assert not list(selected.checkout.parent.glob(".acquire-*"))


def test_queued_source_choice_cannot_change_before_participant_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace
    import update_driver

    from worktree_manager import update_driver_cli

    root = tmp_path / "manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    original = update_driver_cli._source_key()
    config.set_source(config.RuntimeSource("dev", allow_dev=True), root=root)
    request = SimpleNamespace(
        state="running", spec=update_driver.RequestSpec(
            backend="manager", source=original,
            context=(("WORKTREE_MANAGER_ROOT", str(root)),),
        ),
    )

    class Custody:
        request_id = "synthetic-request"
        root = tmp_path

        def __enter__(self) -> Custody:
            return self

        def __exit__(
            self, _type: type[BaseException] | None, _value: BaseException | None,
            _traceback: TracebackType | None,
        ) -> None:
            pass

        def assert_owned(self) -> None:
            pytest.fail("changed source must be rejected before executing the participant")

    monkeypatch.setattr(update_driver, "borrowed_custody", Custody)
    monkeypatch.setattr(update_driver, "status", lambda *args, **kwargs: request)
    assert update_driver_cli.cmd_update_request([]) == 1
    assert "source changed after submission" in capsys.readouterr().err


def test_bulk_git_operations_use_600s_cap_while_metadata_keeps_120s_and_honors_deadline(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _release, _development = repository
    monkeypatch.delenv(source.GIT_TIMEOUT_ENV, raising=False)
    actual = subprocess.run
    observed: list[tuple[str, float]] = []

    def record(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        idx = command.index("-C") + 2
        observed.append((command[idx], float(options["timeout"])))
        return cast(subprocess.CompletedProcess[str], actual(command, **options))

    monkeypatch.setattr(subprocess, "run", record)
    with source.acquire(
        config.RuntimeSource("main", str(repo)), root=tmp_path / "manager",
        deadline=time.monotonic() + 1800,
    ):
        pass

    by_op: dict[str, list[float]] = {}
    for op, timeout in observed:
        by_op.setdefault(op, []).append(timeout)
    for bulk in ("clone", "checkout", "fetch"):
        assert bulk in by_op, by_op
        assert all(timeout == source.DEFAULT_BULK_GIT_TIMEOUT_S for timeout in by_op[bulk]), by_op[bulk]
    for meta in ("rev-parse", "status", "config", "merge-base"):
        assert meta in by_op, by_op
        assert all(timeout == source.DEFAULT_GIT_TIMEOUT_S for timeout in by_op[meta]), by_op[meta]

    # Tighter caller deadline strictly bounds bulk operations (even with a larger env override).
    observed.clear()
    monkeypatch.setenv(source.GIT_TIMEOUT_ENV, "900")
    source._git(repo, "rev-parse", "HEAD", deadline=time.monotonic() + 12)
    assert len(observed) == 1 and 0 < observed[0][1] <= 12.0


def test_git_timeout_env_override_applies_and_rejects_invalid_values(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, release, _development = repository
    actual = subprocess.run
    observed: list[float] = []

    def record(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        observed.append(float(options["timeout"]))
        return cast(subprocess.CompletedProcess[str], actual(command, **options))

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setenv(source.GIT_TIMEOUT_ENV, "900")
    assert source._git(repo, "rev-parse", "HEAD") == release
    assert observed == [900.0]

    # Explicit environment mapping overrides ambient os.environ.
    observed.clear()
    assert source._git(repo, "rev-parse", "HEAD", environment={**os.environ, source.GIT_TIMEOUT_ENV: "45"}) == release
    assert observed == [45.0]

    # Invalid values fail closed before spawning Git or creating runtime-sources state.
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("invalid env override spawned Git"))
    for bad in ("", "   ", "0", "-10", "3601", "nan", "inf", "not-a-number"):
        monkeypatch.setenv(source.GIT_TIMEOUT_ENV, bad)
        with pytest.raises(source.SourceAcquisitionError, match=source.GIT_TIMEOUT_ENV):
            with source.acquire(config.RuntimeSource("main", str(repo)), root=tmp_path / "untouched"):
                pytest.fail("invalid timeout override reached consumption")
    assert not (tmp_path / "untouched").exists()


def test_git_timeout_error_surfaces_override_env_and_cleanup_lock_never_masks_it(
    repository: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _release, _development = repository
    monkeypatch.delenv(source.GIT_TIMEOUT_ENV, raising=False)
    actual_run = subprocess.run
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    def timeout_on_checkout(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        idx = command.index("-C") + 2
        if command[idx] == "checkout":
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return cast(subprocess.CompletedProcess[str], actual_run(command, **options))

    real_cleanup = tempfile.TemporaryDirectory.cleanup
    cleanup_calls: list[int] = []

    def always_locked(self: tempfile.TemporaryDirectory[str]) -> None:
        cleanup_calls.append(1)
        err = PermissionError("sharing violation during AV scan")
        setattr(err, "winerror", 32)
        raise err

    monkeypatch.setattr(subprocess, "run", timeout_on_checkout)
    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", always_locked)
    try:
        with pytest.raises(source.SourceAcquisitionError, match=source.GIT_TIMEOUT_ENV) as exc_info:
            with source.acquire(config.RuntimeSource("main", str(repo)), root=tmp_path / "manager"):
                pytest.fail("timed-out checkout cannot be admitted")
        assert "timed out" in str(exc_info.value)
        assert len(cleanup_calls) == source._SCRATCH_CLEANUP_ATTEMPTS
        assert len(sleeps) == source._SCRATCH_CLEANUP_ATTEMPTS - 1
    finally:
        monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", real_cleanup)

    # Without an active error, transient cleanup lock retries and succeeds.
    flaky_attempts = [0]
    tmp_dir = tempfile.TemporaryDirectory(dir=tmp_path)

    def flaky_cleanup() -> None:
        flaky_attempts[0] += 1
        if flaky_attempts[0] < 3:
            err = PermissionError("transient lock")
            setattr(err, "winerror", 32)
            raise err
        real_cleanup(tmp_dir)

    monkeypatch.setattr(tmp_dir, "cleanup", flaky_cleanup)
    source._cleanup_scratch(tmp_dir, active_error=False)
    assert flaky_attempts[0] == 3
    assert not Path(tmp_dir.name).exists()

