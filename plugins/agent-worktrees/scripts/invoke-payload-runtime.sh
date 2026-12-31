#!/usr/bin/env bash
set -euo pipefail

worktrees_entry_fail() {
    local code="$1" cause="${2:-runtime-selection-failed}"
    local evidence="${BASH_SOURCE[0]%/*}/command-errors/command-errors.sh"
    if [[ -f "$evidence" ]] && . "$evidence" &&
        declare -F command_error_write >/dev/null &&
        command_error_write agent-worktrees agent-worktrees-runtime-gate "$cause" "$code"; then
        :
    else
        printf '%s\n' 'command evidence unavailable (Worktrees entry); inspect command-error discovery' >&2
    fi
    exit "$code"
}
worktrees_entry_unhandled() {
    local code="$1"
    [[ $- != *e* ]] || worktrees_entry_fail "$code" explicit-error
}
trap 'worktrees_entry_unhandled "$?"' ERR

PAYLOAD_ROOT="${AGENT_WORKTREES_PAYLOAD_ROOT:-}"
[[ "$PAYLOAD_ROOT" == /* && -d "$PAYLOAD_ROOT" ]] || {
    printf '[agent-worktrees] owning payload root is unavailable.\n' >&2
    worktrees_entry_fail 126 entrypoint-unavailable
}

SCRIPT_DIR="$PAYLOAD_ROOT/scripts"
_aw_update_entry_dir="$PAYLOAD_ROOT/bin"
_aw_update_caller="$0"
_aw_update_payload=1
. "$_aw_update_entry_dir/agent-worktrees-update-entry.sh"
_aw_passive_observation=0
_aw_readiness_entry=0
_aw_skip_project=0
_aw_worktrees_alias=0
_aw_first_argument=1
for _aw_arg in "$@"; do
    if [[ "$_aw_first_argument" == 1 ]]; then
        _aw_first_argument=0
        [[ "$_aw_arg" != agent-worktrees ]] || continue
    fi
    if [[ "$_aw_skip_project" == 1 ]]; then
        _aw_skip_project=0
        continue
    fi
    case "$_aw_arg" in
        --project|-p) _aw_skip_project=1 ;;
        --project=*) ;;
        worktree|worktrees)
            [[ "$_aw_worktrees_alias" == 0 ]] || break
            _aw_worktrees_alias=1
            ;;
        worktree-observations|worktree-observation-history|worktree-data-read)
            _aw_passive_observation=1
            break
            ;;
        installer-readiness|invocation-contract)
            _aw_readiness_entry=1
            break
            ;;
        *) break ;;
    esac
done
MODE_RUNNER="$SCRIPT_DIR/installation-context/installation-context.sh"
JSON_QUERY="$SCRIPT_DIR/installation-context/json-query.awk"
RUNTIME_RESOLVER="$SCRIPT_DIR/resolve-runtime.sh"
INSTALLER="$SCRIPT_DIR/install.sh"
LEGACY_ROOT="$HOME/.agent-worktrees" # marketplace-isolation: allow legacy compatibility root
SEP=$'\034'

boot_trace_ms() {
    local raw=""
    if raw="$(date +%s%3N 2>/dev/null)"; then
        case "$raw" in
            [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9])
                printf '%s\n' "$raw"
                return 0
                ;;
        esac
    fi
    if raw="$(date +%s%N 2>/dev/null)"; then
        case "$raw" in
            [0-9]*)
                if [[ "${#raw}" -eq 19 ]]; then
                    printf '%s\n' "${raw%??????}"
                    return 0
                fi
                ;;
        esac
    fi
    if raw="$(date +%s 2>/dev/null)"; then
        case "$raw" in
            [0-9]*) printf '%s000\n' "$raw"; return 0 ;;
        esac
    fi
    printf '0000000000000\n'
}

boot_trace_iso() {
    local raw=""
    if raw="$(date -u +%Y-%m-%dT%H:%M:%S+00:00 2>/dev/null)"; then
        printf '%s\n' "$raw"
        return 0
    fi
    printf '1970-01-01T00:00:00+00:00\n'
}

boot_trace_log() {
    [[ -n "${RUNTIME_ROOT:-}" ]] || return 0
    # Never force-create the LEGACY root purely to write a boot-trace
    # record -- see invoke-payload-runtime.ps1's own identical guard for
    # the full rationale (Copilot review follow-up, PR #3310). A genuine
    # first-ever legacy install is NOT suppressed: WILL_PROVISION is set
    # true as soon as self-provisioning is actually committed to (see the
    # call site below), which creates the legacy root eagerly so even the
    # earlier `resolver-loaded`/`shim-start` phases -- emitted before
    # `provision-start`'s own explicit `mkdir -p` -- are captured instead
    # of silently dropped.
    if [[ "$RUNTIME_ROOT" == "$LEGACY_ROOT" && ! -d "$RUNTIME_ROOT" ]]; then
        [[ -n "${WILL_PROVISION:-}" ]] || return 0
        mkdir -p "$RUNTIME_ROOT" 2>/dev/null || return 0
    fi
    local phase="$1" now_ms="$2" dispatch_path="${3-}"
    local log_path="$RUNTIME_ROOT/logs/activity.jsonl"
    local log_dir="${log_path%/*}"
    [[ -d "$log_dir" ]] || mkdir -p "$log_dir" 2>/dev/null || return 0
    local line
    line="{\"ts\":\"$(boot_trace_iso)\",\"event\":\"boot_trace\",\"plugin\":\"agent-worktrees\",\"phase\":\"$(boot_trace_escape_json "$phase")\",\"t_ms\":$now_ms,\"pid\":$$"
    [[ -n "${HOSTNAME:-}" ]] && line="$line,\"host\":\"$(boot_trace_escape_json "$HOSTNAME")\""
    line="$line,\"source\":\"launcher\""
    [[ -n "$dispatch_path" ]] && line="$line,\"path\":\"$(boot_trace_escape_json "$dispatch_path")\""
    line="$line}"
    { printf '%s\n' "$line" >> "$log_path"; } 2>/dev/null || true
    boot_trace_maybe_prune "$log_path"
}

# Escapes backslash and double-quote so an inherited/environment-sourced
# value (HOSTNAME) can never produce a malformed JSONL line (Copilot
# review, PR #3310). Bash builtin substitution -- no subprocess spawn,
# unlike the plain-POSIX-sh templates' sed-based equivalent.
boot_trace_escape_json() {
    local v="$1"
    v="${v//\\/\\\\}"
    v="${v//\"/\\\"}"
    printf '%s' "$v"
}

# Mirrors agent_worktrees.activity._maybe_prune/_prune's own retention window
# (RETENTION_DAYS=7, _PRUNE_SIZE_BYTES=512*1024) so a launch that emits
# boot_trace lines but never triggers a later Python-side log_event() call
# (e.g. it exits before the real module runs any activity-logging code path)
# does not grow activity.jsonl unbounded.
#
# The rewrite itself is NEVER run inline here. This can run on every single
# launch (including one dispatched from a live picker session), and
# rewriting a multi-megabyte log line-by-line takes several seconds -- long
# enough to freeze that picker between keypresses. Instead, once the file is
# large, this claims the current debounce window's marker (see
# boot_trace_claim_prune_marker) and hands the actual rewrite to a detached
# `agent_worktrees activity-prune-worker` child -- mirroring the Python-side
# activity._dispatch_background_prune -- so the caller never waits on it.
# Best-effort throughout: a pruning failure (or no runtime yet resolved to
# dispatch the worker with) never affects the caller.
boot_trace_maybe_prune() {
    local log_path="$1" size
    size="$(wc -c < "$log_path" 2>/dev/null)" || return 0
    size="${size//[[:space:]]/}"
    [[ "$size" =~ ^[0-9]+$ ]] || return 0
    (( size >= 524288 )) || return 0
    [[ -n "${AGENT_RT_PY:-}" ]] || return 0  # no runtime yet to dispatch the worker with
    boot_trace_claim_prune_marker "$log_path" || return 0
    # `( cmd & )` alone only backgrounds the worker -- it stays in this
    # shell's own session/process group, so a terminal teardown, SSH
    # disconnect, or process-group signal can still kill it after the
    # marker above has already claimed the hour's dispatch slot (losing
    # that window's prune until the next bucket). `setsid` gives it its
    # own session, the same real detachment agent_procutil.detached_kwargs()
    # provides on the Python path (start_new_session=True); `nohup` is the
    # fallback where `setsid` isn't installed (e.g. stock macOS) -- it
    # won't survive a process-group-wide signal, but does survive the
    # common SIGHUP-on-hangup case this review was raised against.
    local detach=()
    if command -v setsid >/dev/null 2>&1; then
        detach=(setsid)
    elif command -v nohup >/dev/null 2>&1; then
        detach=(nohup)
    fi
    ( PYTHONPATH="" "${detach[@]}" "$AGENT_RT_PY" -I -m agent_worktrees activity-prune-worker \
        "$log_path" 7 </dev/null >/dev/null 2>&1 & ) || true
}

# Atomically claims *this debounce window's* dispatch slot for $log_path, so
# a burst of concurrent launches -- all seeing the log large at the same
# time -- dispatches at most one background prune for this window, not one
# per launch. Mirrors the Python-side activity._claim_prune_marker: each
# window gets its own marker file (named by its epoch-hour bucket number).
# `set -C` (noclobber) makes the shell's own redirection fail if that exact
# marker already exists, giving an atomic exclusive create. Unlike a single
# shared marker refreshed in place, there is no separate "renew a stale
# marker" step and therefore no window where multiple processes can all
# believe they renewed the same claim.
boot_trace_claim_prune_marker() {
    local log_path="$1" now_epoch bucket marker
    now_epoch="$(date +%s 2>/dev/null || echo 0)"
    bucket=$(( now_epoch / 3600 ))
    marker="${log_path}.prune-marker.${bucket}"
    ( set -o noclobber; : > "$marker" ) 2>/dev/null || return 1
    # Cleans up markers at least 2 whole windows behind $bucket -- never the
    # immediately-preceding one ($bucket - 1). Mirrors the Python-side
    # activity._PRUNE_MARKER_CLEANUP_GRACE_WINDOWS: a caller that read the
    # clock right at the previous window's tail and was then descheduled
    # before its (otherwise instantaneous) exclusive create can still be
    # holding that bucket's claim-in-flight -- deleting it here would let
    # that delayed caller's create succeed a second time once it resumes,
    # dispatching a duplicate worker. Requiring a full extra window's worth
    # of delay between reading the clock and one file-create call makes
    # that race a scheduling pathology, not a realistic occurrence -- same
    # best-effort posture as the rest of this module.
    local cutoff=$(( bucket - 1 ))
    local f suffix
    for f in "${log_path}.prune-marker."*; do
        [[ -e "$f" ]] || continue
        suffix="${f#"${log_path}.prune-marker."}"
        [[ "$suffix" =~ ^[0-9]+$ ]] || continue  # not one of ours -- leave it alone
        (( suffix < cutoff )) && rm -f -- "$f" 2>/dev/null
    done
    return 0
}

boot_trace() {
    local phase="$1" dispatch_path="${2-}" now_ms
    now_ms="$(boot_trace_ms)"
    boot_trace_log "$phase" "$now_ms" "$dispatch_path"
    [[ -n "${COPILOT_EXTENSIONS_BOOT_TRACE:-}" ]] || return 0
    local plugin="${COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN:-agent-worktrees}"
    if [[ -n "$dispatch_path" ]]; then
        printf '::boot-trace:: plugin=%s phase=%s t=%s path=%s\n' \
            "$plugin" "$phase" "$now_ms" "$dispatch_path" >&2
    else
        printf '::boot-trace:: plugin=%s phase=%s t=%s\n' \
            "$plugin" "$phase" "$now_ms" >&2
    fi
}

json_path() {
    local result="" component
    for component in "$@"; do
        [[ -z "$result" ]] || result+="$SEP"
        result+="$component"
    done
    printf '%s' "$result"
}

json_get() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=get -v "query_path=$2" <<<"$1"
}

json_type() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=type -v "query_path=$2" "$3"
}

json_len() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=len -v "query_path=$2" "$3"
}

profile_home() {
    local uid entry="" home_path="" user=""
    uid="$(id -u 2>/dev/null)" || return 1
    if command -v getent >/dev/null 2>&1; then
        entry="$(getent passwd "$uid" 2>/dev/null || true)"
    fi
    if [[ -z "$entry" && -r /etc/passwd ]]; then
        entry="$(LC_ALL=C awk -F: -v uid="$uid" '$3 == uid { print; exit }' /etc/passwd)"
    fi
    if [[ -n "$entry" ]]; then
        home_path="$(printf '%s' "$entry" | LC_ALL=C cut -d: -f6)"
    elif command -v dscl >/dev/null 2>&1; then
        user="$(id -un 2>/dev/null || true)"
        if [[ -n "$user" ]]; then
            home_path="$(dscl . -read "/Users/$user" NFSHomeDirectory 2>/dev/null |
                LC_ALL=C awk '$1 == "NFSHomeDirectory:" { $1 = ""; sub(/^[[:space:]]+/, ""); print; exit }' || true)"
        fi
    fi
    [[ "$home_path" == /* && -d "$home_path" ]] || return 1
    (cd -P -- "$home_path" && pwd)
}

resolve_runtime() {
    local AGENT_RT_RESOLVE_TRACE_MODE=ready result
    AGENT_RT_PY=""
    AW_FENCED=""
    if [[ -n "${COPILOT_EXTENSIONS_BOOT_TRACE:-}" ]]; then
        export COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN="agent-worktrees"
    fi
    AGENT_RT_ROOT="$RUNTIME_ROOT"
    export AGENT_RT_ROOT
    set +e
    # shellcheck source=/dev/null
    . "$RUNTIME_RESOLVER"
    result=$?
    set -e
    if [[ "$result" -ne 0 ]]; then
        printf '[agent-worktrees] runtime resolver failed; update the owning installation.\n' >&2
        worktrees_entry_fail 126
    fi
    # A migration copy-window fence outlasted the resolver's wait; an empty
    # AGENT_RT_PY is then not a missing install to provision around.
    [[ -z "${AW_FENCED:-}" ]] || worktrees_entry_fail 75 runtime-selection-failed
    if [[ -n "$AGENT_RT_PY" ]]; then
        AGENT_RT_PY="$(admit_runtime_python "$AGENT_RT_PY")" || worktrees_entry_fail 126 python-unavailable
    fi
}

admit_runtime_python() (
    local expected="$1" provider="$SCRIPT_DIR/_bootstrap_python/bootstrap-uv.sh"
    local capture="$SCRIPT_DIR/native_capture.sh" uv
    # First-use resolution keeps its lock/traps in the caller, not this helper.
    trap - EXIT INT TERM
    exec 5>&- 6>&- 7>&- 8>&- 9>&-
    if [[ ! -f "$capture" ]]; then
        capture="$PAYLOAD_ROOT/../../libs/agent-procutil/src/agent_procutil/native_capture.sh"
    fi
    if [[ ! -f "$provider" || ! -f "$capture" ]]; then
        printf '%s\n' '[agent-worktrees] application runtime admission support is unavailable; use explicit setup.' >&2
        return 126
    fi
    uv="$(command -v uv)" || {
        printf '%s\n' '[agent-worktrees] uv is unavailable; prepare the command prerequisites through explicit setup.' >&2
        return 126
    }
    . "$capture"
    if ! capture_native_process 10 "$BASH" -c \
        '. "$1"; resolve_uv_runtime_python "$2" "$3"' \
        worktrees-runtime-admission "$provider" "$expected" "$uv"; then
        printf '%s\n' '[agent-worktrees] application runtime admission failed; use explicit setup.' >&2
        return 126
    fi
    printf '%s\n' "$__native_capture_output"
)

run_runtime() {
    if [[ -n "$CONTEXT" ]]; then
        export COPILOT_EXTENSIONS_CONTEXT="$CONTEXT"
    else
        unset COPILOT_EXTENSIONS_CONTEXT
    fi
    if [[ "$_aw_readiness_entry" == 1 ]]; then
        exec "$AGENT_RT_PY" -I -B -X utf8 "$PAYLOAD_ROOT/scripts/versioned_runtime_probe.py" --plugin agent-worktrees --module agent_worktrees -- "$@"
    fi
    local selector_root selected_cache
    local -a cache_arguments=(-B)
    selector_root="$RUNTIME_ROOT"
    if [[ "$AGENT_RT_PY" == *.exe ]]; then
        selector_root="$(cygpath -aw "$RUNTIME_ROOT")" || selector_root=""
    fi
    selected_cache="$("$AGENT_RT_PY" -I -B -X utf8 -c '
import sys
try:
    from agent_procutil.python_cache import POLICY_VERSION, policy_arguments
    assert POLICY_VERSION == 2
    arguments = policy_arguments(sys.argv[1], runtime=sys.executable)
    assert arguments == ["-B"] or (
        len(arguments) == 2 and arguments[0] == "-X"
        and arguments[1].startswith("pycache_prefix=") and len(arguments[1]) > 15
        and not any(c in arguments[1] for c in "\r\n\0"))
except Exception:
    arguments = ["-B"]
sys.stdout.buffer.write("\n".join(arguments).encode("utf-8"))
' "$selector_root" 2>/dev/null)" || selected_cache=""
    if [[ "$selected_cache" == $'-X\npycache_prefix='* ]]; then
        cache_arguments=(-X "${selected_cache#*$'\n'}")
    fi
    if [[ -f "$SCRIPT_DIR/command-errors.pyz" ]]; then
        exec "$AGENT_RT_PY" "${cache_arguments[@]}" "$SCRIPT_DIR/command-errors.pyz" \
            run agent-worktrees agent-worktrees-runtime agent_worktrees -- "$@"
    fi
    printf '[agent-worktrees] command evidence support unavailable; original command continues.\n' >&2
    exec "$AGENT_RT_PY" "${cache_arguments[@]}" -m agent_worktrees "$@"
}

[[ -f "$MODE_RUNNER" && -f "$JSON_QUERY" && -f "$RUNTIME_RESOLVER" &&
   -f "$INSTALLER" ]] || {
    printf '[agent-worktrees] installation-context runtime support is unavailable.\n' >&2
    worktrees_entry_fail 126
}

PROFILE_HOME="$(profile_home)" || {
    printf '[agent-worktrees] cannot determine the canonical account home.\n' >&2
    worktrees_entry_fail 126
}
POLICY="$PROFILE_HOME/.copilot-extensions/installation-mode.json"
POLICY_PRESENT=0
[[ -e "$POLICY" || -L "$POLICY" ]] && POLICY_PRESENT=1
RUNTIME_ROOT="$LEGACY_ROOT"
CONTEXT=""
RESOLUTION_STATUS=ready
RESOLUTION_REASON=policy-default-false
ACTUAL_MODE=legacy
DESIRED_MODE=legacy

STATUS_ARGS=(
    status
    --payload-root "$PAYLOAD_ROOT"
    --plugin-id agent-worktrees
    --legacy-root "$LEGACY_ROOT"
)
if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
    STATUS_ARGS+=(--context "$COPILOT_EXTENSIONS_CONTEXT")
    CONTEXT_DURABLE_HOME="$COPILOT_EXTENSIONS_CONTEXT"
    for _part in 1 2 3 4 5; do
        CONTEXT_DURABLE_HOME="$(dirname -- "$CONTEXT_DURABLE_HOME")"
    done
    STATUS_ARGS+=(--durable-home "$CONTEXT_DURABLE_HOME")
fi
set +e
RESOLUTION="$(bash "$MODE_RUNNER" "${STATUS_ARGS[@]}" 2>&1)"
RESOLUTION_RC=$?
set -e
if [[ "$RESOLUTION_RC" -ne 0 ]]; then
    printf '[agent-worktrees] installation context could not be resolved: %s\n' \
        "$RESOLUTION" >&2
    worktrees_entry_fail 126
fi
RESOLUTION_STATUS="$(json_get "$RESOLUTION" "$(json_path status)" 2>/dev/null || true)"
RESOLUTION_REASON="$(json_get "$RESOLUTION" "$(json_path reason)" 2>/dev/null || true)"
ACTUAL_MODE="$(json_get "$RESOLUTION" "$(json_path actualMode)" 2>/dev/null || true)"
DESIRED_MODE="$(json_get "$RESOLUTION" "$(json_path desiredMode)" 2>/dev/null || true)"
ACTIVATION_GENERATION="$(json_get "$RESOLUTION" "$(json_path activationGeneration)" 2>/dev/null || true)"
# NOTE: the `status` action's result schema never includes `namespaceGeneration`
# (only `activationGeneration` and `installGeneration`). `namespaceGeneration`
# genuinely belongs to the `validate` action's richer result instead -- see the
# `.ps1` twin's fix for the matching crash under Set-StrictMode.
INSTALL_GENERATION="$(json_get "$RESOLUTION" "$(json_path installGeneration)" 2>/dev/null || true)"
SIMPLE_POLICY_LEGACY=0
if [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
      "$POLICY_PRESENT" == 0 &&
      "$RESOLUTION_STATUS" == provenance-blocked &&
      "$(json_get "$RESOLUTION" "$(json_path policy state)" 2>/dev/null || true)" == missing &&
      "$(json_get "$RESOLUTION" "$(json_path policy enabled)" 2>/dev/null || true)" == false &&
      "$(json_get "$RESOLUTION" "$(json_path policy reason)" 2>/dev/null || true)" == policy-default-false &&
      -z "$(json_get "$RESOLUTION" "$(json_path legacy tombstone)" 2>/dev/null || true)" &&
      "$(json_get "$RESOLUTION" "$(json_path legacy disposition)" 2>/dev/null || true)" == active ]]; then
    SIMPLE_POLICY_LEGACY=1
elif [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
      "$RESOLUTION_STATUS" == provenance-blocked &&
      "$(json_get "$RESOLUTION" "$(json_path policy state)" 2>/dev/null || true)" == valid &&
      "$(json_get "$RESOLUTION" "$(json_path policy enabled)" 2>/dev/null || true)" == false &&
      -z "$(json_get "$RESOLUTION" "$(json_path legacy tombstone)" 2>/dev/null || true)" &&
      "$(json_get "$RESOLUTION" "$(json_path legacy disposition)" 2>/dev/null || true)" == active ]]; then
    MARKETPLACES_PATH="$(json_path installationMode marketplaces)"
      set +e
      MARKETPLACES_TYPE="$(
          json_type "$RESOLUTION" "$MARKETPLACES_PATH" "$POLICY" 2>/dev/null
      )"
      MARKETPLACES_TYPE_RC=$?
      set -e
      if [[ "$MARKETPLACES_TYPE_RC" == 3 ]]; then
          SIMPLE_POLICY_LEGACY=1
      elif [[ "$MARKETPLACES_TYPE_RC" == 0 &&
              "$MARKETPLACES_TYPE" == object ]]; then
          set +e
          MARKETPLACES_LEN="$(
              json_len "$RESOLUTION" "$MARKETPLACES_PATH" "$POLICY" 2>/dev/null
          )"
          MARKETPLACES_LEN_RC=$?
          set -e
          if [[ "$MARKETPLACES_LEN_RC" == 0 && "$MARKETPLACES_LEN" == 0 ]]; then
              SIMPLE_POLICY_LEGACY=1
          fi
      fi
fi
_AW_NEW_FOOTPRINT=0
if [[ ( "$RESOLUTION_STATUS" == ready &&
      "$ACTUAL_MODE" == legacy &&
      "$DESIRED_MODE" == legacy ) ||
      "$SIMPLE_POLICY_LEGACY" == 1 ]]; then
    if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        printf '[agent-worktrees] requested installation context is not active.\n' >&2
        worktrees_entry_fail 126
    fi
    _aw_fp_sel="$HOME/.copilot-extensions/install-footprint"
    if [[ "${AGENT_RT_FOLLOW:-}" != 0 && -f "$_aw_fp_sel" && ! -L "$_aw_fp_sel" ]]; then
        _aw_fp_line=""
        _aw_fp_extra=""
        if { { IFS= read -r -n 16 _aw_fp_line || [[ -n "$_aw_fp_line" ]]; } &&
             ! IFS= read -r -n 1 _aw_fp_extra && [[ -z "$_aw_fp_extra" ]]; } < "$_aw_fp_sel" 2>/dev/null; then
            if [[ "$_aw_fp_line" == "new" || "$_aw_fp_line" == $'new\r' ]]; then
                RUNTIME_ROOT="$HOME/.copilot-extensions/apps/agent-worktrees"
                _AW_NEW_FOOTPRINT=1
            fi
        fi
    fi
elif [[ ( "$RESOLUTION_STATUS" == ready &&
          "$RESOLUTION_REASON" == namespaced-active ) ||
        "$RESOLUTION_STATUS" == deactivation-required ]] &&
     [[ "$ACTUAL_MODE" == namespaced ]]; then
    RUNTIME_ROOT="$(json_get "$RESOLUTION" "$(json_path runtimeRoot)" 2>/dev/null || true)"
    CONTEXT="$(json_get "$RESOLUTION" "$(json_path context)" 2>/dev/null || true)"
    if [[ -z "$RUNTIME_ROOT" || -z "$CONTEXT" ]]; then
        printf '[agent-worktrees] active installation context is incomplete.\n' >&2
        worktrees_entry_fail 126
    fi
else
    printf '[agent-worktrees] installation context blocks invocation: status=%s reason=%s.\n' \
        "${RESOLUTION_STATUS:-invalid}" "${RESOLUTION_REASON:-invalid}" >&2
    worktrees_entry_fail 126
fi

VALIDATED_NAMESPACE_GENERATION=""
if [[ "$ACTUAL_MODE" == namespaced ]]; then
    VALIDATION_DURABLE_HOME="$CONTEXT"
    for _part in 1 2 3 4 5; do
        VALIDATION_DURABLE_HOME="$(dirname -- "$VALIDATION_DURABLE_HOME")"
    done
    VALIDATION_ARGS=(
        validate
        --context "$CONTEXT"
        --durable-home "$VALIDATION_DURABLE_HOME"
        --expected-plugin-id agent-worktrees
        --expected-payload-root "$PAYLOAD_ROOT"
    )
    VALIDATION="$(bash "$MODE_RUNNER" "${VALIDATION_ARGS[@]}")" || {
        printf '[agent-worktrees] installation context validation failed.\n' >&2
        worktrees_entry_fail 126
    }
    VALIDATED_NAMESPACE_GENERATION="$(
        json_get "$VALIDATION" "$(json_path namespaceGeneration)" 2>/dev/null || true
    )"
    VALIDATED_INSTALL_GENERATION="$(
        json_get "$VALIDATION" "$(json_path generation)" 2>/dev/null || true
    )"
    [[ "$VALIDATED_INSTALL_GENERATION" == "$INSTALL_GENERATION" ]] || {
        printf '[agent-worktrees] installation context generation does not match governance.\n' >&2
        worktrees_entry_fail 126
    }
fi

installation_resolution_current() {
    local current current_status current_reason current_actual current_desired
    local current_root current_context current_activation_generation
    local current_install_generation
    local current_validation current_validated_namespace current_validated_install
    current="$(bash "$MODE_RUNNER" "${STATUS_ARGS[@]}" 2>/dev/null)" || return 1
    current_status="$(json_get "$current" "$(json_path status)" 2>/dev/null || true)"
    current_reason="$(json_get "$current" "$(json_path reason)" 2>/dev/null || true)"
    current_actual="$(json_get "$current" "$(json_path actualMode)" 2>/dev/null || true)"
    current_desired="$(json_get "$current" "$(json_path desiredMode)" 2>/dev/null || true)"
    current_activation_generation="$(json_get "$current" "$(json_path activationGeneration)" 2>/dev/null || true)"
    current_install_generation="$(json_get "$current" "$(json_path installGeneration)" 2>/dev/null || true)"
    [[ "$current_status" == "$RESOLUTION_STATUS" &&
       "$current_reason" == "$RESOLUTION_REASON" &&
       "$current_actual" == "$ACTUAL_MODE" &&
       "$current_desired" == "$DESIRED_MODE" &&
       "$current_activation_generation" == "$ACTIVATION_GENERATION" &&
       "$current_install_generation" == "$INSTALL_GENERATION" ]] || return 1
    if [[ "$ACTUAL_MODE" == namespaced ]]; then
        current_root="$(json_get "$current" "$(json_path runtimeRoot)" 2>/dev/null || true)"
        current_context="$(json_get "$current" "$(json_path context)" 2>/dev/null || true)"
        [[ "$current_root" == "$RUNTIME_ROOT" && "$current_context" == "$CONTEXT" ]] ||
            return 1
        current_validation="$(
            bash "$MODE_RUNNER" "${VALIDATION_ARGS[@]}" 2>/dev/null
        )" || return 1
        current_validated_namespace="$(
            json_get "$current_validation" "$(json_path namespaceGeneration)" 2>/dev/null || true
        )"
        current_validated_install="$(
            json_get "$current_validation" "$(json_path generation)" 2>/dev/null || true
        )"
        [[ "$current_validated_namespace" == "$VALIDATED_NAMESPACE_GENERATION" &&
           "$current_validated_install" == "$INSTALL_GENERATION" ]] || return 1
    fi
}

assert_plugin_runtime_publication() {
    local probe="" code=0 allowed="" allowed_type="" path="" actual="" expected_root=""
    local probe_args=("${STATUS_ARGS[@]}")
    probe_args[0]=probe-plugin-publication
    probe="$(bash "$MODE_RUNNER" "${probe_args[@]}")" || code=$?
    allowed="$(json_get "$probe" "$(json_path deployment allowPluginPublication)" 2>/dev/null || true)"
    allowed_type="$(LC_ALL=C awk -f "$JSON_QUERY" -v mode=type \
        -v "query_path=$(json_path deployment allowPluginPublication)" <<<"$probe" 2>/dev/null || true)"
    path="$(json_get "$probe" "$(json_path deployment path)" 2>/dev/null || true)"
    actual="$(json_get "$probe" "$(json_path actualMode)" 2>/dev/null || true)"
    if [[ "$ACTUAL_MODE" == legacy || "$SIMPLE_POLICY_LEGACY" == 1 ]]; then
        expected_root="$(json_get "$RESOLUTION" "$(json_path legacy root)" 2>/dev/null || true)"
    else
        expected_root="$(json_get "$RESOLUTION" "$(json_path runtimeRoot)" 2>/dev/null || true)"
    fi
    if [[ "$code" == 0 && "$allowed_type" == boolean && "$allowed" == true &&
          "$actual" == "$ACTUAL_MODE" && "$expected_root" == /* &&
          "$path" == "$expected_root/runtime-deployment.json" ]]; then
        return 0
    fi
    printf '[agent-worktrees] Runtime publication refused: %s Use explicit installation management to install or repair this runtime.\n' "$probe" >&2
    worktrees_entry_fail 126
}

resolve_runtime
if [[ -z "${AGENT_RT_PY:-}" && "$_AW_NEW_FOOTPRINT" != 1 &&
      -z "${AGENT_WORKTREES_NO_SELFPROVISION:-}" &&
      "$_aw_passive_observation" != 1 &&
      "${_aw_update_diagnostic:-0}" != 1 ]]; then
    assert_plugin_runtime_publication
fi
# Commit to self-provisioning (and, in doing so, permit boot_trace_log to
# eagerly create a not-yet-existing legacy root) as soon as we actually
# know provisioning will happen -- i.e. no runtime resolved AND
# self-provisioning isn't disabled -- so the traces below, which fire
# strictly before `provision-start`'s own `mkdir -p`, are captured on a
# genuine first-ever launch instead of silently dropped (Copilot review
# follow-up, PR #3310).
if [[ -z "${AGENT_RT_PY:-}" && "$_AW_NEW_FOOTPRINT" != 1 &&
      -z "${AGENT_WORKTREES_NO_SELFPROVISION:-}" &&
      "$_aw_passive_observation" != 1 &&
      "${_aw_update_diagnostic:-0}" != 1 ]]; then
    WILL_PROVISION=1
fi
boot_trace resolver-loaded
# Log the outer dispatcher template's own `shim-start` phase here, now
# that RUNTIME_ROOT reflects whichever root (legacy or an active
# namespaced context) is genuinely active -- the outer template forwards
# its own timestamp via this env var but never writes the durable record
# itself, precisely because it cannot know which root is correct
# (Copilot review, PR #3310; see the outer dispatcher-posix.tmpl's own
# comment for the full rationale).
if [[ -n "${COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS:-}" ]]; then
    boot_trace_log "shim-start" "$COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS" ""
fi
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    boot_trace dispatch fast
    run_runtime "$@"
fi
if [[ "${_aw_update_diagnostic:-0}" == 1 ]]; then
    printf '%s\n' '[agent-worktrees] selected update operation requires a provisioned runtime; use ordinary update to repair it.' >&2
    worktrees_entry_fail 127
fi
if [[ "$_aw_passive_observation" == 1 ]]; then
    printf '[agent-worktrees] observation reads require an existing runtime; self-provisioning is disabled.\n' >&2
    worktrees_entry_fail 1
fi
if [[ -n "${AGENT_WORKTREES_NO_SELFPROVISION:-}" ]]; then
    printf '[agent-worktrees] runtime not provisioned (AGENT_WORKTREES_NO_SELFPROVISION set).\n' >&2
    worktrees_entry_fail 1
fi
if [[ "$_AW_NEW_FOOTPRINT" == 1 ]]; then
    printf '%s\n' '[agent-worktrees] application-footprint runtime is not provisioned; run worktree-manager update to install or repair it.' >&2
    worktrees_entry_fail 127
fi

printf '[agent-worktrees] runtime not provisioned -- provisioning from the owning payload.\n' >&2
printf '::agent-provisioning:: plugin=agent-worktrees eta_seconds=120 reason=first-use\n' >&2
boot_trace provision-start
mkdir -p "$RUNTIME_ROOT"
LOCK_LINK=""
PROVISION_PID=""
unlock_provision() {
    if [[ -n "$LOCK_LINK" ]]; then
        owner="$(readlink "$LOCK_LINK" 2>/dev/null || true)"
        [[ "$owner" != "$$" ]] || rm -f "$LOCK_LINK"
        LOCK_LINK=""
    else
        flock -u 9 2>/dev/null || true
        exec 9>&-
    fi
}
stop_provision() {
    local exit_code="$1"
    if [[ -n "$PROVISION_PID" ]]; then
        kill -- -"$PROVISION_PID" 2>/dev/null ||
            kill "$PROVISION_PID" 2>/dev/null || true
        wait "$PROVISION_PID" 2>/dev/null || true
        PROVISION_PID=""
    fi
    unlock_provision
    worktrees_entry_fail "$exit_code" interrupted
}
run_provision() {
    local result
    set -m
    "$@" &
    PROVISION_PID=$!
    set +m
    if wait "$PROVISION_PID"; then result=0; else result=$?; fi
    PROVISION_PID=""
    return "$result"
}
if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
    exec 9>"$RUNTIME_ROOT/.provision.lock"
    flock 9
else
    LOCK_LINK="$RUNTIME_ROOT/.provision.lock.pid"
    until ln -s "$$" "$LOCK_LINK" 2>/dev/null; do
        owner="$(readlink "$LOCK_LINK" 2>/dev/null || true)"
        if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
            sleep 1
        elif [[ -n "$owner" && "$(readlink "$LOCK_LINK" 2>/dev/null || true)" == "$owner" ]]; then
            rm -f "$LOCK_LINK"
        else
            # An empty value means the link vanished after the failed
            # `ln -s` (or is not a symlink): never unlink then -- a live lock
            # could be created between the read and the unlink. Just retry.
            sleep 0.1
        fi
    done
fi
trap unlock_provision EXIT
trap 'stop_provision 130' INT
trap 'stop_provision 143' TERM

installation_resolution_current || {
    printf '[agent-worktrees] installation governance changed while waiting; retry.\n' >&2
    worktrees_entry_fail 126
}
resolve_runtime
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    unlock_provision
    trap - EXIT INT TERM
    boot_trace resolver-loaded
    boot_trace dispatch locked-fast
    run_runtime "$@"
fi

assert_plugin_runtime_publication
if [[ "$ACTUAL_MODE" == namespaced ]]; then
    [[ "$RESOLUTION_STATUS" == ready && "$RESOLUTION_REASON" == namespaced-active ]] || {
        printf '[agent-worktrees] deactivation-pending installation cannot provision a new runtime.\n' >&2
        worktrees_entry_fail 126
    }
    export COPILOT_EXTENSIONS_CONTEXT="$CONTEXT"
    run_provision bash "$INSTALLER" install --install-dir "$RUNTIME_ROOT" >&2
else
    run_provision bash "$INSTALLER" stamp >&2
    SNAPSHOT="$(cat "$LEGACY_ROOT/payload-dir" 2>/dev/null || true)"
    SNAPSHOT_INSTALLER="$SNAPSHOT/scripts/install.sh"
    [[ -f "$SNAPSHOT_INSTALLER" ]] || {
        printf '[agent-worktrees] stamped snapshot installer not found: %s\n' \
            "$SNAPSHOT_INSTALLER" >&2
        worktrees_entry_fail 127
    }
    run_provision bash "$SNAPSHOT_INSTALLER" provision >&2
fi
boot_trace provision-end
installation_resolution_current || {
    printf '[agent-worktrees] installation governance changed during provisioning.\n' >&2
    worktrees_entry_fail 126
}
resolve_runtime
boot_trace resolver-loaded
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    unlock_provision
    trap - EXIT INT TERM
    boot_trace dispatch provisioned
    run_runtime "$@"
fi
printf '[agent-worktrees] provisioning completed without a resolvable runtime.\n' >&2
worktrees_entry_fail 1
