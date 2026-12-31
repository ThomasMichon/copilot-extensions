#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == "--recovery" ]]; then
    shift
fi
if [[ "${1:-}" == "--" ]]; then
    shift
fi
if [[ $# -eq 0 ]]; then
    printf '%s\n' 'ERROR: launch-command.sh requires a command.' >&2
    exit 2
fi

_aw_uses_default_setup=""
if [[ "${1##*/}" == "bash" ]] &&
    [[ "${2:-}" != "" ]] &&
    [[ "${2##*/}" == "default-setup.sh" ]]; then
    _aw_uses_default_setup=1
fi
if [[ -z "$_aw_uses_default_setup" ]]; then
    # Stage 3 (copilot_invoked): the config-driven launch-template and legacy
    # tools/setup/setup.sh paths never reach default-setup.sh's own precise
    # exec-point emitter, so this wrapper -- the one seam EVERY resolved
    # command passes through -- emits a coarser "attempted" mark for them
    # instead (best-effort/detached; distinct from the confirmed event
    # default-setup.sh emits for its own path). Honor a contextual/cell
    # launch's validated runtime root before the legacy $HOME fallback (same
    # precedence as default-setup.sh and launch-session.sh itself).
    _aw_rt_root="${AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT:-${AGENT_RT_ROOT:-}}"
    if [[ -z "$_aw_rt_root" ]]; then
        _aw_sel="$HOME/.copilot-extensions/install-footprint"
        _aw_rt_root="$HOME/.agent-worktrees" # footprint-path: allow legacy-default-root
        if [[ "${AGENT_RT_FOLLOW:-}" != 0 && -f "$_aw_sel" && ! -L "$_aw_sel" ]]; then
            _aw_fp_line=""
            _aw_fp_extra=""
            if { { IFS= read -r -n 16 _aw_fp_line || [[ -n "$_aw_fp_line" ]]; } &&
                 ! IFS= read -r -n 1 _aw_fp_extra && [[ -z "$_aw_fp_extra" ]]; } < "$_aw_sel" 2>/dev/null; then
                if [[ "$_aw_fp_line" == "new" || "$_aw_fp_line" == $'new\r' ]]; then
                    _aw_rt_root="$HOME/.copilot-extensions/apps/agent-worktrees"
                fi
            fi
        fi
    fi
    _aw_resolve="$_aw_rt_root/bin/resolve-runtime.sh"
    if [[ -f "$_aw_resolve" ]]; then
        _aw_prev_rt="${AGENT_RT_ROOT-}"
        _aw_had_rt="${AGENT_RT_ROOT+1}"
        AGENT_RT_ROOT="$_aw_rt_root"
        # shellcheck disable=SC1090
        . "$_aw_resolve"
        if [[ -n "$_aw_had_rt" ]]; then AGENT_RT_ROOT="$_aw_prev_rt"; else unset AGENT_RT_ROOT; fi
        if [[ -x "${AW_PY:-}" ]]; then
            _aw_wt="$(PYTHONPATH="" "$AW_PY" -I -m agent_worktrees get worktree-id 2>/dev/null || true)"
            if [[ -n "$_aw_wt" ]]; then
                ( PYTHONPATH="" "$AW_PY" -I -m agent_worktrees activity-log \
                    copilot_invocation_attempted --worktree-id "$_aw_wt" \
                    --source launcher >/dev/null 2>&1 & ) || true
            fi
        fi
    fi
fi
unset _aw_uses_default_setup
for _aw_retired_var in "${!AGENT_WORKTREES_IDENTITY_VAULT_@}"; do
    unset "$_aw_retired_var"
done
unset _aw_retired_var

exec "$@"
