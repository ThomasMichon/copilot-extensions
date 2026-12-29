"""Tests for top-level quickstart and subcommand flag examples in ``agent-dispatch --help``."""

from __future__ import annotations

import shlex
from typing import Any

import pytest

from agent_dispatch import cli_help_examples
from agent_dispatch.__main__ import build_parser


def _help_output(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(argv)
    assert exc_info.value.code == 0
    return capsys.readouterr().out


def _extract_command_lines(block: str) -> list[list[str]]:
    commands: list[list[str]] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line.startswith("agent-dispatch "):
            continue
        cmd_part = line.split("  #", 1)[0].strip()
        tokens = shlex.split(cmd_part)
        assert tokens[0] == "agent-dispatch"
        commands.append(tokens[1:])
    return commands


def test_top_level_help_has_three_line_quickstart_near_top(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = _help_output(["--help"], capsys)
    qs_idx = out.index("Quickstart:")
    pos_idx = out.index("positional arguments:")
    assert qs_idx < pos_idx

    block = out[qs_idx:pos_idx].strip().splitlines()
    assert block[0] == "Quickstart:"
    cmd_lines = [line.strip() for line in block[1:] if line.strip()]
    assert len(cmd_lines) == 3
    assert any("agent-dispatch list" in line for line in cmd_lines)
    assert any("agent-dispatch show" in line for line in cmd_lines)
    assert any(
        "agent-dispatch claim" in line and "run `start` first, then `suspend` or `complete`" in line
        for line in cmd_lines
    )


@pytest.mark.parametrize(
    ("help_argv", "expected_snippets"),
    [
        (["list", "--help"], ("Examples:", "--status queued,started", "--all-repos", "--format table")),
        (["show", "--help"], ("Examples:", "agent-dispatch show <task-id>", "--history", "--format table")),
        (["claim", "--help"], ("Examples:", "agent-dispatch claim <task-id>", "--evaluation", "--capability")),
        (["card", "show", "--help"], ("Examples:", "agent-dispatch card show <task-id>", "--shared card show")),
        (["create", "--help"], ("Examples:", "--prompt", "--dedup-key", "--payload-file")),
        (["suspend", "--help"], ("Examples:", "--reason", "--cooldown-seconds", "--no-cooldown")),
        (["complete", "--help"], ("Examples:", "agent-dispatch complete <task-id>", "--result-json", "--result-file")),
    ],
)
def test_high_traffic_subcommands_include_examples_in_help(
    capsys: pytest.CaptureFixture[str],
    help_argv: list[str],
    expected_snippets: tuple[str, ...],
) -> None:
    out = _help_output(help_argv, capsys)
    for snippet in expected_snippets:
        assert snippet in out


def test_all_documented_help_examples_parse_without_error() -> None:
    blocks = (
        cli_help_examples.TOP_LEVEL_HELP_DESCRIPTION,
        cli_help_examples.LIST_HELP_EPILOG,
        cli_help_examples.SHOW_HELP_EPILOG,
        cli_help_examples.CLAIM_HELP_EPILOG,
        cli_help_examples.CARD_SHOW_HELP_EPILOG,
        cli_help_examples.CREATE_HELP_EPILOG,
        cli_help_examples.SUSPEND_HELP_EPILOG,
        cli_help_examples.COMPLETE_HELP_EPILOG,
    )
    parser = build_parser()
    parsed_count = 0
    for block in blocks:
        for argv in _extract_command_lines(block):
            ns: Any = parser.parse_args(argv)
            assert getattr(ns, "command", None) is not None
            parsed_count += 1
    assert parsed_count == 23


def test_help_additions_preserve_existing_parsing_defaults_and_constraints() -> None:
    parser = build_parser()
    assert parser.allow_abbrev is False

    list_ns = parser.parse_args(["list"])
    assert list_ns.category == "work" and list_ns.limit == 200 and list_ns.all_repos is False
    with pytest.raises(SystemExit):
        parser.parse_args(["list", "--repo", "org/repo", "--all-repos"])

    show_ns = parser.parse_args(["show", "t-1"])
    assert show_ns.task_id == "t-1" and show_ns.history is False

    claim_ns = parser.parse_args(["claim"])
    assert claim_ns.task_id is None and claim_ns.evaluation is False

    card_ns = parser.parse_args(["card", "show", "t-1"])
    assert card_ns.command == "card" and card_ns.card_cmd == "show" and card_ns.task_id == "t-1"

    create_ns = parser.parse_args(["create", "Demo task"])
    assert create_ns.title == "Demo task" and create_ns.prompt == "" and create_ns.dry_run is False

    with pytest.raises(SystemExit):
        parser.parse_args(["suspend", "t-1"])
    susp_ns = parser.parse_args(["suspend", "t-1", "--reason", "waiting"])
    assert susp_ns.task_id == "t-1" and susp_ns.reason == "waiting" and susp_ns.no_cooldown is False

    comp_ns = parser.parse_args(["complete", "t-1"])
    assert comp_ns.task_id == "t-1" and comp_ns.result_json is None and comp_ns.result_file is None
    with pytest.raises(SystemExit):
        parser.parse_args(["complete", "t-1", "--result-json", "{}", "--result-file", "r.json"])
