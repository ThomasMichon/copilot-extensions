"""Positive read-only negotiation never sends an update or guesses a downgrade."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from agent_machines import manager_capability as capability
from agent_machines import manager_selection

from ._manager_capability_helpers import (
    CURRENT_HELP,
    GUARDED_HELP,
    LEGACY_HELP,
    ProtocolRunner,
    Reply,
    default_policy,
    install,
    ownership_reply,
)


@pytest.fixture
def manager_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path.resolve() / "home"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(home / ".worktree-manager"))
    return home


@pytest.mark.parametrize("retained,help_text,mode", [
    (False, LEGACY_HELP, "legacy"),
    (True, LEGACY_HELP, "legacy"),
    (True, GUARDED_HELP, "guarded"),
    (True, CURRENT_HELP, "guarded"),
])
def test_positive_protocol_is_generation_bound_and_read_only(
    manager_home: Path, retained: bool, help_text: str, mode: str,
) -> None:
    install(manager_home, retained=retained)
    selected = manager_selection.read_manager_selection(manager_home)
    before = {path: path.read_bytes() for path in manager_home.rglob("*") if path.is_file()}
    runner = ProtocolRunner(selected, help_text)
    result = capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert result.selection == selected
    assert result.mode == mode
    assert not result.queued_automatic_ownership
    assert runner.calls == (
        [["--version"], ["--help"], ["automatic-updates", "ownership", "--json"]]
        if mode == "guarded" else [["--version"], ["--help"]]
    )
    assert {path: path.read_bytes() for path in manager_home.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("declared,expected", [
    ([], False),
    (["queued-automatic-ownership/v1"], True),
    (["queued-automatic-ownership/v2"], False),
    (["future-capability", "queued-automatic-ownership/v1"], True),
])
def test_queued_ownership_support_comes_from_selected_receiver_not_package_version(
    manager_home: Path, declared: list[str], expected: bool,
) -> None:
    install(manager_home, retained=True)
    selected = manager_selection.read_manager_selection(manager_home)
    runner = ProtocolRunner(selected, CURRENT_HELP)
    reply = ownership_reply(selected.root)
    reply["capabilities"].extend(declared)
    runner.replies[("automatic-updates", "ownership", "--json")] = Reply(stdout=json.dumps(reply))
    result = capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert result.selection == selected and result.mode == "guarded"
    assert result.queued_automatic_ownership is expected
    assert runner.calls == [
        ["--version"], ["--help"], ["automatic-updates", "ownership", "--json"],
    ]


def test_guarded_protocol_requires_fixed_retained_invocation(manager_home: Path) -> None:
    install(manager_home, retained=False)
    runner = ProtocolRunner(manager_selection.read_manager_selection(manager_home), GUARDED_HELP)
    with pytest.raises(capability.ManagerCapabilityRefused, match="immutable retained"):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls == [["--version"], ["--help"]]


@pytest.mark.parametrize("text", [
    "", "not help", LEGACY_HELP.replace("commands:", "operations:"),
    LEGACY_HELP.replace("  --project NAME", "  --project OTHER"),
    LEGACY_HELP.replace("  doctor ", "  diagnose "),
    LEGACY_HELP + "  setup                  duplicate\n",
    LEGACY_HELP.replace("  update ", "  omitted "),
    LEGACY_HELP.replace(
        "  update                 update the Manager and harness",
        "  update --recover-after-restart [--json]  settle interrupted work",
    ),
    LEGACY_HELP + "\nautomatic-updates capability unknown\n",
    GUARDED_HELP + "  automatic-updates      duplicate\n",
    CURRENT_HELP + "  update                 duplicate\n",
    CURRENT_HELP.replace("  update --request-status ID", "  update --unknown ID"),
    CURRENT_HELP + "  update --recover-for-repair-now [--json]  unknown operation\n",
])
def test_unknown_or_ambiguous_help_is_not_legacy_support(text: str) -> None:
    with pytest.raises(capability.ManagerCapabilityRefused):
        capability._help_protocol(text)


@pytest.mark.parametrize("heading", [
    "  --project NAME       duplicate",
    "  --project OTHER      conflicting",
    "  --project",
    "  doctor",
    "  setup",
    "  self-install",
    "  projects",
    "  repos",
    "  worktrees",
    "  update",
    "  automatic-updates",
    "  automatic-updates   ",
    "    doctor            conflicting indentation",
    "doctor                conflicting indentation",
])
def test_all_duplicate_command_headings_refuse_before_ownership_probe(
    manager_home: Path, heading: str,
) -> None:
    install(manager_home, retained=True)
    runner = ProtocolRunner(
        manager_selection.read_manager_selection(manager_home), CURRENT_HELP + heading + "\n",
    )
    with pytest.raises(capability.ManagerCapabilityRefused, match="ambiguous"):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls == [["--version"], ["--help"]]


@pytest.mark.parametrize("entry", [
    "",
    "Bare interactive entry opens Worktrees for one ready project, or Setup / Doctor.",
    "Redirected invocation prints installation status. Setup browsing never installs or adopts.",
])
def test_partial_entry_semantics_are_not_known(entry: str) -> None:
    text = CURRENT_HELP.replace(
        "A bare invocation reads current installation state without changing it.", entry,
    )
    with pytest.raises(capability.ManagerCapabilityRefused, match="known read-only protocol"):
        capability._help_protocol(text)


@pytest.mark.parametrize("repair_row", [
    "", "  update --recover-for-repair [--json]  authorize queue release; no install\n",
])
def test_known_durable_update_help_remains_recognized(repair_row: str) -> None:
    assert capability._help_protocol(CURRENT_HELP + repair_row) == "guarded"


@pytest.mark.parametrize("args,reply", [
    (("--version",), Reply(stdout="worktree-manager 9.9.9\n")),
    (("--version",), Reply(1, "worktree-manager 1.2.3\n", "failed")),
    (("--help",), Reply(0, LEGACY_HELP, "unexpected warning")),
    (("--help",), Reply(1, LEGACY_HELP)),
    (("--help",), Reply(stdout=LEGACY_HELP + "x" * 65536)),
    (("automatic-updates", "ownership", "--json"), Reply(1, "{}", "failed")),
    (("automatic-updates", "ownership", "--json"), Reply(stdout="not JSON")),
    (("automatic-updates", "ownership", "--json"), Reply(stdout="{}")),
    (("automatic-updates", "ownership", "--json"), Reply(stdout='{"root":1,"root":2}')),
])
def test_failed_or_malformed_probe_never_falls_back(
    manager_home: Path, args: tuple[str, ...], reply: Reply,
) -> None:
    install(manager_home, retained=True)
    runner = ProtocolRunner(manager_selection.read_manager_selection(manager_home), CURRENT_HELP)
    runner.replies[args] = reply
    with pytest.raises(capability.ManagerCapabilityRefused):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert tuple(runner.calls[-1]) == args
    assert runner.calls.count(list(args)) == 1


@pytest.mark.parametrize("case", [
    "wrong-root", "relative-root", "invalid-policy", "missing-policy",
    "claimed-owner", "user-disabled", "provenance", "duplicate-policy",
])
def test_guarded_ownership_reply_must_agree_with_absent_policy(
    manager_home: Path, case: str,
) -> None:
    install(manager_home, retained=True)
    selected = manager_selection.read_manager_selection(manager_home)
    policy = default_policy()
    root = str(selected.root)
    if case == "wrong-root":
        root = str(manager_home / "other")
    elif case == "relative-root":
        root = ".worktree-manager"
    elif case == "invalid-policy":
        policy["version"] = True
    elif case == "claimed-owner":
        policy.update(owner="manager", project="example")
    elif case == "user-disabled":
        policy["user_disabled"] = True
    elif case == "provenance":
        policy["provenance"] = "user"
    reply = {**ownership_reply(selected.root), "root": root, "policy": policy}
    if case == "missing-policy":
        del reply["policy"]
    text = json.dumps(reply)
    if case == "duplicate-policy":
        text = text.replace('"version": 1', '"version": 1, "version": 1')
    runner = ProtocolRunner(selected, CURRENT_HELP)
    runner.replies[("automatic-updates", "ownership", "--json")] = Reply(stdout=text)
    with pytest.raises(capability.ManagerCapabilityRefused, match="ownership reply refused"):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert len(runner.calls) == 3


@pytest.mark.parametrize("change", [
    {"schema": "unknown"}, {"version": True}, {"version": "1"}, {"version": 2},
    {"capabilities": None}, {"capabilities": "ownership-v1"},
    {"capabilities": ["ownership-v1"]},
    {"capabilities": ["automatic-trigger-receiver-v1"]},
    {"capabilities": ["ownership-v1", "automatic-trigger-receiver-v1", False]},
    {"capabilities": ["ownership-v1", "automatic-trigger-receiver-v1", ""]},
    {"automatic_triggers": None}, {"automatic_triggers": "legacy-agent-machines"},
    {"automatic_triggers": ["manager"]}, {"automatic_triggers": ["legacy-agent-machines", []]},
])
def test_guarded_protocol_requires_the_versioned_receiving_capability(
    manager_home: Path, change: dict[str, object],
) -> None:
    install(manager_home, retained=True)
    selected = manager_selection.read_manager_selection(manager_home)
    runner = ProtocolRunner(selected, CURRENT_HELP)
    runner.replies[("automatic-updates", "ownership", "--json")] = Reply(
        stdout=json.dumps({**ownership_reply(selected.root), **change}),
    )
    with pytest.raises(capability.ManagerCapabilityRefused, match="ownership reply refused"):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls == [
        ["--version"], ["--help"], ["automatic-updates", "ownership", "--json"],
    ]


def test_unversioned_ownership_is_not_positive_receiver_support(manager_home: Path) -> None:
    install(manager_home, retained=True)
    selected = manager_selection.read_manager_selection(manager_home)
    runner = ProtocolRunner(selected, CURRENT_HELP)
    runner.replies[("automatic-updates", "ownership", "--json")] = Reply(
        stdout=json.dumps({"root": str(selected.root), "policy": default_policy()}),
    )
    with pytest.raises(capability.ManagerCapabilityRefused, match="ownership reply refused"):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert len(runner.calls) == 3


def test_additive_observation_fields_and_unknown_capabilities_are_compatible(
    manager_home: Path,
) -> None:
    install(manager_home, retained=True)
    selected = manager_selection.read_manager_selection(manager_home)
    runner = ProtocolRunner(selected, CURRENT_HELP)
    reply = ownership_reply(selected.root)
    reply["future_property"] = {"ignored": True}
    reply["capabilities"].append("future-observation-v2")
    reply["automatic_triggers"].append("future-trigger")
    runner.replies[("automatic-updates", "ownership", "--json")] = Reply(stdout=json.dumps(reply))
    assert capability.negotiate_manager_capability(runner=runner, home=manager_home).mode == "guarded"
    assert len(runner.calls) == 3


@pytest.mark.parametrize("contents", [
    json.dumps(default_policy()),
    json.dumps({**default_policy(), "owner": "manager", "project": "example"}),
    json.dumps({**default_policy(), "owner": "external", "external_controller": "example"}),
    "{",
])
def test_explicit_or_invalid_policy_stops_before_probes(manager_home: Path, contents: str) -> None:
    install(manager_home, retained=True)
    runner = ProtocolRunner(manager_selection.read_manager_selection(manager_home), CURRENT_HELP)
    (runner.selection.root / "automatic-updates.json").write_text(contents, encoding="utf-8")
    with pytest.raises((capability.OwnershipChanged, capability.ManagerCapabilityRefused)):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls == []


@pytest.mark.parametrize("phase", ["--version", "--help", "automatic-updates"])
@pytest.mark.parametrize("change", ["marker", "payload", "policy"])
def test_change_during_each_probe_refuses_observation(
    manager_home: Path, phase: str, change: str,
) -> None:
    slot = install(manager_home, retained=True)
    runner = ProtocolRunner(manager_selection.read_manager_selection(manager_home), CURRENT_HELP)

    def mutate(args: list[str]) -> None:
        if args[0] != phase:
            return
        if change == "marker":
            (runner.selection.root / "current-version").write_text("2.0.0\n", encoding="utf-8")
        elif change == "payload":
            (slot / "payload/src/worktree_manager/__main__.py").write_text(
                "# changed payload\n", encoding="utf-8",
            )
        else:
            (runner.selection.root / "automatic-updates.json").write_text(
                json.dumps(default_policy()), encoding="utf-8",
            )

    runner.before = mutate
    with pytest.raises((manager_selection.ManagerGenerationChanged, capability.OwnershipChanged)):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls[-1][0] == phase


def test_process_failure_propagates_without_retry(manager_home: Path) -> None:
    install(manager_home, retained=True)
    runner = ProtocolRunner(manager_selection.read_manager_selection(manager_home), CURRENT_HELP)

    def fail(args: list[str]) -> None:
        raise subprocess.TimeoutExpired(args, 60)

    runner.before = fail
    with pytest.raises(subprocess.TimeoutExpired):
        capability.negotiate_manager_capability(runner=runner, home=manager_home)
    assert runner.calls == [["--version"]]


def test_current_source_global_help_remains_a_known_protocol() -> None:
    source = (
        Path(__file__).resolve().parents[3]
        / "worktree-manager/src/worktree_manager/cli_help.py"
    )
    syntax = ast.parse(source.read_text(encoding="utf-8"))
    function = next(
        node for node in syntax.body if isinstance(node, ast.FunctionDef) and node.name == "print_help"
    )
    lines: list[str] = []
    for statement in function.body:
        assert isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
        call = statement.value
        assert isinstance(call.func, ast.Name) and call.func.id == "print"
        assert not call.keywords and len(call.args) <= 1
        value = ast.literal_eval(call.args[0]) if call.args else ""
        assert isinstance(value, str)
        lines.append(value)
    assert capability._help_protocol("\n".join(lines) + "\n") == "guarded"
