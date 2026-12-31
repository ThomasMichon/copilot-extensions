"""Composite agent-ssh driver: ordered outbound drivers, then SSH domain setup.

Implements the ``agent-ssh`` ``driver-result`` v1 contract for a machine whose
``ssh.driver`` is ``fleet-manager:gateway-ssh`` (or compatibility aliases
``fleet-manager:topology`` / ``gateway-ssh:topology``). It reads the same
``machines.yaml`` that ``agent-ssh`` selected and composes, in order:

1. every ``machines.<M>.ssh.outbound`` driver, then
2. every top-level ``ssh_domains.<name>`` whose ``members`` include ``M`` and
   which declares a setup/status command, run from the ``machines.yaml`` directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .member_entrypoint import MemberOwner, run_member
from .protocol import Refused

SCHEMA = "agent-ssh.driver-result"
VERSION = 1
LABEL = "fleet-manager:gateway-ssh"
COMPAT_LABELS = frozenset({
    "fleet-manager:gateway-ssh",
    "fleet-manager:topology",
    "gateway-ssh:topology",
})
STATE_EXIT = {
    "ready": 0,
    "planned": 0,
    "applied": 0,
    "operator-action-required": 2,
    "failed": 1,
}
MAX_TEXT = 4096
MAX_AUTH_REQUESTS = 32
MAX_OUTBOUND = 8
MAX_ARGS = 64
TAIL = 600
BUDGET = {"setup": 870.0, "status": 285.0}
PLACEHOLDERS = {"{python}", "{agent-ssh-argv-json}"}

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_DOMAIN_KEYS = {"members", "controller", "transport", "auth", "summary", "setup", "status", "gateway"}
_INBOUND_KEYS = {"domain", "driver"}


class TopologyError(Exception):
    """Invalid topology or environment, reported as a ``failed`` result."""


def make_result(
    state: str,
    detail: str,
    auth_requests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if len(detail) > MAX_TEXT:
        detail = detail[: MAX_TEXT - 3] + "..."
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "state": state,
        "detail": detail,
        "auth_requests": list(auth_requests or []),
    }


@dataclass(frozen=True)
class DriverRef:
    plugin: str
    module: str

    @property
    def label(self) -> str:
        return f"{self.plugin}:{self.module}"


@dataclass(frozen=True)
class Domain:
    name: str
    members: tuple[str, ...]
    apply: tuple[str, ...] | None = None
    plan: tuple[str, ...] | None = None
    status: tuple[str, ...] | None = None
    gateway_role: bool = False


@dataclass(frozen=True)
class Plan:
    machine: str
    driver_label: str
    outbound: tuple[DriverRef, ...]
    domains: tuple[Domain, ...] = field(default_factory=tuple)


def _driver_ref(raw: Any, where: str) -> DriverRef:
    if not isinstance(raw, dict) or set(raw) != {"plugin", "module"}:
        raise TopologyError(f"{where} must be a mapping with exactly 'plugin' and 'module'")
    for key in ("plugin", "module"):
        if not isinstance(raw[key], str) or not _NAME.fullmatch(raw[key]):
            raise TopologyError(f"{where}.{key} must match {_NAME.pattern}")
    return DriverRef(raw["plugin"], raw["module"])


def _argv(raw: Any, where: str) -> tuple[str, ...]:
    if (
        not isinstance(raw, list)
        or len(raw) < 2
        or len(raw) > MAX_ARGS
        or any(not isinstance(a, str) or not a or "\x00" in a or "\n" in a for a in raw)
    ):
        raise TopologyError(f"{where} must be an argv list of 2-{MAX_ARGS} non-empty strings")
    if raw[0] != "{python}":
        raise TopologyError(f"{where}[0] must be '{{python}}' followed by a repository-relative script")
    for arg in raw:
        if "{" in arg and arg not in PLACEHOLDERS:
            raise TopologyError(f"{where} uses an unknown placeholder {arg!r}")
        if arg == "--machine" or arg.startswith("--machine="):
            raise TopologyError(f"{where} must not pass --machine; it is appended for the local machine")
    if raw[1] in PLACEHOLDERS:
        raise TopologyError(f"{where}[1] must be a repository-relative script path")
    return tuple(raw)


def _domains(doc: dict[str, Any], machines: dict[str, Any]) -> dict[str, Domain]:
    raw = doc.get("ssh_domains")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TopologyError("ssh_domains must be a mapping")
    domains: dict[str, Domain] = {}
    for name, spec in raw.items():
        where = f"ssh_domains.{name}"
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise TopologyError(f"ssh domain name {name!r} must match {_NAME.pattern}")
        if name in machines:
            raise TopologyError(f"{where} must not reuse a machine name")
        if not isinstance(spec, dict):
            raise TopologyError(f"{where} must be a mapping")
        unknown = set(spec) - _DOMAIN_KEYS
        if unknown:
            raise TopologyError(f"{where} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
        members = spec.get("members")
        if (
            not isinstance(members, list)
            or not members
            or len(set(map(str, members))) != len(members)
            or any(not isinstance(m, str) or m not in machines for m in members)
        ):
            raise TopologyError(f"{where}.members must be a non-empty list of distinct declared machines")
        controller = spec.get("controller")
        if controller is not None and (not isinstance(controller, str) or controller not in machines):
            raise TopologyError(f"{where}.controller must be a declared machine")
        for key in ("transport", "auth"):
            if key in spec and (not isinstance(spec[key], str) or not _NAME.fullmatch(spec[key])):
                raise TopologyError(f"{where}.{key} must match {_NAME.pattern}")
        if "summary" in spec and not isinstance(spec["summary"], str):
            raise TopologyError(f"{where}.summary must be a string")
        apply_argv = plan_argv = status_argv = None
        if "setup" in spec:
            setup_spec = spec["setup"]
            if (
                not isinstance(setup_spec, dict)
                or "apply" not in setup_spec
                or set(setup_spec) - {"apply", "plan"}
            ):
                raise TopologyError(f"{where}.setup must be a mapping with 'apply' and optional 'plan'")
            apply_argv = _argv(setup_spec["apply"], f"{where}.setup.apply")
            if "plan" in setup_spec:
                plan_argv = _argv(setup_spec["plan"], f"{where}.setup.plan")
        if "status" in spec:
            status_argv = _argv(spec["status"], f"{where}.status")
        domains[name] = Domain(name, tuple(members), apply_argv, plan_argv, status_argv, "gateway" in spec)
    return domains


def build_plan(doc: Any, machine: str, *, accepted_labels: frozenset[str] = COMPAT_LABELS) -> Plan:
    """Strictly validate the topology the local machine depends on."""
    if not isinstance(doc, dict) or not isinstance(doc.get("machines"), dict):
        raise TopologyError("machines.yaml must contain a 'machines' mapping")
    machines = doc["machines"]
    entry = machines.get(machine)
    if not isinstance(entry, dict):
        raise TopologyError(f"machine '{machine}' is not declared")
    ssh = entry.get("ssh")
    if not isinstance(ssh, dict):
        raise TopologyError(f"machine '{machine}' ssh must be a mapping")
    declared_driver = _driver_ref(ssh.get("driver"), f"machines.{machine}.ssh.driver").label
    if declared_driver not in accepted_labels:
        raise TopologyError(
            f"machine '{machine}' ssh.driver '{declared_driver}' is not handled by {LABEL}"
        )
    domains = _domains(doc, machines)

    raw_out = ssh.get("outbound", [])
    if not isinstance(raw_out, list) or len(raw_out) > MAX_OUTBOUND:
        raise TopologyError(f"machines.{machine}.ssh.outbound must be a list of at most {MAX_OUTBOUND}")
    outbound: list[DriverRef] = []
    for index, raw in enumerate(raw_out):
        ref = _driver_ref(raw, f"machines.{machine}.ssh.outbound[{index}]")
        if ref.label in COMPAT_LABELS:
            raise TopologyError("ssh.outbound must not reference the Gateway SSH composite driver itself")
        if ref in outbound:
            raise TopologyError(f"ssh.outbound lists {ref.label} twice")
        outbound.append(ref)

    inbound = ssh.get("inbound")
    if inbound is not None:
        where = f"machines.{machine}.ssh.inbound"
        if not isinstance(inbound, dict) or len(inbound) != 1 or set(inbound) - _INBOUND_KEYS:
            raise TopologyError(f"{where} must declare exactly one of 'domain' or 'driver'")
        if "domain" in inbound:
            domain = domains.get(inbound["domain"]) if isinstance(inbound["domain"], str) else None
            if domain is None or machine not in domain.members:
                raise TopologyError(f"{where}.domain must name an ssh_domains entry listing '{machine}'")
        else:
            _driver_ref(inbound["driver"], f"{where}.driver")

    joined = tuple(d for d in domains.values() if machine in d.members)
    return Plan(machine, declared_driver, tuple(outbound), joined)


@dataclass
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes


class Backend(Protocol):
    def load(self, path: Path) -> Any: ...

    def run_driver(
        self,
        ref: DriverRef,
        *,
        verb: str,
        machine: str,
        machines: Path,
        apply: bool,
        timeout: float,
    ) -> tuple[dict[str, Any], Path]: ...

    def run_command(self, argv: list[str], *, cwd: Path, timeout: float) -> Completed: ...

    def agent_ssh_argv(self) -> list[str]: ...


class AgentSshBackend:
    """Discovery and execution through the installed ``agent_ssh.driver``."""

    def __init__(self, module_dir: Path) -> None:
        try:
            from agent_ssh import driver as ssh_driver
        except ImportError as exc:
            raise TopologyError(
                "agent_ssh is not importable; run this module through agent-ssh's driver runner"
            ) from exc
        self.d: Any = ssh_driver
        self.module_dir = module_dir

    def load(self, path: Path) -> Any:
        from agent_ssh import mesh

        try:
            return mesh._load(path, strict=True)
        except (OSError, ValueError, UnicodeError) as exc:
            raise TopologyError(str(exc)) from exc

    def _runner(self, cap: float) -> Callable[..., Any]:
        def run(argv: list[str], *, timeout: float, cwd: str) -> Any:
            return self.d.bounded_runner(argv, timeout=min(timeout, cap), cwd=cwd)

        return run

    def run_driver(
        self,
        ref: DriverRef,
        *,
        verb: str,
        machine: str,
        machines: Path,
        apply: bool,
        timeout: float,
    ) -> tuple[dict[str, Any], Path]:
        d = self.d
        driver = d.Driver(ref.plugin, ref.module)
        try:
            path = d.find_module(driver, self.module_dir)
            module = d.load_module(path, driver)
            if verb == "status" and not d.capability(module, "status"):
                verb, apply = "setup", False
            if not d.capability(module, verb):
                return make_result("ready", f"{ref.label} declares no driver {verb}"), path.parent
            inv = d.Invocation(
                verb=verb,
                driver=driver,
                machine=machine,
                machines_file=machines,
                script=d.entrypoint_script(path, module, verb, windows=os.name == "nt"),
                module_dir=path.parent,
                apply=apply,
                interactive=False,
            )
        except d.DriverError as exc:
            return make_result("failed", str(exc)), self.module_dir
        result: dict[str, Any] = d.run_entrypoint(inv, runner=self._runner(timeout))
        return result, path.parent

    def run_command(self, argv: list[str], *, cwd: Path, timeout: float) -> Completed:
        done = self.d.bounded_runner(argv, timeout=timeout, cwd=str(cwd))
        return Completed(done.returncode, done.stdout or b"", done.stderr or b"")

    def agent_ssh_argv(self) -> list[str]:
        from agent_ssh import host_restore

        name = "agent-ssh.ps1" if os.name == "nt" else "agent-ssh"
        path = Path(host_restore.payload_root()) / "bin" / name
        if not path.is_file():
            raise TopologyError(f"agent-ssh launcher not found: {path}")
        argv: list[str] = self.d.script_argv(path, [], windows=os.name == "nt")
        return argv


def relabel(
    result: dict[str, Any],
    ref: DriverRef,
    module_dir: Path,
    machine: str,
    *,
    owner_label: str = LABEL,
) -> list[dict[str, Any]]:
    """Re-home a child's auth requests under the composite driver label."""
    base = module_dir.resolve()
    out: list[dict[str, Any]] = []
    for req in result.get("auth_requests", []):
        command = list(req["command"])
        head = command[0]
        if not Path(head).anchor and ("/" in head or (os.name == "nt" and "\\" in head)):
            path = (base / head).resolve()
            if path != base and base not in path.parents:
                raise TopologyError(f"{ref.label} auth command escapes its module directory")
            command[0] = str(path)
        out.append({
            "key": f"{ref.label}/{req['key']}"[:MAX_TEXT],
            "driver": owner_label,
            "machine": machine,
            "reason": req["reason"],
            "command": command,
        })
    return out


