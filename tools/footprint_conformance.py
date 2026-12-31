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
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import footprint_conformance_guard as guard
from footprint_conformance_producer import (
    NO_GOVERNED_FEED,
    Seeds,
    checkout,
    produce,
    produce_prerequisites,
    resolve_seeds,
    supports_toolchain_source,
)
from footprint_conformance_roster import (
    REPO,
    RUNNERS,
    application_closure,
    changed_apps,
    discover,
    matrix,
    select_footprint,
)

SCHEMA = "copilot-extensions.footprint-conformance"
# Ordinary activity of other sessions on a developer profile; still fails when it names the run.
ACTIVE_PROFILE_NOISE = (
    "copilot-extensions/worktrees/*", "copilot-extensions/logs/*",
    "copilot-extensions/workspace-creation.sqlite3*", "copilot-extensions/update*",
    "daemon-registry/*",
)
# Windows maintains its own tasks on every host (OneSettings, SoftwareProtectionPlatform, ...).
OS_NOISE = ("scheduled-tasks/\\Microsoft\\Windows\\*",)
PASSED, FAILED, SKIPPED, NOT_APPLICABLE, REFUSED = (
    "passed", "failed", "skipped", "not-applicable", "refused",
)
ALWAYS = frozenset({"stop", "cleanup", "native-cleanup", "residual", "service-survival", "isolation-guard"})
EXIT_CODES = {"passed": 0, "failed": 1, "incomplete": 2}
NO_PRIVATE_ROUTING = "lifecycle skipped: no private routing"
PRODUCE_PREREQUISITES = "produce skipped: environment prerequisites missing"
# Appended to produce's detail, refused or not, when a source predating --toolchain-source keeps
# the governed policy; feed-gap still recognizes a refusal that carries it.
_GOVERNED_FALLBACK = re.compile(r" toolchain=governed \([0-9a-f]{12} predates --toolchain-source\)")
COMMAND_TIMEOUT = 120.0
# Teardown's own budget per retained native cleanup, independent of the run deadline and lease.
NATIVE_CLEANUP_SECONDS = 60.0
# Held back from ordinary work: lifecycle teardown refuses to remove its owner or expire its
# records once its own deadline has passed, so it must outlast the steps that can exhaust theirs.
TEARDOWN_RESERVE_SECONDS = 180.0
# CreateProcess rejects a working directory longer than this (MAX_PATH less separator and NUL).
WINDOWS_DIRECTORY_LIMIT = 258


class StepRefused(Exception):
    """The step cannot be proved safe here; the run is incomplete, never passed."""


class NotApplicable(Exception):
    """The step has nothing to prove for this selection."""


# --------------------------------------------------------------------------- steps


@dataclass
class Step:
    name: str
    status: str
    detail: str = ""
    seconds: float = 0.0


class Recorder:
    """Runs steps in order; a failure or refusal blocks every later non-always step.

    A failure that still holds native process custody (``OwnedCleanupError``) is retained
    unchanged in ``retained`` so teardown can settle it; its text alone loses that custody.
    """

    def __init__(self, echo: Callable[[Step], None] | None = None) -> None:
        self.steps: list[Step] = []
        self.blocker: str | None = None
        self.echo = echo
        self.retained: list[BaseException] = []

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
            custody = retained_cleanup(error)
            if custody:
                self.retained.extend(custody)
                detail += f" [native cleanup unsettled for {len(custody)} owned process(es); retained]"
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


def retained_cleanup(error: BaseException) -> list[BaseException]:
    """Errors in ``error``'s chain that still hold native process custody."""
    found: list[BaseException] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if callable(getattr(current, "retry_cleanup", None)):
            found.append(current)
        pending.extend((current.__cause__, current.__context__))
    return found


def settle_retained(errors: list[BaseException], *, seconds: float) -> list[str]:
    """Retry each retained cleanup under its own deadline; unsettled errors stay in ``errors``."""
    problems = []
    for error in list(errors):
        try:
            error.retry_cleanup(deadline=time.monotonic() + seconds)  # type: ignore[attr-defined]
        except Exception as failure:
            problems.append(f"{type(failure).__name__}: {failure}")
            continue
        errors.remove(error)
    return problems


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
# Applications whose declared service runs only after configuration opts in. The
# fixture never opts in, so activation must succeed with nothing started.
CONFIGURATION_GATED = frozenset({"agent-vault"})


def service_note(name: str, declaration: Mapping[str, Any], live: list[int]) -> str:
    """Judge one application's service after activation."""
    if name in CONFIGURATION_GATED:
        if live:
            raise AssertionError(f"{name}: started a service without a configuration opt-in: pids={live}")
        return f"{name}: inactive until configuration opts in; nothing started"
    if declaration.get("start") and not live:
        raise AssertionError(f"{name}: declares start but no service is live")
    return f"{name}: live pids={live}"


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


