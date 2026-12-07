#!/usr/bin/env python3
"""Per-application conformance harness for Manager-owned application footprints.

``run`` composes (or reuses) a prepared footprint, installs the selected
applications into an isolated profile through the Manager's own
``application_footprints`` owner and drives stage -> activate -> health ->
idempotent repeat -> commands -> stop -> settled cleanup -> no residuals. An
isolation guard proves the real profile and every pre-existing service were
left untouched. ``select`` maps changed paths to the workflow's app matrix.

Lanes, policy and the isolation design: ``tools/footprint_conformance.md``.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import footprint_conformance_guard as guard

REPO = Path(__file__).resolve().parents[1]
REPOSITORY = "ThomasMichon/copilot-extensions"
SCHEMA = "copilot-extensions.footprint-conformance"
SOURCE_SCHEMA = "copilot-extensions.application-source"
RUNNERS = {"windows": "windows-latest", "linux": "ubuntu-latest"}
FALLBACK_APP = "worktree-manager"
SHARED_PREFIXES = ("libs/", "tools/", "install/", "bundle/", "schemas/", ".github/")
# Ordinary activity of other sessions on a developer profile; still fails when it names the run.
ACTIVE_PROFILE_NOISE = (
    "copilot-extensions/worktrees/*", "copilot-extensions/logs/*",
    "copilot-extensions/workspace-creation.sqlite3*", "copilot-extensions/update*",
    "daemon-registry/*",
)
PASSED, FAILED, SKIPPED, NOT_APPLICABLE, REFUSED = (
    "passed", "failed", "skipped", "not-applicable", "refused",
)
ALWAYS = frozenset({"stop", "cleanup", "residual", "service-survival", "isolation-guard"})
EXIT_CODES = {"passed": 0, "failed": 1, "incomplete": 2}
NO_PRIVATE_ROUTING = "lifecycle skipped: no private routing"
COMMAND_TIMEOUT = 120.0
_BOOT = (
    "import runpy,sys;from pathlib import Path;p=Path(sys.argv.pop(1));"
    "sys.path.insert(0,str(p.parent));runpy.run_path(str(p),run_name='__main__')"
)


class StepRefused(Exception):
    """The step cannot be proved safe here; the run is incomplete, never passed."""


class NotApplicable(Exception):
    """The step has nothing to prove for this selection."""


# --------------------------------------------------------------------------- roster


@dataclass(frozen=True)
class Source:
    app: str
    directory: str
    component: str


def component_name(directory: str) -> str:
    """The producer's ``--component`` name for an application source directory."""
    parts = directory.split("/")
    return f"{parts[1]}-service" if len(parts) == 2 and parts[0] == "services" else parts[-1]


def discover(repo: Path = REPO) -> dict[str, Source]:
    found: dict[str, Source] = {}
    for pattern in ("*/application-source.json", "*/*/application-source.json"):
        for path in sorted(repo.glob(pattern)):
            directory = path.parent.relative_to(repo).as_posix()
            if directory.split("/")[0] in {"apps", "tools"}:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(record, dict) and record.get("schema") == SOURCE_SCHEMA
                and isinstance(record.get("name"), str)
            ):
                found[record["name"]] = Source(record["name"], directory, component_name(directory))
    return found


