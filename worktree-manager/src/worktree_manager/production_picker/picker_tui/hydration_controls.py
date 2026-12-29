"""Provider capability discovery, execution and modals for checkout dehydration (Phase 5)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from typing import Any, ClassVar, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static

from ... import engine_client
from .. import context
from .styles import C_CAUTION, C_DIM, C_WARN

HYDRATION_CAPABILITY_SCHEMA = "agent-worktrees.checkout-hydration.v1"
HYDRATION_OPS = frozenset({
    "dehydrate",
    "rehydrate",
    "reconcile_hydration",
    "hold_dehydration",
    "clear_dehydration_hold",
})
_CAP_TTL_SECS = 60.0
_CAP_LOCK = threading.Lock()
_CAP_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_TRUSTED_CLI_TOKENS = frozenset({
    "dehydrate",
    "rehydrate",
    "hydration",
    "--capabilities",
    "--json",
    "--reconcile",
    "--hold",
    "--clear-hold",
    "--reason",
    "--policy",
    "--set-mode",
    "manual",
    "automatic",
})


def clear_capability_cache() -> None:
    """Clear discovered provider hydration capabilities (used by tests and reloads)."""
    with _CAP_LOCK:
        _CAP_CACHE.clear()


def parse_capabilities(payload: object, *, probed: bool = True) -> dict[str, Any]:
    """Normalize a ``dehydrate --capabilities`` JSON payload (fail-closed on older providers)."""
    if (
        not isinstance(payload, Mapping)
        or payload.get("schema") != HYDRATION_CAPABILITY_SCHEMA
        or payload.get("version") != 1
    ):
        return {
            "probed": probed,
            "supported": False,
            "entry_hydration": False,
            "dehydrate": False,
            "rehydrate": False,
            "reconcile": False,
            "holds": False,
            "policy_control": False,
            "list_projection": False,
            "automatic": False,
        }
    ops = payload.get("operations")
    op_set = {str(item) for item in ops} if isinstance(ops, list) else set()
    return {
        "probed": probed,
        "supported": True,
        "entry_hydration": bool(payload.get("entry_hydration")),
        "dehydrate": "dehydrate" in op_set,
        "rehydrate": "rehydrate" in op_set,
        "reconcile": "reconcile" in op_set,
        "holds": bool(payload.get("holds")) and "hold" in op_set and "clear-hold" in op_set,
        "policy_control": bool(payload.get("policy_control")) and "policy" in op_set and "set-mode" in op_set,
        "list_projection": bool(payload.get("list_projection")),
        "automatic": bool(payload.get("automatic")),
    }


def _remote_hydration_argv(
    machine: str | None,
    env: str | None,
    args: list[str],
    *,
    source_id: str | None = None,
) -> list[str] | None:
    from . import data_ssh

    find_source: Any = data_ssh._find_source
    source = find_source(machine, env, source_id=source_id)
    if source is None:
        return None
    if source.source_kind != data_ssh.SOURCE_KIND_MACHINE_SSH:
        return None
    if source.local or not source.ready or not source.alias:
        return None
    project = data_ssh._project()
    quoted = " ".join(
        token if token in _TRUSTED_CLI_TOKENS
        else data_ssh._remote_arg(source.shell, token)
        for token in args
    )
    return cast(list[str], data_ssh._wrap_remote(source.shell, source.alias, f"{project} {quoted}"))


def _run_provider_json(
    args: list[str],
    *,
    project: str,
    is_local: bool,
    machine: str | None = None,
    env: str | None = None,
    source_id: str | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    if is_local:
        return engine_client.run_json(
            project, args, timeout=timeout, allow_nonzero=True, preserve_failure_detail=True,
        )
    from .maintenance import _ssh_json

    argv = _remote_hydration_argv(machine, env, args, source_id=source_id)
    if argv is None:
        target = source_id or f"{machine or '?'} {env or ''}".strip()
        return {
            "complete": False,
            "code": "source-unavailable",
            "error": f"remote source is unavailable: {target}",
        }
    return _ssh_json(argv, timeout=timeout, preserve_failure_detail=True)


def cached_capabilities(
    *,
    project: str | None = None,
    is_local: bool = True,
    machine: str | None = None,
    env: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any] | None:
    """Return non-expired cached hydration capabilities without performing any I/O."""
    try:
        proj = project or context.project()
    except RuntimeError:
        return None
    cache_key = (proj, "local" if is_local else (source_id or f"{machine}:{env}"))
    now = time.monotonic()
    with _CAP_LOCK:
        cached = _CAP_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _CAP_TTL_SECS:
            return dict(cached[1])
    return None


def discover_capabilities(
    *,
    project: str | None = None,
    is_local: bool = True,
    machine: str | None = None,
    env: str | None = None,
    source_id: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Query and cache the executing provider's checkout-hydration capabilities."""
    proj = project or context.project()
    cache_key = (proj, "local" if is_local else (source_id or f"{machine}:{env}"))
    now = time.monotonic()
    if not refresh:
        with _CAP_LOCK:
            cached = _CAP_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _CAP_TTL_SECS:
                return dict(cached[1])
    try:
        payload = _run_provider_json(
            ["dehydrate", "--capabilities"],
            project=proj, is_local=is_local, machine=machine, env=env, source_id=source_id, timeout=15,
        )
    except Exception:
        return parse_capabilities(None, probed=False)
    if isinstance(payload, Mapping) and payload.get("code") == "source-unavailable":
        return parse_capabilities(None, probed=False)
    parsed = parse_capabilities(payload, probed=True)
    with _CAP_LOCK:
        _CAP_CACHE[cache_key] = (now, parsed)
    return dict(parsed)


