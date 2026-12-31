"""Prepare a checkout for launch and remove retired instruction copies.

The bounded hook backup still runs guarded-anchor preparation and the
retired-copy cleanup in a queued worker so SessionStart never waits on Git.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
import sys
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from .launch_progress import step

if TYPE_CHECKING:
    from .config import Config

_LOG = logging.getLogger(__name__)
RefreshStatus = Literal["ready", "partial", "unavailable", "failed", "timeout", "skipped", "queued"]
DEFAULT_TIMEOUT_S = 120.0


class _LaunchOptions(TypedDict, total=False):
    compose_pair: bool
    config: Config
    checked_profile: str


class ToolRosterAdmissionError(RuntimeError):
    """Launch tool prerequisites were not met."""


class RequiredMarketplaceRedirectError(ToolRosterAdmissionError):
    """A required local marketplace could not be resolved."""


@dataclass(frozen=True)
class RefreshResult:
    status: RefreshStatus
    changed: int = 0
    unchanged: int = 0
    warnings: int = 0
    blocking: int = 0
    detail: str = ""
    removed: int = 0
    generation: str = ""
    reused: bool = False
    elapsed_ns: int | None = None
    counts_known: bool = True
    tool_roster_blocked: bool = field(default=False, kw_only=True)
    required_redirect_blocked: bool = field(default=False, kw_only=True)
    restart_required: bool | None = field(default=None, kw_only=True)

    @property
    def diagnostic(self) -> str:
        counts = (
            f"{self.changed} installed, {self.unchanged} unchanged, "
            f"{self.removed} removed, {self.warnings} warnings, {self.blocking} failures"
        )
        if not self.counts_known:
            counts = f"publication counts unavailable, {self.blocking} failures"
        return f"[local-guidance] {self.status}: {counts}" + (f"; {self.detail}" if self.detail else "")


def _report(result: RefreshResult) -> RefreshResult:
    if result.status not in ("ready", "skipped") or result.warnings or result.detail:
        _LOG.warning(result.diagnostic)
    return result


def _checkout_root(path: str | Path) -> Path:
    candidate = Path(path).absolute()
    for root in (candidate, *candidate.parents):
        if (root / ".git").exists():
            return root
    return candidate


def require_redirect_admission(summary: Mapping[str, Any]) -> None:
    if summary.get("required_redirect_failed") is True:
        raise RequiredMarketplaceRedirectError(str(summary["error"]))


def prepare_checkout_overlay(
    repo_root: str | Path, *, ensure_trust: bool = False, lock_timeout: float = 2.0,
) -> None:
    from . import promoted_footprint_overlay

    require_redirect_admission(promoted_footprint_overlay.sync_checkout_overlay_best_effort(
        _checkout_root(repo_root), ensure_trust=ensure_trust, lock_timeout=lock_timeout,
    ))


def prepare_for_launch(
    repo_root: str | Path, *, dry_run: bool = False,
    compose_pair: bool = False, config: Config | None = None,
    checked_profile: str | None = None,
) -> RefreshResult:
    if dry_run:
        return RefreshResult("skipped", detail="dry-run launch")
    with step("Preparing launch tools"):
        try:
            prepare_tool_roster(repo_root, config=config, **(
                {"checked_profile": checked_profile} if checked_profile is not None else {}))
        except ToolRosterAdmissionError as exc:
            result = RefreshResult("failed", blocking=1, detail=str(exc), tool_roster_blocked=True)
            return _report(result)
        if compose_pair:
            from . import knowledge_plugins

            try:
                knowledge_plugins.compose_from_pair(cwd=repo_root, config=config)
            except (knowledge_plugins.KnowledgePluginError, OSError, RuntimeError, ValueError) as exc:
                result = RefreshResult(
                    "failed", blocking=1, detail=f"plugin composition failed: {exc}",
                    required_redirect_blocked=isinstance(exc, knowledge_plugins.KnowledgeRedirectError),
                )
                print(result.diagnostic, file=sys.stderr, flush=True)
                return _report(result)
        try:
            prepare_checkout_overlay(repo_root)
        except RequiredMarketplaceRedirectError as exc:
            return _report(RefreshResult("failed", blocking=1, detail=str(exc), required_redirect_blocked=True))
        from . import guarded_anchors

        diagnostic = guarded_anchors.prepare(repo_root)
        if diagnostic:
            print(diagnostic, file=sys.stderr, end="", flush=True)
        return refresh_local_cache(repo_root, timeout=None)


def prepare_tool_roster(repo_root: str | Path, *, config: Config | None = None,
                        checked_profile: str | None = None) -> None:
    from . import copilot_plugin_profile as tool

    try:
        tool.prepare_checkout(repo_root, config=config, **(
            {"checked_profile": checked_profile} if checked_profile is not None else {}))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolRosterAdmissionError(f"tool plugin preparation failed: {exc}") from exc


def prepare_admitted_launch(
    repo_root: str | Path, *, dry_run: bool = False, defer_projections: bool = False,
    compose_pair: bool = False, config: Config | None = None,
    checked_profile: str | None = None,
) -> None:
    """Block tool and required-marketplace failures even when deferring projections."""
    if dry_run:
        return
    tool_options = {"checked_profile": checked_profile} if checked_profile is not None else {}
    if defer_projections:
        prepare_tool_roster(repo_root, config=config, **tool_options)
        prepare_checkout_overlay(repo_root)
        return
    options: _LaunchOptions = {}
    if compose_pair:
        options["compose_pair"] = True
    if config is not None:
        options["config"] = config
    if checked_profile is not None:
        options["checked_profile"] = checked_profile
    result = prepare_for_launch(repo_root, **options)
    if getattr(result, "tool_roster_blocked", False):
        raise ToolRosterAdmissionError(result.detail)
    if getattr(result, "required_redirect_blocked", False):
        raise RequiredMarketplaceRedirectError(result.detail)


def refresh_local_cache(
    repo_root: str | Path, *, home: Path | None = None,
    timeout: float | None = DEFAULT_TIMEOUT_S,
) -> RefreshResult:
    """Remove copies left by the retired static instruction publisher."""
    from .static_instructions import cleanup

    del home  # Retained for older callers; cleanup reads no user settings.
    started = time.monotonic_ns()
    deadline = time.monotonic() + timeout if timeout is not None else None
    with step("Removing retired instruction copies", enabled=timeout is None):
        cleaned = cleanup(_checkout_root(repo_root).resolve(), deadline=deadline)
    # Cleanup is best-effort: a failure or a skipped path is a warning, never a launch blocker.
    warnings = [*cleaned.failures, *cleaned.skipped]
    result = RefreshResult(
        "ready", removed=cleaned.removed, warnings=len(warnings),
        detail="; ".join(warnings), restart_required=False,
        elapsed_ns=time.monotonic_ns() - started,
    )
    if timeout is None and (cleaned.removed or warnings):
        print(result.diagnostic, file=sys.stderr, flush=True)
    return _report(result)


def _worker_directory(root: Path) -> Path:
    from . import local_cache_worker

    directory = local_cache_worker.metadata_directory(root)
    if directory is None:
        raise ValueError("cannot resolve this checkout's Git administrative directory")
    return directory


def _queue_refresh(cwd: str) -> RefreshResult:
    from . import local_cache_worker

    root = _checkout_root(cwd).resolve()
    return local_cache_worker.queue(root, _worker_directory(root))


def _run_refresh_worker(cwd: str) -> int:
    from . import local_cache_worker

    root = _checkout_root(cwd).resolve()
    return local_cache_worker.run(root, _worker_directory(root))


def sessionstart_diagnostic(cwd: str, *, deadline: float | None, session_id: str | None = None) -> str:
    """Queue the bounded backup without waiting inside SessionStart."""
    del session_id  # Retained for older callers.
    try:
        if deadline is not None and deadline - time.time() < 1.5:
            return RefreshResult("skipped", detail="backup refresh deadline too short").diagnostic + "\n"
        return _queue_refresh(cwd).diagnostic + "\n"
    except Exception as exc:
        return _report(RefreshResult("failed", detail=f"backup refresh failed: {exc}")).diagnostic + "\n"


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the queued local guidance backup.")
    parser.add_argument("--refresh", required=True)
    raise SystemExit(_run_refresh_worker(parser.parse_args().refresh))