def _table(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def application_closure(tree: Path, apps: Sequence[str], sources: Mapping[str, Source]) -> list[str]:
    """The selected applications plus every first-party application they depend on.

    The producer resolves a dependency that is not a composed first-party project from the
    package registry, where an unrelated distribution can share a first-party name, so a
    subset composition must include its first-party application dependencies.
    """
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    by_distribution: dict[str, str] = {}
    by_component = {source.component: source.app for source in sources.values()}
    metadata: dict[str, dict[str, Any]] = {}
    for source in sources.values():
        try:
            data = tomllib.loads((tree / source.directory / "pyproject.toml").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        metadata[source.app] = data
        name = _table(data.get("project")).get("name")
        if isinstance(name, str):
            by_distribution[canonicalize_name(name)] = source.app
    result = list(dict.fromkeys(apps))
    pending: list[tuple[str, frozenset[str]]] = [(app, frozenset()) for app in result]
    seen: set[tuple[str, frozenset[str]]] = set(pending)
    while pending:
        app, extras = pending.pop()
        data = metadata.get(app, {})
        project = _table(data.get("project"))
        texts = [text for text in project.get("dependencies") or [] if isinstance(text, str)]
        for extra, values in _table(project.get("optional-dependencies")).items():
            if canonicalize_name(extra) in extras and isinstance(values, list):
                texts.extend(text for text in values if isinstance(text, str))
        settings = _table(_table(data.get("tool")).get("copilot-extensions"))
        associations = {
            canonicalize_name(name): by_component.get(selector.removeprefix("standalone:"))
            for name, selector in _table(settings.get("application-sources")).items()
            if isinstance(selector, str)
        }
        for text in texts:
            try:
                requirement = Requirement(text)
            except InvalidRequirement:
                continue
            name = canonicalize_name(requirement.name)
            target = associations[name] if name in associations else by_distribution.get(name)
            if target is None:
                continue
            key = (target, frozenset(canonicalize_name(extra) for extra in requirement.extras))
            if target not in result:
                result.append(target)
            if key not in seen:
                seen.add(key)
                pending.append(key)
    return result


def select_footprint(footprint: Path, apps: Sequence[str], destination: Path) -> tuple[Path, list[str]]:
    """Project a prepared footprint onto the selected applications and their IPC dependencies.

    Composition includes first-party dependencies only so they resolve to first-party
    projects. They are not under test, and some applications share one install root by
    design, which the Manager refuses to plan together. The projection copies the
    producer's prepared applications unchanged; it never builds or rewrites them.
    """
    record = json.loads((footprint / "footprint.json").read_text(encoding="utf-8"))
    rows = [row for row in _table(record).get("apps") or [] if isinstance(row, dict)]
    by_name = {row["name"]: row for row in rows if isinstance(row.get("name"), str)}
    missing = [app for app in apps if app not in by_name]
    if missing:
        raise ValueError(f"footprint {footprint} has no application(s) {missing}")
    keep: set[str] = set()
    pending = list(apps)
    while pending:
        name = pending.pop()
        if name in keep or name not in by_name:
            continue  # the Manager's plan rejects an undeclared dependency itself
        keep.add(name)
        pending.extend(dep for dep in by_name[name].get("dependencies") or [] if isinstance(dep, str))
    selected = [row for row in rows if row.get("name") in keep]
    names = [row["name"] for row in selected]
    if keep == set(by_name):
        return footprint, names
    destination.mkdir(parents=True)
    (destination / "apps").mkdir()
    for name in names:
        shutil.copytree(footprint / "apps" / name, destination / "apps" / name, symlinks=True)
    (destination / "footprint.json").write_text(
        json.dumps({**record, "apps": selected}, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    return destination, names


def changed_apps(paths: Iterable[str], sources: Mapping[str, Source]) -> list[str]:
    """Applications whose sources changed; shared tooling alone falls back to the Manager."""
    prefixes = sorted(
        ((source.directory + "/", source.app) for source in sources.values()),
        key=lambda item: -len(item[0]),
    )
    apps: set[str] = set()
    shared = False
    for raw in paths:
        path = raw.strip().replace("\\", "/").removeprefix("./")
        if not path or path.endswith(".md") or "/tests/" in f"/{path}":
            continue
        if path.startswith("apps/"):
            name = path.split("/")[1]
            if name in sources:
                apps.add(name)
            continue
        owner = next((app for prefix, app in prefixes if path.startswith(prefix)), None)
        if owner is not None:
            apps.add(owner)
        elif "/" not in path or path.startswith(SHARED_PREFIXES):
            shared = True
    if shared and not apps:
        apps.add(FALLBACK_APP)
    return sorted(apps)


def matrix(apps: Sequence[str], systems: Sequence[str], limit: int = 0) -> dict[str, Any]:
    """Select apps per runner; workflows keep one static runner label per job."""
    ordered = sorted(dict.fromkeys(apps))
    chosen = ordered[:limit] if limit > 0 else ordered
    return {
        "apps": chosen,
        "systems": [system for system in RUNNERS if system in systems and chosen],
        "truncated": ordered[len(chosen):],
    }


# --------------------------------------------------------------------------- steps


@dataclass
class Step:
    name: str
    status: str
    detail: str = ""
    seconds: float = 0.0


class Recorder:
    """Runs steps in order; a failure or refusal blocks every later non-always step."""

    def __init__(self, echo: Callable[[Step], None] | None = None) -> None:
        self.steps: list[Step] = []
        self.blocker: str | None = None
        self.echo = echo

    def run(self, name: str, action: Callable[[], str | None], *, always: bool = False) -> Step:
        if self.blocker is not None and not always:
            return self._record(Step(name, SKIPPED, f"blocked by {self.blocker}"))
        started = time.monotonic()
        try:
            status, detail = PASSED, action() or ""
        except StepRefused as error:
            status, detail = REFUSED, str(error)
        except NotApplicable as error:
            status, detail = NOT_APPLICABLE, str(error)
        except Exception as error:  # every other exception is a failed step, never a crash
            status, detail = FAILED, f"{type(error).__name__}: {error}"
        if status in {FAILED, REFUSED} and self.blocker is None:
            self.blocker = name
        return self._record(Step(name, status, detail, round(time.monotonic() - started, 1)))

    def _record(self, step: Step) -> Step:
        self.steps.append(step)
        if self.echo is not None:
            self.echo(step)
        return step

    @property
    def verdict(self) -> str:
        statuses = {step.status for step in self.steps}
        if FAILED in statuses:
            return "failed"
        return "incomplete" if REFUSED in statuses else "passed"


# --------------------------------------------------------------------------- routing


@dataclass(frozen=True)
class Routing:
    """Where an application publishes its lifecycle endpoints, relative to its root."""

    files: tuple[str, ...] = ()
    legacy: tuple[str, str] | None = None  # (root environment variable, default directory under home)
    env_files: tuple[tuple[str, str], ...] = ()  # (directory environment variable, file name)
    env_paths: tuple[str, ...] = ()  # environment variables naming an endpoint file
    global_ports: tuple[int, ...] = ()
    manager: bool = False


# Applications whose lifecycle endpoints are proved root-relative (fixture-private).
ROUTING: dict[str, Routing] = {
    "worktree-manager": Routing(
        files=("mux-daemon-routing/active.json",),
        legacy=("WORKTREE_MANAGER_ROOT", ".worktree-manager"), manager=True,
    ),
    "agent-worktrees": Routing(
        files=("status-monitor-routing/active.json",),
        legacy=("AGENT_WORKTREES_ROOT", ".agent-worktrees"),
    ),
    "agent-dispatch-service": Routing(
        files=("running-version.json", "active.json", "run/endpoint.json"),
        legacy=("AGENT_DISPATCH_INSTALL_DIR", ".agent-dispatch"),
        env_files=(("AGENT_DISPATCH_ROUTING_DIR", "active.json"), ("AGENT_DISPATCH_RUN_DIR", "endpoint.json")),
        env_paths=("AGENT_DISPATCH_ENDPOINT",),
        global_ports=(9847,),
    ),
}
# Inherited overrides that would route the fixture to an existing install.
INHERITED_ROUTES = (
    "WORKTREE_MANAGER_ROOT", "AGENT_WORKTREES_ROOT", "AGENT_DISPATCH_INSTALL_DIR",
    "AGENT_DISPATCH_ROUTING_DIR", "AGENT_DISPATCH_RUN_DIR", "AGENT_DISPATCH_PORT", "AGENT_DISPATCH_URL",
)


def _unique_paths(paths: Iterable[Path]) -> list[Path]:
    return list(dict.fromkeys(paths))


def survey_locations(home: Path, environ: Mapping[str, str]) -> tuple[list[Path], list[int]]:
    """Every endpoint file and global port a pre-existing install of a routed app could own."""
    paths: list[Path] = []
    ports: set[int] = set()
    for name, routing in ROUTING.items():
        roots = [home / ".copilot-extensions" / "apps" / name]
        if routing.legacy is not None:
            variable, default = routing.legacy
            roots.append(Path(environ[variable]) if environ.get(variable) else home / default)
        paths.extend(root / relative for root in roots for relative in routing.files)
        paths.extend(Path(environ[var]) / file for var, file in routing.env_files if environ.get(var))
        paths.extend(Path(environ[var]) for var in routing.env_paths if environ.get(var))
        ports.update(routing.global_ports)
    return _unique_paths(paths), sorted(ports)


def fixture_endpoints(name: str, root: Path, environ: Mapping[str, str]) -> list[guard.Endpoint]:
    routing = ROUTING[name]
    candidates = [root / relative for relative in routing.files]
    candidates += [Path(environ[var]) / file for var, file in routing.env_files if environ.get(var)]
    candidates += [Path(environ[var]) for var in routing.env_paths if environ.get(var)]
    endpoints = []
    for path in _unique_paths(candidates):
        endpoint = guard.read_endpoint(path) if path.is_file() else None
        if endpoint is not None and (endpoint.pid is not None or endpoint.port is not None):
            endpoints.append(endpoint)
    return endpoints


def classify(name: str, declaration: Mapping[str, Any]) -> str:
    if name in ROUTING:
        return "private"
    if not declaration.get("setup") and not declaration.get("start"):
        return "command-only"
    return "unrouted"


def gate(kinds: Mapping[str, str], *, disposable: bool) -> str:
    """Refuse lifecycle for apps without proved private routing unless the host is disposable."""
    summary = ", ".join(f"{name}={kind}" for name, kind in sorted(kinds.items()))
    unrouted = sorted(name for name, kind in kinds.items() if kind == "unrouted")
    if unrouted and not disposable:
        raise StepRefused(
            f"{NO_PRIVATE_ROUTING} for {', '.join(unrouted)}; lifecycle needs a disposable host"
            f" (hosted CI runner or --disposable-host) [{summary}]"
        )
    return summary + ("; unrouted lifecycle on a disposable host" if unrouted else "")


# --------------------------------------------------------------------------- producer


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
    return guard.run_text([*prefix, *arguments], timeout=timeout).strip()


def resolve_seeds(tree: Path, apps: Sequence[str], *, main_mode: bool, commit: str | None) -> Seeds:
    origin_main = git(tree, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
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


def produce(
    tree: Path, work: Path, components: Sequence[str], seeds: Seeds, *,
    deadline: float, cold_cache: bool, environ: Mapping[str, str],
) -> Path:
    """Compose the frozen candidate through the promotion producer, from a private clone."""
    from agent_procutil.owned_process import run_owned

    clone = work / "src"
    git(None, "clone", "--quiet", "--shared", "--no-checkout", str(tree), str(clone), timeout=900)
    git(clone, "update-ref", "refs/remotes/origin/main", seeds.main)
    git(clone, "update-ref", "refs/remotes/origin/dev", seeds.origin_dev)
    git(clone, "checkout", "--quiet", "--detach", seeds.commit, timeout=900)
    git(clone, "remote", "set-url", "origin", f"https://github.com/{REPOSITORY}.git")
    temporary = work / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    env = dict(environ)
    env.update({name: str(temporary) for name in ("TMP", "TEMP", "TMPDIR")})
    # Keep uv from writing interpreter shims or registry entries into the real profile.
    env.update({"UV_PYTHON_INSTALL_BIN": "0", "UV_PYTHON_INSTALL_REGISTRY": "0"})
    if cold_cache:
        env["UV_CACHE_DIR"] = str(work / "uv-cache")
    argv = [
        sys.executable, "-I", "-B", "-c", _BOOT, str(clone / "tools" / "bootstrap_manager_release.py"),
        "--checkout", str(clone), "--commit", seeds.commit, "--repository", REPOSITORY,
        "--output", str(work / "p"), *(value for name in components for value in ("--component", name)),
        "--frozen-seeds", seeds.main, seeds.dev, "--deadline", repr(deadline),
    ]
    if seeds.published:
        argv.append("--published-applications")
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


# --------------------------------------------------------------------------- lifecycle helpers


def bootstrap_paths(repo: Path = REPO) -> None:
    roots = [repo / "worktree-manager" / "src", *sorted((repo / "libs").glob("*/src")), repo / "tools"]
    for path in reversed(roots):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def fixture_environment(
    real_env: Mapping[str, str], fixture: Path, *, selected: Iterable[str],
) -> dict[str, str]:
    from plugin_test_environment import isolated_environment

    env = isolated_environment(dict(real_env), fixture / "i", allow_explicit_tiers=True)
    env["AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR"] = str(fixture / "providers")
    env["WORKTREE_NO_UPDATE"] = "1"
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = "1"
    if "agent-worktrees" not in set(selected):
        env["AGENT_WORKTREES_STATUS_MONITOR"] = "0"
    for name in INHERITED_ROUTES:
        env.pop(name, None)
    return env


@contextmanager
def manager_subscriber(endpoint: Any, root: Path) -> Iterator[None]:
    """Hold real consumer demand so the Manager's idle linger cannot end it mid-run."""
    from work_coalescing_singleton import client
    from worktree_manager.mux_serving_observation import _existing_token

    token, _identity = _existing_token(root)
    identity = client.new_client_id()
    errors: list[Exception] = []
    stopped = threading.Event()

    def renew() -> None:
        while not stopped.wait(10):
            try:
                client.subscribe(endpoint.client_host, endpoint.port, token, identity)
            except Exception as error:
                errors.append(error)
                return

    client.subscribe(endpoint.client_host, endpoint.port, token, identity)
    renewal = threading.Thread(target=renew, daemon=True)
    renewal.start()
    try:
        yield
    finally:
        stopped.set()
        renewal.join(timeout=5)
        client.release(endpoint.client_host, endpoint.port, token, identity)
        if errors:
            raise RuntimeError(f"consumer renewal failed: {errors}")


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _tail(result: Any) -> str:
    return f"stdout={str(result.stdout or '')[-400:]!r} stderr={str(result.stderr or '')[-400:]!r}"


def _pids(entries: Iterable[str], exclude: set[int]) -> set[int]:
    return guard.owned_pids(entries) - exclude


# --------------------------------------------------------------------------- harness


class Conformance:
    def __init__(self, args: argparse.Namespace, *, echo: Callable[[Step], None] | None = None) -> None:
        self.args = args
        self.apps: list[str] = list(dict.fromkeys(args.app))
        self.work = Path(args.work_root).absolute()
        self.fixture = self.work / "f"
        self.real_env = dict(os.environ)
        self.profile = guard.RealProfile.detect(self.real_env)
        self.isolation = guard.IsolationGuard(self.profile)
        self.recorder = Recorder(echo)
        self.paths, self.ports = survey_locations(self.profile.home, self.real_env)
        self.before: dict[str, guard.Identity] | None = None
        self.footprint: Path | None = Path(args.footprint).absolute() if args.footprint else None
        self.seeds: Seeds | None = None
        self.home = self.fixture
        self.applications: tuple[Any, ...] = ()
        self.kinds: dict[str, str] = {}
        self.lifecycle: ExitStack | None = None
        self.subscribers = ExitStack()
        self.cleanup: list[Any] = []
        self.pids: dict[str, set[int]] = {}
        self.listeners: set[int] = set()
        self.own = {os.getpid(), os.getppid()}
        self.deadline = time.monotonic() + float(args.timeout)
        self.guard_result: guard.GuardResult | None = None

    @property
    def mode(self) -> str:
        if self.args.footprint:
            return "footprint"
        return "main" if self.args.main else "candidate"

    def execute(self) -> dict[str, Any]:
        started = time.monotonic()
        step = self.recorder.run
        try:
            for name, action in (
                ("baseline", self.baseline), ("survey", self.survey), ("produce", self.produce),
                ("plan", self.plan), ("stage", self.stage), ("gate", self.gate),
                ("activate", self.activate), ("private-endpoint", self.private_endpoint),
                ("health", self.health), ("repeat", self.repeat), ("commands", self.commands),
                ("stop", self.stop), ("cleanup", self.settled), ("residual", self.residual),
            ):
                step(name, action, always=name in ALWAYS)
        finally:
            self.subscribers.close()
            if self.lifecycle is not None:
                self.lifecycle.close()
            os.environ.clear()
            os.environ.update(self.real_env)
        step("service-survival", self.service_survival, always=True)
        step("isolation-guard", self.isolation_guard, always=True)
        return self.receipt(time.monotonic() - started)

    def _remaining(self, cap: float | None = None) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("conformance deadline exhausted")
        return min(remaining, cap) if cap is not None else remaining

    def _scan(self, root: Path | None = None) -> list[str]:
        return guard.processes_mentioning(root or self.fixture, env=self.real_env)

    def _install(self, *, stage: bool) -> None:
        from worktree_manager.application_footprints import install

        try:
            install(self.applications, stage=stage, deadline=self.deadline)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"install(stage={stage}) failed: {_tail(error)}") from error

    def _declaration(self, app: Any) -> dict[str, Any]:
        declaration = json.loads(app.declaration)
        if not isinstance(declaration, dict):
            raise ValueError(f"{app.name}: declaration is not an object")
        return declaration

    # ----- steps

    def baseline(self) -> str:
        self.isolation.start()
        if self.isolation.errors:
            raise RuntimeError(f"real-profile surfaces unreadable: {self.isolation.errors}")
        return "real-profile surfaces: " + ", ".join(sorted(self.isolation.before))

    def survey(self) -> str:
        self.before = guard.live_services(self.paths, self.ports)
        found = ", ".join(f"{key}={list(value)}" for key, value in sorted(self.before.items()))
        return f"pre-existing services: {found or 'none'}"

    def produce(self) -> str:
        if self.footprint is not None:
            raise NotApplicable(f"reusing prepared footprint {self.footprint}")
        tree = Path(self.args.tree or REPO).absolute()
        sources = discover(tree)
        unknown = [app for app in self.apps if app not in sources]
        if unknown:
            raise ValueError(f"unknown applications for {tree}: {unknown}")
        composed = application_closure(tree, self.apps, sources)
        self.seeds = resolve_seeds(tree, composed, main_mode=self.args.main, commit=self.args.commit)
        self.footprint = produce(
            tree, self.work, [sources[app].component for app in composed], self.seeds,
            deadline=self.deadline, cold_cache=self.args.cold_cache, environ=self.real_env,
        )
        seeds = self.seeds
        return (f"commit={seeds.commit[:12]} main={seeds.main[:12]} dev={seeds.dev[:12]}"
                f" published-applications={seeds.published} composed={','.join(composed)}")

    def plan(self) -> str:
        from worktree_manager.application_footprints import plan

        if self.footprint is None:
            raise RuntimeError("no footprint to plan")
        footprint, kept = select_footprint(self.footprint, self.apps, self.work / "footprint-selected")
        env = fixture_environment(self.real_env, self.fixture, selected=self.apps)
        os.environ.clear()
        os.environ.update(env)
        self.home = Path(env["HOME"])
        selector = self.home / ".copilot-extensions" / "install-footprint"
        selector.parent.mkdir(parents=True, exist_ok=True)
        selector.write_bytes(b"new\n")
        self.applications = plan(
            footprint, self.home / ".copilot-extensions" / "apps", selected=tuple(self.apps),
        )
        for app in self.applications:
            os.environ.pop(app.environment, None)
            self.kinds[app.name] = classify(app.name, self._declaration(app))
        projected = f" (projected footprint onto {','.join(kept)})" if footprint != self.footprint else ""
        return ", ".join(f"{app.name}@{app.version}" for app in self.applications) + projected

    def stage(self) -> str:
        self._install(stage=True)
        wrong = [
            app.name for app in self.applications
            if not (app.slot / app.declaration_name).is_file() or (app.root / "current-version").exists()
        ]
        if wrong:
            raise AssertionError(f"staging did not leave an inactive prepared slot: {wrong}")
        return f"{len(self.applications)} slot(s) staged, none selected"

    def gate(self) -> str:
        return gate(self.kinds, disposable=guard.disposable_host(self.real_env, self.args.disposable_host))

    def activate(self) -> str:
        from agent_procutil.daemon_instances import daemon_test_lifecycle

        self.lifecycle = ExitStack()
        lease = self.lifecycle.enter_context(daemon_test_lifecycle(
            owner="footprint-conformance", registry_root=self.fixture / "daemon-instances",
            deadline=self.deadline, cleanup_results=self.cleanup,
        ))
        os.environ.update(lease)
        # As in the explicit lane: daemons outlive the activation caller under the renewable lease.
        os.environ.pop("COPILOT_EXTENSIONS_TEST_CONTAINED", None)
        self._install(stage=False)
        wrong = {app.name: _read(app.root / "current-version") for app in self.applications
                 if _read(app.root / "current-version") != app.version}
        if wrong:
            raise AssertionError(f"activation selected the wrong version: {wrong}")
        return f"{len(self.applications)} application(s) selected"

    def private_endpoint(self) -> str:
        endpoints = [
            endpoint for app in self.applications if self.kinds[app.name] == "private"
            for endpoint in fixture_endpoints(app.name, app.root, os.environ)
        ]
        if not endpoints:
            raise NotApplicable("no lifecycle endpoint published by a routed application")
        owned = _pids(self._scan(), self.own)
        problems = guard.private_endpoint_problems(
            endpoints, preexisting=self.before or {}, global_ports=self.ports, owned=owned,
        )
        if problems:
            raise AssertionError("; ".join(problems))
        return "; ".join(f"{Path(item.source).name} pid={item.pid} port={item.port}" for item in endpoints)

    def _manager_endpoint(self, app: Any) -> Any:
        from worktree_manager import mux_daemon_cutover as cutover

        endpoint = cutover.routed_endpoint(app.root)
        if endpoint is None or endpoint.version != app.version:
            raise AssertionError(f"{app.name}: routed endpoint is not version {app.version}: {endpoint}")
        if not cutover._health_check(endpoint.client_host, endpoint.port, root=app.root, generation=app.version):
            raise AssertionError(f"{app.name}: health check failed on port {endpoint.port}")
        self.listeners.add(endpoint.port)
        return endpoint

    def health(self) -> str:
        if all(kind == "command-only" for kind in self.kinds.values()):
            raise NotApplicable("command-only applications declare no service")
        notes = []
        for app in self.applications:
            kind, declaration = self.kinds[app.name], self._declaration(app)
            if kind == "command-only":
                notes.append(f"{app.name}: no service declared")
                continue
            if ROUTING.get(app.name, Routing()).manager:
                endpoint = self._manager_endpoint(app)
                self.pids[app.name] = {endpoint.pid} if endpoint.pid else set()
                self.subscribers.enter_context(manager_subscriber(endpoint, app.root))
                notes.append(f"{app.name}: healthy pid={endpoint.pid}; consumer held")
                continue
            if kind == "private":
                endpoints = fixture_endpoints(app.name, app.root, os.environ)
                dead = [f"{item.source} pid={item.pid}" for item in endpoints
                        if item.pid is not None and not guard.pid_alive(item.pid)]
                closed = [item.port for item in endpoints if item.port and not guard.port_open(item.port)]
                if dead or closed:
                    raise AssertionError(f"{app.name}: dead={dead} closed ports={closed}")
                self.pids[app.name] = {item.pid for item in endpoints if item.pid}
                self.listeners.update(item.port for item in endpoints if item.port)
                live = sorted(self.pids[app.name])
            else:
                self.pids[app.name] = _pids(self._scan(app.root), self.own)
                live = sorted(self.pids[app.name])
            if declaration.get("start") and not live:
                raise AssertionError(f"{app.name}: declares start but no service is live")
            notes.append(f"{app.name}: live pids={live}")
        return "; ".join(notes)

    def _current_pids(self, app: Any) -> set[int]:
        if ROUTING.get(app.name, Routing()).manager:
            endpoint = self._manager_endpoint(app)
            return {endpoint.pid} if endpoint.pid else set()
        if self.kinds[app.name] == "private":
            return {item.pid for item in fixture_endpoints(app.name, app.root, os.environ) if item.pid}
        return {pid for pid in self.pids.get(app.name, set()) if guard.pid_alive(pid)}

    def repeat(self) -> str:
        before = _pids(self._scan(), self.own)
        self._install(stage=False)
        problems = []
        for app in self.applications:
            if _read(app.root / "current-version") != app.version:
                problems.append(f"{app.name}: selected version changed")
            expected = self.pids.get(app.name, set())
            if expected and self._current_pids(app) != expected:
                problems.append(f"{app.name}: service {sorted(expected)} was not reused")
        time.sleep(3)
        spawned = _pids(self._scan(), self.own) - before
        if spawned and not guard.wait_until(
            lambda: not any(guard.pid_alive(pid) for pid in spawned), timeout=15,
        ):
            problems.append(f"repeat left new fixture processes: {sorted(spawned)}")
        if problems:
            raise AssertionError("; ".join(problems))
        return "second start reused " + ", ".join(
            f"{name}={sorted(pids)}" for name, pids in sorted(self.pids.items())) if self.pids else "nothing to reuse"

    def _invoke(self, command: str, argument: str) -> subprocess.CompletedProcess[Any]:
        from agent_procutil.owned_process import run_installation_owned

        launcher = self.home / ".local" / "bin" / (command + (".ps1" if os.name == "nt" else ""))
        if not launcher.is_file():
            raise AssertionError(f"{command}: launcher {launcher.name} was not installed")
        if os.name == "nt":
            shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            prefix = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(launcher)]
        else:
            prefix = [str(launcher)]
        return run_installation_owned(
            [*prefix, argument], cwd=str(self.home), env=dict(os.environ),
            timeout=self._remaining(COMMAND_TIMEOUT), max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20,
        )

    def commands(self) -> str:
        nonce = uuid.uuid4().hex[:12]
        probe = f"--footprint-conformance-probe-{nonce}"
        notes = []
        for app in self.applications:
            for command in self._declaration(app)["commands"]:
                result = self._invoke(command, "--help")
                if result.returncode != 0 or not f"{result.stdout}{result.stderr}".strip():
                    raise AssertionError(f"{command} --help exited {result.returncode}: {_tail(result)}")
                echoed = self._invoke(command, probe)
                if probe not in f"{echoed.stdout}{echoed.stderr}":
                    raise AssertionError(f"{command}: probe argument was not preserved: {_tail(echoed)}")
                notes.append(command)
        return "--help exit 0 and arguments preserved: " + ", ".join(notes)

    def stop(self) -> str:
        if self.lifecycle is None:
            raise NotApplicable("lifecycle never started")
        try:
            self.subscribers.close()
        finally:
            self.lifecycle.close()
        return f"lease released with {len(self.cleanup)} cleanup record(s)"

    def settled(self) -> str:
        if self.lifecycle is None:
            raise NotApplicable("lifecycle never started")
        statuses = [str(getattr(result, "status", result)) for result in self.cleanup]
        if any(self.pids.values()) and not statuses:
            raise AssertionError("services ran but no cleanup receipt was recorded")
        if any(status != "settled" for status in statuses):
            raise AssertionError(f"unsettled cleanup receipts: {statuses}")
        return f"{len(statuses)} cleanup receipt(s) settled"

    def residual(self) -> str:
        if self.lifecycle is None:
            raise NotApplicable("lifecycle never started")
        tracked = {pid for pids in self.pids.values() for pid in pids}
        state: dict[str, list[Any]] = {}

        def clear() -> bool:
            state["live"] = sorted(pid for pid in tracked if guard.pid_alive(pid))
            state["listening"] = sorted(port for port in self.listeners if guard.port_open(port))
            state["rooted"] = [entry for entry in self._scan()
                               if int(entry.split(":", 1)[0]) not in self.own]
            return not any(state.values())

        if guard.wait_until(clear, timeout=60, interval=2):
            return "no residual processes, listeners or fixture-rooted processes"
        reaped = []
        for pid in sorted(_pids(state["rooted"], self.own)):
            try:
                os.kill(pid, signal.SIGTERM)
                reaped.append(pid)
            except OSError:
                pass
        raise AssertionError(f"residual after stop: {state}; reaped fixture pids {reaped}")

    def service_survival(self) -> str:
        if self.before is None:
            raise NotApplicable("services were never surveyed")
        problems = guard.service_problems(self.before, guard.live_services(self.paths, self.ports))
        if problems:
            raise AssertionError("; ".join(problems))
        return f"{len(self.before)} pre-existing service(s) kept their identity"

    def isolation_guard(self) -> str:
        if not self.isolation.before:
            raise NotApplicable("no real-profile baseline")
        allow = [*self.args.guard_allow, *(ACTIVE_PROFILE_NOISE if self.args.tolerate_active_profile else ())]
        self.guard_result = self.isolation.finish(
            allow=allow, isolation_root=self.work, read_file=guard.file_reader(self.profile),
        )
        if not self.guard_result.ok:
            raise AssertionError(json.dumps(self.guard_result.as_dict(limit=20)))
        return f"real profile unchanged ({len(self.guard_result.tolerated)} tolerated change(s))"

    def receipt(self, wall: float) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "apps": self.apps,
            "planned": [{"name": app.name, "version": app.version} for app in self.applications],
            "kinds": self.kinds,
            "platform": sys.platform,
            "mode": self.mode,
            "seeds": asdict(self.seeds) if self.seeds is not None else None,
            "steps": [asdict(step) for step in self.recorder.steps],
            "wall_seconds": round(wall, 1),
            "guard": self.guard_result.as_dict() if self.guard_result is not None else None,
            "verdict": self.recorder.verdict,
        }


# --------------------------------------------------------------------------- CLI


def _echo(step: Step) -> None:
    print(f"[footprint-conformance] {step.name}: {step.status} ({step.seconds}s) {step.detail}",
          file=sys.stderr, flush=True)


def run_command(args: argparse.Namespace) -> int:
    if args.footprint and (args.tree or args.main or args.commit):
        raise SystemExit("--footprint excludes --tree, --main and --commit")
    if args.main and args.commit:
        raise SystemExit("--main and --commit are mutually exclusive")
    work = Path(args.work_root).absolute()
    if work.exists() and any(work.iterdir()):
        raise SystemExit(f"--work-root must be new or empty: {work}")
    work.mkdir(parents=True, exist_ok=True)
    bootstrap_paths()
    harness = Conformance(args, echo=_echo)
    receipt = harness.execute()
    destination = Path(args.receipt or work / "receipt.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    if receipt["verdict"] == "passed" and not args.keep:
        for leftover in (harness.fixture, work / "src", work / "tmp"):
            shutil.rmtree(leftover, ignore_errors=True)
    print(f"{receipt['verdict']}: {' '.join(receipt['apps'])} in {receipt['wall_seconds']}s -> {destination}")
    return EXIT_CODES[receipt["verdict"]]


def select_command(args: argparse.Namespace) -> int:
    sources = discover(REPO)
    if args.all:
        apps, limit = sorted(sources), 0
    else:
        apps, limit = list(args.app), args.limit
        if args.changed_paths_file:
            lines = Path(args.changed_paths_file).read_text(encoding="utf-8").splitlines()
            apps += changed_apps(lines, sources)
    unknown = sorted(set(apps) - set(sources))
    if unknown:
        raise SystemExit(f"unknown applications: {unknown}")
    result = matrix(apps, args.os or list(RUNNERS), limit)
    print(json.dumps(result, indent=2))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"apps_json={json.dumps(result['apps'], separators=(',', ':'))}\n")
            for system in RUNNERS:
                handle.write(f"{system}={'true' if system in result['systems'] else 'false'}\n")
            handle.write(f"apps={' '.join(result['apps'])}\n")
            handle.write(f"truncated={' '.join(result['truncated'])}\n")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", allow_abbrev=False, help="run conformance for one or more apps")
    run.add_argument("--app", action="append", required=True)
    run.add_argument("--footprint", help="reuse a prepared footprint directory instead of producing one")
    run.add_argument("--tree", help="checkout to compose from (default: this repository)")
    run.add_argument("--main", action="store_true", help="compose Main's exact promoted apps/ bytes")
    run.add_argument("--commit", help="candidate commit (default: HEAD of --tree)")
    run.add_argument("--work-root", required=True, help="new or empty directory for all run output")
    run.add_argument("--timeout", type=float, default=2400.0)
    run.add_argument("--receipt", help="receipt path (default: <work-root>/receipt.json)")
    run.add_argument("--guard-allow", action="append", default=[], metavar="GLOB")
    run.add_argument("--tolerate-active-profile", action="store_true")
    run.add_argument("--disposable-host", action="store_true")
    run.add_argument("--cold-cache", action="store_true")
    run.add_argument("--keep", action="store_true")
    select = commands.add_parser("select", allow_abbrev=False, help="map changes to the app matrix")
    select.add_argument("--changed-paths-file")
    select.add_argument("--all", action="store_true")
    select.add_argument("--app", action="append", default=[])
    select.add_argument("--limit", type=int, default=4)
    select.add_argument("--os", action="append", choices=sorted(RUNNERS))
    select.add_argument("--github-output")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return run_command(args) if args.command == "run" else select_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
