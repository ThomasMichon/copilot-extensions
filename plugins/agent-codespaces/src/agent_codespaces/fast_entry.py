"""Early lazy-import entry for hot read-only ``agent-codespaces`` CLI queries.

Keeps high-frequency bridge/CLI subprocesses (``namespace-list``, ``version``,
``acp-model-flags``) out of ``__main__.py`` so they skip eager imports of the
SSH, session, pool, capture, and HTTP client stacks while retaining exact
telemetry, logging, context-refusal, and exit-code parity
(ThomasMichon/copilot-extensions#17733).
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import cast

_COORDINATION_EXIT = 78


def select_fast_entry(argv: list[str]) -> Callable[[], int] | None:
    """Select an exact zero-flag read-only query without eager imports or I/O."""
    if len(argv) != 1:
        return None
    cmd = argv[0]
    if cmd == "version":
        return _run_version
    if cmd == "acp-model-flags":
        return _run_acp_model_flags
    if cmd == "namespace-list":
        return _run_namespace_list
    return None


def _run_version() -> int:
    from ._peer_launch import ContextRefused

    try:
        from . import __version__
        from .source_build import effective_runtime_version

        try:
            from ._build_info import BUILD_INFO  # type: ignore[import-not-found]

            ver = effective_runtime_version(BUILD_INFO.get("version", "0.0.0"))
            commit = BUILD_INFO.get("commit", "unknown")[:8]
            print(f"agent-codespaces {ver} ({commit})")
        except ImportError:
            print(f"agent-codespaces {__version__}")
        return 0
    except ContextRefused as error:
        print(
            f"[BLOCKED] CodeSpace installation context refused: {error}",
            file=sys.stderr,
        )
        return _COORDINATION_EXIT
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _run_acp_model_flags() -> int:
    import logging

    from ._peer_launch import ContextRefused
    from .worktrees import validate_context

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        validate_context()
        from .model_launch import build_model_flags

        print(build_model_flags().strip())
        return 0
    except ContextRefused as error:
        print(
            f"[BLOCKED] CodeSpace installation context refused: {error}",
            file=sys.stderr,
        )
        return _COORDINATION_EXIT
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _exec_namespace_list(_argv: list[str] | None = None) -> int:
    import asyncio
    import json
    import logging

    from ._peer_launch import ContextRefused
    from .worktrees import validate_context

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        validate_context()
        from .resolver import list_specs_tolerant

        specs = asyncio.run(list_specs_tolerant())
        print(json.dumps(specs))
        return 0
    except ContextRefused as error:
        print(
            f"[BLOCKED] CodeSpace installation context refused: {error}",
            file=sys.stderr,
        )
        return _COORDINATION_EXIT
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _run_namespace_list() -> int:
    from . import consumer_telemetry

    return cast(
        int,
        consumer_telemetry.instrument(_exec_namespace_list)(["namespace-list"]),
    )


def run_module_if_selected() -> None:
    """Exit early for ``python -m agent_codespaces`` when a fast path matches."""
    selected = select_fast_entry(sys.argv[1:])
    if selected is not None:
        sys.exit(selected())


def console_entry(argv: list[str] | None = None) -> int:
    """Console-script entry point delegating unselected commands to ``__main__``."""
    args = sys.argv[1:] if argv is None else argv
    selected = select_fast_entry(args)
    if selected is not None:
        return selected()
    from .__main__ import main

    return main(argv)