def unsupported_dehydrated_entry_reason(
    rec: Mapping[str, Any],
    *,
    project: str | None = None,
    is_local: bool = True,
) -> str | None:
    """Refuse resuming a dehydrated checkout when the provider lacks entry hydration."""
    if not rec.get("dehydrated"):
        return None
    caps = discover_capabilities(
        project=project,
        is_local=is_local,
        machine=cast(str | None, rec.get("machine")),
        env=cast(str | None, rec.get("env")),
        source_id=cast(str | None, rec.get("source_id")),
    )
    if caps.get("probed") and not caps.get("entry_hydration"):
        target = rec.get("machine_env") or rec.get("machine") or "this host"
        return (
            f"The executing agent-worktrees provider on {target} does not support "
            "rehydrating dehydrated checkouts; update agent-worktrees before resuming."
        )
    return None


def _is_row_live(rec: Mapping[str, Any]) -> bool:
    return bool(
        rec.get("mux_live")
        or rec.get("mux_observation_unknown")
        or rec.get("session_lock_live")
        or rec.get("session_lock_observation_unavailable")
        or rec.get("session_lock_stale")
        or rec.get("session_bound_live")
        or rec.get("session_bridge_live")
        or rec.get("session_ahp_live")
        or rec.get("execution_leg_live")
        or rec.get("session_bare_orphan")
    )