# --------------------------------------------------------------------------- lifecycle helpers


def bootstrap_paths(repo: Path = REPO) -> None:
    roots = [
        repo / "worktree-manager" / "src", *sorted((repo / "libs").glob("*/src")),
        repo / "libs" / "installer-engine", repo / "tools",
    ]
    for path in reversed(roots):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def fixture_environment(
    real_env: Mapping[str, str], fixture: Path, *, selected: Iterable[str],
) -> dict[str, str]:
    from plugin_test_environment import isolated_environment
    from worktree_manager.git_routing import checkout_environment

    env = checkout_environment(isolated_environment(dict(real_env), fixture / "i", allow_explicit_tiers=True))
    # Activation writes global Git options (core.longpaths); an inherited path would reach the real file.
    for name in [name for name in env if name.upper() == "GIT_CONFIG_GLOBAL"]:
        env.pop(name)
    env["GIT_CONFIG_GLOBAL"] = str(Path(env["HOME"]) / ".gitconfig")
    env["AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR"] = str(fixture / "providers")
    env["WORKTREE_NO_UPDATE"] = "1"
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = "1"
    if "agent-worktrees" not in set(selected):
        env["AGENT_WORKTREES_STATUS_MONITOR"] = "0"
    for name in INHERITED_ROUTES:
        env.pop(name, None)
    return env


def native_scope_route(env: dict[str, str], sandbox: Path, *, disposable: bool) -> dict[str, str]:
    """Let a Linux resident's own systemd user scope reach this disposable host's user manager.

    A caller inside a system unit (as a hosted runner's step is) launches residents through
    `systemd-run --user --scope`, which needs the user manager the fixture's private
    XDG_RUNTIME_DIR lacks. The committed native-application lane binds the existing manager;
    the transient scope is collected when the resident ends. Never on a host that is kept.
    """
    if not disposable:
        return env
    from plugin_test_lifecycle import _bind_native_scope_bus, _native_scope_environment

    try:
        routed = _native_scope_environment(env)
        _bind_native_scope_bus(routed, sandbox)
    except ValueError as error:
        raise ValueError(f"{error} Start this disposable host's user manager first.") from None
    return routed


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


def arguments_dropped(shown: Any, version: Any) -> str | None:
    """Explain why ``--help`` and ``--version`` results show the launcher dropped arguments.

    A launcher that drops arguments runs the same default for both probes, so the
    command must answer ``--version`` (supported or rejected) differently from ``--help``.
    """
    def result(probe: Any) -> tuple[int, str]:
        return probe.returncode, f"{probe.stdout or ''}{probe.stderr or ''}"

    if result(version) != result(shown):
        return None
    return (f"--help and --version produced identical results (exit {version.returncode}), "
            f"so arguments were not preserved: {_tail(version)}")


def deep_slots(slots: Mapping[str, Path], limit: int = WINDOWS_DIRECTORY_LIMIT) -> dict[str, int]:
    """Return the slots too long to be a Windows process working directory."""
    return {name: len(str(slot)) for name, slot in slots.items() if len(str(slot)) > limit}


def run_deadlines(started: float, timeout: float) -> tuple[float, float]:
    """The ordinary-work deadline and the later daemon-lifecycle deadline, both within ``timeout``."""
    lifecycle = started + timeout
    return lifecycle - min(TEARDOWN_RESERVE_SECONDS, timeout / 4), lifecycle


def _pids(entries: Iterable[str], exclude: set[int]) -> set[int]:
    return guard.owned_pids(entries) - exclude


