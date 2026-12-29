"""Top-level quickstart and subcommand usage examples for ``agent-dispatch --help``."""

from __future__ import annotations

TOP_LEVEL_HELP_DESCRIPTION = (
    "Agent task queue + coordinator\n"
    "\n"
    "Quickstart:\n"
    "  agent-dispatch list --status queued,started    # discover open tasks in this repo\n"
    "  agent-dispatch show <task-id>                  # inspect task state, card, and payload\n"
    "  agent-dispatch claim <task-id>                 # claim, run `start` first, then `suspend` or `complete`"
)

LIST_HELP_EPILOG = (
    "Examples:\n"
    "  agent-dispatch list --status queued,started\n"
    "  agent-dispatch list --all-repos --category all --format table\n"
    "  agent-dispatch list --label triage --limit 50"
)

SHOW_HELP_EPILOG = (
    "Examples:\n"
    "  agent-dispatch show <task-id>\n"
    "  agent-dispatch show <task-id> --history\n"
    "  agent-dispatch show <task-id> --format table"
)

CLAIM_HELP_EPILOG = (
    "Examples:\n"
    "  agent-dispatch claim <task-id>\n"
    "  agent-dispatch claim --evaluation --lease-seconds 120\n"
    "  agent-dispatch claim --repo <owner/repo> --capability linux"
)

CARD_SHOW_HELP_EPILOG = (
    "Examples:\n"
    "  agent-dispatch card show <task-id>\n"
    "  agent-dispatch --shared card show <task-id>"
)

CREATE_HELP_EPILOG = (
    "Examples:\n"
    '  agent-dispatch create "Fix parser edge case" --prompt "Details..." --label bug\n'
    '  agent-dispatch create "Review PR #42" --dedup-key pr-42 --claim --dry-run\n'
    '  agent-dispatch create "Run suite" --payload-file task.md --require-verification'
)

SUSPEND_HELP_EPILOG = (
    "Examples:\n"
    '  agent-dispatch suspend <task-id> --reason "Waiting for CI checks"\n'
    '  agent-dispatch suspend <task-id> --reason "Waiting on PR review" --cooldown-seconds 300\n'
    '  agent-dispatch suspend <task-id> --reason "External waiter armed" --no-cooldown'
)

COMPLETE_HELP_EPILOG = (
    "Examples:\n"
    "  agent-dispatch complete <task-id>\n"
    "  agent-dispatch complete <task-id> --result-json '{\"status\": \"ok\"}'\n"
    "  agent-dispatch complete <task-id> --result-file result.json"
)
