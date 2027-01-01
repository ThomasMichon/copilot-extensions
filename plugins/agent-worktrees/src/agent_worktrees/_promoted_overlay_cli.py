"""CLI subcommand and payload-acquisition helpers for promoted-footprint overlays."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from plugin_resolve import (
    PROMOTED_MARKETPLACE_NAME,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_lease import active_promoted_footprint_lease
from plugin_resolve.promoted_override import (
    INSTALL_FOOTPRINT_FILE,
    MAIN_MARKETPLACE_DIR_NAME,
    OVERRIDE_DISABLE_ENV,
    OVERRIDE_ENV,
    OVERRIDE_FILE_NAME,
)

from . import config as cfg
from . import knowledge_overlay as overlay
from .promoted_footprint_ledger import PromotedFootprintOverlayError

_SETTINGS_REL = Path(".github") / "copilot" / "settings.local.json"
_VERSION_TOKEN_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*$")
STANDING_MAIN_HANDOFF_ENV = "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF"


def resolve_user_copilot_home(
    *,
    copilot_home: Path | None,
    suite_root: Path | None,
    effective_suite_root: Path,
    env: Mapping[str, str] | None,
) -> Path:
    if copilot_home is not None:
        return Path(copilot_home)
    if env is not None:
        raw = env.get("COPILOT_HOME", "").strip()
        if raw:
            cand = Path(raw)
            if cand.is_absolute():
                return cand
        if suite_root is not None:
            return effective_suite_root.parent / ".copilot"
        return Path.home() / ".copilot"
    if suite_root is not None:
        return effective_suite_root.parent / ".copilot"
    return cfg.copilot_home()


def is_standing_legacy_footprint(suite_root: Path) -> bool:
    """True only when ``<suite_root>/install-footprint`` is absent or explicitly ``legacy``."""
    selector = suite_root / INSTALL_FOOTPRINT_FILE
    if not os.path.lexists(selector):
        return True
    try:
        info = selector.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > 32
        ):
            return False
        return selector.read_text(encoding="utf-8-sig").strip().lower() == "legacy"
    except (OSError, UnicodeError):
        return False


def is_standing_main_marketplace_source(
    *,
    suite_root: Path,
    env: Mapping[str, str] | None = None,
) -> bool:
    """True only when standing ``<suite_root>/main-marketplace`` won resolution."""
    environ = os.environ if env is None else env
    if environ.get(OVERRIDE_DISABLE_ENV) == "1":
        return False
    raw_env = environ.get(OVERRIDE_ENV)
    if raw_env is not None and raw_env != "":
        if environ.get(STANDING_MAIN_HANDOFF_ENV) != "1":
            return False
        expected = suite_root / MAIN_MARKETPLACE_DIR_NAME
        try:
            if (
                not os.path.lexists(expected)
                or stat.S_ISLNK(expected.lstat().st_mode)
                or bool(getattr(expected.lstat(), "st_file_attributes", 0) & 0x400)
                or Path(raw_env).expanduser().resolve() != expected.resolve()
            ):
                return False
        except OSError:
            return False
    try:
        if active_promoted_footprint_lease(suite_root) is not None:
            return False
    except Exception:
        return False
    if os.path.lexists(suite_root / OVERRIDE_FILE_NAME):
        return False
    return True


def manager_supports_user_marketplace_rollback(manager_root: Path | None) -> bool:
    """Return True when the selected Manager slot declares user-marketplace rollback support."""
    if manager_root is None:
        return False
    current_file = manager_root / "current-version"
    try:
        if not current_file.is_file() or current_file.stat().st_size > 256:
            return False
        version = current_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return False
    if not _VERSION_TOKEN_RE.fullmatch(version):
        return False
    venv_root = manager_root / "versions" / version / ".venv"
    if not venv_root.is_dir():
        return False
    pattern = (
        "Lib/site-packages/worktree_manager/data/user-marketplace-rollback-v1.json"
        if os.name == "nt"
        else "lib/python*/site-packages/worktree_manager/data/user-marketplace-rollback-v1.json"
    )
    try:
        paths = list(venv_root.glob(pattern))
        if len(paths) != 1:
            return False
        descriptor = paths[0]
        if not descriptor.resolve().is_relative_to(venv_root.resolve()) or descriptor.stat().st_size > 65536:
            return False
        data = json.loads(descriptor.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("contract") == "worktree-manager.user-marketplace-rollback"
        and type(data.get("version")) is int
        and data["version"] == 1
        and isinstance(data.get("capabilities"), list)
        and "promoted-user-marketplace-rollback" in data["capabilities"]
    )


def materialize_acquisition_context(
    context: Path | None,
    *,
    override: PromotedMarketplaceOverride | None = None,
    fallback: Path | None = None,
    isolated_dir: Path | None = None,
) -> Path | None:
    """Ensure ``copilot`` payload acquisition sees a local promoted directory, never silent remote fallback."""
    from . import promoted_footprint_overlay as pfo

    active = override if override is not None else resolve_promoted_marketplace_override()
    if active is None:
        return context
    target = context if (context is not None and context.is_dir()) else (
        fallback if (fallback is not None and fallback.is_dir()) else None
    )
    if target is not None:
        try:
            res = pfo.sync_checkout_overlay(target, override=active, ensure_trust=False)
            action = res.get("action")
            if action in {"stamped", "updated", "unchanged"}:
                return target
            if action == "preserved_operator_edit":
                from plugin_resolve import local_marketplace_path, read_repo_settings

                if local_marketplace_path(
                    PROMOTED_MARKETPLACE_NAME, read_repo_settings(target), repo_dir=target,
                ) is not None:
                    return target
        except (PromotedFootprintOverlayError, PromotedOverrideError, overlay.KnowledgePluginError, OSError):
            pass
    if isolated_dir is not None:
        settings_file = isolated_dir / _SETTINGS_REL
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(
            json.dumps(
                {"extraKnownMarketplaces": {PROMOTED_MARKETPLACE_NAME: active.marketplace_definition()}},
                indent=2,
                sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        return isolated_dir
    return target


@contextmanager
def promoted_acquisition_contexts(
    contexts: Iterable[Path | None],
    *,
    fallback_resolver: Callable[[], Path | None],
) -> Iterator[dict[Path | None, Path | None]]:
    """Hold the shared promoted-footprint read lease and materialize acquisition contexts."""
    from . import promoted_footprint_overlay as pfo
    from ._promoted_payload import (
        acquire_promoted_override,
        lease_acquisition_targets,
        materialize_leased_context,
        record_acquisition_overrides,
    )

    with ExitStack() as stack:
        suppressed, override = stack.enter_context(acquire_promoted_override())
        if suppressed:
            yield {}
            return
        unique_contexts = list(dict.fromkeys(contexts))
        try:
            fallback = fallback_resolver()
        except Exception:
            fallback = None
        if override is None:
            retire_targets = [c for c in unique_contexts if c is not None and c.is_dir()]
            if any(c is None for c in unique_contexts):
                if fallback is not None and fallback.is_dir():
                    retire_targets.append(fallback)
                with suppress(OSError):
                    if (cwd_path := Path.cwd().resolve()).is_dir():
                        retire_targets.append(cwd_path)
            for target_ctx in dict.fromkeys(retire_targets):
                pfo.sync_checkout_overlay(target_ctx, override=None, ensure_trust=False)
            yield {}
            return
        target_overrides = lease_acquisition_targets(
            stack, unique_contexts, machine_override=override, fallback=fallback,
        )
        iso_by_root: dict[str, Path] = {}
        mapping: dict[Path | None, Path | None] = {
            raw_ctx: materialize_leased_context(
                raw_ctx, machine_override=override, fallback=fallback,
                target_overrides=target_overrides, iso_by_root=iso_by_root,
                stack=stack, materialize_fn=materialize_acquisition_context,
            ) for raw_ctx in unique_contexts
        }
        record_acquisition_overrides(
            mapping, fallback=fallback, target_overrides=target_overrides,
        )
        yield mapping


def add_parsers(sub: Any) -> None:
    """Register the ``refresh-promoted-overlays`` subcommand on ``sub``."""
    sp = sub.add_parser(
        "refresh-promoted-overlays",
        help="Stamp, refresh, or retire pure-schema promoted-footprint settings.local.json overlays",
        allow_abbrev=False,
    )
    sp.add_argument(
        "--checkout", action="append", default=[], metavar="PATH",
        help="Target checkout path (repeatable; defaults to all registered anchors and active worktrees)",
    )
    sp.add_argument("--no-anchors", action="store_true", help="Skip registered repository anchors")
    sp.add_argument("--no-worktrees", action="store_true", help="Skip active worktrees")
    sp.add_argument("--no-trust", action="store_true", help="Do not update Copilot trustedFolders")
    sp.add_argument(
        "--include-user-settings", action="store_true",
        help=(
            "Opt in to reconciling user-global ~/.copilot/settings.json to Manager-owned "
            "main-marketplace (requires a worktree-manager slot declaring rollback support)"
        ),
    )
    sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")


add_parser = add_parsers


def cmd_refresh_promoted_overlays(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-worktrees refresh-promoted-overlays``."""
    from . import manager_launch_cli, promoted_footprint_overlay as pfo

    raw_checkouts = getattr(args, "checkout", None) or []
    checkouts = [Path(item) for item in raw_checkouts] if raw_checkouts else None
    explicit_include = bool(getattr(args, "include_user_settings", False))
    include_user: bool | None
    rollback_capable = False
    if checkouts is not None:
        include_user = False
    elif explicit_include:
        include_user = True
        if not is_standing_legacy_footprint(pfo.default_suite_root()):
            wm_root = manager_launch_cli._worktree_manager_root().expanduser()
            rollback_capable = manager_supports_user_marketplace_rollback(wm_root)
    else:
        include_user = None
    try:
        report = pfo.refresh_managed_overlays(
            checkouts=checkouts,
            anchors=not getattr(args, "no_anchors", False),
            worktrees=not getattr(args, "no_worktrees", False),
            ensure_trust=not getattr(args, "no_trust", False),
            include_user_settings=include_user,
            rollback_capable=rollback_capable,
        )
    except (PromotedOverrideError, PromotedFootprintOverlayError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            from . import output

            output.err(f"Promoted-footprint overlay refresh failed: {exc}")
        return 1

    user_mp = report.get("user_global_marketplace")
    if isinstance(user_mp, dict) and user_mp.get("action") == "skipped_manager_lacks_rollback_support":
        msg = (
            "User-global settings reconciliation skipped: selected worktree-manager does not "
            "declare rollback support (user-marketplace-rollback-v1.json). Upgrade worktree-manager "
            "and re-run with --include-user-settings."
        )
        report["errors"] = [*report["errors"], {"checkout": "user-global settings.json", "error": msg}]
    elif isinstance(user_mp, dict) and user_mp.get("action") in {
        "pending_unavailable_profile",
        "pending_unavailable_settings",
        "pending_missing_prior_directory",
        "skipped_maintenance_active",
    }:
        action = str(user_mp["action"])
        target = str(user_mp.get("settings_path") or "user-global settings.json")
        detail = str(user_mp.get("remediation") or f"User-global settings restoration incomplete ({action}); retry after profile/maintenance clears.")
        report["errors"] = [*report["errors"], {"checkout": target, "error": detail}]

    if getattr(args, "json", False):
        print(json.dumps({"ok": not report["errors"], **report}, sort_keys=True))
    else:
        from . import output

        mode = f"active ({report['marketplace_dir']})" if report["override_active"] else "retired/inactive"
        output.ok(
            f"Promoted-footprint overlays {mode}: {report['processed']} checked, "
            f"{report['changed']} updated, {len(report['errors'])} error(s)"
        )
        user_mp = report.get("user_global_marketplace")
        if isinstance(user_mp, dict):
            action = str(user_mp.get("action", ""))
            if action == "skipped_incompatible_installed_plugins":
                names = ", ".join(str(p) for p in user_mp.get("incompatible_plugins", []))
                src = "mirror plugins" if user_mp.get("incompatible_source") == "mirror" else "cached plugins"
                remediation = str(user_mp.get("remediation", ""))
                output.warn(f"User-global settings.json deferred ({src}: {names}): {remediation}")
            elif action == "skipped_mismatched_mirror_repo":
                remediation = str(
                    user_mp.get("remediation")
                    or "Sync main-marketplace from this profile's upstream and retry with --include-user-settings."
                )
                output.warn(f"User-global settings.json deferred (mirror repository mismatch): {remediation}")
            elif action:
                output.ok(f"User-global settings.json: {action}")
        for item in report["errors"]:
            output.warn(f"  {item['checkout']}: {item['error']}")
    return 1 if report["errors"] else 0