def compose(
    tree: Path, work: Path, apps: list[str], *, main_mode: bool, commit: str | None, deadline: float,
    cold_cache: bool, environ: Mapping[str, str], main_ref: str | None = None,
    toolchain_source: str = "governed",
) -> tuple[Path, Seeds, str]:
    """Produce a footprint for ``apps`` (and their closure) under ``work``; refuse without a feed."""
    seeds = resolve_seeds(tree, apps, main_mode=main_mode, commit=commit, main_ref=main_ref)
    clone = checkout(tree, work, seeds)
    toolchain, fallback = toolchain_source, ""
    if toolchain != "governed" and not supports_toolchain_source(clone):
        # Main's promoted source can predate the option; it then keeps the governed policy.
        toolchain = "governed"
        fallback = f" toolchain=governed ({seeds.commit[:12]} predates --toolchain-source)"
        print(f"produce:{fallback}", flush=True)
    missing = produce_prerequisites(work, environ, cwd=clone, toolchain_source=toolchain)
    if missing:
        raise StepRefused(f"{PRODUCE_PREREQUISITES}: {'; '.join(missing)}{fallback}")
    sources = discover(clone)
    unknown = [app for app in apps if app not in sources]
    if unknown:
        raise ValueError(f"unknown applications at {seeds.commit}: {unknown}")
    composed = application_closure(clone, apps, sources)
    if main_mode and composed != apps:
        # Every composed dependency must be promoted from the same exact source commit.
        resolve_seeds(tree, composed, main_mode=True, commit=None, main_ref=main_ref)
    footprint = produce(
        clone, work, [sources[app].component for app in composed], seeds,
        deadline=deadline, cold_cache=cold_cache, environ=environ, toolchain_source=toolchain,
    )
    note = (f"commit={seeds.commit[:12]} main={seeds.main[:12]} dev={seeds.dev[:12]}"
            f" published-applications={seeds.published} composed={','.join(composed)}"
            + (fallback or f" toolchain={toolchain}"))
    return footprint, seeds, note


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
        self.deadline, self.lifecycle_deadline = run_deadlines(time.monotonic(), float(args.timeout))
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
                ("stop", self.stop), ("cleanup", self.settled), ("native-cleanup", self.native_cleanup),
                ("residual", self.residual),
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

    def _install(self, *, stage: bool, applications: tuple[Any, ...] | None = None) -> None:
        from worktree_manager.application_footprints import install

        try:
            install(self.applications if applications is None else applications, stage=stage,
                    deadline=self.deadline)
        except subprocess.CalledProcessError as error:
            # Application commands write to the inherited console, so the run log holds their output.
            raise RuntimeError(f"install(stage={stage}) exited {error.returncode} (application output precedes "
                               f"this step in the run log): {_tail(error)}") from error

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
        self.footprint, self.seeds, note = compose(
            tree, self.work, self.apps, main_mode=self.args.main, commit=self.args.commit,
            deadline=self.deadline, cold_cache=self.args.cold_cache, environ=self.real_env,
            toolchain_source=self.args.toolchain_source,
        )
        return note

    def plan(self) -> str:
        from worktree_manager.application_footprints import plan

        if self.footprint is None:
            raise RuntimeError("no footprint to plan")
        footprint, kept = select_footprint(self.footprint, self.apps, self.work / "footprint-selected")
        env = native_scope_route(
            fixture_environment(self.real_env, self.fixture, selected=self.apps), self.fixture / "i",
            disposable=guard.disposable_host(self.real_env, self.args.disposable_host),
        )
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
        deep = deep_slots({app.name: app.slot for app in self.applications}) if os.name == "nt" else {}
        if deep:
            raise ValueError(f"slot paths exceed the Windows working-directory limit of "
                             f"{WINDOWS_DIRECTORY_LIMIT} characters {deep}; use a shorter --work-root")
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
            deadline=self.lifecycle_deadline, cleanup_results=self.cleanup,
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

    def subscriber(self, endpoint: Any, root: Path) -> Any:
        return manager_subscriber(endpoint, root)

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
                self.subscribers.enter_context(self.subscriber(endpoint, app.root))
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
            notes.append(service_note(app.name, declaration, live))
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
        notes = []
        for app in self.applications:
            for command in self._declaration(app)["commands"]:
                shown = self._invoke(command, "--help")
                if shown.returncode != 0 or not f"{shown.stdout}{shown.stderr}".strip():
                    raise AssertionError(f"{command} --help exited {shown.returncode}: {_tail(shown)}")
                problem = arguments_dropped(shown, self._invoke(command, "--version"))
                if problem:
                    raise AssertionError(f"{command}: {problem}")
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
            raise AssertionError("unsettled cleanup receipts: " + ", ".join(
                f"{getattr(result, 'status', result)}:{getattr(result, 'reason', '?')}" for result in self.cleanup))
        return f"{len(statuses)} cleanup receipt(s) settled"

    def native_cleanup(self) -> str:
        retained = self.recorder.retained
        if not retained:
            raise NotApplicable("no step left an owned process's cleanup unsettled")
        count = len(retained)
        problems = settle_retained(retained, seconds=NATIVE_CLEANUP_SECONDS)
        if problems:
            raise AssertionError(f"{len(retained)} of {count} retained native cleanup(s) unsettled: {problems}")
        return f"settled {count} retained native cleanup(s)"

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
        # Reported, never signalled: a command-line match or a recorded pid does not prove ownership.
        raise AssertionError(f"residual after stop: {state}")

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
        allow = [*OS_NOISE, *self.args.guard_allow, *(ACTIVE_PROFILE_NOISE if self.args.tolerate_active_profile else ())]
        self.guard_result = self.isolation.finish(
            allow=allow, isolation_root=self.work, read_file=guard.file_reader(self.profile),
        )
        if not self.guard_result.ok:
            raise AssertionError(json.dumps(self.guard_result.as_dict(limit=20)))
        return f"real profile unchanged ({len(self.guard_result.tolerated)} tolerated change(s))"

    def disposable(self) -> list[Path]:
        """Run output removed after a pass unless ``--keep``."""
        return [self.fixture, self.work / "src", self.work / "tmp"]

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
            "unsettled_native_cleanup": len(self.recorder.retained),
            "verdict": self.recorder.verdict,
        }