def resolve_command(
    argv: tuple[str, ...],
    root: Path,
    machine: str,
    backend: Backend,
) -> list[str]:
    """Expand placeholders and confine the script under the machines.yaml directory."""
    script = argv[1]
    base = root.resolve()
    if os.path.isabs(script) or Path(script).anchor or ".." in Path(script).parts:
        raise TopologyError(f"script '{script}' must be relative to the machines.yaml directory")
    path = (base / script).resolve()
    if base not in path.parents:
        raise TopologyError(f"script '{script}' escapes the machines.yaml directory")
    if not path.is_file():
        raise TopologyError(f"script not found: {script}")
    resolved = [sys.executable, str(path)]
    for arg in argv[2:]:
        if arg == "{python}":
            resolved.append(sys.executable)
        elif arg == "{agent-ssh-argv-json}":
            resolved.append(json.dumps(backend.agent_ssh_argv()))
        else:
            resolved.append(arg)
    return [*resolved, "--machine", machine]


def _tail(data: bytes) -> str:
    return data.decode("utf-8", "replace").strip()[-TAIL:]


def _domain_argv(
    domain: Domain,
    verb: str,
    apply: bool,
) -> tuple[tuple[str, ...] | None, dict[int, str]]:
    if verb == "status":
        return domain.status, {0: "ready", 2: "planned"}
    if apply:
        return domain.apply, {0: "applied"}
    return domain.plan, {0: "planned", 2: "planned"}


