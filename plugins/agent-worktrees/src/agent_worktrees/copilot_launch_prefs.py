"""Re-express the persisted Copilot model/effort/Fusion/context preference as
explicit CLI flags at launch time.

Copilot CLI has been observed to ignore its own persisted
``~/.copilot/settings.json`` values (``model`` / ``effortLevel`` /
``contextTier``) at startup, honoring only an explicit CLI flag or a
mid-session ``/model`` change -- a gap recorded against more than one of
this facility's launch paths that start a Copilot process on an operator's
behalf. ``agent-machines`` remains the single source of truth for the
preference on a managed machine (it is typically the sole writer of that
settings file, see its ``copilot.settings`` resource); this module only
re-expresses whatever is already persisted as the matching CLI flag, so
new conversations carry the intended model even when the persisted setting
alone would be ignored. Resumed conversations keep Copilot's own saved model
selection, including Fusion routing/tier or named-model reasoning effort.
Fresh conversations also carry a valid configured ``fusionTier`` as
``--fusion-tier`` only when the effective model selects Auto/Fusion
(``auto`` or ``fusion``) and no conflicting CLI flag is present.

Deliberately reads the plain settings file rather than depending on
``agent-machines`` itself: that keeps this launch-time translation correct
even when ``agent-machines`` isn't installed, and avoids a reverse runtime
dependency between the two plugins.

Not applied to ACP sessions -- see the ``_build_launch_cmd`` call site.
"""

from __future__ import annotations

import json
from pathlib import Path as Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import argparse

    from . import config as cfg
    from . import tracking
    from .session_model_state import SessionModelSelection

# Maps each persisted settings.json key to the CLI flag that carries the
# same value explicitly. Order matters: this is also the order flags are
# appended in.
_LAUNCH_PREF_FLAGS: dict[str, str] = {
    "model": "--model",
    "effortLevel": "--reasoning-effort",
    "fusionTier": "--fusion-tier",
    "contextTier": "--context",
}


def _strip_line_comments(raw: str) -> str:
    """Strip ``//`` JSON line comments while preserving ``//`` inside strings.

    Copilot CLI's own settings.json may contain ``//`` comments (JSON-with-
    comments), which a plain ``json.loads`` rejects outright. Mirrors the
    equivalent resolver in ``libs/venue-copilot``.
    """
    lines: list[str] = []
    for line in raw.splitlines():
        in_string = False
        escaped = False
        cut_at: int | None = None
        for index, char in enumerate(line):
            if escaped:
                escaped = False
                continue
            if in_string and char == "\\":
                escaped = True
                continue
            if char == '"':
                in_string = not in_string
                continue
            if not in_string and char == "/" and index + 1 < len(line):
                if line[index + 1] == "/":
                    cut_at = index
                    break
        if cut_at is not None:
            line = line[:cut_at].rstrip()
        lines.append(line)
    return "\n".join(lines)


def _user_copilot_settings() -> dict[str, object]:
    """Best-effort read of ``~/.copilot/settings.json``.

    Never raises: a missing, unreadable, or malformed file just means "no
    persisted preference", which the caller treats as "nothing to inject"
    rather than a launch failure. Tolerates ``//`` line comments, which a
    plain ``json.loads`` would otherwise reject wholesale.
    """
    from . import config as cfg

    path = cfg.copilot_home() / "settings.json"
    try:
        data = json.loads(_strip_line_comments(path.read_text(encoding="utf-8")))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _flag_already_present(passthrough: list[str], flag: str) -> bool:
    """True if ``passthrough`` already carries ``flag`` as an option (operand-aware)."""
    from . import session_model_state

    return session_model_state.flag_present(passthrough, flag)


