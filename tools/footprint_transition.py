#!/usr/bin/env python3
"""Update and transition matrix (T2) for Manager-owned application footprints.

Extends the per-application conformance harness (``footprint_conformance``) with
version transitions inside the same isolated profile, isolation guard, private
routing and service-survival checks:

``update``
    A -> B -> A for one application: A is active and held, B is staged while A
    keeps serving, B is activated (A retires), B repeats idempotently, then the
    profile reverses to A (B retires).
``overlap``
    The Manager is moved A -> B and, while the outgoing daemon is still retiring,
    a second transition back to A starts; the profile must converge on one
    routed daemon with no orphan and settled cleanup receipts.
``legacy``
    The Manager's legacy footprint runs and is held while the profile selector
    moves legacy -> new -> legacy; exactly one fixture Manager daemon may serve
    after each move.

A is the previous Main ``apps/`` tree (the last first-parent Main commit before
B that changed the application) and B is current Main or a dispatched
candidate, so no unreleased package is fetched. Every case holds an
authenticated subscriber across staging so idle shutdown cannot cause a false
failure. Lanes and policy: ``tools/footprint_conformance.md`` (T2).
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import footprint_conformance as base
from footprint_conformance import (
    NotApplicable,
    Routing,
    ROUTING,
    Step,
    StepRefused,
    _read,
    compose,
    run_command,
)
import footprint_conformance_guard as guard
from footprint_conformance_roster import REPO
from footprint_conformance_producer import git

CASES = ("update", "overlap", "legacy")
# An outgoing service must retire within this budget once its successor is routed.
RETIRE_SECONDS = 120.0
RENEW_SECONDS = 10.0
RENEW_JOIN_SECONDS = 15.0
LEGACY_SELECTOR = b"legacy\n"
NEW_SELECTOR = b"new\n"
# Open product defects a case reproduces, matched exactly: (case, app) -> (issue, failing step, detail marker,
# daemon census). Remove an entry once its issue is fixed; the case must then pass.
KNOWN_DEFECTS = {("legacy", "worktree-manager"): (15681, "legacy-to-new", "(duplicate daemon)", "legacy -> new")}


def known_defect(receipt: dict[str, Any]) -> int | None:
    """The open product issue a failed receipt reproduces, when that is its only failure."""
    case, apps = receipt.get("case"), receipt.get("apps") or []
    known = KNOWN_DEFECTS.get((case, apps[0])) if isinstance(case, str) and len(apps) == 1 else None
    if known is None or receipt.get("verdict") != "failed" or receipt.get("unsettled_native_cleanup"):
        return None
    issue, name, marker, when = known
    blocking = [step for step in receipt["steps"] if step["status"] in {base.FAILED, base.REFUSED}]
    if len(blocking) != 1 or blocking[0]["name"] != name or marker not in blocking[0]["detail"]:
        return None
    # Only the outgoing daemon still running beside its routed successor, and nothing else, is the defect;
    # a missing successor or any other daemon is a different failure.
    census = ((receipt.get("transition") or {}).get("census") or {}).get(when) or {}
    expected, outgoing = census.get("expected"), set(census.get("outgoing") or [])
    if outgoing and expected not in outgoing and set(census.get("daemons") or []) == {expected, *outgoing}:
        return issue
    return None


def previous_main(tree: Path, main: str, app: str) -> str:
    """The Main release of ``app`` before the one ``main`` currently carries.

    Main's tip need not have changed ``app``: first find the promotion supplying B, then search
    before it for A.
    """
    path = f"apps/{app}/runtime-source.json"
    current = git(tree, "rev-list", "--first-parent", "-n", "1", main, "--", path)
    found = current and git(tree, "rev-list", "--first-parent", "-n", "1", f"{current}^", "--", path)
    if not found:
        raise ValueError(f"no earlier Main commit promoted {app} before {main[:12]}")
    return found


def is_manager_daemon(command: str) -> bool:
    from worktree_manager import mux_daemon_cutover as cutover

    return cutover._is_mux_daemon_cmdline(command.replace('"', " "))


@contextmanager
def held_subscriber(endpoint: Any, root: Path, *, deadline: float | None = None) -> Iterator[None]:
    """Hold consumer demand on one daemon instance across a transition that retires it.

    Renewal and release errors are tolerated only once that instance has exited;
    a failure while it is still alive is a real consumer failure. Renewal only
    records failures; they are judged on exit, within ``deadline`` (monotonic).
    """
    from work_coalescing_singleton import client
    from worktree_manager.mux_serving_observation import _existing_token

    token, _identity = _existing_token(root)
    identity = client.new_client_id()
    failures: list[Exception] = []
    stopped = threading.Event()

    def retired() -> bool:
        # A retiring daemon may stop answering shortly before it exits.
        budget = RETIRE_SECONDS if deadline is None else min(RETIRE_SECONDS, deadline - time.monotonic())
        return bool(endpoint.pid) and guard.wait_until(
            lambda: not guard.pid_alive(endpoint.pid), timeout=max(0.0, budget), interval=1)

    def renew() -> None:
        while not stopped.wait(RENEW_SECONDS):
            try:
                client.subscribe(endpoint.client_host, endpoint.port, token, identity)
            except Exception as error:
                failures.append(error)
                return

    client.subscribe(endpoint.client_host, endpoint.port, token, identity)
    renewal = threading.Thread(target=renew, daemon=True)
    renewal.start()
    try:
        yield
    finally:
        stopped.set()
        # Each request is bounded by the client's own dial and completion timeouts.
        renewal.join(timeout=RENEW_JOIN_SECONDS)
        errors: list[Exception] = []
        if renewal.is_alive():
            errors.append(TimeoutError(f"renewal still running after {RENEW_JOIN_SECONDS:.0f}s"))
        try:
            client.release(endpoint.client_host, endpoint.port, token, identity)
        except Exception as error:
            failures.append(error)
        if failures and not retired():
            errors.extend(failures)
        if errors:
            raise RuntimeError(f"consumer of pid {endpoint.pid} failed while it was alive: {errors}")


class Transition(base.Conformance):
    def __init__(self, args: argparse.Namespace, *, echo: Callable[[Step], None] | None = None) -> None:
        super().__init__(args, echo=echo)
        self.case: str = args.case
        self.sources: dict[str, Path | None] = {
            "A": Path(args.a_footprint).absolute() if args.a_footprint else None,
            "B": Path(args.b_footprint).absolute() if args.b_footprint else None,
        }
        self.plans: dict[str, tuple[Any, ...]] = {}
        self.seen: set[int] = set()
        self.evidence: dict[str, Any] = {}
        self.legacy_root: Path | None = None
        self.legacy_source: Path | None = None
        self.legacy_endpoint: Any = None
        self.overlap_middle: set[int] = set()
        self.overlap_endpoint: Any = None
        self.side_kinds: dict[str, dict[str, str]] = {}

    @property
    def mode(self) -> str:
        return f"transition-{self.case}"

    def execute(self) -> dict[str, Any]:
        started = time.monotonic()
        step = self.recorder.run
        middle: tuple[tuple[str, Callable[[], str]], ...]
        if self.case == "legacy":
            middle = (("legacy-start", self.legacy_start), ("legacy-to-new", self.legacy_to_new),
                      ("new-to-legacy", self.new_to_legacy))
        else:
            middle = (("stage", self.stage), ("activate", self.activate),
                      ("private-endpoint", self.private_endpoint), ("health", self.health),
                      ("stage-b", self.stage_b))
            # Probe B's launchers while B is selected, then A's after the reverse.
            middle += ((("activate-b", self.activate_b), ("repeat", self.repeat), ("commands-b", self.commands),
                        ("reverse", self.reverse), ("commands", self.commands)) if self.case == "update" else
                       (("overlap", self.overlap),))
        try:
            for name, action in (
                ("baseline", self.baseline), ("survey", self.survey), ("produce", self.produce),
                ("plan", self.plan), ("gate", self.gate), *middle,
                ("stop", self.stop), ("cleanup", self.settled), ("native-cleanup", self.native_cleanup),
                ("residual", self.residual),
            ):
                step(name, action, always=name in base.ALWAYS)
        finally:
            self.subscribers.close()
            if self.lifecycle is not None:
                self.lifecycle.close()
            os.environ.clear()
            os.environ.update(self.real_env)
        step("service-survival", self.service_survival, always=True)
        step("isolation-guard", self.isolation_guard, always=True)
        receipt = self.receipt(time.monotonic() - started)
        receipt["case"] = self.case
        receipt["transition"] = self.evidence
        return receipt

    def disposable(self) -> list[Path]:
        return [*super().disposable(), *(self.work / side / "src" for side in "ab"), self.work / "l"]

    # ----- production and planning

    def produce(self) -> str:
        tree = Path(self.args.tree or REPO).absolute()
        resolved: list[str] = []

        def main() -> str:
            # Only composition and the legacy checkout need Main; prepared footprints do not.
            if not resolved:
                resolved.append(git(tree, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"))
            return resolved[0]

        notes = []
        if self.sources["B"] is None:
            self.sources["B"], self.seeds, note = compose(
                tree, self.work / "b", self.apps, main_mode=self.args.main, commit=self.args.commit,
                deadline=self.deadline, cold_cache=self.args.cold_cache, environ=self.real_env,
                toolchain_source=self.args.toolchain_source,
            )
            notes.append(f"B {note}")
            # A refusal composing A replaces the step detail; keep B's result in the log.
            print(f"produce: B {note}", flush=True)
        if self.sources["A"] is None and self.case != "legacy":
            # A candidate B updates from the current Main release; Main B from the release before it.
            candidate = not self.args.main and self.args.b_footprint is None
            reference = self.args.a_main or (main() if candidate else previous_main(tree, main(), self.apps[0]))
            self.sources["A"], _seeds, note = compose(
                tree, self.work / "a", self.apps, main_mode=True, commit=None, main_ref=reference,
                deadline=self.deadline, cold_cache=self.args.cold_cache, environ=self.real_env,
                toolchain_source=self.args.toolchain_source,
            )
            notes.append(f"A {note}")
        if self.case == "legacy":
            self.legacy_source = self.work / "l"
            reference = self.args.legacy_commit or main()
            git(None, "clone", "--quiet", "--shared", "--no-checkout", str(tree), str(self.legacy_source),
                timeout=900)
            git(self.legacy_source, "checkout", "--quiet", "--detach", reference, timeout=900)
            notes.append(f"legacy checkout {git(self.legacy_source, 'rev-parse', 'HEAD')[:12]}")
        if not notes:
            raise NotApplicable("reusing prepared footprints " + ", ".join(
                f"{side}={path}" for side, path in self.sources.items() if path))
        return "; ".join(notes)

    def plan(self) -> str:
        from footprint_conformance_roster import select_footprint
        from worktree_manager.application_footprints import plan

        self.footprint = self.sources["B"] if self.case == "legacy" else self.sources["A"]
        note = super().plan()
        first = "B" if self.case == "legacy" else "A"
        self.plans[first] = self.applications
        self.side_kinds[first] = dict(self.kinds)
        if self.case == "legacy":
            if self.apps != ["worktree-manager"]:
                raise ValueError("the legacy case covers the resident Manager only (--app worktree-manager)")
            self.legacy_root = self.home / ".worktree-manager"
            return f"new={note}; legacy root {self.legacy_root}"
        if self.case == "overlap" and not ROUTING.get(self.apps[0], Routing()).manager:
            raise ValueError("the overlap case covers the resident Manager only (--app worktree-manager)")
        source_b = self.sources["B"]
        assert source_b is not None
        footprint, _kept = select_footprint(source_b, self.apps, self.work / "footprint-selected-b")
        self.plans["B"] = plan(footprint, self.home / ".copilot-extensions" / "apps", selected=tuple(self.apps))
        # B may declare a service A did not, so each side keeps its own classification.
        self.side_kinds["B"] = {app.name: base.classify(app.name, self._declaration(app))
                                 for app in self.plans["B"]}
        same = [a.name for a, b in zip(self.plans["A"], self.plans["B"]) if a.version == b.version]
        if same:
            raise StepRefused(f"A and B carry the same version for {same}; nothing to transition")
        return "A " + note + "; B " + ", ".join(f"{app.name}@{app.version}" for app in self.plans["B"])

    def gate(self) -> str:
        """Gate every side; transitions observe successors only through private routing."""
        notes = []
        for side, kinds in sorted(self.side_kinds.items()):
            unrouted = sorted(name for name, kind in kinds.items() if kind == "unrouted")
            if unrouted:
                raise StepRefused(f"{side}: {', '.join(unrouted)} declares a service without proved private "
                                  f"routing; a transition cannot observe its successor")
            notes.append(f"{side} " + base.gate(kinds, disposable=False))
        return "; ".join(notes)

    # ----- observation helpers

    def _use(self, side: str) -> None:
        self.applications = self.plans[side]
        self.kinds = dict(self.side_kinds.get(side, self.kinds))

    def _versions(self) -> dict[str, str | None]:
        return {app.name: _read(app.root / "current-version") for app in self.applications}

    def _expect_versions(self, side: str, when: str) -> None:
        wanted = {app.name: app.version for app in self.plans[side]}
        actual = self._versions()
        if actual != wanted:
            raise AssertionError(f"{when}: selected {actual}, expected {side} {wanted}")

    def _live(self) -> dict[str, set[int]]:
        live = {}
        for app in self.applications:
            if self.kinds[app.name] == "command-only":
                continue
            pids = self._current_pids(app)
            live[app.name] = pids
            self.seen |= pids
        return live

    def _manager_daemons(self) -> dict[int, str]:
        lines = guard.command_lines_mentioning(self.fixture, env=self.real_env)
        return {pid: line for pid, line in lines.items() if pid not in self.own and is_manager_daemon(line)}

    def subscriber(self, endpoint: Any, root: Path) -> Any:
        # The daemon a consumer holds legitimately retires when the profile moves on.
        return held_subscriber(endpoint, root, deadline=self.deadline)

    def _hold(self, app: Any) -> Any:
        endpoint = self._manager_endpoint(app)
        self.subscribers.enter_context(self.subscriber(endpoint, app.root))
        self.seen.add(endpoint.pid)
        return endpoint

    def _retired(self, pids: set[int]) -> list[int]:
        """Wait for ``pids`` to exit within the ordinary-work deadline; return those still alive."""
        if pids:
            guard.wait_until(lambda: not any(guard.pid_alive(pid) for pid in pids),
                             timeout=self._remaining(RETIRE_SECONDS), interval=1)
        return sorted(pid for pid in pids if guard.pid_alive(pid))

    def _move(self, target: str, *, staged: bool) -> str:
        """Activate ``target`` over the current side and prove the outgoing services retire."""
        outgoing = self._live()
        self._use(target)
        if not staged:
            self._install(stage=True)
        started = time.monotonic()
        self._install(stage=False)
        seconds = round(time.monotonic() - started, 1)
        self._expect_versions(target, f"after activating {target}")
        notes = [f"activation {seconds}s"]
        for app in self.applications:
            kind = self.kinds[app.name]
            if kind == "command-only":
                notes.append(f"{app.name}: selected {app.version}")
                continue
            if ROUTING.get(app.name, Routing()).manager:
                endpoint = self._hold(app)
                incoming = {endpoint.pid}
            else:
                incoming = self._current_pids(app)
                if not incoming or not all(guard.pid_alive(pid) for pid in incoming):
                    raise AssertionError(f"{app.name}: no live service after activating {target}")
                endpoints = base.fixture_endpoints(app.name, app.root, os.environ)
                stale = [item for item in endpoints if item.version and item.version != app.version]
                if stale:
                    raise AssertionError(f"{app.name}: endpoint still publishes the outgoing version {stale}")
                if kind == "private":
                    self._private_successor(app, endpoints, target)
            previous = outgoing.get(app.name, set())
            if previous and previous == incoming:
                raise AssertionError(f"{app.name}: outgoing process {sorted(previous)} still serves {target}")
            left = self._retired(previous - incoming)
            if left:
                raise AssertionError(f"{app.name}: outgoing {sorted(previous)} still alive after "
                                     f"{RETIRE_SECONDS:.0f}s: {left}")
            self.pids[app.name] = incoming
            self.seen |= incoming
            notes.append(f"{app.name}: {sorted(previous)} -> {sorted(incoming)} healthy, outgoing retired")
        self.evidence[f"to-{target}"] = notes
        return "; ".join(notes)

    def _private_successor(self, app: Any, endpoints: list[Any], target: str) -> None:
        """The incoming private service must listen and stay fixture-private, like the first activation."""
        if not endpoints:
            raise AssertionError(f"{app.name}: no lifecycle endpoint published after activating {target}")
        # Version records (running-version.json) carry no port; routing records must.
        ports = {item.port for item in endpoints if item.port}
        if not ports:
            raise AssertionError(f"{app.name}: no endpoint published a port after activating {target}")
        closed = sorted(port for port in ports if not guard.port_open(port))
        if closed:
            raise AssertionError(f"{app.name}: successor is not listening after activating {target}: {closed}")
        self.listeners.update(ports)
        problems = guard.private_endpoint_problems(
            endpoints, preexisting=self.before or {}, global_ports=self.ports,
            owned=base._pids(self._scan(), self.own),
        )
        if problems:
            raise AssertionError(f"{app.name} after activating {target}: " + "; ".join(problems))

    # ----- update and overlap steps

    def stage_b(self) -> str:
        serving = self._live()
        self._use("B")
        self._install(stage=True)
        missing = [app.name for app in self.applications if not (app.slot / app.declaration_name).is_file()]
        if missing:
            raise AssertionError(f"B was not staged for {missing}")
        self._use("A")
        self._expect_versions("A", "after staging B")
        still = self._live()
        if still != serving:
            raise AssertionError(f"staging B disturbed A's services: {serving} -> {still}")
        for app in self.applications:
            if ROUTING.get(app.name, Routing()).manager:
                self._manager_endpoint(app)
        return "B staged; A still selected and serving " + (
            ", ".join(f"{name}={sorted(pids)}" for name, pids in sorted(serving.items())) or "(no service)")

    def activate_b(self) -> str:
        return self._move("B", staged=True)

    def reverse(self) -> str:
        return self._move("A", staged=False)

    def overlap(self) -> str:
        """Start B -> A while the first transition's outgoing daemon is still retiring."""
        app = self.applications[0]
        first_out = self._live()[app.name]
        failures: list[BaseException] = []

        def first() -> None:
            try:
                self._install(stage=False, applications=self.plans["B"])
            except BaseException as error:  # reported after the join
                failures.append(error)

        worker = threading.Thread(target=first, daemon=True)
        worker.start()
        try:
            self._overlap_second(app, first_out, worker)
        finally:
            # Teardown must not inspect records or restore the environment while the first leg can
            # still publish slots or start daemons; its installer is bounded by the run deadline.
            worker.join(timeout=max(0.0, self.lifecycle_deadline - time.monotonic()))
            for error in failures:
                self.recorder.retained.extend(base.retained_cleanup(error))
            if worker.is_alive():
                raise AssertionError("first transition did not finish before the teardown reserve")
        if failures:
            raise AssertionError("; ".join(f"first: {type(error).__name__}: {error}" for error in failures))
        return self._overlap_converge(app, first_out)

    def _overlap_second(self, app: Any, first_out: set[int], worker: threading.Thread) -> None:
        from worktree_manager import mux_daemon_cutover as cutover

        b_version = self.plans["B"][0].version
        reached: dict[str, int | None] = {}

        def routed_b() -> bool:
            route = cutover.routed_endpoint(app.root)
            if route is not None and route.version == b_version:
                reached["pid"] = route.pid
                return True
            return not worker.is_alive()

        if not guard.wait_until(routed_b, timeout=self._remaining(600), interval=0.2):
            raise AssertionError("first transition neither routed B nor finished in time")
        if "pid" not in reached:
            raise AssertionError(f"first transition finished without ever routing B {b_version}")
        self._hold_while_alive(cutover.routed_endpoint(app.root), app, b_version)
        overlapped = worker.is_alive() or any(guard.pid_alive(pid) for pid in first_out)
        middle = {reached["pid"]} if reached["pid"] else set()
        self.seen |= middle
        self.overlap_middle = middle
        self.evidence["overlap"] = {
            "first-transition-running": worker.is_alive(),
            "outgoing-alive": sorted(pid for pid in first_out if guard.pid_alive(pid)),
            "routed-at-second-start": b_version,
        }
        if not overlapped:
            raise StepRefused("first transition and its retirement finished before the second could start; "
                              "overlap not achieved")
        self._use("A")
        try:
            self._install(stage=False)
        except Exception as error:
            # Chained so the recorder still retains any native cleanup custody it carries.
            raise AssertionError(f"second: {type(error).__name__}: {error}") from error
        # Hold A before joining the first installer so idle grace cannot retire it meanwhile.
        self.overlap_endpoint = self._hold_while_alive(cutover.routed_endpoint(app.root), app, app.version)

    def _hold_while_alive(self, endpoint: Any, app: Any, version: str) -> Any:
        """Hold ``endpoint`` if it still routes ``version``; a holder lost to retirement is not a failure."""
        if endpoint is None or endpoint.version != version or not endpoint.pid:
            return None
        try:
            self.subscribers.enter_context(self.subscriber(endpoint, app.root))
        except Exception:
            if guard.pid_alive(endpoint.pid):
                raise
            return None
        self.seen.add(endpoint.pid)
        return endpoint

    def _overlap_converge(self, app: Any, first_out: set[int]) -> str:
        self._expect_versions("A", "after the overlapping transitions")
        endpoint = self._manager_endpoint(app)
        if self.overlap_endpoint is None or self.overlap_endpoint.pid != endpoint.pid:
            endpoint = self._hold(app)
        retiring = (first_out | self.overlap_middle) - {endpoint.pid}
        left = self._retired(retiring)
        if left:
            self.seen |= set(left)
            raise AssertionError(f"no convergence: outgoing {left} still alive (routed {endpoint.pid})")
        state: dict[str, Any] = {}

        def single() -> bool:
            state["daemons"] = sorted(self._manager_daemons())
            return bool(state["daemons"] == [endpoint.pid])

        converged = guard.wait_until(single, timeout=self._remaining(RETIRE_SECONDS), interval=2)
        self.pids[app.name] = {endpoint.pid}
        self.seen |= set(state.get("daemons", []))
        self.evidence["overlap"]["converged"] = {"pid": endpoint.pid, "daemons": state.get("daemons")}
        if not converged:
            raise AssertionError(f"no convergence: fixture daemons {state.get('daemons')} (routed {endpoint.pid})")
        return (f"second transition started with first running={self.evidence['overlap']['first-transition-running']}"
                f" outgoing alive={self.evidence['overlap']['outgoing-alive']}; converged on pid "
                f"{endpoint.pid} at A with one fixture daemon")

    # ----- legacy steps

    def _selector(self, value: bytes) -> None:
        selector = self.home / ".copilot-extensions" / "install-footprint"
        selector.parent.mkdir(parents=True, exist_ok=True)
        selector.write_bytes(value)

    def _legacy_ensure(self) -> Any:
        from agent_procutil.owned_process import run_installation_owned
        from worktree_manager import mux_daemon_cutover as cutover

        assert self.legacy_source is not None and self.legacy_root is not None
        python = getattr(sys, "_base_executable", None) or sys.executable
        payload = self.legacy_source / "worktree-manager"
        result = run_installation_owned(
            [python, "-I", "-S", "-B", str(payload / "scripts" / "runtime_install.py"), "--root",
             str(self.legacy_root), "--payload", str(payload), "--", "mux-daemon", "ensure"],
            cwd=str(self.home), env=dict(os.environ), timeout=self._remaining(1200),
            max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20,
        )
        if result.returncode != 0:
            raise RuntimeError(f"legacy install exited {result.returncode}: {base._tail(result)}")
        endpoint = cutover.routed_endpoint(self.legacy_root)
        if endpoint is None or not endpoint.pid or not guard.pid_alive(endpoint.pid):
            raise AssertionError(f"legacy Manager is not serving: {endpoint}")
        if not cutover._health_check(endpoint.client_host, endpoint.port, root=self.legacy_root,
                                     generation=endpoint.version):
            raise AssertionError(f"legacy Manager health check failed on port {endpoint.port}")
        self.listeners.add(endpoint.port)
        self.seen.add(endpoint.pid)
        return endpoint

    def _legacy_still_serving(self, legacy: set[int], when: str) -> None:
        from worktree_manager import mux_daemon_cutover as cutover

        exited = sorted(pid for pid in legacy if not guard.pid_alive(pid))
        if exited:
            raise AssertionError(f"{when}: legacy Manager {exited} exited before activation")
        endpoint = self.legacy_endpoint
        assert self.legacy_root is not None
        if not cutover._health_check(endpoint.client_host, endpoint.port, root=self.legacy_root,
                                     generation=endpoint.version):
            raise AssertionError(f"{when}: legacy Manager stopped serving on port {endpoint.port}")

    def _single_daemon(self, expected: int, when: str, outgoing: set[int] | None = None) -> list[int]:
        state: dict[str, list[int]] = {}

        def single() -> bool:
            state["daemons"] = sorted(self._manager_daemons())
            return state["daemons"] == [expected]

        if not guard.wait_until(single, timeout=self._remaining(RETIRE_SECONDS), interval=2):
            daemons = state["daemons"]
            self.seen |= set(daemons)
            self.evidence.setdefault("census", {})[when] = {
                "expected": expected, "outgoing": sorted(outgoing or ()), "daemons": daemons}
            shape = "duplicate daemon" if expected in daemons else "expected daemon missing"
            raise AssertionError(f"{when}: fixture Manager daemons {daemons}, expected only {expected} ({shape})")
        return state["daemons"]

    def legacy_start(self) -> str:
        from agent_procutil.daemon_instances import daemon_test_lifecycle

        self.lifecycle = ExitStack()
        lease = self.lifecycle.enter_context(daemon_test_lifecycle(
            owner="footprint-transition", registry_root=self.fixture / "daemon-instances",
            deadline=self.lifecycle_deadline, cleanup_results=self.cleanup,
        ))
        os.environ.update(lease)
        os.environ.pop("COPILOT_EXTENSIONS_TEST_CONTAINED", None)
        self._selector(LEGACY_SELECTOR)
        endpoint = self._legacy_ensure()
        assert self.legacy_root is not None
        self.subscribers.enter_context(self.subscriber(endpoint, self.legacy_root))
        self._single_daemon(endpoint.pid, "legacy start")
        self.pids["worktree-manager@legacy"] = {endpoint.pid}
        self.legacy_endpoint = endpoint
        self.evidence["legacy"] = {"pid": endpoint.pid, "version": endpoint.version}
        return f"legacy Manager pid={endpoint.pid} version={endpoint.version} serving; consumer held"

    def legacy_to_new(self) -> str:
        legacy = self.pids["worktree-manager@legacy"]
        self._selector(NEW_SELECTOR)
        self._install(stage=True)
        self._legacy_still_serving(legacy, "after staging new")
        alive = sorted(legacy)
        self._install(stage=False)
        self._expect_versions("B", "after legacy -> new")
        app = self.applications[0]
        endpoint = self._hold(app)
        daemons = self._single_daemon(endpoint.pid, "legacy -> new", outgoing=legacy)
        self.pids[app.name] = {endpoint.pid}
        self.evidence["new"] = {"pid": endpoint.pid, "legacy-alive-after-staging": alive, "daemons": daemons}
        return (f"legacy pid {sorted(legacy)} kept serving through staging; new pid={endpoint.pid} "
                f"version={endpoint.version} is the only fixture daemon")

    def new_to_legacy(self) -> str:
        new = self.pids["worktree-manager"]
        self._selector(LEGACY_SELECTOR)
        endpoint = self._legacy_ensure()
        assert self.legacy_root is not None
        self.subscribers.enter_context(self.subscriber(endpoint, self.legacy_root))
        daemons = self._single_daemon(endpoint.pid, "new -> legacy", outgoing=new)
        self.pids["worktree-manager@legacy"] = {endpoint.pid}
        self.evidence["restored"] = {"pid": endpoint.pid, "version": endpoint.version, "daemons": daemons}
        return (f"legacy restored pid={endpoint.pid} version={endpoint.version}; new pid {sorted(new)} retired; "
                f"one fixture daemon")

    # ----- teardown

    def residual(self) -> str:
        self.pids["seen"] = set(self.seen)
        return super().residual()


