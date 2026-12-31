#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# Terminal-agnostic remote SSH attachment wrapper (zero Python held open).
# Registers a live attachment lease in local status-monitor before running ssh
# and releases it in an EXIT trap so detach/exit leaves no stale pane label.
# ---------------------------------------------------------------------------
_aw_run_remote_with_lease() {
    local wt_id="" origin_env_id="" machine="" env_label="" tab_title=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --) shift; break ;;
            --worktree-id)   wt_id="${2:-}"; shift 2 ;;
            --origin-env-id) origin_env_id="${2:-}"; shift 2 ;;
            --machine)       machine="${2:-}"; shift 2 ;;
            --env)           env_label="${2:-}"; shift 2 ;;
            --tab-title)     tab_title="${2:-}"; shift 2 ;;
            *) shift ;;
        esac
    done
    if [[ $# -eq 0 ]]; then
        printf 'error: --remote-attach requires a command after --\n' >&2
        return 2
    fi
    local att_id=""
    if [[ -n "$wt_id" ]] && command -v agent-worktrees >/dev/null 2>&1; then
        local candidate_id
        if [[ -r /proc/sys/kernel/random/uuid ]]; then
            candidate_id="att-$(tr -d '-' < /proc/sys/kernel/random/uuid | cut -c1-16)"
        else
            candidate_id="att-$(printf '%x-%x' "$(date +%s 2>/dev/null || echo 0)" "$$")"
        fi
        local reg_args=(
            terminal --timeout 1.5 attach-register
            --worktree-id "$wt_id"
            --wrapper-pid "$$"
            --attachment-id "$candidate_id"
            --json
        )
        [[ -n "$origin_env_id" ]] && reg_args+=(--origin-env-id "$origin_env_id")
        [[ -n "$machine" ]]       && reg_args+=(--machine "$machine")
        [[ -n "$env_label" ]]     && reg_args+=(--env "$env_label")
        [[ -n "$tab_title" ]]     && reg_args+=(--tab-title "$tab_title")
        att_id="$candidate_id"
        agent-worktrees "${reg_args[@]}" >/dev/null 2>&1 || true
    fi
    _AW_ACTIVE_REMOTE_ATT_ID="$att_id"
    _aw_release_remote_lease() {
        if [[ -n "${_AW_ACTIVE_REMOTE_ATT_ID:-}" ]] && command -v agent-worktrees >/dev/null 2>&1; then
            agent-worktrees terminal --timeout 1.5 attach-release \
                --attachment-id "$_AW_ACTIVE_REMOTE_ATT_ID" --json >/dev/null 2>&1 || true
            _AW_ACTIVE_REMOTE_ATT_ID=""
        fi
    }
    trap _aw_release_remote_lease EXIT
    local rc=0
    "$@" || rc=$?
    _aw_release_remote_lease
    trap - EXIT
    return "$rc"
}

if [[ "${1:-}" == "--remote-attach" ]]; then
    shift
    _aw_run_remote_with_lease "$@"
    exit $?
fi

_MANAGER_POLICY_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || _MANAGER_POLICY_DIR=""

# ---------------------------------------------------------------------------
# Setup log — per-launch log file with PID disambiguation
# ---------------------------------------------------------------------------
_SETUP_LOG_DIR="${TMPDIR:-/tmp}/worktree-setup-logs"
SETUP_LOG="${WORKTREE_SETUP_LOG:-$_SETUP_LOG_DIR/setup-$$.log}"
unset WORKTREE_SETUP_LOG
_LAUNCH_ADMITTED=0
_LAUNCH_POLICY_PATH=""
_PENDING_SETUP_LOGS=()
_PENDING_LAUNCH_EVENTS=()

# ---------------------------------------------------------------------------
# Launch-flow correlation id -- minted once per launcher run and threaded
# through the whole flow (activity marks, the mux server env, and thus the
# in-pane session hooks) so one launch is reconstructable via
# `agent-worktrees activity --launch-id`. Best-effort, dependency-free.
# ---------------------------------------------------------------------------
if [[ -r /proc/sys/kernel/random/uuid ]]; then
    LAUNCH_ID="$(tr -d '-' < /proc/sys/kernel/random/uuid | cut -c1-12)"
else
    LAUNCH_ID="$(printf '%08x%x' "$(date +%s 2>/dev/null || echo 0)" "$$")"
fi
export WORKTREE_LAUNCH_ID="$LAUNCH_ID"

setup_log() {
    local level="$1" msg="$2"
    if [[ "$_LAUNCH_ADMITTED" != 1 ]]; then
        _PENDING_SETUP_LOGS+=("$level" "$msg")
        return 0
    fi
    if [[ -n "${_SETUP_PROGRESS_DIR:-}" || "${_SETUP_PROGRESS_FAILED:-}" == 1 ]]; then
        _setup_progress_emit log "$level" "$msg" || _setup_progress_unavailable "$level" "$msg" 0
        return 0
    fi
    _setup_progress_unavailable "$level" "$msg" 0
}

_setup_progress_unavailable() {
    local level="$1" msg="$2" echo_line="$3" state=running line stamp
    stamp="$(date -u '+%H:%M:%SZ' 2>/dev/null)" || stamp="time unavailable"
    case "$level" in WARN) state=warning ;; ERROR) state=failed ;; esac
    while IFS= read -r line; do
        line="[$stamp] launch $state $line [elapsed unavailable]"
        printf '%s\n' "$line" >> "$SETUP_LOG" 2>/dev/null || true
        [[ "$echo_line" == 1 && "${_SHOW_LAUNCH_STATUS:-}" == 1 ]] && printf '%s\n' "$line" >&2 || true
    done <<< "$msg"
}

_setup_progress_emit() {
    if [[ "${_SETUP_PROGRESS_FAILED:-}" != 1 ]] && kill -0 "$_SETUP_PROGRESS_PID" 2>/dev/null \
        && printf '%s\0%s\0%s\0' "$1" "$2" "$3" >> "$_SETUP_PROGRESS_DIR/events"; then
        return 0
    fi
    if [[ "${_SETUP_PROGRESS_FAILED:-}" != 1 ]]; then
        printf 'WARNING: launch progress formatter unavailable; timing is unavailable (diagnostics: %s).\n' "$_SETUP_PROGRESS_DIR" >&2
    fi
    _SETUP_PROGRESS_FAILED=1
    return 1
}

_setup_progress_wait() {
    local expected="$1" attempt seen
    for (( attempt=0; attempt<500; attempt++ )); do
        kill -0 "$_SETUP_PROGRESS_PID" 2>/dev/null || return 1
        if [[ -f "$_SETUP_PROGRESS_DIR/ready" ]]; then
            IFS= read -r seen < "$_SETUP_PROGRESS_DIR/ready" || seen=""
            [[ "$seen" == "$expected" ]] && return 0
        fi
        sleep 0.01
    done
    return 1
}

_setup_progress_job() {
    local job pid remainder
    _SETUP_PROGRESS_FOUND_JOB=""
    while read -r job pid remainder; do
        [[ "$pid" == "$_SETUP_PROGRESS_PID" ]] || continue
        [[ "$remainder" == *"-m update_telemetry.shell"* ]] || continue
        job="${job#\[}"
        job="${job%%\]*}"
        [[ -z "${_SETUP_PROGRESS_JOB:-}" || "$job" == "$_SETUP_PROGRESS_JOB" ]] || continue
        _SETUP_PROGRESS_FOUND_JOB="$job"
        return 0
    done < <(jobs -l -r; jobs -l -s)
    return 1
}

_setup_progress_signal() {
    [[ -n "${_SETUP_PROGRESS_JOB:-}" ]] || return 1
    _setup_progress_job || return 1
    # Resolve the shell's still-owned job, never signal a cached numeric PID.
    kill "-$1" -- "%$_SETUP_PROGRESS_FOUND_JOB" 2>/dev/null
}

_start_setup_progress() {
    [[ "$_LAUNCH_ADMITTED" == 1 ]] || return 3
    if ! _SETUP_PROGRESS_DIR="$(mktemp -d "$_SETUP_LOG_DIR/progress-$$-XXXXXXXX")"; then
        printf 'WARNING: could not create private launch progress spool; native timing remains unavailable.\n' >&2
        _SETUP_PROGRESS_FAILED=1
        return 0
    fi
    if ! : > "$_SETUP_PROGRESS_DIR/events"; then
        printf 'WARNING: could not initialize launch progress spool; timing is unavailable.\n' >&2
        _SETUP_PROGRESS_FAILED=1
        return 0
    fi
    "$PYTHON" -m update_telemetry.shell \
        --events "$_SETUP_PROGRESS_DIR/events" --ready "$_SETUP_PROGRESS_DIR/ready" \
        --log "$SETUP_LOG" --parent "$$" --interactive "$_SHOW_LAUNCH_STATUS" \
        </dev/null >/dev/null &
    _SETUP_PROGRESS_PID=$!
    _setup_progress_job || true
    _SETUP_PROGRESS_JOB="$_SETUP_PROGRESS_FOUND_JOB"
    if ! _setup_progress_wait 0; then
        printf 'WARNING: launch progress formatter did not become ready; timing is unavailable.\n' >&2
        _SETUP_PROGRESS_FAILED=1
    fi
}

_setup_progress_begin() {
    _SETUP_PROGRESS_SEQUENCE=$((_SETUP_PROGRESS_SEQUENCE + 1))
    if ! _setup_progress_emit begin "$_SETUP_PROGRESS_SEQUENCE" "$1" \
        || ! _setup_progress_wait "$_SETUP_PROGRESS_SEQUENCE"; then
        _SETUP_PROGRESS_FAILED=1
        _setup_progress_unavailable WARN "$1 starting; timing unavailable" 1
    fi
}

_setup_progress_end() {
    _setup_progress_emit end "$1" "$2" || _setup_progress_unavailable WARN "$2; duration unavailable" 1
}

_stop_setup_progress() {
    [[ -n "$_SETUP_PROGRESS_DIR" ]] || return 0
    _setup_progress_emit finish "" "" || true
    local attempt completed=""
    for (( attempt=0; attempt<500; attempt++ )); do
        _setup_progress_job || break
        [[ "$_SETUP_PROGRESS_FAILED" == 1 ]] && break
        sleep 0.01
    done
    if _setup_progress_job; then
        _setup_progress_signal TERM || true
        _SETUP_PROGRESS_FAILED=1
        for (( attempt=0; attempt<100; attempt++ )); do
            _setup_progress_job || break
            sleep 0.01
        done
        if _setup_progress_job; then
            _setup_progress_signal KILL || true
        fi
    fi
    if [[ -f "$_SETUP_PROGRESS_DIR/ready" ]]; then
        IFS= read -r completed < "$_SETUP_PROGRESS_DIR/ready" || completed=""
    fi
    if [[ "$completed" == finished && "$_SETUP_PROGRESS_FAILED" != 1 ]] && ! _setup_progress_job; then
        rm -f -- "$_SETUP_PROGRESS_DIR/events" "$_SETUP_PROGRESS_DIR/ready"
        rmdir -- "$_SETUP_PROGRESS_DIR"
    else
        printf 'WARNING: launch progress formatter failed; retained private diagnostics at %s.\n' "$_SETUP_PROGRESS_DIR" >&2
    fi
    _SETUP_PROGRESS_DIR=""
}

launch_trace() {
    local event="$1" path="${AGENT_WORKTREES_LAUNCH_TRACE:-}"
    if [[ "$_LAUNCH_ADMITTED" != 1 ]]; then
        _PENDING_LAUNCH_EVENTS+=("$event")
        return 0
    fi
    [[ -n "$path" ]] || return 0
    case "${path,,}" in 0|false|no|off) return 0 ;; esac
    mkdir -p "$(dirname "$path")" 2>/dev/null || true
    printf '%s\n' '{"timestamp":"'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'","event":"'"$event"'","launch_id":"'"${AGENT_WORKTREES_LAUNCH_ID:-}"'","project":"'"${LAUNCH_PROJECT:-}"'"}' >>"$path" 2>/dev/null || true
}