def resolve_launch_pref_flags(
    passthrough: list[str],
    *,
    resuming: bool = False,
    resume_session: str | None = None,
    persisted_selection: SessionModelSelection | None = None,
    acp: bool = False,
) -> list[str]:
    """Return the CLI flags needed to carry the persisted model/effort/
    Fusion/context preference through to this launch.

    ``passthrough`` is every argument assembled into the launch command so
    far (a configured ``launch`` template plus operator ``copilot_args`` plus
    any profile ``copilot_args``) -- an explicit ``--model``/
    ``--reasoning-effort``/``--fusion-tier``/``--context`` already present anywhere in it
    always wins over any session or settings.json default, so this never
    duplicates or overrides one of those, however it was supplied.

    On Resume, re-express the resumed conversation's last-known model,
    reasoning effort, Fusion tier, and context tier (from ``events.jsonl``
    and/or the persisted worktree/session record) so Copilot CLI does not
    reset a mid-session model switch back to a facility default. When no
    session selection is recorded, leave model/effort/Fusion to Copilot and
    keep context as an independent launch preference.

    On a fresh launch, an explicit persisted seed on the worktree (e.g.
    ``create --model ...``) precedes ambient ``settings.json`` defaults.
    """
    from . import session_model_state

    settings = _user_copilot_settings()
    flags: list[str] = []
    if acp:
        # ACP sessions carry model/effort through ACP configuration and
        # reject `--fusion-tier` at CLI startup; keep only context tier.
        context_val: str | None = None
        if resuming:
            target_session = (
                resume_session or session_model_state.extract_resume_session_id(passthrough)
            )
            selection = session_model_state.resolve_resume_selection(
                target_session, persisted=persisted_selection,
            )
            context_val = selection.context_tier
        elif persisted_selection is not None:
            context_val = persisted_selection.context_tier
        if context_val not in session_model_state.VALID_CONTEXT_TIERS:
            context_val = session_model_state._clean(settings.get("contextTier"))
        if (
            context_val in session_model_state.VALID_CONTEXT_TIERS
            and not _flag_already_present(passthrough, "--context")
        ):
            flags.extend(["--context", context_val])
        return flags

    if resuming:
        target_session = (
            resume_session or session_model_state.extract_resume_session_id(passthrough)
        )
        selection = session_model_state.resolve_resume_selection(
            target_session, persisted=persisted_selection,
        )
        if not selection.is_empty():
            flags.extend(selection.to_cli_flags(passthrough))
        context_val = session_model_state._clean(settings.get("contextTier"))
        if (
            context_val in session_model_state.VALID_CONTEXT_TIERS
            and not _flag_already_present(passthrough, "--context")
            and not _flag_already_present(flags, "--context")
        ):
            flags.extend(["--context", context_val])
        return flags

    if persisted_selection is not None and not persisted_selection.is_empty():
        effective_seed = persisted_selection
        if (
            effective_seed.model is None
            and not _flag_already_present(passthrough, "--model")
        ):
            raw_model = settings.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                effective_seed = effective_seed.merge_fallback(
                    session_model_state.SessionModelSelection(model=raw_model.strip()),
                )
        flags.extend(effective_seed.to_cli_flags(passthrough))
    combined = [*passthrough, *flags]

    model_present, effective_model = session_model_state._flag_value(combined, "--model")
    if not model_present:
        model_val = session_model_state._clean(settings.get("model"))
        if model_val is not None:
            flags.extend(["--model", model_val])
            effective_model = model_val
            combined = [*passthrough, *flags]

    effort_val = session_model_state._clean(settings.get("effortLevel"))
    if (
        effort_val in session_model_state.VALID_REASONING_EFFORTS
        and not session_model_state.effort_flag_present(combined)
    ):
        flags.extend(["--reasoning-effort", effort_val])
        combined = [*passthrough, *flags]

    fusion_val = session_model_state._clean(settings.get("fusionTier"))
    if (
        fusion_val in session_model_state.VALID_FUSION_TIERS
        and session_model_state.fusion_tier_allowed(effective_model, combined)
    ):
        flags.extend(["--fusion-tier", fusion_val])
        combined = [*passthrough, *flags]

    context_val = session_model_state._clean(settings.get("contextTier"))
    if (
        context_val in session_model_state.VALID_CONTEXT_TIERS
        and not _flag_already_present(combined, "--context")
    ):
        flags.extend(["--context", context_val])

    return flags


def non_json_bridge_interface(
    config: cfg.Config,
    args: argparse.Namespace,
    profile: cfg.CopilotProfile | None,
) -> tracking.WorktreeInterface:
    """Derive stored interface from the same assembled options as ``_build_launch_cmd``."""
    from .process_launcher import native_option_tokens

    recovery = bool(getattr(args, "recovery", False))
    repo = config.default_repo
    plat_key = config.platform if config.platform != "wsl" else "linux"
    launch_map = repo.launch_recovery if recovery else repo.launch
    prefix = list(launch_map.get(plat_key, ())) or ["copilot"]
    copilot_args = list(getattr(args, "copilot_args", None) or ())
    profile_args = list(profile.copilot_args) if profile and profile.copilot_args else []
    assembled = [*prefix, *copilot_args, *profile_args]
    return "acp" if "--acp" in native_option_tokens(assembled, passthrough_start=len(prefix)) else "cli"


def normalize_bash_forwarding(command: list[str], passthrough_start: int) -> list[str]:
    """Ensure recognized Bash ``-c`` Copilot templates forward arguments after ``$0``."""
    from pathlib import PureWindowsPath

    from .native_arguments import bash_command_index

    if not command or PureWindowsPath(command[0]).stem.casefold() != "bash":
        return list(command)
    script_index = cast(int | None, cast(Any, bash_command_index)(command, limit=passthrough_start))
    if script_index is None or script_index >= passthrough_start:
        return list(command)
    script = command[script_index].strip()
    if script not in {"copilot", "exec copilot", 'copilot "$@"', 'exec copilot "$@"'}:
        return list(command)
    normalized = (
        [*command[:script_index], 'exec copilot "$@"', *command[script_index + 1:]]
        if script in {"copilot", "exec copilot"}
        else list(command)
    )
    if passthrough_start == script_index + 1:
        normalized = [*normalized[:passthrough_start], "copilot", *normalized[passthrough_start:]]
    return normalized