def add_parser(commands: Any) -> None:
    run = commands.add_parser("transition", allow_abbrev=False,
                              help="update/transition matrix: A -> B -> A, overlap, legacy -> new -> legacy")
    run.add_argument("--case", choices=CASES, required=True)
    run.add_argument("--app", action="append", required=True)
    run.add_argument("--a-footprint", help="prepared footprint for version A")
    run.add_argument("--b-footprint", help="prepared footprint for version B")
    run.add_argument("--a-main", help="Main commit whose promoted apps/ are version A")
    run.add_argument("--legacy-commit", help="Main commit whose legacy worktree-manager/ runs (default: Main)")
    run.add_argument("--tree", help="checkout to compose from (default: this repository)")
    run.add_argument("--main", action="store_true", help="B is Main's exact promoted apps/ bytes")
    run.add_argument("--commit", help="candidate commit for B (default: HEAD of --tree)")
    run.add_argument("--work-root", required=True, help="new or empty directory for all run output")
    run.add_argument("--timeout", type=float, default=3600.0)
    run.add_argument("--receipt", help="receipt path (default: <work-root>/receipt.json)")
    run.add_argument("--summary", help="append a Markdown verdict summary (e.g. $GITHUB_STEP_SUMMARY)")
    run.add_argument("--guard-allow", action="append", default=[], metavar="GLOB")
    run.add_argument("--tolerate-active-profile", action="store_true")
    run.add_argument("--disposable-host", action="store_true")
    run.add_argument("--cold-cache", action="store_true")
    run.add_argument(
        "--toolchain-source", choices=("governed", "seasoned-public"), default="governed",
        help="build-toolchain source for A and B; seasoned-public is honoured only on GitHub-hosted runners",
    )
    run.add_argument("--keep", action="store_true")
    run.set_defaults(footprint=None)
    known = commands.add_parser(
        "known-defect", allow_abbrev=False,
        help="print the open product issue a failed transition receipt reproduces exactly; exit 1 if none",
    )
    known.add_argument("--receipt", required=True)


def transition_command(args: argparse.Namespace) -> int:
    if len(dict.fromkeys(args.app)) != 1:
        raise SystemExit("a transition covers exactly one --app")
    if args.b_footprint and (args.commit or args.main):
        raise SystemExit("--commit and --main select B; they exclude --b-footprint")
    return run_command(args, Transition)