# Launch-status line: always logged, and ALSO echoed to the terminal (stderr,
# to stay clear of any stdout capture / ACP channel) during an interactive
# launch so the operator understands what the otherwise-silent post-Picker /
# pre-mux pause is waiting on -- the staged update join + apply, which can
# block for up to 90s. Gated on _SHOW_LAUNCH_STATUS so machine/direct-dispatch
# and JSON paths stay quiet (they never enable it).
_SHOW_LAUNCH_STATUS=""
setup_status() {
    local level="$1" msg="$2"
    if [[ "$_LAUNCH_ADMITTED" != 1 ]]; then
        setup_log "$level" "$msg"
        return 0
    fi
    if [[ -n "${_SETUP_PROGRESS_DIR:-}" || "${_SETUP_PROGRESS_FAILED:-}" == 1 ]]; then
        _setup_progress_emit status "$level" "$msg" || _setup_progress_unavailable "$level" "$msg" 1
        return 0
    fi
    _setup_progress_unavailable "$level" "$msg" 1
}


# Write header only after target admission; early diagnostics stay in memory.
initialize_launch_diagnostics() {
    [[ "$_LAUNCH_ADMITTED" != 1 ]] || return 0
    _LAUNCH_ADMITTED=1
    export WORKTREE_SETUP_LOG="$SETUP_LOG"
    mkdir -p "$_SETUP_LOG_DIR" 2>/dev/null || true
    {
        echo "# Worktree Manager — session launch log"
        echo "# Started: $(date '+%Y-%m-%d %H:%M:%S %z')"
        echo "# PID: $$"
        echo "# Host: $(hostname)"
        echo ""
    } > "$SETUP_LOG" 2>/dev/null || true
    chmod 600 "$SETUP_LOG" 2>/dev/null || true
    # shellcheck disable=SC2012
    ls -t "$_SETUP_LOG_DIR"/setup-*.log 2>/dev/null | tail -n +11 | xargs rm -f 2>/dev/null || true
    local index event
    for ((index=0; index<${#_PENDING_SETUP_LOGS[@]}; index+=2)); do
        setup_log "${_PENDING_SETUP_LOGS[index]}" "${_PENDING_SETUP_LOGS[index+1]}"
    done
    for event in "${_PENDING_LAUNCH_EVENTS[@]+"${_PENDING_LAUNCH_EVENTS[@]}"}"; do
        launch_trace "$event"
    done
    _PENDING_SETUP_LOGS=()
    _PENDING_LAUNCH_EVENTS=()
}

admit_launch_target() {
    local target="$1" operation="${2:-launch}" answer
    if [[ -z "$target" ]]; then
        echo "ERROR: Launch admission requires an absolute execution workspace." >&2
        return 3
    fi
    if ! answer=$("$PYTHON" -m agent_worktrees agent-policy check --path "$target" --operation "$operation" --json); then
        printf '%s\n' "$answer" >&2
        return 3
    fi
    if ! printf '%s' "$answer" | "$PYTHON" -c '
import json,sys
from pathlib import Path
from repository_policy import validate_hosting_result
try:
    if not Path(sys.argv[1]).is_absolute():
        raise ValueError("Launch admission requires an absolute execution workspace")
    validate_hosting_result(json.load(sys.stdin))
except ValueError as exc:
    print(str(exc), file=sys.stderr)
    sys.exit(3)
' "$target"; then
        echo "ERROR: Repository hosting owner returned unusable admission." >&2
        return 3
    fi
    _LAUNCH_POLICY_PATH="$target"
}

admit_refresh_target() {
    local query=(-m agent_worktrees) target
    target=$(printf '%s' "$JSON" | "$PYTHON" -c "import json,sys; d=json.load(sys.stdin); print(d.get('status_path') or d.get('work_dir') or '')")
    if [[ -n "$target" ]]; then
        admit_launch_target "$target" refresh
        return
    fi
    [[ -z "$LAUNCH_PROJECT" ]] || query+=(--project "$LAUNCH_PROJECT")
    query+=(get repo-dir)
    if ! target=$("$PYTHON" "${query[@]}"); then
        echo "ERROR: Cannot resolve the refresh project's execution workspace." >&2
        return 3
    fi
    admit_launch_target "$target" refresh
}

# --recovery: bypass worktree resolution entirely, go straight to setup script
# --project: explicit project identity for CWD-neutral callers
# --: everything after this separator is copilot passthrough args (e.g. --acp --stdio)
LAUNCH_PROJECT=""
RECOVERY_MODE=0
FILTERED_ARGS=()
COPILOT_PASSTHROUGH=()
_SEEN_SEPARATOR=0
while [[ $# -gt 0 ]]; do
    arg="$1"
    shift
    if [[ $_SEEN_SEPARATOR -eq 1 ]]; then
        COPILOT_PASSTHROUGH+=("$arg")
    elif [[ "$arg" == "--" ]]; then
        _SEEN_SEPARATOR=1
    elif [[ "$arg" == "--project" ]]; then
        if [[ -n "$LAUNCH_PROJECT" ]]; then
            setup_log ERROR '--project may be specified only once'
            echo "ERROR: --project may be specified only once." >&2
            exit 2
        fi
        if [[ $# -eq 0 ]]; then
            setup_log ERROR '--project requires a value'
            echo "ERROR: --project requires a value." >&2
            exit 2
        fi
        LAUNCH_PROJECT="$1"
        shift
        if [[ ! "$LAUNCH_PROJECT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
            setup_log ERROR "Invalid --project value: $LAUNCH_PROJECT"
            echo "ERROR: Invalid --project value '$LAUNCH_PROJECT'." >&2
            exit 2
        fi
    elif [[ "$arg" == "--recovery" || "$arg" == "-Recovery" || "$arg" == "recovery" ]]; then
        RECOVERY_MODE=1
        setup_log INFO 'Recovery mode requested via CLI arg'
    else
        FILTERED_ARGS+=("$arg")
    fi
done
set -- "${FILTERED_ARGS[@]+"${FILTERED_ARGS[@]}"}"

setup_log INFO 'launch-session.sh starting'
launch_trace launcher_start
if [[ ${#COPILOT_PASSTHROUGH[@]} -gt 0 ]]; then
    setup_log INFO "Copilot passthrough: ${#COPILOT_PASSTHROUGH[@]} argument(s)"
fi

# Recovery escape hatch resolves from explicit project identity or CWD.
run_recovery() {
    CANDIDATES=()
    if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
          -n "${AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR:-}" ]]; then
        CANDIDATES+=("$AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR")
    fi
    if [[ -n "$LAUNCH_PROJECT" && -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        case "${AGENT_HOME:-}" in /*) _CFG_HOME="$AGENT_HOME" ;; *) _CFG_HOME="$HOME" ;; esac
        CONFIG="$_CFG_HOME/.$LAUNCH_PROJECT/config.yaml"
        if [[ -f "$CONFIG" ]]; then
            CONFIG_ANCHOR=$(sed -nE 's/^[[:space:]]+anchor:[[:space:]]+["'"'"']?([^"'"'"']+)["'"'"']?[[:space:]]*$/\1/p' "$CONFIG" | head -n 1)
            [[ -n "$CONFIG_ANCHOR" ]] && CANDIDATES+=("$CONFIG_ANCHOR")
        fi
    fi
    GIT_ROOT=$(git rev-parse --show-toplevel 2>/dev/null || true)
    [[ -n "$GIT_ROOT" ]] && CANDIDATES+=("$GIT_ROOT")
    CANDIDATES+=("$PWD")
    for ANCHOR in "${CANDIDATES[@]}"; do
        SETUP_SCRIPT="$ANCHOR/tools/setup/setup.sh"
        if [[ -f "$SETUP_SCRIPT" ]]; then
            admit_launch_target "$ANCHOR" recovery || exit 3
            initialize_launch_diagnostics
            RECOVERY_ARGS=(--recovery "$@")
            if [[ ${#COPILOT_PASSTHROUGH[@]} -gt 0 ]]; then
                RECOVERY_ARGS+=("${COPILOT_PASSTHROUGH[@]}")
            fi
            cd "$ANCHOR"
            exec bash "$SETUP_SCRIPT" "${RECOVERY_ARGS[@]}"
        fi
    done
    echo "ERROR: Cannot find a recovery setup script in the project anchor, Git root, or current directory." >&2
    exit 1
}

# Runtime resolution (junction-free, marker-only). Prefer the `current-version`
# marker -> versions/<ver>/bin/python; fall back to the newest slot only -- the
# `.venv` symlink is retired (#1106).
_fallback_follow_selector() {
    local suite="$1" fline="" fextra="" cr
    if [[ ! -e "$suite/install-footprint" && ! -L "$suite/install-footprint" ]]; then
        printf legacy
        return 0
    fi
    [[ -f "$suite/install-footprint" && ! -L "$suite/install-footprint" ]] || return 0
    {
        IFS= read -r fline || [[ -n "$fline" ]] || return 0
        if IFS= read -r fextra || [[ -n "$fextra" ]]; then
            return 0
        fi
    } < "$suite/install-footprint" 2>/dev/null || return 0
    cr="$(printf '\r')"
    case "$fline" in
        new|"new$cr") printf new ;;
        legacy|"legacy$cr") printf legacy ;;
    esac
}

_normalize_posix_path() {
    local p="$1" prefix=""
    case "$p" in
        ///*) ;;
        //*) prefix="//"; p="${p#//}" ;;
    esac
    while [[ "$p" == *//* ]]; do p="${p//\/\//\/}"; done
    p="${prefix}${p}"
    while [[ "$p" != "/" && "$p" != "//" && "$p" == */ ]]; do p="${p%/}"; done
    printf '%s' "$p"
}

case "${AGENT_HOME:-}" in /*) _AGENT_HOME="$(_normalize_posix_path "$AGENT_HOME")" ;; *) _AGENT_HOME="$(_normalize_posix_path "${HOME:-}")" ;; esac
if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
    RUNTIME_DIR="${AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT:-}"
    CONTEXT_ROOT="$(dirname -- "$COPILOT_EXTENSIONS_CONTEXT")"
    [[ "$RUNTIME_DIR" == /* && -d "$RUNTIME_DIR" &&
       "$(cd -P -- "$RUNTIME_DIR" && pwd)" == "$(cd -P -- "$CONTEXT_ROOT" && pwd)" ]] || {
        setup_log ERROR 'Validated cell runtime root is unavailable'
        echo "ERROR: Validated cell runtime root is unavailable." >&2
        exit 1
    }
else
    # Standard cross-plugin resolution: AGENT_RT_ROOT is the marketplace-
    # specific install-folder override every plugin's own resolve-runtime.sh
    # already honors (see below); default here too so this pre-check (which
    # locates resolve-runtime.sh itself) stays consistent with it.
    if [[ -n "${AGENT_RT_ROOT:-}" ]]; then
        RUNTIME_DIR="$AGENT_RT_ROOT"
    else
        if [[ "$(_fallback_follow_selector "$_AGENT_HOME/.copilot-extensions")" == "new" ]]; then
            RUNTIME_DIR="$_AGENT_HOME/.copilot-extensions/apps/agent-worktrees"
        else
            RUNTIME_DIR="$_AGENT_HOME/.agent-worktrees" # footprint-path: allow legacy-fallback
        fi
    fi
fi

_fallback_fence_active() {
    local fdir="$1" fpid="" fexp="" fid="" fextra="" bytes=""
    fence_id=""
    [[ -e "$fdir/fence" || -L "$fdir/fence" ]] || return 0
    fence_id='?'
    if [[ ! -f "$fdir/fence" || -L "$fdir/fence" ]]; then return 0; fi
    bytes=$(LC_ALL=C od -An -v -tu1 -N4097 "$fdir/fence" 2>/dev/null) || return 0
    # These cache variables belong to _fallback_resolve_root in this shell.
    if [[ "$bytes" != "$fence_cached_bytes" ]]; then
        fence_cached_bytes=$bytes
        fence_record=$(printf '%s\n' "$bytes" | LC_ALL=C awk '
            {
                for (i = 1; i <= NF; i++) {
                    b = $i + 0
                    if (++n > 4096 || (b != 9 && b != 10 && b != 13 && (b < 32 || b > 126))) { bad = 1; exit }
                    text = text sprintf("%c", b)
                }
            }
            END {
                if (bad) exit 1
                n = split(text, lines, "\n")
                for (i = 1; i <= n; i++) {
                    $0 = lines[i]
                    gsub(/\r/, " ")
                    if (NF) {
                        if (seen++ || NF != 3) exit 1
                        record = $1 " " $2 " " $3
                    }
                }
                if (seen != 1) exit 1
                print record
            }
        ') || fence_record=""
    fi
    read -r fpid fexp fid fextra <<< "$fence_record"
    case "$fpid" in ''|*[!0-9]*) return 0 ;; esac
    case "$fexp" in ''|*[!0-9]*) return 0 ;; esac
    if ! { [ "$fpid" -gt 0 ] && [ "$fpid" -le 2147483647 ] &&
           [ "$fexp" -le 9223372036854775807 ] && [[ -n "$fid" && -z "$fextra" ]]; } 2>/dev/null; then
        return 0
    fi
    fence_id=""
    [ "$(date +%s 2>/dev/null || echo 0)" -lt "$fexp" ] || return 0
    [[ "${COPILOT_FOOTPRINT_FENCE_OWNER:-}" != "$fid" ]] || return 0
    kill -0 "$fpid" 2>/dev/null || [[ -d "/proc/$fpid" ]] || return 0
    fence_id=$fid
}

_fallback_process_started() {
    local target_pid="$1" pstat="" pstart="-"
    if [[ "$(uname -s 2>/dev/null)" == "Linux" ]]; then
        pstat="$(cat "/proc/$target_pid/stat" 2>/dev/null || true)"
        pstart="$(printf '%s' "${pstat##*) }" | cut -d ' ' -f 20 2>/dev/null || true)"
        case "$pstart" in ''|*[!0-9]*) pstart="-" ;; esac
    fi
    printf '%s' "$pstart"
}

_fallback_resolve_root() {
    local root="$1"
    _FALLBACK_EFFECTIVE_ROOT="$root"
    if [[ "${AGENT_RT_FOLLOW:-}" == "0" || -z "${HOME:-}" ]]; then
        return 0
    fi
    local home_norm suite fdir root_norm side=""
    home_norm="$(_normalize_posix_path "$HOME")"
    root_norm="$(_normalize_posix_path "$root")"
    suite="$home_norm/.copilot-extensions"
    fdir="$suite/footprint-migration"
    case "$root_norm" in
        "$home_norm/.agent-worktrees") side="legacy" ;; # footprint-path: allow legacy-fallback
        "$suite/apps/agent-worktrees") side="new" ;;
    esac
    if [[ -z "$side" || ! -d "$fdir" ]]; then
        return 0
    fi
    local fence_id="" fence_cached_bytes="" fence_record=""
    _fallback_fence_active "$fdir"
    if [[ -n "$fence_id" ]]; then
        local self_pid="${BASHPID:-$$}"
        {
            mkdir -p "$fdir/fence-waiters" &&
            printf '%s %s\n' "$fence_id" "$(_fallback_process_started "$$")" > "$fdir/fence-waiters/$$" &&
            { [[ "$self_pid" == "$$" ]] || printf '%s %s\n' "$fence_id" "$(_fallback_process_started "$self_pid")" > "$fdir/fence-waiters/$self_pid"; }
        } 2>/dev/null || true
        local fence_wait=60
        case "${AGENT_RT_FENCE_WAIT:-}" in
            ''|*[!0-9]*) ;;
            *) (( AGENT_RT_FENCE_WAIT < 60 )) && fence_wait="$AGENT_RT_FENCE_WAIT" ;;
        esac
        local deadline=$(( $(date +%s 2>/dev/null || echo 0) + fence_wait ))
        while [[ -n "$fence_id" ]] && (( $(date +%s 2>/dev/null || echo 0) < deadline )); do
            sleep 0.25 2>/dev/null || sleep 1
            _fallback_fence_active "$fdir"
        done
        rm -f "$fdir/fence-waiters/$$" 2>/dev/null || true
        [[ "$self_pid" == "$$" ]] || rm -f "$fdir/fence-waiters/$self_pid" 2>/dev/null || true
        if [[ -n "$fence_id" ]]; then
            if [[ "$fence_id" == '?' ]]; then
                printf '%s\n' "footprint migration write fence is unreadable or invalid; inspect with 'worktree-manager footprint migrate --status'" >&2
            else
                printf '%s\n' "footprint migration $fence_id is copying state; retry shortly" >&2
            fi
            return 1
        fi
    fi
    if [[ ! -x "$fdir" || -e "$fdir/reconciliation-hold" || -L "$fdir/reconciliation-hold" ]]; then
        printf '%s\n' "footprint migration reconciliation holds writers until the pending exchange is settled" >&2
        return 1
    fi
    local fsel
    fsel="$(_fallback_follow_selector "$suite")"
    if [[ -z "$fsel" && -e "$fdir/recovery" ]]; then
        local rid=""
        { read -r rid; } < "$fdir/recovery" 2>/dev/null || true
        rid="$(printf '%s' "$rid" | tr -d ' \t\r')"
        [[ -n "$rid" ]] || rid="?"
        printf '%s\n' "footprint migration $rid left the install-footprint selector unreadable; repair it before retrying" >&2
        return 1
    fi
    if [[ -n "$fsel" ]] && grep -q '^  "schema": "copilot-extensions.footprint-follow",$' "$fdir/selected.json" 2>/dev/null; then
        if [[ "$fsel" == "new" && "$side" == "legacy" ]]; then
            _FALLBACK_EFFECTIVE_ROOT="$suite/apps/agent-worktrees"
        elif [[ "$fsel" == "legacy" && "$side" == "new" ]]; then
            _FALLBACK_EFFECTIVE_ROOT="$home_norm/.agent-worktrees" # footprint-path: allow legacy-fallback
        fi
    fi
    return 0
}

_resolve_direct_slot_python() {
    local root="$1" effective_root selector_name ver slot env_dir sub candidate marker_path
    _FALLBACK_EFFECTIVE_ROOT=""
    _fallback_resolve_root "$root" || return 1
    effective_root="$_FALLBACK_EFFECTIVE_ROOT"
    for selector_name in current-version last-known-good; do
        [[ -f "$effective_root/$selector_name" && ! -L "$effective_root/$selector_name" ]] || continue
        ver="$(tr -d ' \t\r\n' < "$effective_root/$selector_name" 2>/dev/null || true)"
        [[ "$ver" =~ ^[0-9][0-9A-Za-z._+-]*$ ]] || continue
        slot="$effective_root/versions/$ver"
        [[ -d "$slot" && ! -L "$slot" ]] || continue
        [[ ! -L "$slot/.venv" ]] || continue
        marker_path="$slot/.install-complete.json"
        [[ -f "$marker_path" && ! -L "$marker_path" ]] || continue
        awk -v expected="$ver" '
            NR != 1 { bad = 1 }
            NR == 1 {
                if ($0 !~ /^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (0|[1-9][0-9]*)(, "payload_hash": "[^"\\]+")?\}$/) {
                    bad = 1; next
                }
                version = $0
                sub(/^\{"version": "/, "", version)
                sub(/".*$/, "", version)
            }
            END { exit !(NR == 1 && !bad && version == expected) }
        ' "$marker_path" 2>/dev/null || continue
        for env_dir in "$slot/.venv" "$slot"; do
            for sub in bin/python Scripts/python.exe; do
                candidate="$env_dir/$sub"
                if [[ -f "$candidate" && -x "$candidate" ]]; then
                    printf '%s\n' "$candidate"
                    return 0
                fi
            done
        done
    done
    return 1
}

resolve_runtime_python() {
    AW_PY=""
    AGENT_RT_PY=""
    AW_FENCED=""
    if [[ -f "$RUNTIME_DIR/bin/resolve-runtime.sh" ]]; then
        local _had_rt_root=0 _prior_rt_root=""
        if [[ "${AGENT_RT_ROOT+x}" == "x" ]]; then
            _had_rt_root=1
            _prior_rt_root="$AGENT_RT_ROOT"
        fi
        AGENT_RT_ROOT="$RUNTIME_DIR"
        export AGENT_RT_ROOT
        # shellcheck source=../scripts/resolve-runtime.sh
        source "$RUNTIME_DIR/bin/resolve-runtime.sh"
        if [[ "$_had_rt_root" == "1" ]]; then
            AGENT_RT_ROOT="$_prior_rt_root"
            export AGENT_RT_ROOT
        else
            unset AGENT_RT_ROOT
        fi
        local _resolved="${AW_PY:-${AGENT_RT_PY:-}}"
        [[ -n "$_resolved" ]] || return 1
        printf '%s\n' "$_resolved"
        return 0
    fi
    _resolve_direct_slot_python "$RUNTIME_DIR"
}

AW_PY="$(resolve_runtime_python || true)"
PYTHON="$AW_PY"

_aw_mux_core() {
    local mode="$1"
    shift
    local -a command=("$PYTHON" -I -X utf8 -c '
import json, sys
from pathlib import Path
try:
    from agent_procutil.owned_process import run_caller_owned
except ImportError:
    raise SystemExit(4 if sys.argv[1] == "select" else 3)

def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate mux reply property")
        value[key] = item
    return value

try:
    if sys.argv[1] == "select":
        reply = run_caller_owned(
            [sys.executable, "-I", "-X", "utf8", "-m", "agent_remote_driver.mux_creation", "--describe-contract"],
            timeout=10, max_stdout_bytes=65536, max_stderr_bytes=4096,
        )
        if reply.returncode != 0:
            raise SystemExit(4)
        core = json.loads(reply.stdout, object_pairs_hook=unique)
        if (
            not isinstance(core, dict) or core.get("contract") != "copilot-driver.mux-creation"
            or type(core.get("version")) is not int or core["version"] != 1
            or not isinstance(core.get("operations"), list)
            or "posix-tmux-create-or-join" not in core["operations"]
        ):
            raise SystemExit(4)
        for name in ("python", "entrypoint"):
            path = Path(core[name])
            if not path.is_absolute() or not path.is_file():
                raise ValueError("Selected mux runtime is unavailable")
        print(json.dumps(core))
    elif sys.argv[1] == "create":
        core = json.loads(sys.argv[2], object_pairs_hook=unique)
        request = {"version": 1, "binary": sys.argv[3], "session": sys.argv[4], "argv": sys.argv[5:]}
        reply = run_caller_owned(
            [core["python"], "-I", "-X", "utf8", core["entrypoint"], "--create"],
            input_text=json.dumps(request), timeout=40, max_stdout_bytes=65536, max_stderr_bytes=4096,
        )
        result = json.loads(reply.stdout, object_pairs_hook=unique)
        if (
            not isinstance(result, dict) or set(result) != {"contract", "version", "status"}
            or result["contract"] != "copilot-driver.mux-creation"
            or type(result["version"]) is not int or result["version"] != 1
            or result["status"] not in ("created", "joined", "rejected", "unknown")
            or (reply.returncode == 0) != (result["status"] in ("created", "joined"))
        ):
            raise ValueError("Mux result is unconfirmed")
        print(result["status"])
        raise SystemExit(reply.returncode)
    else:
        raise ValueError("Unknown mux operation")
except Exception:
    raise SystemExit(3)
' "$mode" "$@")
    if [[ "${_AHP_RESUME_AVAILABLE:-0}" == 1 ]]; then
        env -u GH_TOKEN -u GITHUB_TOKEN -u AGENT_WORKTREES_AHP_AUTH_TOKEN \
            -u COPILOT_CLI_ENABLED_FEATURE_FLAGS "${command[@]}"
    else
        "${command[@]}"
    fi
}

# Runs a best-effort `agent_worktrees` preflight subcommand (knowledge
# composition, marketplace overrides, ...) with retry-and-reresolve.
#
# #stale-venv-preflight: a background plugin update can flip `current-version`
# to a brand-new slot WHILE this launch is mid-flight, and observed evidence
# (a real-world consuming harness's own tracker issue) shows the OLD,
# still-"current"-at-the-time
# slot can transiently fail to import its own package during that swap (e.g.
# "No module named agent_worktrees") even though the interpreter itself still
# resolves and the slot is intact a moment later. Re-resolving the interpreter
# on every attempt and retrying rides out that window instead of trusting a
# single, possibly-stale snapshot of $PYTHON.
#
# These preflights are best-effort enrichments -- their output is only logged,
# never consumed downstream -- so persistent failure (not just a transient
# race) degrades to a warning rather than exiting the whole launch. Killing
# the process here previously took the entire terminal tab down with no
# recovery path.
#
# Usage: run_runtime_preflight "<label>" arg1 arg2 ...
run_runtime_preflight() {
    local label="$1"; shift
    local stream_progress=0
    if [[ "${1:-}" == "--stream-progress" ]]; then
        stream_progress=1
        shift
    fi
    local max_attempts=3
    local retry_delay_s=0.4
    local attempt py output rc=1
    local _SETUP_PROGRESS_DIR="" _SETUP_PROGRESS_PID="" _SETUP_PROGRESS_JOB="" _SETUP_PROGRESS_SEQUENCE=0 _SETUP_PROGRESS_FAILED=0
    local _SHOW_LAUNCH_STATUS=0
    _start_setup_progress
    _setup_progress_begin "preflight/$label"
    for ((attempt = 1; attempt <= max_attempts; attempt++)); do
        py="$(resolve_runtime_python)" || py=""
        [[ -n "$py" && -x "$py" ]] || py="$PYTHON"
        if [[ -z "$py" || ! -x "$py" ]]; then
            setup_log WARN "$label: runtime python unavailable on attempt $attempt/$max_attempts"
        else
            if [[ "$stream_progress" == "1" ]]; then
                if output=$("$py" "$@"); then rc=0; else rc=$?; fi
            else
                if output=$("$py" "$@" 2>&1); then rc=0; else rc=$?; fi
            fi
            if ((rc == 0)); then
                setup_log INFO "$label completed: $output"
                break
            fi
            setup_log WARN "$label failed on attempt $attempt/$max_attempts (exit $rc): ${output:-no details}"
        fi
        if ((attempt < max_attempts)); then
            sleep "$retry_delay_s"
        fi
    done
    if ((rc == 0)); then
        _setup_progress_end done 'exit 0'
    else
        setup_log ERROR "$label failed after $max_attempts attempts -- continuing launch without it"
        _setup_progress_end failed 'exit 1; continuing launch'
    fi
    _stop_setup_progress
    if ((rc != 0)); then
        printf 'WARNING: %s failed after %s attempts -- continuing launch without it (see %s)\n' \
            "$label" "$max_attempts" "${WORKTREE_SETUP_LOG:-the setup log}" >&2
        return 1
    fi
    return 0
}

if [[ -n "$PYTHON" && -x "$PYTHON" ]]; then
    setup_log INFO "Venv resolved: $RUNTIME_DIR"
else
    setup_log ERROR 'Venv not found - aborting'
    echo "ERROR: Venv not found. Run the installer first." >&2
    exit 1
fi

export PYTHONPATH="$RUNTIME_DIR/lib"
unset PYTHONHOME

if [[ "$RECOVERY_MODE" == "1" ]]; then
    run_recovery
fi

run_post_exit() {
    local worktree_id="$1"
    # Re-resolve before use: post-exit runs after the interactive Copilot
    # session ends, and the runtime may have been upgraded/pruned to a
    # different version dir in the meantime, leaving the cached $PYTHON
    # pointing at a now-deleted interpreter (#stale-venv).
    local refreshed
    if refreshed="$(resolve_runtime_python)" && [[ -n "$refreshed" && -x "$refreshed" ]]; then
        PYTHON="$refreshed"
    fi
    if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
        setup_log ERROR "Post-exit: runtime python unavailable (cached path stale and re-resolve failed)"
        echo "WARNING: Post-exit finalization skipped: agent-worktrees runtime python not found. Run 'agent-worktrees finalize' to retry." >&2
        return 1
    fi
    local post_args=(-m agent_worktrees)
    [[ -n "$LAUNCH_PROJECT" ]] && post_args+=(--project "$LAUNCH_PROJECT")
    post_args+=(post-exit "$worktree_id")
    "$PYTHON" "${post_args[@]}"
}

# Append a high-level lifecycle event to the persistent activity log.
# Best-effort and fully detached -- never blocks or fails the launch.
#   activity_log EVENT WORKTREE_ID [key=value ...]
activity_log() {
    [[ "$_LAUNCH_ADMITTED" == 1 ]] || return 0
    local event="$1" wt="${2:-}"; shift 2 2>/dev/null || shift $# 
    [[ -z "$event" || -z "$wt" ]] && return 0
    # Re-resolve before use: this can fire long after the interactive Copilot
    # session ends, and the runtime may have been upgraded/pruned to a
    # different version dir in the meantime (#stale-venv).
    local refreshed
    if refreshed="$(resolve_runtime_python)" && [[ -n "$refreshed" && -x "$refreshed" ]]; then
        PYTHON="$refreshed"
    fi
    [[ -n "$PYTHON" && -x "$PYTHON" ]] || return 0
    local fields=()
    local kv
    for kv in "$@"; do
        fields+=(--field "$kv")
    done
    ( "$PYTHON" -m agent_worktrees activity-log "$event" \
        --worktree-id "$wt" --source launcher \
        ${LAUNCH_ID:+--launch-id "$LAUNCH_ID"} \
        "${fields[@]+"${fields[@]}"}" >/dev/null 2>&1 & ) || true
}

# ── Crash detector ──────────────────────────────────────────────────────────
# A global ERR trap so `set -e` killing the script anywhere below this point
# (a tmux create/attach failure not otherwise caught, or any other unguarded
# command) is diagnosed and recorded instead of exiting silently with a bare
# code (#4454, Windows counterpart of this gap in launch-session.ps1).
# WORKTREE_ID/LAUNCH_PROJECT may still be unset if the crash happens early;
# handled defensively so this never masks the real failure with a trap error.
_aw_crash_trap() {
    local exit_code=$? line_no=$1 cmd="$2"
    setup_log ERROR "UNHANDLED: '$cmd' failed (exit $exit_code) at line $line_no"
    if [[ -n "${WORKTREE_ID:-}" ]]; then
        activity_log mux_failed "$WORKTREE_ID" mux=unknown reason=unhandled_exception "exit_code=$exit_code"
    fi
    local recovery_project="${LAUNCH_PROJECT:-agent-worktrees}"
    local recovery_hint
    if [[ -n "${WORKTREE_ID:-}" ]]; then
        recovery_hint="Run '$recovery_project --worktree-id $WORKTREE_ID' to retry, or use --no-mux to request a direct session explicitly."
    else
        recovery_hint="Run '$recovery_project' again to retry, or use --no-mux to request a direct session explicitly."
    fi
    echo "" >&2
    echo "Worktree launcher crashed unexpectedly ('$cmd' exited $exit_code)." >&2
    echo "$recovery_hint" >&2
    if [[ "$_LAUNCH_ADMITTED" == 1 ]]; then
        echo "Details logged to: $SETUP_LOG" >&2
    else
        echo "No launch diagnostics were persisted before repository admission." >&2
    fi
}
trap '_aw_crash_trap "$LINENO" "$BASH_COMMAND"' ERR

# ── Plugin auto-update ─────────────────────────────────────────────────────
# If installed from the copilot-extensions marketplace plugin, check for
# updates.  When the plugin source changes: run the full installer (which
# deploys package, launch scripts, binstubs, terminal configs), then
# re-exec into the newly deployed launch-session so the rest of the boot
# uses updated code.
#
# Guard: WORKTREE_NO_UPDATE=1 skips this block entirely (set by --no-update
# and by the re-exec below to prevent infinite loops).

_NO_UPDATE="${WORKTREE_NO_UPDATE:-}"
_STAGE_PID=""
_UPDATE_APPLIED=""

# ── Optional maintenance: submit by default, join only in blocking mode ─────
# After target admission and Picker exit, submit canonical update --auto.
# Blocking mode observes that same owner before handoff; ordinary launches
# return after submission. The installed launcher changes on the next launch.

automatic_maintenance_enabled() {
    local diagnostic
    if [[ -z "$_MANAGER_POLICY_DIR" ]]; then
        setup_log WARN 'Automatic maintenance policy location unavailable'
        return 1
    fi
    if diagnostic="$("$PYTHON" "$_MANAGER_POLICY_DIR/check-automatic-maintenance.py" 2>&1)"; then
        return 0
    fi
    setup_log WARN "Automatic maintenance not admitted: $diagnostic"
    return 1
}

start_update_stage() {
    # Acquisition and application belong to the same canonical update request.
    return 0
}

invoke_update_apply() {
    # $1 = "1" to also run plugin reconcile (Picker path); "0" otherwise.
    # $2 = "1" to echo status to the terminal (interactive launch); "0" otherwise.
    # Idempotent: runs its body at most once per launch.
    local with_reconcile="${1:-0}"
    [[ "$_LAUNCH_ADMITTED" == 1 ]] || return 3
    admit_launch_target "$_LAUNCH_POLICY_PATH" maintenance || return 3
    _SHOW_LAUNCH_STATUS="${2:-0}"
    [[ -n "$_UPDATE_APPLIED" ]] && return 0
    _UPDATE_APPLIED=1
    automatic_maintenance_enabled || return 0
    local _SETUP_PROGRESS_DIR="" _SETUP_PROGRESS_PID="" _SETUP_PROGRESS_JOB="" _SETUP_PROGRESS_SEQUENCE=0 _SETUP_PROGRESS_FAILED=0
    local _automatic_args=(-m agent_worktrees)
    [[ -n "$LAUNCH_PROJECT" ]] && _automatic_args+=(--project "$LAUNCH_PROJECT")
    local _include_reconcile=""
    [[ "$with_reconcile" == "1" && "${WORKTREE_NO_RECONCILE:-}" != "1" ]] && _include_reconcile=1
    if [[ "$_NO_UPDATE" == "1" ]]; then
        [[ -z "$_include_reconcile" ]] && return 0
        _automatic_args+=(launch-update automatic --auto --no-update --with-reconcile)
        [[ -z "${WORKTREE_BLOCKING_INSTALL:-}" ]] && _automatic_args+=(--detach)
    else
        _automatic_args+=(update --auto)
        if [[ -n "${WORKTREE_BLOCKING_INSTALL:-}" ]]; then
            _automatic_args+=(--wait)
        else
            _automatic_args+=(--detach)
        fi
        [[ -z "$_include_reconcile" ]] && _automatic_args+=(--skip-modules)
    fi
    _start_setup_progress
    _run_launch_request maintenance 'Automatic update submission' "$PYTHON" "${_automatic_args[@]}"
    _stop_setup_progress
    if [[ -n "${WORKTREE_BLOCKING_INSTALL:-}" ]] &&
        _refreshed_python="$(resolve_runtime_python)" &&
        [[ -n "$_refreshed_python" && -x "$_refreshed_python" ]]; then
        PYTHON="$_refreshed_python"
    fi
    return 0
}

_run_launch_request() {
    local scope="$1" label="$2"
    shift 2
    automatic_maintenance_enabled || return 0
    _setup_progress_begin "$scope"
    local result=()
    if "$@" 2>&1 | while IFS= read -r line || [[ -n "$line" ]]; do setup_log INFO "$line"; done; then
        result=("${PIPESTATUS[@]}")
    else
        result=("${PIPESTATUS[@]}")
    fi
    if [[ "${result[0]}" == "0" ]]; then
        _setup_progress_end done "$label done (exit 0)"
    else
        _setup_progress_end failed "$label failed (exit ${result[0]}); continuing"
    fi
}

# ── Pre-launch self-update + reconcile now run via invoke_update_apply ────
# (moved into the stage-then-join functions defined above, #1430).


# ── Direct-dispatch commands (bypass resolve/picker) ─────────────────────
# Subcommands that agent_worktrees's main() handles directly — these
# must NOT fall through to the resolve→picker flow.  Keep in sync with
# COMMAND_MAP in __main__.py, plus "services" and "agent-worktrees".
_DIRECT_COMMANDS="agent-policy services repos knowledge worktree agent-worktrees resolve execution-leg post-exit finalize push-changes mark-complete status list create cleanup validate install register unregister uninstall update install-status deploy-instructions get pre-launch launch-update stage-update reconcile-plugins dev handoff-cutover register-session deregister-session backfill-sessions anchor-check activity activity-log"
_IS_DIRECT=""
if [[ $# -gt 0 ]]; then
    for _dc in $_DIRECT_COMMANDS; do
        if [[ "$1" == "$_dc" ]]; then _IS_DIRECT=1; break; fi
    done
fi
if [[ -n "$_IS_DIRECT" ]]; then
    setup_log INFO "Direct dispatch: $1 (bypassing resolve)"
    # Inspection/source commands get no implicit launch maintenance or diagnostics.
    direct_args=(-m agent_worktrees)
    [[ -n "$LAUNCH_PROJECT" && "$1" != agent-policy ]] && direct_args+=(--project "$LAUNCH_PROJECT")
    direct_args+=("$@")
    exec "$PYTHON" "${direct_args[@]}"
fi

# Optional maintenance starts only after the resolved target passes admission.

# ── Resolve launch plan via Python ────────────────────────────────────────

setup_log INFO 'Calling agent_worktrees resolve'
launch_trace resolve_start
resolve_args=(-m agent_worktrees)
[[ -n "$LAUNCH_PROJECT" ]] && resolve_args+=(--project "$LAUNCH_PROJECT")
resolve_args+=(resolve "$@")
JSON=$("$PYTHON" "${resolve_args[@]}")
RC=$?
if [[ $RC -ne 0 ]]; then
    setup_log ERROR "agent_worktrees resolve failed (exit $RC)"
    exit $RC
fi

# Non-interactive resolves (`resolve --json --worktree-id` / `--json --new`,
# used by agent-bridge ACP launches) emit the bridge's nested plan shape:
#   {"worktree": {...}, "launch": {"action": "exec", ...}}
# The launcher below consumes the *flat* plan ({"action": "exec", ...}); the
# nested `launch` object carries the identical keys, so unwrap it when present.
# A flat plan (no top-level `launch`) passes through unchanged.
JSON=$(printf '%s' "$JSON" | "$PYTHON" -c "import sys, json
d = json.load(sys.stdin)
print(json.dumps(d['launch'] if isinstance(d, dict) and 'launch' in d else d))")
# The resolved plan's `project` is authoritative for the worktree this launch
# actually targets -- it can legitimately differ from this script's own
# ambient/starting project (e.g. an initial --project inherited from how this
# launcher was invoked). Always prefer it over a stale ambient value so every
# downstream direct call (execution-leg get, etc.) is scoped to the
# project that really owns the resolved worktree, not wherever this script
# happened to start (#2338).
_PLAN_PROJECT=$(printf '%s' "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('project',''))")
if [[ -n "$_PLAN_PROJECT" ]]; then
    LAUNCH_PROJECT="$_PLAN_PROJECT"
fi

ACTION=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('action','none'))")
setup_log INFO "Plan resolved: action=$ACTION"

if [[ "$ACTION" == "none" ]]; then
    EXIT_CODE=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('exit_code',0))")
    exit "$EXIT_CODE"
fi

# ── Remote machine handoff via SSH ───────────────────────────────────────
if [[ "$ACTION" == "remote" ]]; then
    SSH_ALIAS=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('ssh_alias',''))")
    REMOTE_CMD=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('remote_command',''))")
    DISPLAY_NAME=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('display_name',''))")
    REMOTE_WT_ID=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('worktree_id') or '')")
    REMOTE_ORIGIN=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('origin_env_id') or '')")
    REMOTE_MACHINE=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('target_machine') or '')")
    REMOTE_ENV=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('target_env') or '')")
    REMOTE_TITLE=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('tab_title') or '')")
    setup_log INFO "Handing off to remote machine: $DISPLAY_NAME via $SSH_ALIAS"
    echo "Connecting to $DISPLAY_NAME..."
    if [[ -n "$REMOTE_WT_ID" ]]; then
        _aw_run_remote_with_lease \
            --worktree-id "$REMOTE_WT_ID" \
            --origin-env-id "$REMOTE_ORIGIN" \
            --machine "$REMOTE_MACHINE" \
            --env "$REMOTE_ENV" \
            --tab-title "$REMOTE_TITLE" \
            -- ssh -t "$SSH_ALIAS" "$REMOTE_CMD"
        exit $?
    fi
    exec ssh -t "$SSH_ALIAS" "$REMOTE_CMD"
fi

if [[ "$ACTION" == "refresh" ]]; then
    admit_refresh_target || exit 3
    initialize_launch_diagnostics
    start_update_stage
    # ── Picker refresh: apply the staged update, then relaunch (#1430) ───────
    # The picker's refresh icon exits with action=refresh. It runs from the
    # runtime venv the update replaces, so apply here (venv now free), then
    # re-exec the (now-updated) launcher to reopen the picker on the new version.
    setup_log INFO 'Picker refresh -- running full update and relaunching'
    # The explicit "Update available" -> enter gesture runs the SAME
    # comprehensive update as the `update` command (every registered plugin
    # payload + sibling modules + the runtime installer), not just the
    # opportunistic staged apply, which only pulls agent-worktrees and gates
    # its installer on a fingerprint diff / venv-drift -- so an
    # already-pulled-but-not-yet-deployed payload or sibling could relaunch
    # stale (dotfiles#443). `update` is itself version-gated, so it stays quick
    # when everything is already current.
    if [[ "${WORKTREE_NO_UPDATE:-}" != "1" ]]; then
        update_args=(-m agent_worktrees)
        [[ -n "$LAUNCH_PROJECT" ]] && update_args+=(--project "$LAUNCH_PROJECT")
        update_args+=(update)
        "$PYTHON" "${update_args[@]}" \
            || setup_log WARN 'Full update returned non-zero -- continuing to reconcile/relaunch'
    fi
    invoke_update_apply 1 1
    # Relaunch through the Python entry point rather than re-resolving a
    # launcher path by hand here: `agent_worktrees`'s own cmd_launch already
    # owns (and keeps current) the "where does the live Worktree Manager
    # launcher now live" resolution -- a retired "$HOME/.agent-worktrees/bin/
    # launch-session.sh" path was never updated for the phase-3b relocation
    # and hasn't existed since (worktree-manager-control-plane/phase-3b-mux-
    # relocation.md), so hand-rolling it here silently broke every Picker
    # "refresh" relaunch. Delegating re-resolves fresh, post-update, exactly
    # like the `update` call above.
    relaunch_args=(-m agent_worktrees)
    [[ -n "$LAUNCH_PROJECT" ]] && relaunch_args+=(--project "$LAUNCH_PROJECT")
    relaunch_args+=("$@")
    if [[ ${#COPILOT_PASSTHROUGH[@]} -gt 0 ]]; then
        relaunch_args+=(-- "${COPILOT_PASSTHROUGH[@]}")
    fi
    exec "$PYTHON" "${relaunch_args[@]}"
fi

# ── Fast re-attach: skip the update when JOINING an already-live session ──
# Opening a worktree whose tmux session is already running just re-attaches to
# the Copilot already executing inside it. The plugin/runtime update is
# irrelevant to that running process (it applies on the process's next fresh
# start), so paying for the staged download join + installer + pre-launch here
# only delays the re-attach. When a live `wt-<id>` session exists, skip the
# apply for a fast jump-back-in; a fresh create/resume (no live session) still
# updates normally. Self-contained probe (mirrors the Windows launcher's
# Test-AwJoiningLiveSession, dev329) so it stays a surgical gate without
# reordering the rest of the launcher. The staged background download started
# only starts for an admitted fresh launch; re-attach starts no maintenance.
aw_joining_live_session() {
    # No-mux launches always (re)start Copilot directly -- the update is relevant.
    local _nomux_env="${WORKTREE_NO_MUX:-}"
    local _nomux_plan
    _nomux_plan=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('no_mux') else '0')" 2>/dev/null) || _nomux_plan=0
    if [[ "$_nomux_env" == "1" || "$_nomux_plan" == "1" ]]; then
        return 1
    fi
    command -v tmux &>/dev/null || return 1
    local _wtid
    _wtid=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('worktree_id') or 'base')" 2>/dev/null) || _wtid=base
    [[ -z "$_wtid" ]] && _wtid=base
    # `.` is the window/pane separator in a target spec -- keep in sync with
    # `sessions.mux_session_name` (and the session name built below).
    _wtid="${_wtid//./_}"
    # `=`-prefix forces an exact session-name match (mirrors the join probe below).
    tmux has-session -t "=wt-${_wtid}" 2>/dev/null
}

aw_assert_cold_resume() {
    [[ "$_SEEDED_LAUNCH" == "1" ]] || return 0
    local message='Launch prompt is cold-start-only; a live session appeared. Use Open or retry after it stops. The seed remains staged.'
    if [[ "${1:-}" != "live-known" ]]; then
        local check_args=(-m agent_worktrees)
        [[ -z "$LAUNCH_PROJECT" ]] || check_args+=(--project "$LAUNCH_PROJECT")
        check_args+=(worktree-status-bundle --worktree "$_SEEDED_WORKTREE_ID" --force-refresh --json)
        local bundle detail probe_exit=0
        if bundle=$("$PYTHON" "${check_args[@]}"); then
            detail=$(printf '%s' "$bundle" | "$PYTHON" -c '
import json,sys
try:
    d=json.load(sys.stdin)
    if d.get("error"):
        raise ValueError(d["error"])
    if d.get("worktree_id")!=sys.argv[1]:
        raise ValueError("Status probe returned a different or missing worktree identity")
    f=d.get("facts",{}).get("liveness") or {}
    v=f.get("value") or {}
    if f.get("confirmed") is not True or type(v.get("active")) is not bool:
        raise ValueError((d.get("availability") or {}).get("reason") or "Status probe did not confirm liveness")
except (ValueError, AttributeError, TypeError) as error:
    print(error)
    sys.exit(2)
sys.exit(0 if v["active"] is False else 1)
' "$_SEEDED_WORKTREE_ID") || probe_exit=$?
            [[ "$probe_exit" != "0" ]] || return 0
        else
            probe_exit=$?
            detail="Status probe exited with code ${probe_exit}: ${bundle}"
            probe_exit=2
        fi
        if [[ "$probe_exit" != "1" ]]; then
            message="Could not verify cold launch target: ${detail}. Refresh and retry. The seed remains staged."
        fi
    fi
    setup_log ERROR "$message"
    echo "ERROR: $message" >&2
    exit 3
}

if [[ "$ACTION" == "exec" ]]; then
    WORK_DIR=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('work_dir',''))")
    STATUS_PATH=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('status_path') or d.get('work_dir',''))")
    admit_launch_target "${STATUS_PATH:-$WORK_DIR}" || exit 3
    initialize_launch_diagnostics
    _SEEDED_LAUNCH=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('seed_claimed') or d.get('seed_pending') else '0')")
    read -r _PENDING_NEW_SEED _PRESERVED_LAUNCH_SEED <<< "$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('seed_pending') else '0', '1' if d.get('seed_preserved_id') else '0')")"
    _SEEDED_WORKTREE_ID=$(echo "$JSON" | "$PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('worktree_id') or '')")
    for _launch_arg in "${FILTERED_ARGS[@]+"${FILTERED_ARGS[@]}"}"; do
        [[ "$_launch_arg" != "--seed" && "$_launch_arg" != "--seed-id" ]] || _SEEDED_LAUNCH=1
    done
    aw_assert_cold_resume
    _JOINING_LIVE=0
    if aw_joining_live_session; then
        _JOINING_LIVE=1
    fi
    setup_log INFO 'Opening the existing worktree setup; use Sync for repository and plugin updates.'

    WORK_DIR=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('work_dir',''))")
    # Path the status-bar updater renders from. Normally the pane cwd (work_dir),
    # but for deprecated Bare resume work_dir is HOME while the bar must still
    # show the worktree's identity + git disposition -- so prefer status_path
    # (the real worktree) when present.
    STATUS_PATH=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('status_path') or d.get('work_dir',''))")
    admit_launch_target "${STATUS_PATH:-$WORK_DIR}" || exit 3
    POST_EXIT=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('post_exit') else '0')")
    WORKTREE_ID=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print(d.get('worktree_id') or '')")
    NO_MUX=$(echo "$JSON" | "$PYTHON" -c "import sys,json; d=json.load(sys.stdin); print('1' if d.get('no_mux') else '0')")

    # Register this launcher's own root pid as a protected process root
    # (#4454 follow-up: a version-cutover reap elsewhere on the machine
    # unconditionally kills every process resolved under a superseded
    # runtime slot -- including a short-lived `agent_worktrees
    # resolve`/`activity-log`/`get` subprocess THIS launcher spawns later in
    # its own run, if the cutover lands at the wrong instant). Synchronous,
    # not backgrounded: the write must complete before any later subprocess
    # call in this run could become a reap target. Best-effort -- a failure
    # here only widens the pre-existing race back to today's behavior.
    if [[ -n "$WORKTREE_ID" ]]; then
        "$PYTHON" -m agent_worktrees register-launch \
            --worktree-id "$WORKTREE_ID" --pid "$$" --launch-id "$LAUNCH_ID" \
            >/dev/null 2>&1 \
            || setup_log WARN "register-launch failed (exit $?)"
    fi

    # Env var override takes precedence
    _NO_MUX="${WORKTREE_NO_MUX:-}"
    if [[ "$_NO_MUX" == "1" ]]; then
        NO_MUX="1"
    fi

    # Durable launcher-start mark (Tier-A). Fires once WORKTREE_ID + mux mode
    # are known, before the (possibly hanging) mux/handoff step, so a launcher
    # that dies mid-flow still leaves a persistent trace. Records the mux mode
    # and links to the verbose Tier-B setup log via setup_log=.
    activity_log launcher_started "$WORKTREE_ID" \
        "mux=$([[ "$NO_MUX" == "1" ]] && echo none || echo tmux)" \
        "setup_log=$SETUP_LOG"

    # Worktree ID stays a LOCAL (non-exported) shell var: the launcher uses it
    # for the tmux session name, activity log, handoff, and post-exit, but it is
    # NOT exported into the child Copilot session. In-session tools resolve the
    # worktree from CWD (git-like), so no identity env var is leaked. See the
    # env -u prefix on the child launches below.

    # Export profile env vars (BYOK, offline mode, token limits, etc.)
    # One quoted assignment array serves both export and literal tmux argv.
    ENV_ASSIGNMENTS=()
    ENV_EXPORTS=$(echo "$JSON" | "$PYTHON" -c "
import sys, json, shlex
d = json.load(sys.stdin)
assignments = [shlex.quote(f'{k}={v}') for k, v in d.get('env', {}).items()]
print('ENV_ASSIGNMENTS=(' + ' '.join(assignments) + ')')
if assignments:
    print('export ' + ' '.join(assignments))
" 2>/dev/null) || true
    if [[ -n "$ENV_EXPORTS" ]]; then
        eval "$ENV_EXPORTS"
    fi

    # Build command array from JSON
    eval "CMD_ARRAY=( $( echo "$JSON" | "$PYTHON" -c "
import sys, json, shlex
d = json.load(sys.stdin)
print(' '.join(shlex.quote(a) for a in d.get('cmd', [])))
") )"

    SESSION_BACKEND_JSON=""
    _AHP_RESUME_AVAILABLE=0
    if [[ -n "$WORKTREE_ID" && "$_JOINING_LIVE" != "1" ]]; then
        _BACKEND_BASE_ARGS=(-m agent_worktrees)
        [[ -n "$LAUNCH_PROJECT" ]] \
            && _BACKEND_BASE_ARGS+=(--project "$LAUNCH_PROJECT")
        _EXECUTION_LEG_ARGS=(
            "${_BACKEND_BASE_ARGS[@]}" execution-leg get
            --worktree-id "$WORKTREE_ID" --json
        )
        if EXECUTION_LEG_JSON=$(
            "$PYTHON" "${_EXECUTION_LEG_ARGS[@]}" 2>&1
        ); then
            :
        else
            _BACKEND_RC=$?
            setup_log ERROR "Execution-leg get failed (exit $_BACKEND_RC): $EXECUTION_LEG_JSON"
            printf 'ERROR: Execution-leg get failed: %s\n' \
                "$EXECUTION_LEG_JSON" >&2
            exit "$_BACKEND_RC"
        fi
        _AHP_STATE=$(printf '%s' "$EXECUTION_LEG_JSON" | "$PYTHON" -c "
import json, sys
d = json.load(sys.stdin)
leg = d.get('execution_leg')
print(str(leg.get('state', '')) if isinstance(leg, dict) and leg.get('provider') == 'ahp' else '')
")
        if [[ "$_AHP_STATE" == "active" || "$_AHP_STATE" == "unknown" ]]; then
            _AHP_RESUME_AVAILABLE=1
            _AHP_ACCOUNT=$(printf '%s' "$EXECUTION_LEG_JSON" | "$PYTHON" -c \
                "import json,sys; leg=json.load(sys.stdin)['execution_leg']; print((leg.get('blob') or {}).get('auth_account',''))")
            _AHP_ENDPOINT=$(printf '%s' "$EXECUTION_LEG_JSON" | "$PYTHON" -c \
                "import json,sys; leg=json.load(sys.stdin)['execution_leg']; print((leg.get('blob') or {}).get('endpoint_url',''))")
            _AHP_SESSION=$(printf '%s' "$EXECUTION_LEG_JSON" | "$PYTHON" -c \
                "import json,sys; leg=json.load(sys.stdin)['execution_leg']; print((leg.get('blob') or {}).get('session_id',''))")
            if [[ -z "$_AHP_ACCOUNT" || -z "$_AHP_ENDPOINT" || -z "$_AHP_SESSION" ]]; then
                setup_log ERROR "Persisted AHP execution leg for $WORKTREE_ID is missing auth_account, endpoint_url, or session_id."
                printf 'ERROR: Persisted AHP execution leg for %s is missing auth_account, endpoint_url, or session_id.\n' \
                    "$WORKTREE_ID" >&2
                exit 3
            fi
            if ! GH_TOKEN="$(gh auth token --user "$_AHP_ACCOUNT" 2>/dev/null)" \
                || [[ -z "$GH_TOKEN" ]]; then
                setup_log ERROR "Could not mint the AHP client token for account $_AHP_ACCOUNT."
                printf 'ERROR: Could not mint the AHP client token for account %s.\n' \
                    "$_AHP_ACCOUNT" >&2
                exit 3
            fi
            export -n GH_TOKEN 2>/dev/null || true
            if [[ ",${COPILOT_CLI_ENABLED_FEATURE_FLAGS:-}," != *",AHP_CLIENT,"* ]]; then
                if [[ -n "${COPILOT_CLI_ENABLED_FEATURE_FLAGS:-}" ]]; then
                    export COPILOT_CLI_ENABLED_FEATURE_FLAGS="${COPILOT_CLI_ENABLED_FEATURE_FLAGS},AHP_CLIENT"
                else
                    export COPILOT_CLI_ENABLED_FEATURE_FLAGS="AHP_CLIENT"
                fi
            fi
            POST_EXIT=0
            setup_log INFO "AHP client bound to session $_AHP_SESSION at $_AHP_ENDPOINT"
        elif [[ "$_AHP_STATE" == "disposed" ]]; then
            _AHP_WARNING="Persisted AHP execution leg for $WORKTREE_ID is disposed; launching direct. Establishing a new AHP session now requires launching via the Worktree Manager Picker."
            setup_log WARN "$_AHP_WARNING"
            printf 'WARNING: %s\n' "$_AHP_WARNING" >&2
        fi
    fi

    # Append copilot passthrough args (from after -- separator)
    if [[ ${#COPILOT_PASSTHROUGH[@]} -gt 0 ]]; then
        CMD_ARRAY+=("${COPILOT_PASSTHROUGH[@]}")
    fi

    if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
        _AHP_HELPER="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-launch-session.sh}")" && pwd)/ahp-command.py"
        if ! _AHP_COMMAND=$("$PYTHON" "$_AHP_HELPER" bash "$_AHP_ENDPOINT" "$_AHP_SESSION" -- "${CMD_ARRAY[@]}"); then
            setup_log ERROR "Could not rebind the prepared native AHP command."
            exit 3
        fi
        eval "CMD_ARRAY=( $_AHP_COMMAND )"
    fi

    # Identity vars are stripped from the CHILD Copilot process so the session
    # env carries no ambient project/worktree identity -- in-session tools
    # resolve context from CWD (git-like). `env -u` runs inside the pane, so it
    # is robust to tmux-server-env inheritance. The launcher's own logic keeps
    # its local WORKTREE_ID / WORKTREE_PROJECT shell vars.
    CLEAN_ENV=(env -u WORKTREE_PROJECT -u WORKTREE_ID)

    if [[ -n "$WORK_DIR" ]]; then
        cd "$WORK_DIR"
    fi

    # An independent explicit update may have replaced the runtime since resolution.
    if ! _REFRESHED_PYTHON="$(resolve_runtime_python)"; then
        setup_log ERROR "Agent-worktrees runtime is unavailable after update apply; expected a complete slot under $RUNTIME_DIR"
        printf 'ERROR: Agent-worktrees runtime is unavailable after update apply; expected a complete slot under %s\n' \
            "$RUNTIME_DIR" >&2
        exit 1
    fi
    PYTHON="$_REFRESHED_PYTHON"
    setup_log INFO "Runtime selected for launch: $PYTHON"
    if [[ "${CMD_ARRAY[1]:-}" == "-m" &&
        "${CMD_ARRAY[2]:-}" == "agent_worktrees.launch_seed_exec" ]]; then
        CMD_ARRAY[0]="$PYTHON"
    fi
    _HEADED_SHELL_INDEX=0
    if [[ "${CMD_ARRAY[0]##*/}" == "env" && "${CMD_ARRAY[1]:-}" == "BASH_ENV=" ]]; then
        _HEADED_SHELL_INDEX=2
    fi
    _HEADED_SHELL="${CMD_ARRAY[$_HEADED_SHELL_INDEX]:-}"
    _HEADED_WRAPPER="${CMD_ARRAY[$((_HEADED_SHELL_INDEX + 1))]:-}"
    _HEADED_OWNER_INDEX=$((_HEADED_SHELL_INDEX + 3))
    if [[ "${CMD_ARRAY[$((_HEADED_SHELL_INDEX + 2))]:-}" == "--recovery" ]]; then
        _HEADED_OWNER_INDEX=$((_HEADED_OWNER_INDEX + 1))
    fi
    if [[ "${_HEADED_SHELL##*/}" == "bash" && "${_HEADED_WRAPPER##*/}" == "launch-command.sh" &&
        "${CMD_ARRAY[$((_HEADED_OWNER_INDEX - 1))]:-}" == "--" &&
        "${CMD_ARRAY[$((_HEADED_OWNER_INDEX + 1))]:-}" == "-m" &&
        "${CMD_ARRAY[$((_HEADED_OWNER_INDEX + 2))]:-}" == "agent_worktrees.launch_seed_exec" ]]; then
        case "${CMD_ARRAY[$_HEADED_OWNER_INDEX]##*/}" in
            python|python[0-9]|python[0-9].[0-9]*)
                CMD_ARRAY[$_HEADED_OWNER_INDEX]="$PYTHON"
                ;;
        esac
    fi

    # Patch a stale `--runtime-python` embedded in CMD_ARRAY (#stale-venv).
    # `resolve` (run BEFORE the update-apply above) bakes the interpreter that
    # ran it (Python's `sys.executable`) into the plan's cmd as the literal
    # `--runtime-python <path>` argument default-setup.sh will use. If
    # stage-update swapped the runtime venv in between (installing a new
    # version and pruning the old one's pyvenv.cfg / marker), that baked path
    # now points at a partially-deleted venv -- rewrite it to the
    # just-refreshed $PYTHON so the pane command always launches on a runtime
    # that's actually still on disk.
    for _i in "${!CMD_ARRAY[@]}"; do
        if [[ "${CMD_ARRAY[$_i]}" == "--runtime-python" ]]; then
            _next=$((_i + 1))
            if [[ $_next -lt ${#CMD_ARRAY[@]} && "${CMD_ARRAY[$_next]}" != "$PYTHON" ]]; then
                setup_log INFO "Patching stale --runtime-python in resolved plan: ${CMD_ARRAY[$_next]} -> $PYTHON"
                CMD_ARRAY[$_next]="$PYTHON"
            fi
        fi
    done

    aw_assert_cold_resume
    if [[ "$NO_MUX" == "1" ]]; then
        setup_log INFO "Mux disabled; launching directly"
    fi

    # ── tmux session-per-worktree (exec actions only) ─────────────────
    # Each worktree gets a single shared tmux session. Multiple terminal
    # connections (local, SSH) all land in the same session. The tmux
    # session ends when the launched process exits.
    #
    # WSL delegation (action=wsl) skips tmux — handled on the Linux side.
    # --no-mux / WORKTREE_NO_MUX=1 bypasses tmux for debugging.
    if [[ "$NO_MUX" != "1" && "$ACTION" == "exec" ]]; then
        if ! command -v tmux &>/dev/null; then
            setup_log ERROR "tmux is required for interactive sessions but was not found. Use --no-mux to request a direct session explicitly."
            activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=not_found exit_code=1
            echo "ERROR: tmux is required for interactive sessions but was not found. Use --no-mux to request a direct session explicitly." >&2
            exit 1
        fi
        AW_MUX_CORE=""
        AW_MUX_CORE_SELECTION=0
        AW_MUX_CORE="$(_aw_mux_core select)" || AW_MUX_CORE_SELECTION=$?
        if [[ "$AW_MUX_CORE_SELECTION" == 4 ]]; then
            AW_MUX_CORE=""
        elif [[ "$AW_MUX_CORE_SELECTION" != 0 ]]; then
            setup_log ERROR "Selected mux core support is unconfirmed; no creation attempted"
            exit 3
        fi

        # tmux/psmux parse `.` in a target spec as the `window.pane` separator,
        # so a dotted WORKTREE_ID yields a session that can be created but never
        # addressed again ("can't find window: wt-<host>"). Worktree ids embed
        # the machine name, which is routinely dotted (every default macOS box
        # is `<name>.local`). Keep this in sync with `sessions.mux_session_name`.
        TMUX_SESS="wt-${WORKTREE_ID:-base}"
        TMUX_SESS="${TMUX_SESS//./_}"
        setup_log INFO "tmux: looking for session $TMUX_SESS"

        _aw_owned_tmux_session_id() {
            local sess="$1"
            [[ -n "${LAUNCH_ID:-}" ]] || return 1
            local session_id owner
            session_id="$(tmux display-message -p -t "=$sess" '#{session_id}' 2>/dev/null)" || return 1
            [[ -n "$session_id" ]] || return 1
            owner="$(tmux show-environment -t "$session_id" WORKTREE_LAUNCH_ID 2>/dev/null)" || return 1
            [[ "$owner" == "WORKTREE_LAUNCH_ID=$LAUNCH_ID" ]] || return 1
            printf '%s\n' "$session_id"
        }
        _aw_cleanup_owned_tmux_session() {
            local sess="$1"
            local session_id
            if session_id="$(_aw_owned_tmux_session_id "$sess")"; then
                tmux kill-session -t "$session_id" >/dev/null 2>&1 || true
                setup_log WARN "tmux: removed session owned by this launch: $sess"
            else
                setup_log WARN "tmux: cannot prove ownership of failed session $sess; leaving it intact"
            fi
        }

        # Per-session status bar + behaviors. agent-worktrees does NOT own your
        # global ~/.tmux.conf; instead we stamp these onto each session we
        # create/join, scoped to that session (`tmux set -t`, no -g), leaving
        # your personal config and any ad-hoc tmux sessions untouched.
        _AW_SESSION_OPTS="${RUNTIME_DIR:-$HOME/.agent-worktrees}/bin/session-options.sh"
        if [[ -r "$_AW_SESSION_OPTS" ]]; then
            # shellcheck source=/dev/null
            source "$_AW_SESSION_OPTS"
        fi
        _aw_apply_session_opts() {
            if declare -F aw_apply_tmux_session_options >/dev/null 2>&1; then
                aw_apply_tmux_session_options "$1" "${WORKTREE_ID:-}" || true
            fi
        }
        # Register the Manager-owned mux mapping and immediately publish a
        # live observation into agent-worktrees. Once that cache entry exists,
        # the resident status-monitor routes rendered @aw_* values through
        # Worktree Manager's daemon instead of leaving a per-session
        # status-updater loop behind.
        _aw_publish_managed_mux_live() {
            local sess="$1"
            local spath="$2"
            [[ -n "$sess" && -n "${LAUNCH_PROJECT:-}" && -n "${WORKTREE_ID:-}" ]] || return 0
            local wm_root
            wm_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P 2>/dev/null || true)"
            [[ -n "$wm_root" ]] || return 0
            source "$wm_root/bin/manager-runtime.sh" || return 0
            # The real mux session's own stable identity (Copilot review
            # finding on PR #3906): stored so a later teardown's own live
            # probe of the SAME tmux session (pane-wrapper.sh) can be
            # compared against it -- the display session name alone is not
            # unique per launch incarnation. Cheap/local/synchronous (a
            # single tmux IPC call), unlike the detached register dispatch
            # below.
            local incarnation=""
            incarnation="$(tmux display-message -t "$sess" -p '#{session_id}:#{session_created}' 2>/dev/null || true)"
            local cli_pane=""
            local -a cli_pane_args=()
            if [[ "${3:-}" == created ]]; then
                cli_pane="$(tmux display-message -t "$sess" -p '#{pane_id}' 2>/dev/null || true)"
                if [[ "$cli_pane" =~ ^%[0-9]+$ ]]; then
                    cli_pane_args=("--cli-pane=$cli_pane")
                fi
            fi
            # Only the canonical spawn handshake is synchronous; expensive
            # registration continues outside the launcher's lifetime.
            aw_manager_callback "$wm_root" register \
                --project="$LAUNCH_PROJECT" \
                --worktree-id="$WORKTREE_ID" \
                --worktree-path="$spath" \
                --mux-session="$sess" \
                --mux-bin="$(type -P tmux)" \
                "${cli_pane_args[@]+"${cli_pane_args[@]}"}" \
                ${incarnation:+--session-incarnation="$incarnation"} \
                >/dev/null 2>&1 || true
        }

        # The external pane creator explicitly settles only its staged New prompt.
        # Creation-only: ordinary embody/attach never injects text, and the
        # potentially slow readiness wait must not block the operator's attach.
        _aw_deliver_pending_seed() {
            local wtid="$1"
            [[ -n "$wtid" ]] || return 0
            [[ -n "$PYTHON" && -x "$PYTHON" ]] || return 0
            local embody_args=(-m agent_worktrees)
            [[ -n "${LAUNCH_PROJECT:-}" ]] && embody_args+=(--project "$LAUNCH_PROJECT")
            embody_args+=(embody --worktree-id "$wtid" --deliver-pending-seed --json)
            ( "$PYTHON" "${embody_args[@]}" >/dev/null 2>&1 & ) || \
                setup_log WARN "seed-delivery embody dispatch failed"
        }

        # If a tmux session already exists for this worktree, join it.
        # The attacher gets the shared view; no post-exit responsibility.
        _aw_join_existing_tmux() {
            aw_assert_cold_resume live-known
            echo "Joining existing session: $TMUX_SESS"
            activity_log mux_attached "$WORKTREE_ID" mux=join
            # Refresh per-session options on (re)connect so a long-lived
            # session picks up the current bar without us owning the global.
            _aw_apply_session_opts "$TMUX_SESS"
            _aw_publish_managed_mux_live "$TMUX_SESS" "${STATUS_PATH:-${WORK_DIR:-$PWD}}"
            set +e
            if [[ -n "${TMUX:-}" ]]; then
                tmux switch-client -t "=$TMUX_SESS"
            else
                tmux attach-session -t "=$TMUX_SESS"
            fi
            TMUX_ATTACH_EXIT=$?
            set -e
            if [[ "$TMUX_ATTACH_EXIT" -ne 0 ]]; then
                setup_log ERROR "Failed to attach to existing tmux session $TMUX_SESS (exit $TMUX_ATTACH_EXIT)."
                activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=attach_failed "exit_code=$TMUX_ATTACH_EXIT"
                echo "ERROR: Failed to attach to existing tmux session '$TMUX_SESS' (exit code $TMUX_ATTACH_EXIT)." >&2
            fi
            exit "$TMUX_ATTACH_EXIT"
        }
        if tmux has-session -t "=$TMUX_SESS" 2>/dev/null; then
            _aw_join_existing_tmux
        fi

        # Create a new tmux session for this worktree.
        # The command is passed directly to new-session so the pane
        # (and session) exits when the process finishes — no lingering
        # shell.
        #
        # Disable errexit while creating the session so we can capture the
        # literal exit code, clean up any partial session, and emit diagnostics
        # before failing the launch.
        set +e
        setup_log INFO "tmux: creating session $TMUX_SESS"
        echo "Creating tmux session: $TMUX_SESS"
        echo ""

        # Propagate profile env vars into the tmux session.
        # The tmux server may predate this shell, so exported vars aren't
        # automatically inherited by new sessions. Identity vars
        # (WORKTREE_PROJECT/WORKTREE_ID) are deliberately NOT injected -- the
        # child resolves context from CWD, and CLEAN_ENV strips any inherited
        # copies inside the pane.
        TMUX_ENV_FLAGS=()
        if [[ -n "${SETUP_LOG:-}" ]]; then
            TMUX_ENV_FLAGS+=(-e "WORKTREE_SETUP_LOG=$SETUP_LOG")
        fi
        if [[ -n "${LAUNCH_ID:-}" ]]; then
            TMUX_ENV_FLAGS+=(-e "WORKTREE_LAUNCH_ID=$LAUNCH_ID")
        fi
        for local_kv in ${ENV_ASSIGNMENTS[@]+"${ENV_ASSIGNMENTS[@]}"}; do
            if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
                case "$local_kv" in
                    GH_TOKEN=*|GITHUB_TOKEN=*|AGENT_WORKTREES_AHP_AUTH_TOKEN=*)
                        continue
                        ;;
                esac
            fi
            TMUX_ENV_FLAGS+=(-e "$local_kv")
        done
        if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
            TMUX_ENV_FLAGS+=(
                -e "COPILOT_CLI_ENABLED_FEATURE_FLAGS=$COPILOT_CLI_ENABLED_FEATURE_FLAGS"
            )
        fi

        # Pane wrapper — catches exit codes, records the pane_exited activity
        # mark, shows diagnostics on crash, and always exits 0 so
        # remain-on-exit doesn't trap the pane. `--aw-wt` carries the worktree
        # id for the mark and is consumed by the wrapper (not forwarded).
        SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
        PANE_WRAPPER="$SCRIPT_DIR/pane-wrapper.sh"
        PANE_MANAGER_ROOT=""
        RECORD_PATH="$(printf '%s' "$JSON" | "$PYTHON" -c \
            'import json,sys; print(json.load(sys.stdin).get("record_path") or "")')" || exit 3
        PANE_SHELL_VERSION="$(printf '%s' "$JSON" | "$PYTHON" -c \
            'import json,sys; print(json.load(sys.stdin).get("pane_shell_version") or "")')" || exit 3
        source "$SCRIPT_DIR/manager-runtime.sh"
        if [[ "$PANE_SHELL_VERSION" == 1 && -n "$RECORD_PATH" \
              && "$OSTYPE" != msys* && "$OSTYPE" != cygwin* ]] \
              && MANAGER_SLOT="$(aw_manager_runtime_slot "${SCRIPT_DIR%/bin}")"; then
            PANE_MANAGER_ROOT="${MANAGER_SLOT%/versions/*}"
            if ! PREPARED_SHELL=$(
                "$PYTHON" -I -m agent_worktrees.session_shell \
                    --record "$RECORD_PATH" --wrapper "$PANE_WRAPPER" \
                    --installation-root "$RUNTIME_DIR" --installation-root "$PANE_MANAGER_ROOT"
            ); then
                setup_log ERROR "Could not prepare installation-independent pane assets"
                exit 3
            fi
            PANE_WRAPPER="$(printf '%s' "$PREPARED_SHELL" | "$PYTHON" -c \
                'import json,sys; print(json.load(sys.stdin)["wrapper"])')" || exit 3
            [[ -r "$PANE_WRAPPER" ]] || exit 3
        fi
        AHP_TOKEN_FILE=""
        TMUX_CREATION_UNCERTAIN=0
        if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
            if [[ ! -r "$PANE_WRAPPER" ]]; then
                setup_log ERROR "AHP tmux launch requires the pane wrapper at $PANE_WRAPPER"
                echo "ERROR: AHP tmux launch requires the agent-worktrees pane wrapper." >&2
                exit 3
            fi
            AHP_TOKEN_DIR=$(mktemp -d \
                "${TMPDIR:-/tmp}/agent-worktrees-ahp.XXXXXX") || exit 3
            if ! chmod 700 "$AHP_TOKEN_DIR"; then
                rmdir "$AHP_TOKEN_DIR" 2>/dev/null || true
                exit 3
            fi
            AHP_TOKEN_FILE="$AHP_TOKEN_DIR/token"
            if ! (umask 077 && printf '%s' "$GH_TOKEN" > "$AHP_TOKEN_FILE"); then
                rm -f -- "$AHP_TOKEN_FILE"
                rmdir "$AHP_TOKEN_DIR" 2>/dev/null || true
                exit 3
            fi
            trap '
                if [[ "${TMUX_CREATION_UNCERTAIN:-0}" != 1 ]]; then
                    [[ -z "${AHP_TOKEN_FILE:-}" ]] || rm -f -- "$AHP_TOKEN_FILE"
                    [[ -z "${AHP_TOKEN_DIR:-}" ]] || rmdir "$AHP_TOKEN_DIR" 2>/dev/null || true
                fi
            ' EXIT
        fi
        if [[ -r "$PANE_WRAPPER" ]]; then
            PANE_CONTROL=(--aw-wt "${WORKTREE_ID:-}")
            if [[ -n "$PANE_MANAGER_ROOT" ]]; then
                PANE_CONTROL+=(--aw-manager-root "$PANE_MANAGER_ROOT" --aw-mux-bin "$(type -P tmux)")
            fi
            if [[ -n "${LAUNCH_PROJECT:-}" ]]; then
                PANE_CONTROL+=(--aw-project "$LAUNCH_PROJECT")
            fi
            if [[ -n "${TMUX_SESS:-}" ]]; then
                PANE_CONTROL+=(--aw-mux-session "$TMUX_SESS")
            fi
            if [[ -n "$AHP_TOKEN_FILE" ]]; then
                PANE_CONTROL+=(--aw-ahp-token-file "$AHP_TOKEN_FILE")
            fi
            PANE_CMD=(
                "${CLEAN_ENV[@]}" bash "$PANE_WRAPPER"
                "${PANE_CONTROL[@]}" "${CMD_ARRAY[@]}"
            )
        else
            setup_log WARN "pane wrapper missing at $PANE_WRAPPER; using direct command"
            PANE_CMD=("${CLEAN_ENV[@]}" "${CMD_ARRAY[@]}")
        fi
        TMUX_COMMAND=(tmux)
        if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
            TMUX_COMMAND=(
                env -u GH_TOKEN -u GITHUB_TOKEN
                -u AGENT_WORKTREES_AHP_AUTH_TOKEN
                -u COPILOT_CLI_ENABLED_FEATURE_FLAGS tmux
            )
        fi

        TMUX_CREATE_MAX_ATTEMPTS=3
        TMUX_CREATE_TOTAL_ATTEMPTS=0
        TMUX_CREATE_EXIT=1
        TMUX_RETRY_CYCLE=1
        TMUX_RETRY_PROMPT="$_SHOW_LAUNCH_STATUS"
        for _copilot_arg in "${COPILOT_PASSTHROUGH[@]+"${COPILOT_PASSTHROUGH[@]}"}"; do
            [[ "$_copilot_arg" == "--stdio" ]] && TMUX_RETRY_PROMPT=0
        done
        if [[ -n "$AW_MUX_CORE" ]]; then
            aw_assert_cold_resume
            TMUX_CREATE_TOTAL_ATTEMPTS=1
            TMUX_RETRY_CYCLE=0
            TMUX_CREATION_UNCERTAIN=1
            TMUX_CORE_STATUS="$(_aw_mux_core create "$AW_MUX_CORE" "$(type -P tmux)" "$TMUX_SESS" \
                new-session -d -s "$TMUX_SESS" -c "${WORK_DIR:-.}" \
                "${TMUX_ENV_FLAGS[@]+"${TMUX_ENV_FLAGS[@]}"}" "${PANE_CMD[@]}")"
            TMUX_CREATE_EXIT=$?
            if [[ "$TMUX_CREATE_EXIT" == 0 ]]; then
                TMUX_CREATION_UNCERTAIN=0
                if [[ "$TMUX_CORE_STATUS" == joined ]]; then
                    if [[ -n "$AHP_TOKEN_FILE" ]]; then
                        rm -f -- "$AHP_TOKEN_FILE"
                        rmdir "$AHP_TOKEN_DIR" 2>/dev/null || true
                    fi
                    _aw_join_existing_tmux
                fi
            elif [[ "$TMUX_CORE_STATUS" == rejected ]]; then
                TMUX_CREATION_UNCERTAIN=0
            fi
        fi
        while [[ "$TMUX_RETRY_CYCLE" == "1" ]]; do
            TMUX_RETRY_CYCLE=0
            for ((TMUX_CREATE_ATTEMPT=1;
                  TMUX_CREATE_ATTEMPT<=TMUX_CREATE_MAX_ATTEMPTS;
                  TMUX_CREATE_ATTEMPT++)); do
                aw_assert_cold_resume
                TMUX_CREATE_TOTAL_ATTEMPTS=$((TMUX_CREATE_TOTAL_ATTEMPTS + 1))
                "${TMUX_COMMAND[@]}" new-session -d -s "$TMUX_SESS" \
                    -c "${WORK_DIR:-.}" \
                    "${TMUX_ENV_FLAGS[@]+"${TMUX_ENV_FLAGS[@]}"}" \
                    "${PANE_CMD[@]}"
                TMUX_CREATE_EXIT=$?
                [[ "$TMUX_CREATE_EXIT" -eq 0 ]] && break

                _aw_cleanup_owned_tmux_session "$TMUX_SESS"
                setup_log WARN \
                    "tmux: create attempt $TMUX_CREATE_ATTEMPT/$TMUX_CREATE_MAX_ATTEMPTS failed (exit $TMUX_CREATE_EXIT)"
                if [[ "$TMUX_CREATE_ATTEMPT" -lt "$TMUX_CREATE_MAX_ATTEMPTS" ]]; then
                    echo "WARNING: tmux startup attempt $TMUX_CREATE_ATTEMPT/$TMUX_CREATE_MAX_ATTEMPTS failed; retrying in 1 second..." >&2
                    sleep 1
                fi
            done

            if [[ "$TMUX_CREATE_EXIT" -ne 0 &&
                  "$TMUX_RETRY_PROMPT" == "1" && -t 0 && -t 1 ]]; then
                read -r -p "tmux could not create '$TMUX_SESS'. Retry? [y/N] " TMUX_RETRY_CHOICE
                case "$TMUX_RETRY_CHOICE" in
                    y|Y|yes|YES|Yes)
                        echo "Retrying tmux startup..." >&2
                        TMUX_RETRY_CYCLE=1
                        ;;
                esac
            fi
        done
        if [[ "$TMUX_CREATE_EXIT" -ne 0 ]]; then
            set -e
            if [[ "$TMUX_CREATION_UNCERTAIN" == 1 ]]; then
                setup_log ERROR "tmux creation outcome is unconfirmed; original handoffs retained without retry"
                activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=create_uncertain \
                    "exit_code=$TMUX_CREATE_EXIT"
                echo "ERROR: tmux creation outcome is unconfirmed. The worktree and original handoffs are retained; inspect them before retrying." >&2
                exit "$TMUX_CREATE_EXIT"
            fi
            RECOVERY_PROJECT="${LAUNCH_PROJECT:-agent-worktrees}"
            RECOVERY_COMMAND="$RECOVERY_PROJECT --worktree-id $WORKTREE_ID"
            PRESERVED_PATH="${STATUS_PATH:-${WORK_DIR:-.}}"
            setup_log ERROR "Failed to create tmux session $TMUX_SESS after $TMUX_CREATE_TOTAL_ATTEMPTS attempts (exit $TMUX_CREATE_EXIT). Worktree preserved at $PRESERVED_PATH; retry with: $RECOVERY_COMMAND"
            activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=create_failed \
                "exit_code=$TMUX_CREATE_EXIT" "attempts=$TMUX_CREATE_TOTAL_ATTEMPTS" \
                recoverable=true
            echo "ERROR: Failed to create tmux session '$TMUX_SESS' after $TMUX_CREATE_TOTAL_ATTEMPTS attempts (exit code $TMUX_CREATE_EXIT). The worktree remains at '$PRESERVED_PATH'. Run '$RECOVERY_COMMAND' to retry, or use --no-mux to request a direct session explicitly." >&2
            exit "$TMUX_CREATE_EXIT"
        else

            activity_log mux_attached "$WORKTREE_ID" mux=create \
                "attempts=$TMUX_CREATE_TOTAL_ATTEMPTS"
            _aw_apply_session_opts "$TMUX_SESS"
            _aw_publish_managed_mux_live "$TMUX_SESS" "${STATUS_PATH:-${WORK_DIR:-$PWD}}" created
            if [[ "$_PENDING_NEW_SEED" != "1" && "$_PRESERVED_LAUNCH_SEED" != "1" ]]; then
                _aw_deliver_pending_seed "$WORKTREE_ID"
            fi
            if [[ -n "${TMUX:-}" ]]; then
                tmux switch-client -t "=$TMUX_SESS"
            else
                tmux attach-session -t "=$TMUX_SESS"
            fi
            TMUX_ATTACH_EXIT=$?
            set -e
            if [[ "$TMUX_ATTACH_EXIT" -ne 0 ]]; then
                setup_log ERROR "Failed to attach to new tmux session $TMUX_SESS (exit $TMUX_ATTACH_EXIT)."
                activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=attach_failed "exit_code=$TMUX_ATTACH_EXIT"
                echo "ERROR: Failed to attach to new tmux session '$TMUX_SESS' (exit code $TMUX_ATTACH_EXIT)." >&2
                exit "$TMUX_ATTACH_EXIT"
            fi

            # We're back — either the user detached or the session ended.
            # Only run post-exit if the session is truly gone (user exited
            # the shell, not just detached).
            activity_log mux_detached "$WORKTREE_ID"
            if ! tmux has-session -t "=$TMUX_SESS" 2>/dev/null; then
                activity_log copilot_exited "$WORKTREE_ID" mux=tmux
                # Post-exit finalization
                if ! tmux has-session -t "=$TMUX_SESS" 2>/dev/null; then
                    if [[ "$POST_EXIT" == "1" && -n "$WORKTREE_ID" ]]; then
                        run_post_exit "$WORKTREE_ID" || \
                            echo "WARNING: Post-exit finalization failed. Run 'agent-worktrees finalize' to retry." >&2
                    fi
                fi
            fi

            exit 0
        fi
    fi

    # ── Direct launch (explicit --no-mux only) ────────────────────────

    if [[ "$NO_MUX" != "1" ]]; then
        setup_log ERROR "Internal launcher error: reached direct launch without --no-mux."
        activity_log mux_failed "$WORKTREE_ID" mux=tmux reason=unexpected_fallthrough exit_code=1
        echo "ERROR: Internal launcher error: reached direct launch without --no-mux." >&2
        exit 1
    fi

    setup_log INFO "Handing off to setup script"
    echo "Launching Copilot..."
    echo ""

    set +e
    if [[ "$_AHP_RESUME_AVAILABLE" == "1" ]]; then
        GH_TOKEN="$GH_TOKEN" \
        COPILOT_CLI_ENABLED_FEATURE_FLAGS="$COPILOT_CLI_ENABLED_FEATURE_FLAGS" \
            env -u GITHUB_TOKEN -u AGENT_WORKTREES_AHP_AUTH_TOKEN \
            "${CLEAN_ENV[@]}" "${CMD_ARRAY[@]}"
    else
        "${CLEAN_ENV[@]}" "${CMD_ARRAY[@]}"
    fi
    COPILOT_EXIT=$?
    set -e
    activity_log copilot_exited "$WORKTREE_ID" mux=none "exit_code=$COPILOT_EXIT"

    # Post-exit finalization
    if [[ "$POST_EXIT" == "1" && -n "$WORKTREE_ID" ]]; then
        run_post_exit "$WORKTREE_ID" || \
            echo "WARNING: Post-exit finalization failed. Run 'agent-worktrees finalize' to retry." >&2
    fi

    exit $COPILOT_EXIT
fi

echo "ERROR: Unknown action: $ACTION" >&2
exit 1