def hydration_menu_verbs(
    rec: Mapping[str, Any],
    caps: Mapping[str, Any] | None = None,
) -> list[str]:
    """Compute worktree Actions menu verbs for dehydration, holds and policy."""
    if rec.get("source_kind", "machine-ssh") != "machine-ssh":
        return []
    if rec.get("managed_child") or rec.get("cleanup_bucket") == "gone":
        return []
    verbs: list[str] = []
    dehydrated = bool(rec.get("dehydrated"))
    interrupted = bool(rec.get("hydration_interrupted"))
    hstate = str(rec.get("hydration_state") or "hydrated")
    has_recovery_hold = bool(rec.get("hydration_recovery_hold"))
    has_hold = bool(rec.get("hydration_hold"))

    if caps is not None and not caps.get("supported"):
        # Older provider: hide unsupported controls; keep hydrated rows untouched.
        return []

    can_dehydrate = True if caps is None else bool(caps.get("dehydrate"))
    can_rehydrate = True if caps is None else bool(caps.get("rehydrate"))
    can_reconcile = True if caps is None else bool(caps.get("reconcile"))
    can_hold = False if caps is None else bool(caps.get("holds"))
    can_policy = False if caps is None else bool(caps.get("policy_control"))

    if dehydrated:
        if (interrupted or hstate == "hold") and not has_recovery_hold and can_reconcile:
            verbs.append("Reconcile hydration")
        elif not has_recovery_hold and can_rehydrate:
            verbs.append("Rehydrate")
    elif not _is_row_live(rec) and caps is not None and can_dehydrate:
        verbs.append("Dehydrate")

    if can_hold:
        verbs.append("Clear dehydration hold" if has_hold else "Hold dehydration")
    if can_policy:
        verbs.append("Dehydration policy…")
    return verbs


def hydration_result_ok(op: str, res: Mapping[str, Any]) -> bool:
    """Map one hydration CLI JSON response onto DONE/FAILED."""
    if op == "reconcile_hydration":
        if res.get("complete") is False or res.get("error") or res.get("state") == "hold":
            return False
        if res.get("state") in ("hydrated", "dehydrated"):
            return True
        return res.get("complete") is True
    return res.get("complete") is True