def run_domain(
    domain: Domain,
    *,
    verb: str,
    apply: bool,
    machine: str,
    root: Path,
    backend: Backend,
    timeout: float,
) -> tuple[str, str]:
    argv, ok = _domain_argv(domain, verb, apply)
    if argv is None:
        if verb == "setup" and not apply and domain.apply is not None:
            return "planned", f"would run {' '.join(domain.apply[1:2])}"
        return "skip", f"no {verb} command declared"
    command = resolve_command(argv, root, machine, backend)
    try:
        done = backend.run_command(command, cwd=root, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "failed", f"timed out after {int(timeout)}s"
    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError) as exc:
        return "failed", f"cannot run: {exc}"[:TAIL]
    state = ok.get(done.returncode)
    if state is None:
        tail = " | ".join(t for t in (_tail(done.stdout), _tail(done.stderr)) if t)
        return "failed", f"exit {done.returncode}" + (f": {tail}" if tail else "")
    return state, f"exit {done.returncode}"


def aggregate(states: list[str], verb: str, apply: bool) -> str:
    if "failed" in states:
        return "failed"
    if "operator-action-required" in states:
        return "operator-action-required"
    if "planned" in states:
        return "planned"
    return "applied" if verb == "setup" and apply and "applied" in states else "ready"


