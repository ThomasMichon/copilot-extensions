#!/usr/bin/env bash
# agent-worktrees:launch-seed-boundary-v1
# agent-worktrees:launch-attempt-boundary-v1
# agent-worktrees:native-setup-owner-v1
# Default / normalized session setup script for repos.
#
# Used by agent-worktrees as the normalized launcher. Prepends any
# repo-provided session PATH directories, runs an optional repo setup hook
# (vault / MCP; context passed by argument, not ambient env), displays a brief
# welcome banner, and launches the Copilot CLI.
#
# A repo opts into this normalized flow by declaring a setup_hook in its
# .agent-worktrees/config.yaml. When absent, this script is still used as the
# fallback launcher for repos without their own tools/setup/setup.sh.
#
# The launcher (launch-session.sh) sets the working directory before calling
# this script. Context (project) resolves from CWD, git-like -- no ambient
# Project identity is resolved from the worktree path.

set -euo pipefail

MACHINE="${HOSTNAME:-$(hostname)}"
RECOVERY=false
SETUP_HOOK=""
SESSION_PATH=""
ENV_SCRIPT=""
COPILOT_PATH_OVERRIDE=""
EXECUTION_DIRECTORY=""
CONFIG_ROOT=""
RUNTIME_PYTHON=""
LAUNCH_SEED_RECORD=""
LAUNCH_SEED_ID=""
LAUNCH_SEED_RUNTIME_PYTHON=""
LAUNCH_SEED_PREPARATION=""
LAUNCH_SEED_NATIVE_ROOT=""
LAUNCH_SEED_PRESERVE_ID=""
LAUNCH_NATIVE_RESUME_SESSION=""
LAUNCH_ATTEMPT_ID=""
LAUNCH_RESOLUTION_ID=""
LAUNCH_PARENT_ID=""
# Bash 3.2 needs guarded expansion of empty arrays under nounset.
COPILOT_ARGS=()
native_value_option() {
    case "$1" in
        -C|-i|--interactive|-p|--prompt|--model|--reasoning-effort|\
        --fusion-tier|--context|--auto-tier|--agent|-n|--name|--session-id|\
        --log-dir|--extension-sdk-path|--log-level|--stream|--output-format|\
        --add-dir|--attachment|--disable-mcp-server|--add-github-mcp-toolset|\
        --add-github-mcp-tool|--plugin-dir|--additional-mcp-config|--mcp-github-auth|\
        --max-autopilot-continues|--mode|--environment-host|--environment-compute-id|\
        --dynamic-retrieval|--enable-mcp-server|--max-ai-credits|--usage-output-file)
            return 0 ;;
    esac
    return 1
}
while [[ $# -gt 0 ]]; do
    if native_value_option "$1"; then
        if [[ $# -lt 2 ]]; then
            printf 'Native Copilot option %s requires a value\n' "$1" >&2
            exit 2
        fi
        COPILOT_ARGS+=("$1" "$2")
        shift 2
        continue
    fi
    case "$1" in
        --)             COPILOT_ARGS+=("$@"); break ;;
        --machine)      MACHINE="$2"; shift 2 ;;
        --recovery)     RECOVERY=true; shift ;;
        --setup-hook)   SETUP_HOOK="$2"; shift 2 ;;
        --session-path) SESSION_PATH="$2"; shift 2 ;;
        --env-script)   ENV_SCRIPT="$2"; shift 2 ;;
        --copilot-path) COPILOT_PATH_OVERRIDE="$2"; shift 2 ;;
        --execution-directory) EXECUTION_DIRECTORY="$2"; shift 2 ;;
        --config-root)  CONFIG_ROOT="$2"; shift 2 ;;
        --runtime-python) RUNTIME_PYTHON="$2"; shift 2 ;;
        --launch-seed-record) LAUNCH_SEED_RECORD="$2"; shift 2 ;;
        --launch-seed-id) LAUNCH_SEED_ID="$2"; shift 2 ;;
        --launch-seed-runtime-python) LAUNCH_SEED_RUNTIME_PYTHON="$2"; shift 2 ;;
        --launch-seed-preparation) LAUNCH_SEED_PREPARATION="$2"; shift 2 ;;
        --launch-seed-native-root) LAUNCH_SEED_NATIVE_ROOT="$2"; shift 2 ;;
        --launch-seed-preserve-id) LAUNCH_SEED_PRESERVE_ID="$2"; shift 2 ;;
        --launch-native-resume-session) LAUNCH_NATIVE_RESUME_SESSION="$2"; shift 2 ;;
        --launch-attempt-id) LAUNCH_ATTEMPT_ID="$2"; shift 2 ;;
        --launch-resolution-id) LAUNCH_RESOLUTION_ID="$2"; shift 2 ;;
        --launch-parent-id) LAUNCH_PARENT_ID="$2"; shift 2 ;;
        *)              COPILOT_ARGS+=("$1"); shift ;;
    esac