def run_hydration_op(
    op: str,
    wt_id: str | None,
    *,
    project: str,
    is_local: bool,
    machine: str | None = None,
    env: str | None = None,
    source_id: str | None = None,
    reason: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Execute one Worktrees-owned hydration operation after capability verification."""
    caps = discover_capabilities(
        project=project, is_local=is_local, machine=machine, env=env, source_id=source_id,
    )
    required_cap = {
        "dehydrate": "dehydrate",
        "rehydrate": "rehydrate",
        "reconcile_hydration": "reconcile",
        "hold_dehydration": "holds",
        "clear_dehydration_hold": "holds",
        "hydration_policy": "policy_control",
        "set_hydration_mode": "policy_control",
    }.get(op)
    if required_cap:
        if not caps.get("probed"):
            return {
                "complete": False,
                "code": "capability-unavailable",
                "error": f"could not verify agent-worktrees provider capabilities for {op.replace('_', ' ')}",
            }
        if not caps.get(required_cap):
            return {
                "complete": False,
                "code": "unsupported-provider",
                "error": f"executing agent-worktrees provider does not support {op.replace('_', ' ')}",
            }
    if op == "dehydrate":
        if not wt_id:
            return {"complete": False, "code": "invalid-id", "error": "no worktree id"}
        args = ["dehydrate", wt_id, "--json"]
    elif op == "rehydrate":
        if not wt_id:
            return {"complete": False, "code": "invalid-id", "error": "no worktree id"}
        args = ["rehydrate", wt_id, "--json"]
    elif op == "reconcile_hydration":
        if not wt_id:
            return {"complete": False, "code": "invalid-id", "error": "no worktree id"}
        args = ["hydration", "--reconcile", wt_id, "--json"]
    elif op == "hold_dehydration":
        cleaned = " ".join((reason or "").split())
        if not wt_id or not cleaned:
            return {"complete": False, "code": "invalid-reason", "error": "dehydration hold requires a non-empty reason"}
        args = ["hydration", "--hold", wt_id, f"--reason={cleaned}", "--json"]
    elif op == "clear_dehydration_hold":
        if not wt_id:
            return {"complete": False, "code": "invalid-id", "error": "no worktree id"}
        args = ["hydration", "--clear-hold", wt_id, "--json"]
    elif op == "hydration_policy":
        args = ["hydration", "--policy", "--json"]
    elif op == "set_hydration_mode":
        if mode not in ("manual", "automatic"):
            return {"complete": False, "code": "invalid-mode", "error": f"invalid mode: {mode!r}"}
        args = ["hydration", "--set-mode", mode, "--json"]
    else:
        return {"complete": False, "code": "unknown-op", "error": f"unknown hydration operation: {op}"}
    return _run_provider_json(
        args, project=project, is_local=is_local, machine=machine, env=env, source_id=source_id,
    )


class HoldReasonScreen(ModalScreen[str | None]):
    """Prompt the operator for a visible per-worktree dehydration hold reason."""

    CSS = """
    HoldReasonScreen { align: center middle; background: $background 55%; }
    HoldReasonScreen > #hold-frame {
        width: 72; height: auto; border: round #ffaf00; background: $surface; padding: 1 2;
    }
    HoldReasonScreen #hold-error { color: red; height: auto; }
    HoldReasonScreen #hold-foot { color: grey; height: 1; padding: 1 0 0 0; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", show=False),
    ]

    def __init__(self, rec: Mapping[str, Any]) -> None:
        super().__init__()
        self._rec = rec

    def compose(self) -> ComposeResult:
        title = str(self._rec.get("title") or "(untitled)")
        id4 = str(self._rec.get("id4") or "")
        with Vertical(id="hold-frame"):
            yield Static(Text(f"Hold dehydration · {id4} · {title}", style="bold"))
            yield Static(
                Text("Manual and automatic dehydration will refuse until this hold is cleared.", style=C_DIM)
            )
            yield Input(placeholder="Reason for keeping this checkout hydrated…", id="hold-reason")
            yield Static("", id="hold-error")
            yield Static(" Enter: save hold · Esc: cancel", id="hold-foot")

    def on_mount(self) -> None:
        self.query_one("#hold-reason", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        cleaned = " ".join(event.value.split())
        if not cleaned:
            self.query_one("#hold-error", Static).update("Please enter a non-empty hold reason.")
            return
        self.dismiss(cleaned)

    def action_cancel(self) -> None:
        self.dismiss(None)


class DehydrationPolicyScreen(ModalScreen[str | None]):
    """Inspect and switch machine-local ``checkout_dehydration.mode`` (manual/automatic)."""

    CSS = """
    DehydrationPolicyScreen { align: center middle; background: $background 55%; }
    DehydrationPolicyScreen > #policy-frame {
        width: 72; height: auto; border: round #ffaf00; background: $surface; padding: 1 2;
    }
    DehydrationPolicyScreen OptionList {
        height: auto; border: none; background: $surface; padding: 0;
    }
    DehydrationPolicyScreen OptionList > .option-list--option-highlighted {
        background: #ffaf00; color: black; text-style: bold;
    }
    DehydrationPolicyScreen #policy-foot { color: grey; height: 1; padding: 1 0 0 0; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", show=False),
        Binding("q", "cancel", show=False),
    ]

    _OPTIONS = (
        ("manual", "manual — manual Dehydrate only; Resume still hydrates automatically"),
        ("automatic", "automatic — dehydrate clean stopped worktrees automatically after exit"),
    )

    def __init__(self, target_label: str, policy: Mapping[str, Any] | None = None) -> None:
        super().__init__()
        self._target_label = target_label
        self._policy = dict(policy) if isinstance(policy, Mapping) else {}

    def compose(self) -> ComposeResult:
        current = str(self._policy.get("mode") or "manual")
        configured = self._policy.get("configured")
        suffix = "" if configured else " (default)"
        head = Text(f"Checkout dehydration policy · {self._target_label}\n", style="bold")
        head.append(f"Current mode: {current}{suffix}\n", style=C_DIM)
        if self._policy.get("malformed"):
            head.append("⚠ Existing config entry is malformed; selecting a mode repairs it.\n", style=C_WARN)
        if self._policy.get("error"):
            head.append(f"⚠ Could not read current policy: {self._policy['error']}\n", style=C_CAUTION)
        with Vertical(id="policy-frame"):
            yield Static(head, id="policy-head")
            yield OptionList(*[label for _mode, label in self._OPTIONS], id="policy-list")
            yield Static(" ↑↓ choose · Enter: save mode · Esc: cancel", id="policy-foot")

    def on_mount(self) -> None:
        ol = self.query_one("#policy-list", OptionList)
        current = str(self._policy.get("mode") or "manual")
        ol.highlighted = 1 if current == "automatic" else 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if 0 <= event.option_index < len(self._OPTIONS):
            self.dismiss(self._OPTIONS[event.option_index][0])

    def action_cancel(self) -> None:
        self.dismiss(None)


def probe_for_submenu(rec: Mapping[str, Any], engine: Any, project: str) -> dict[str, Any]:
    """Query provider hydration capabilities for one submenu row (off UI thread)."""
    from .engine_dialogs import SubMenuScreen

    is_local = SubMenuScreen.record_is_local(rec, engine)
    return discover_capabilities(
        project=project,
        is_local=is_local,
        machine=cast(str | None, rec.get("machine")),
        env=cast(str | None, rec.get("env")),
        source_id=cast(str | None, rec.get("source_id")),
    )


def format_policy_notice(result: Mapping[str, Any], target_label: str) -> str:
    """Format a concise status-bar notice after updating dehydration policy."""
    if result.get("complete") is True:
        return f"dehydration policy ({target_label}): {result.get('mode', '?')}"
    code = result.get("code") or "error"
    err = result.get("error") or result.get("reason") or "failed"
    return f"dehydration policy ({target_label}) failed ({code}): {err}"


def check_dehydrated_entry(engine: Any, rec: Mapping[str, Any], verb: str) -> str | None:
    """Return an actionable refusal when resuming a dehydrated row without confirmed support.

    Never performs synchronous subprocess or SSH I/O on the Textual event thread:
    consults engine-stored or cached capabilities only, returning a fast pending
    refusal while capability discovery is still in flight in real_ops mode.
    """
    if verb not in ("Open", "Resume", "Launch in new window") or not rec.get("dehydrated"):
        return None
    target = rec.get("machine_env") or rec.get("machine") or "this host"
    caps: Mapping[str, Any] | None = None
    if hasattr(engine, "_hydration_caps_for"):
        caps = engine._hydration_caps_for(rec)
    else:
        direct = rec.get("_hydration_capabilities")
        if isinstance(direct, Mapping):
            observed = direct.get("_observed_at")
            if observed is None or (isinstance(observed, (int, float)) and (time.monotonic() - float(observed)) < _CAP_TTL_SECS):
                caps = direct
    if not isinstance(caps, Mapping):
        from .engine_dialogs import SubMenuScreen

        is_local = SubMenuScreen.record_is_local(rec, engine)
        caps = cached_capabilities(
            is_local=is_local,
            machine=cast(str | None, rec.get("machine")),
            env=cast(str | None, rec.get("env")),
            source_id=cast(str | None, rec.get("source_id")),
        )
    if isinstance(caps, Mapping) and caps.get("probed"):
        if not caps.get("entry_hydration"):
            return (
                f"The executing agent-worktrees provider on {target} does not support "
                "rehydrating dehydrated checkouts; update agent-worktrees before resuming."
            )
        return None
    if getattr(engine, "real_ops", False):
        return (
            f"Provider hydration capabilities are still loading for {target}; "
            "wait a moment and retry Resume."
        )
    return None


def dispatch_hydration_verb(engine: Any, rec: Mapping[str, Any], verb: str) -> bool:
    """Dispatch a hydration submenu verb on ``engine``; return True if handled."""
    handler = {
        "Dehydrate": "_start_dehydrate",
        "Rehydrate": "_start_rehydrate",
        "Reconcile hydration": "_start_reconcile_hydration",
        "Hold dehydration": "_start_hold_dehydration",
        "Clear dehydration hold": "_start_clear_dehydration_hold",
        "Dehydration policy…": "_start_dehydration_policy",
    }.get(verb)
    if handler is None:
        return False
    getattr(engine, handler)(rec)
    return True


def json_dumps_safe(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)