# --------------------------------------------------------------------------- CLI


def _echo(step: Step) -> None:
    print(f"[footprint-conformance] {step.name}: {step.status} ({step.seconds}s) {step.detail}",
          file=sys.stderr, flush=True)


def summary_markdown(receipt: Mapping[str, Any]) -> str:
    """A step-summary block naming the verdict and each step that kept it from passing."""
    lines = [f"### Footprint conformance: {' '.join(receipt['apps'])} on {receipt['platform']} "
             f"-- **{receipt['verdict']}** ({receipt['wall_seconds']}s)", ""]
    for step in receipt["steps"]:
        if step["status"] in {FAILED, REFUSED}:
            lines.append(f"- `{step['name']}` {step['status']}: {step['detail']}")
    return "\n".join(lines) + "\n\n"


def only_governed_feed_missing(receipt: Mapping[str, Any]) -> bool:
    """Whether the run stopped solely because no governed package feed is configured."""
    blocking = [step for step in receipt["steps"] if step["status"] in {FAILED, REFUSED}]
    feed_gap = f"{PRODUCE_PREREQUISITES}: {NO_GOVERNED_FEED}"
    if len(blocking) != 1 or blocking[0]["name"] != "produce":
        return False
    detail = blocking[0]["detail"]
    return (
        receipt["verdict"] == "incomplete" and not receipt["unsettled_native_cleanup"]
        and detail.startswith(feed_gap)
        and (detail == feed_gap or _GOVERNED_FALLBACK.fullmatch(detail[len(feed_gap):]) is not None)
    )


def run_command(args: argparse.Namespace, factory: Callable[..., Conformance] | None = None) -> int:
    if args.footprint and (args.tree or args.main or args.commit):
        raise SystemExit("--footprint excludes --tree, --main and --commit")
    if args.main and args.commit:
        raise SystemExit("--main and --commit are mutually exclusive")
    if args.toolchain_source != "governed" and not guard.github_hosted(os.environ):
        raise SystemExit("--toolchain-source seasoned-public is only for GitHub-hosted runners; "
                         "managed machines keep the governed package feed")
    work = Path(args.work_root).absolute()
    if work.exists() and any(work.iterdir()):
        raise SystemExit(f"--work-root must be new or empty: {work}")
    work.mkdir(parents=True, exist_ok=True)
    bootstrap_paths()
    harness = (factory or Conformance)(args, echo=_echo)
    receipt = harness.execute()
    destination = Path(args.receipt or work / "receipt.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(summary_markdown(receipt))
    if receipt["verdict"] == "passed" and not args.keep:
        for leftover in harness.disposable():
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
                shard_list = result["shards"].get(system, [])
                handle.write(f"{system}_shards={json.dumps(shard_list, separators=(',', ':'))}\n")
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
    run.add_argument("--summary", help="append a Markdown verdict summary (e.g. $GITHUB_STEP_SUMMARY)")
    run.add_argument("--guard-allow", action="append", default=[], metavar="GLOB")
    run.add_argument("--tolerate-active-profile", action="store_true")
    run.add_argument("--disposable-host", action="store_true")
    run.add_argument("--cold-cache", action="store_true")
    run.add_argument(
        "--toolchain-source", choices=("governed", "seasoned-public"), default="governed",
        help="build-toolchain source for produce; seasoned-public is honoured only on GitHub-hosted runners",
    )
    run.add_argument("--keep", action="store_true")
    select = commands.add_parser("select", allow_abbrev=False, help="map changes to the app matrix")
    select.add_argument("--changed-paths-file")
    select.add_argument("--all", action="store_true")
    select.add_argument("--app", action="append", default=[])
    select.add_argument("--limit", type=int, default=4)
    select.add_argument("--os", action="append", choices=sorted(RUNNERS))
    select.add_argument("--github-output")
    feed_gap = commands.add_parser(
        "feed-gap", allow_abbrev=False,
        help="exit 0 when a receipt is incomplete solely for want of a governed package feed",
    )
    feed_gap.add_argument("--receipt", required=True)
    from footprint_transition import add_parser as add_transition

    add_transition(commands)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "feed-gap":
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
        return 0 if only_governed_feed_missing(receipt) else 1
    if args.command == "transition":
        from footprint_transition import transition_command

        return transition_command(args)
    if args.command == "known-defect":
        from footprint_transition import known_defect

        issue = known_defect(json.loads(Path(args.receipt).read_text(encoding="utf-8")))
        if issue is None:
            return 1
        print(issue)
        return 0
    return run_command(args) if args.command == "run" else select_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