def execute(
    plan: Plan,
    *,
    verb: str,
    apply: bool,
    machines: Path,
    backend: Backend,
    clock: Callable[[], float] = time.monotonic,
    member_doc: dict[str, Any] | None = None,
    member_owners: Mapping[str, MemberOwner] | None = None,
) -> dict[str, Any]:
    deadline = clock() + BUDGET[verb]
    states: list[str] = []
    notes: list[str] = []
    requests: list[dict[str, Any]] = []
    steps: list[tuple[str, Any]] = [("driver", ref) for ref in plan.outbound]
    steps += [("domain", domain) for domain in plan.domains]
    for domain in plan.domains:
        argv, _ = _domain_argv(domain, verb, apply)
        if argv is not None:
            try:
                resolve_command(argv, machines.parent, plan.machine, backend)
            except TopologyError as exc:
                return make_result("failed", f"[domain {domain.name}] {exc}; no steps were run")
    for index, (kind, item) in enumerate(steps):
        name = item.label if kind == "driver" else f"domain {item.name}"
        remaining = deadline - clock()
        if remaining <= 1:
            state, note = "failed", "time budget exhausted"
        elif kind == "driver":
            child, module_dir = backend.run_driver(
                item,
                verb=verb,
                machine=plan.machine,
                machines=machines,
                apply=apply,
                timeout=remaining,
            )
            state, note = child["state"], child["detail"] or child["state"]
            if state == "operator-action-required":
                requests += relabel(child, item, module_dir, plan.machine, owner_label=plan.driver_label)
        else:
            try:
                legacy = item.status if verb == "status" else item.apply
                if member_doc is not None and item.gateway_role and legacy is None:
                    state, note = run_member(
                        member_doc, item.name, plan.machine, verb=verb, apply=apply,
                        owner=member_owners.get(item.name) if member_owners is not None else None,
                        timeout=remaining,
                    )
                else:
                    state, note = run_domain(
                        item, verb=verb, apply=apply, machine=plan.machine,
                        root=machines.parent, backend=backend, timeout=remaining,
                    )
            except (TopologyError, Refused) as exc:
                state, note = "failed", str(exc)
        notes.append(f"[{name}] {state}: {note}")
        if state != "skip":
            states.append(state)
        if state == "failed":
            skipped = [s.label if k == "driver" else f"domain {s.name}" for k, s in steps[index + 1 :]]
            if skipped:
                notes.append("skipped after failure: " + ", ".join(skipped))
            break
    if not steps:
        notes.append("no outbound drivers or SSH domains declared")
    final = aggregate(states, verb, apply)
    if len(requests) > MAX_AUTH_REQUESTS:
        return make_result("failed", f"children requested more than {MAX_AUTH_REQUESTS} auth actions")
    return make_result(final, "; ".join(notes), requests if final == "operator-action-required" else [])