done
if [[ -n "$EXECUTION_DIRECTORY" ]]; then
    COPILOT_ARGS=(-C "$EXECUTION_DIRECTORY" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"})
fi

# In --stdio (ACP) mode, stdout is the JSON-RPC channel; keep all human-facing
# output (banner, hook output) off it. `say` and the hook redirect to stderr.
STDIO=false
for _a in "${COPILOT_ARGS[@]:-}"; do
    [[ "$_a" == "--stdio" ]] && STDIO=true
done
say() { if $STDIO; then echo "$@" >&2; else echo "$@"; fi; }

if [[ -n "$LAUNCH_SEED_PREPARATION" ]]; then
    if [[ -n "$ENV_SCRIPT" ]]; then
        printf 'Native POSIX setup cannot own env_script; no backend started.\n' >&2
        exit 3
    fi
    if [[ -n "${BASH_ENV:-}" ]]; then
        printf 'Native POSIX setup cannot own BASH_ENV; no backend started.\n' >&2
        exit 3
    fi
    . "${BASH_SOURCE[0]%/*}/native-seed-setup.sh"
    aw_native_setup_begin "$BASH" "${BASH_SOURCE[0]}" || exit 3
fi

# -- Runtime --------------------------------------------------------------
# Contextual/cell launches validate and export their runtime root as
# AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT (bin/launch-session.sh); honor it before
# the legacy $HOME/.agent-worktrees fallback so a contextual install's own
# resolve-runtime.sh (and RUNTIME_PYTHON derived from it) is used, not a
# possibly-nonexistent legacy path.
_aw_launch_root="${AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT:-${AGENT_RT_ROOT:-}}"
if [[ -z "$_aw_launch_root" ]]; then
    _aw_launch_root="$HOME/.agent-worktrees" # footprint-path: allow legacy-default-root
    _aw_ds_sel="$HOME/.copilot-extensions/install-footprint"
    if [[ -f "$_aw_ds_sel" && ! -L "$_aw_ds_sel" ]]; then
        if printf 'new' | cmp -s - "$_aw_ds_sel" 2>/dev/null \
            || printf 'new\n' | cmp -s - "$_aw_ds_sel" 2>/dev/null \
            || printf 'new\r\n' | cmp -s - "$_aw_ds_sel" 2>/dev/null; then
            _aw_launch_root="$HOME/.copilot-extensions/apps/agent-worktrees"
        fi
    fi
fi
_awresolve="$_aw_launch_root/bin/resolve-runtime.sh"
if [[ -n "${AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT:-}" && -z "$RUNTIME_PYTHON" ]]; then
    AW_PY=""
fi
if [[ -f "$_awresolve" ]]; then
    _aw_saved_root_set="${AGENT_RT_ROOT+x}"
    _aw_saved_root="${AGENT_RT_ROOT-}"
    AGENT_RT_ROOT="$_aw_launch_root"
    . "$_awresolve"
    if [[ -n "$_aw_saved_root_set" ]]; then AGENT_RT_ROOT="$_aw_saved_root"; else unset AGENT_RT_ROOT; fi
    unset _aw_saved_root_set _aw_saved_root
fi
_AW_PY="${RUNTIME_PYTHON:-${AW_PY:-}}"

# -- Guarded setup configuration root ------------------------------------
# setup_hook is the supported cooperative writer boundary. Resolve its
# machine-local root, or validate an explicit caller-supplied root, before the
# hook gets a chance to execute.
if [[ -n "$SETUP_HOOK" && "$RECOVERY" != true ]]; then
    if [[ -n "$_AW_PY" && "$_AW_PY" != */* ]]; then
        _resolved_aw_py="$(command -v -- "$_AW_PY" 2>/dev/null || true)"
        [[ -n "$_resolved_aw_py" ]] && _AW_PY="$_resolved_aw_py"
    fi
    if [[ -z "$_AW_PY" || ! -x "$_AW_PY" ]]; then
        echo "ERROR: agent-worktrees runtime is unavailable; cannot validate the setup config root." >&2
        exit 3
    fi
    _config_root_args=(-m agent_worktrees config-root)
    if [[ -n "$CONFIG_ROOT" ]]; then
        _config_root_args+=(--destination "$CONFIG_ROOT")
    fi
    set +e
    _guarded_config_root="$(PYTHONPATH="" "$_AW_PY" -I "${_config_root_args[@]}")"
    _config_root_rc=$?
    set -e
    if [[ $_config_root_rc -ne 0 ]]; then
        exit "$_config_root_rc"
    fi
    if [[ -z "$_guarded_config_root" ]]; then
        echo "ERROR: agent-worktrees returned an empty setup config root." >&2
        exit 3
    fi
fi

# -- Session PATH prepend (generic; repo-provided dirs) -------------------
if [[ -n "$SESSION_PATH" ]]; then
    export PATH="${SESSION_PATH}:${PATH}"
fi

for _aw_retired_var in "${!AGENT_WORKTREES_IDENTITY_VAULT_@}"; do
    unset "$_aw_retired_var"
done
unset _aw_retired_var

# -- Enlistment env priming (repo env_script) -----------------------------
# Source the repo's env-priming script so the vars it exports reach the Copilot
# exec below (UNLIKE the setup hook, which runs as a child and loses its env).
# `set -a` auto-exports; the script's own stdout is redirected to stderr to keep
# the ACP channel clean. Runs even in recovery -- the build env is always needed.
if [[ -n "$ENV_SCRIPT" ]]; then
    if [[ -f "$ENV_SCRIPT" ]]; then
        say "  Env:      $ENV_SCRIPT"
        set -a
        # shellcheck disable=SC1090
        . "$ENV_SCRIPT" >/dev/null 2>&1 || echo "  WARN: env_script exited non-zero; continuing." >&2
        set +a
    else
        echo "  WARN: env_script not found: $ENV_SCRIPT" >&2
    fi
fi

# -- Environment ----------------------------------------------------------
# Resolve the project from CWD (git-like); fall back to the directory name if
# the CLI is unavailable (e.g. recovery mode).
PROJECT=""
if [[ -x "$_AW_PY" ]]; then
    PROJECT="$(PYTHONPATH="" "$_AW_PY" -m agent_worktrees get project 2>/dev/null || true)"
fi
[[ -z "$PROJECT" ]] && PROJECT="${PWD##*/}"
export WORKTREE_MACHINE="$MACHINE"

for _aw_retired_var in "${!AGENT_WORKTREES_IDENTITY_VAULT_@}"; do
    unset "$_aw_retired_var"
done
unset _aw_retired_var

# -- Repo setup hook (vault / MCP; repo-specific) -------------------------
# Runs before launch, context passed by argument. Skipped in recovery so a
# broken hook can never lock the operator out of a recovery session. A
# non-zero exit warns but does not abort the launch.
if [[ -n "$SETUP_HOOK" && "$RECOVERY" != true ]]; then
    export AGENT_WORKTREES_CONFIG_ROOT="$_guarded_config_root"
    if [[ -f "$SETUP_HOOK" ]]; then
        say "  Setup:    $SETUP_HOOK"
        if $STDIO; then
            # Keep the hook's stdout off the ACP channel.
            if ! "$BASH" "$SETUP_HOOK" --machine "$MACHINE" >&2; then
                echo "  WARN: setup hook exited non-zero; continuing to launch." >&2
            fi
        elif ! "$BASH" "$SETUP_HOOK" --machine "$MACHINE"; then
            echo "  WARN: setup hook exited non-zero; continuing to launch." >&2
        fi
    else
        echo "  WARN: setup hook not found: $SETUP_HOOK" >&2
    fi
fi

# -- Welcome banner -------------------------------------------------------
BRANCH="(detached)"
DIRTY=""
if command -v git &>/dev/null; then
    BRANCH=$(git branch --show-current 2>/dev/null || echo "(detached)")
    # Guard against set -e: outside a git repo (e.g. Bare resume launches
    # Copilot in ~/), `git status` exits 128 and would otherwise abort launch.
    DIRTY=$(git status --porcelain 2>/dev/null || true)
fi
STATUS="clean"
[[ -n "$DIRTY" ]] && STATUS="dirty"

say ""
say "  Project:  $PROJECT"
say "  Branch:   $BRANCH ($STATUS)"
say "  Machine:  $MACHINE"
say "  Path:     $PWD"
say ""

# Stage 3 (copilot_invoked): this is the true final resolution/exec point --
# fired right before each `exec` below so a setup failure earlier never
# reports a false "Copilot invoked". Best-effort and detached, like the
# launcher's own activity_log helper.
_log_copilot_invoked() {
    [[ -x "$_AW_PY" ]] || return 0
    local wt
    wt="$(PYTHONPATH="" "$_AW_PY" -I -m agent_worktrees get worktree-id 2>/dev/null || true)"
    [[ -n "$wt" ]] || return 0
    ( PYTHONPATH="" "$_AW_PY" -I -m agent_worktrees activity-log copilot_invoked \
        --worktree-id "$wt" --source launcher >/dev/null 2>&1 & ) || true
}

# -- Launch Copilot -------------------------------------------------------
_exec_copilot_backend() {
    if [[ -n "$LAUNCH_SEED_PREPARATION" ]]; then
        case $- in *x*) set +x ;; esac
        set +a
        local code=0
        aw_native_setup_backend "$@" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"} || code=$?
        exit "$code"
    fi
    if [[ -n "$LAUNCH_SEED_RECORD" ]]; then
        if [[ -z "$LAUNCH_SEED_RUNTIME_PYTHON" || ! -x "$LAUNCH_SEED_RUNTIME_PYTHON" ]]; then
            echo 'ERROR: Launch-seed runtime is unavailable; the prompt remains staged.' >&2
            exit 3
        fi
        local attempt_args=()
        if [[ -n "$LAUNCH_ATTEMPT_ID$LAUNCH_RESOLUTION_ID$LAUNCH_PARENT_ID" ]]; then
            if [[ -z "$LAUNCH_ATTEMPT_ID" || -z "$LAUNCH_RESOLUTION_ID" ]]; then
                printf 'Launch-attempt correlation is incomplete; no backend started.\n' >&2
                return 3
            fi
            attempt_args=(--launch-attempt-id "$LAUNCH_ATTEMPT_ID" --launch-resolution-id "$LAUNCH_RESOLUTION_ID")
            if [[ -n "$LAUNCH_PARENT_ID" ]]; then
                attempt_args+=(--launch-parent-id "$LAUNCH_PARENT_ID")
            fi
        fi
        exec "$LAUNCH_SEED_RUNTIME_PYTHON" -I -m agent_worktrees.launch_seed_exec \
            --invoke --record "$LAUNCH_SEED_RECORD" --seed-id "$LAUNCH_SEED_ID" \
            ${attempt_args[@]+"${attempt_args[@]}"} -- "$@" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"}
    fi
    if [[ $# -eq 1 && -n "$_AW_PY${AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT:-}" &&
          ( "${1##*/}" == copilot || "${1##*/}" == copilot.exe ) ]]; then
        if [[ -z "$_AW_PY" || ! -x "$_AW_PY" ]]; then
            printf 'Normalized Copilot runtime is unavailable; no backend started.\n' >&2
            exit 3
        fi
        exec "$_AW_PY" -I -m agent_worktrees.normalized_backend -- "$@" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"}
    fi
    exec "$@" ${COPILOT_ARGS[@]+"${COPILOT_ARGS[@]}"}
}

_native_user_copilot() {
    local release=""
    if [[ -r /proc/sys/kernel/osrelease ]]; then
        IFS= read -r release </proc/sys/kernel/osrelease || return 1
    fi
    [[ -n "${WSL_DISTRO_NAME:-}" || "$release" == *[Mm]icrosoft* ]] \
        && [[ -f "$HOME/.local/bin/copilot" && -x "$HOME/.local/bin/copilot" ]]
}

if [[ -n "$COPILOT_PATH_OVERRIDE" ]]; then
    if command -v "$COPILOT_PATH_OVERRIDE" &>/dev/null; then
        _log_copilot_invoked
        _exec_copilot_backend "$COPILOT_PATH_OVERRIDE"
    else
        echo "ERROR: Configured Copilot executable not found: $COPILOT_PATH_OVERRIDE" >&2
        exit 1
    fi
elif _native_user_copilot; then
    _log_copilot_invoked
    _exec_copilot_backend "$HOME/.local/bin/copilot"
elif command -v copilot &>/dev/null; then
    _log_copilot_invoked
    _exec_copilot_backend copilot
elif command -v gh &>/dev/null; then
    _log_copilot_invoked
    _exec_copilot_backend gh copilot
else
    echo "ERROR: Neither copilot nor gh found on PATH." >&2
    exit 1
fi
