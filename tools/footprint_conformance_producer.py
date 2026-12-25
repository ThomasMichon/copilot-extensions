"""Producer side of ``footprint_conformance``: resolve the source, clone it privately and
compose the frozen candidate through the promotion producer with private producer state.

Lanes, policy and the isolation design: ``tools/footprint_conformance.md``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

import footprint_conformance_guard as guard

REPOSITORY = "ThomasMichon/copilot-extensions"
NO_GOVERNED_FEED = ("no non-public HTTPS governed package feed is configured "
                    "(the producer refuses public PyPI by design)")
_BOOT = (
    "import runpy,sys;from pathlib import Path;p=Path(sys.argv.pop(1));"
    "sys.path.insert(0,str(p.parent));runpy.run_path(str(p),run_name='__main__')"
)


@dataclass(frozen=True)
class Seeds:
    commit: str
    main: str
    dev: str
    origin_dev: str
    published: bool


def _hex40(value: str) -> bool:
    return len(value) == 40 and all(char in "0123456789abcdef" for char in value)


def main_source_commit(commits: Mapping[str, str]) -> str:
    """Main's promoted apps must agree on one exact source commit to be composed together."""
    values = set(commits.values())
    if len(values) != 1 or not all(_hex40(value) for value in values):
        raise ValueError(f"Main applications do not share one exact source commit: {dict(sorted(commits.items()))}")
    return values.pop()


def git(cwd: Path | None, *arguments: str, timeout: float = 300) -> str:
    prefix = ["git"] + (["-C", str(cwd)] if cwd is not None else [])
    return guard.run_text([*prefix, *arguments], env=repository_neutral(os.environ), timeout=timeout).strip()