def run(
    verb: str,
    args: list[str],
    *,
    backend: Backend | None = None,
    module_dir: Path | None = None,
    packaged_members: bool = False,
    member_owners: Mapping[str, MemberOwner] | None = None,
) -> dict[str, Any]:
    parser = argparse.ArgumentParser(prog=f"fleet-manager gateway-ssh {verb}", add_help=False)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--machines", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--json", action="store_true")
    try:
        opts = parser.parse_args(args)
    except SystemExit:
        return make_result("failed", f"invalid {verb} arguments")
    machines = opts.machines.resolve()
    try:
        if backend is None:
            backend = AgentSshBackend(module_dir or Path.cwd())
        doc = backend.load(machines)
        plan = build_plan(doc, opts.machine)
    except TopologyError as exc:
        return make_result("failed", str(exc))
    return execute(
        plan,
        verb=verb,
        apply=opts.apply and verb == "setup",
        machines=machines,
        backend=backend,
        member_doc=doc if packaged_members else None,
        member_owners=member_owners,
    )


def main(
    verb: str,
    argv: list[str] | None = None,
    *,
    module_dir: Path | None = None,
    packaged_members: bool = False,
    member_owners: Mapping[str, MemberOwner] | None = None,
) -> int:
    if verb not in BUDGET:
        raise SystemExit(f"unknown verb {verb!r}")
    try:
        result = run(
            verb, list(sys.argv[1:] if argv is None else argv), module_dir=module_dir,
            packaged_members=packaged_members, member_owners=member_owners,
        )
    except Exception as exc:  # noqa: BLE001 -- the contract requires a result document
        result = make_result("failed", f"gateway-ssh driver error: {type(exc).__name__}: {exc}")
    sys.stdout.write(json.dumps(result, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return STATE_EXIT[result["state"]]