def repository_neutral(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` without inherited repository selectors (``GIT_DIR``, ``GIT_INDEX_FILE``, ...).

    They override ``-C`` and the producer's own checkout; credential configuration is kept.
    """
    from worktree_manager.git_routing import checkout_environment

    return checkout_environment(environ)


def resolve_seeds(
    tree: Path, apps: Sequence[str], *, main_mode: bool, commit: str | None, main_ref: str | None = None,
) -> Seeds:
    """``main_ref`` names an earlier Main commit whose promoted ``apps/`` bytes to compose."""
    origin_main = git(tree, "rev-parse", "--verify", f"{main_ref or 'refs/remotes/origin/main'}^{{commit}}")
    origin_dev = git(tree, "rev-parse", "--verify", "refs/remotes/origin/dev^{commit}")
    if main_mode:
        commits = {}
        for app in apps:
            record = json.loads(git(tree, "show", f"{origin_main}:apps/{app}/runtime-source.json"))
            commits[app] = str(record.get("source_commit") or "")
        source = main_source_commit(commits)
        return Seeds(source, origin_main, source, origin_dev, True)
    candidate = git(tree, "rev-parse", "--verify", f"{commit or 'HEAD'}^{{commit}}")
    return Seeds(candidate, origin_main, git(tree, "merge-base", candidate, origin_dev), origin_dev, False)


def checkout(tree: Path, work: Path, seeds: Seeds) -> Path:
    """A private clone of the resolved source; nothing else reads the mutable working tree."""
    clone = work / "src"
    git(None, "clone", "--quiet", "--shared", "--no-checkout", str(tree), str(clone), timeout=900)
    git(clone, "update-ref", "refs/remotes/origin/main", seeds.main)
    git(clone, "update-ref", "refs/remotes/origin/dev", seeds.origin_dev)
    git(clone, "checkout", "--quiet", "--detach", seeds.commit, timeout=900)
    git(clone, "remote", "set-url", "origin", f"https://github.com/{REPOSITORY}.git")
    return clone


def supports_toolchain_source(clone: Path) -> bool:
    """Whether the cloned producer accepts ``--toolchain-source`` (older promoted sources do not)."""
    producer = clone / "tools" / "bootstrap_manager_release.py"
    return producer.is_file() and '"--toolchain-source"' in producer.read_text(encoding="utf-8")


def produce_prerequisites(
    work: Path, environ: Mapping[str, str], *, cwd: Path, toolchain_source: str = "governed",
) -> list[str]:
    """Environment the promotion producer refuses without, found before it spends the budget."""
    from agent_procutil import python_cache_permissions
    from governed_feed_trust import _validated_trusted_index_url

    missing = []
    try:
        python_cache_permissions.check(work, ancestor=True)
        python_cache_permissions.check_ancestors(work)
    except (OSError, ValueError) as error:
        missing.append(f"work root or an ancestor is not privately owned ({error}); "
                       "use a --work-root under the current user's profile")
    if toolchain_source != "governed":
        return missing
    previous = os.getcwd()
    os.chdir(cwd)  # uv's project configuration is discovered from the producer's cwd
    try:
        feed = _validated_trusted_index_url(dict(environ))
    finally:
        os.chdir(previous)
    if feed is None:
        missing.append(NO_GOVERNED_FEED)
    return missing


def _metadata_runner() -> Callable[..., Any]:
    from agent_procutil.owned_budget import OwnedExecutionBudget
    from agent_procutil.owned_process import run_caller_owned

    def run(argv: list[str], **options: Any) -> Any:
        return run_caller_owned(argv, **options, budget=OwnedExecutionBudget.from_timeout(20, cleanup_reserve=5))

    return run


def uv_cache_directory(
    uv: str, environ: Mapping[str, str], cwd: Path, *, run_metadata: Callable[..., Any],
) -> str:
    """The cache directory uv resolves for ``environ`` and ``cwd`` (environment, then configuration)."""
    import installer_dependency_policy as dependencies

    result = run_metadata(
        [dependencies._select_uv_executable(uv), "cache", "dir"], env=dict(environ), cwd=cwd,
        timeout=15, capture=True, binary=True, input_text=None,
        max_stdout_bytes=32768, max_stderr_bytes=16384,
    )
    value = result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else ""
    if not value or "\n" in value or not Path(value).is_absolute():
        raise RuntimeError("uv did not report one absolute cache directory")
    return value


def producer_environment(
    environ: Mapping[str, str], work: Path, *, cold_cache: bool, cwd: Path,
    run_metadata: Callable[..., Any] | None = None, toolchain_source: str = "governed",
) -> dict[str, str]:
    """The producer's environment: feed configuration, auth and Git/gh identity kept, state private.

    Producer-owned state (the governed-feed provenance key, uv's default Windows cache) lives
    under ``LOCALAPPDATA``/``XDG_STATE_HOME``, so both move into the work root. uv's auth
    directory, the netrc location and the uv cache are first captured from the original
    environment and pinned, so moving those roots neither drops credentials nor warms a
    second cache. ``HOME``/``APPDATA``/``XDG_CONFIG_HOME`` stay real: gh and Git read their
    configuration there, and the isolation guard watches what they could write.

    The seasoned-public toolchain resolves from public PyPI and needs no feed credentials, so
    its uv auth directory is private too: uv locks its credentials store even to read it, and
    on a fresh runner that lock would create the store's directories in the real profile.
    """
    import plugin_test_environment

    # The shared capture helper is untyped; pin the contract this caller relies on.
    capture_auth: Callable[..., dict[str, str]] = plugin_test_environment.capture_preparation_auth
    run_metadata = run_metadata or _metadata_runner()
    uv = shutil.which("uv", path=environ.get("PATH")) or "uv"
    if toolchain_source == "governed":
        pinned = capture_auth(uv, environ, cwd, run_metadata=run_metadata)
    else:
        credentials = work / "state" / "uv-credentials"
        credentials.mkdir(parents=True, exist_ok=True)
        pinned = {"UV_CREDENTIALS_DIR": str(credentials)}
    pinned.update(plugin_test_environment.capture_preparation_netrc(environ))
    pinned["UV_CACHE_DIR"] = (
        str(work / "uv-cache") if cold_cache else uv_cache_directory(uv, environ, cwd, run_metadata=run_metadata)
    )
    temporary = work / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    env = repository_neutral(environ)
    env.update(pinned)
    env.update({name: str(temporary) for name in ("TMP", "TEMP", "TMPDIR")})
    for name in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        state = work / "state" / name.lower()
        state.mkdir(parents=True, exist_ok=True)
        env[name] = str(state)
    # Keep uv from writing interpreter shims or registry entries into the real profile.
    env.update({"UV_PYTHON_INSTALL_BIN": "0", "UV_PYTHON_INSTALL_REGISTRY": "0"})
    return env


def produce(
    clone: Path, work: Path, components: Sequence[str], seeds: Seeds, *,
    deadline: float, cold_cache: bool, environ: Mapping[str, str], toolchain_source: str = "governed",
) -> Path:
    """Compose the frozen candidate through the promotion producer, from the private clone."""
    from agent_procutil.owned_process import run_owned

    env = producer_environment(environ, work, cold_cache=cold_cache, cwd=clone, toolchain_source=toolchain_source)
    argv = [
        sys.executable, "-I", "-B", "-c", _BOOT, str(clone / "tools" / "bootstrap_manager_release.py"),
        "--checkout", str(clone), "--commit", seeds.commit, "--repository", REPOSITORY,
        "--output", str(work / "p"), *(value for name in components for value in ("--component", name)),
        "--frozen-seeds", seeds.main, seeds.dev, "--deadline", repr(deadline),
    ]
    if seeds.published:
        argv.append("--published-applications")
    if toolchain_source != "governed":
        argv.extend(["--toolchain-source", toolchain_source])
    result = run_owned(
        argv, timeout=max(1.0, deadline - time.monotonic()), cwd=str(clone), env=env, errors="replace",
    )
    logs = work / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "produce.stdout.log").write_text(result.stdout or "", encoding="utf-8")
    (logs / "produce.stderr.log").write_text(result.stderr or "", encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"producer exited {result.returncode}: {(result.stderr or '')[-1200:]}")
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    footprint = Path(lines[-1]) if lines else work / "p" / "footprint"
    if not (footprint / "footprint.json").is_file():
        raise RuntimeError(f"producer published no footprint at {footprint}")
    return footprint
