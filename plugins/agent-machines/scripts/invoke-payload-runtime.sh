#!/usr/bin/env bash
set -euo pipefail
entry_fail() {
    local code="$1" cause="${2:-runtime-selection-failed}"
    local evidence="${BASH_SOURCE[0]%/*}/command-errors/command-errors.sh"
    if [[ -f "$evidence" ]] && . "$evidence" &&
        declare -F command_error_write >/dev/null &&
        command_error_write agent-machines agent-machines-runtime-gate "$cause" "$code"; then
        :
    else
        printf '%s\n' 'command evidence unavailable (Machines entry); inspect command-error discovery' >&2
    fi
    exit "$code"
}
entry_unhandled() {
    local code="$1"
    [[ $- != *e* ]] || entry_fail "$code" explicit-error
}
trap 'entry_unhandled "$?"' ERR
export PYTHONUTF8=1
unset PYTHONPATH PYTHONHOME
CONFIGURATION_ENTRY=0
HEALTH_RUN_ENTRY=0
READ_ONLY_RUNTIME_ENTRY=0
if [[ "${1:-}" == installation-configuration ]]; then
    CONFIGURATION_ENTRY=1
fi
if [[ "${1:-}" == health && ( "${2:-}" == run || "${2:-}" == prepare-job || "${2:-}" == job ) ]]; then
    HEALTH_RUN_ENTRY=1
fi
if [[ "$CONFIGURATION_ENTRY" == 1 || "$HEALTH_RUN_ENTRY" == 1 ]]; then
    READ_ONLY_RUNTIME_ENTRY=1
    export AGENT_RT_RESOLVE_TRACE_MODE=read-only
fi

PAYLOAD_ROOT="${AGENT_MACHINES_PAYLOAD_ROOT:-}"
[[ "$PAYLOAD_ROOT" == /* && -d "$PAYLOAD_ROOT" ]] || {
    printf '[agent-machines] owning payload root is unavailable.\n' >&2
    entry_fail 126 entrypoint-unavailable
}

SCRIPT_DIR="$PAYLOAD_ROOT/scripts"
MODE_RUNNER="$SCRIPT_DIR/installation-context/installation-context.sh"
JSON_QUERY="$SCRIPT_DIR/installation-context/json-query.awk"
RUNTIME_RESOLVER="$SCRIPT_DIR/resolve-runtime.sh"
LEGACY_ROOT="$HOME/.agent-machines" # marketplace-isolation: allow legacy compatibility root
SEP=$'\034'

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
    local result
    AGENT_RT_PY=""
    if [[ -f "$RUNTIME_RESOLVER" ]]; then
        AGENT_RT_ROOT="$RUNTIME_ROOT"
        export AGENT_RT_ROOT
        set +e
        # shellcheck source=/dev/null
        . "$RUNTIME_RESOLVER"
        result=$?
        set -e
        if [[ "$result" -eq 0 && -n "${AGENT_RT_ROOT:-}" ]]; then
            RUNTIME_ROOT="$AGENT_RT_ROOT"
        fi
        if [[ "$result" -ne 0 ]]; then
            printf '[agent-machines] runtime resolver failed; update the owning installation.\n' >&2
            entry_fail 126
        fi
    fi
}

admit_runtime_python() (
    local expected="$1" provider="$SCRIPT_DIR/_bootstrap_python/bootstrap-uv.sh"
    local capture="$SCRIPT_DIR/native_capture.sh" uv
    exec 5>&- 6>&- 7>&- 8>&- 9>&-
    if [[ ! -f "$capture" ]]; then
        capture="$PAYLOAD_ROOT/../../libs/agent-procutil/src/agent_procutil/native_capture.sh"
    fi
    if [[ ! -f "$provider" || ! -f "$capture" ]]; then
        printf '%s\n' '[agent-machines] application runtime admission support is unavailable; use explicit setup.' >&2
        entry_fail 126 entrypoint-unavailable
    fi
    uv="$(command -v uv)" || {
        printf '%s\n' '[agent-machines] uv is unavailable; prepare the command prerequisites through explicit setup.' >&2
        entry_fail 126 uv-unavailable
    }
    . "$capture"
    if ! capture_native_process 10 "$BASH" -c \
        '. "$1"; resolve_uv_runtime_python "$2" "$3"' \
        machines-runtime-admission "$provider" "$expected" "$uv"; then
        printf '%s\n' '[agent-machines] application runtime admission failed; use explicit setup.' >&2
        entry_fail 126
    fi
    printf '%s\n' "$__native_capture_output"
)

run_runtime() {
    AGENT_RT_PY="$(admit_runtime_python "$AGENT_RT_PY")" || exit 126
    if [[ -n "$CONTEXT" ]]; then
        export COPILOT_EXTENSIONS_CONTEXT="$CONTEXT"
    else
        unset COPILOT_EXTENSIONS_CONTEXT
    fi
    if [[ "$HEALTH_RUN_ENTRY" == 1 ]]; then
        exec "$AGENT_RT_PY" -I "$SCRIPT_DIR/health-collection-entry.py" "$@"
    fi
    case "${1:-}" in
        installer-readiness|invocation-contract)
            exec "$AGENT_RT_PY" -I -B -X utf8 "$SCRIPT_DIR/versioned_runtime_probe.py" \
                --plugin agent-machines --module agent_machines -- "$@" ;;
    esac
    if [[ -f "$SCRIPT_DIR/command-errors.pyz" ]]; then
        exec "$AGENT_RT_PY" "$SCRIPT_DIR/command-errors.pyz" run \
            agent-machines agent-machines-runtime agent_machines -- "$@"
    fi
    printf '%s\n' '[agent-machines] command evidence support unavailable; original command continues.' >&2
    exec "$AGENT_RT_PY" -m agent_machines "$@"
}

[[ -f "$MODE_RUNNER" && -f "$JSON_QUERY" && -f "$RUNTIME_RESOLVER" ]] || {
    printf '[agent-machines] installation-context runtime resolver is unavailable.\n' >&2
    entry_fail 126 entrypoint-unavailable
}

PROFILE_HOME="$(profile_home)" || {
    printf '[agent-machines] cannot determine the canonical account home.\n' >&2
    entry_fail 126
}
POLICY="$PROFILE_HOME/.copilot-extensions/installation-mode.json"
POLICY_PRESENT=0
[[ -e "$POLICY" || -L "$POLICY" ]] && POLICY_PRESENT=1
RUNTIME_ROOT="$LEGACY_ROOT"
CONTEXT=""
MARKETPLACE_ID=""
RESOLUTION_STATUS=ready
RESOLUTION_REASON=policy-default-false
ACTUAL_MODE=legacy
DESIRED_MODE=legacy

    STATUS_ARGS=(
        status
        --payload-root "$PAYLOAD_ROOT"
        --plugin-id agent-machines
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
        printf '[agent-machines] installation context could not be resolved: %s\n' "$RESOLUTION" >&2
        entry_fail 126
    fi
    RESOLUTION_STATUS="$(json_get "$RESOLUTION" "$(json_path status)" 2>/dev/null || true)"
    RESOLUTION_REASON="$(json_get "$RESOLUTION" "$(json_path reason)" 2>/dev/null || true)"
    ACTUAL_MODE="$(json_get "$RESOLUTION" "$(json_path actualMode)" 2>/dev/null || true)"
    DESIRED_MODE="$(json_get "$RESOLUTION" "$(json_path desiredMode)" 2>/dev/null || true)"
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
        MARKETPLACES_TYPE="$(json_type "$RESOLUTION" "$MARKETPLACES_PATH" "$POLICY" 2>/dev/null || true)"
        if [[ -z "$MARKETPLACES_TYPE" ]] ||
           [[ "$MARKETPLACES_TYPE" == object &&
              "$(json_len "$RESOLUTION" "$MARKETPLACES_PATH" "$POLICY" 2>/dev/null || true)" == 0 ]]; then
            SIMPLE_POLICY_LEGACY=1
        fi
    fi
    if [[ ( "$RESOLUTION_STATUS" == ready &&
          "$ACTUAL_MODE" == legacy &&
          "$DESIRED_MODE" == legacy ) ||
          "$SIMPLE_POLICY_LEGACY" == 1 ]]; then
        if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
            printf '[agent-machines] requested installation context is not active.\n' >&2
            entry_fail 126
        fi
        RUNTIME_ROOT="$LEGACY_ROOT"
    elif [[ ( "$RESOLUTION_STATUS" == ready &&
              "$RESOLUTION_REASON" == namespaced-active ) ||
            "$RESOLUTION_STATUS" == deactivation-required ]] &&
         [[ "$ACTUAL_MODE" == namespaced ]]; then
        RUNTIME_ROOT="$(json_get "$RESOLUTION" "$(json_path runtimeRoot)" 2>/dev/null || true)"
        CONTEXT="$(json_get "$RESOLUTION" "$(json_path context)" 2>/dev/null || true)"
        MARKETPLACE_ID="$(json_get "$RESOLUTION" "$(json_path marketplaceId)" 2>/dev/null || true)"
        if [[ -z "$RUNTIME_ROOT" || -z "$CONTEXT" || -z "$MARKETPLACE_ID" ]]; then
            printf '[agent-machines] active installation context is incomplete.\n' >&2
            entry_fail 126
        fi
    else
        printf '[agent-machines] installation context blocks invocation: status=%s reason=%s.\n' \
            "${RESOLUTION_STATUS:-invalid}" "${RESOLUTION_REASON:-invalid}" >&2
        entry_fail 126
    fi

resolve_runtime
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    run_runtime "$@"
fi
if [[ "$READ_ONLY_RUNTIME_ENTRY" == 1 ]]; then
    operation=Configuration
    if [[ "$HEALTH_RUN_ENTRY" == 1 ]]; then operation='Health collection'; fi
    printf '[agent-machines] %s requires an already provisioned runtime; use the native setup owner.\n' "$operation" >&2
    entry_fail 1 python-unavailable
fi
if [[ -n "${AGENT_MACHINES_NO_SELFPROVISION:-}" ]]; then
    printf '[agent-machines] runtime not provisioned (AGENT_MACHINES_NO_SELFPROVISION set).\n' >&2
    entry_fail 1 python-unavailable
fi

INSTALLER="$SCRIPT_DIR/init.sh"
[[ -f "$INSTALLER" ]] || {
    printf '[agent-machines] payload installer not found: %s\n' "$INSTALLER" >&2
    entry_fail 127 entrypoint-unavailable
}
printf '[agent-machines] runtime not provisioned -- provisioning from the owning payload.\n' >&2
printf '::agent-provisioning:: plugin=agent-machines eta_seconds=120 reason=first-use\n' >&2
if [[ "$ACTUAL_MODE" == namespaced ]]; then
    [[ "$RESOLUTION_STATUS" == ready && "$RESOLUTION_REASON" == namespaced-active ]] || {
        printf '[agent-machines] deactivation-pending installation cannot provision a new runtime.\n' >&2
        entry_fail 126
    }
    bash "$INSTALLER" cell-provision \
        --context "$CONTEXT" \
        --expected-marketplace-id "$MARKETPLACE_ID" >&2 || entry_fail "$?" bootstrap-failed
    resolve_runtime
    if [[ -n "${AGENT_RT_PY:-}" ]]; then
        run_runtime "$@"
    fi
    printf '[agent-machines] provisioning completed without a resolvable runtime.\n' >&2
    entry_fail 1 bootstrap-failed
fi

mkdir -p "$RUNTIME_ROOT"
LOCK_LINK=""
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
if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
    exec 9>"$RUNTIME_ROOT/.provision.lock"
    flock 9
else
    LOCK_LINK="$RUNTIME_ROOT/.provision.lock.pid"
    REAP_MUTEX="$RUNTIME_ROOT/.provision.reap.mutex"
    until ln -s "$$" "$LOCK_LINK" 2>/dev/null; do
        owner="$(readlink "$LOCK_LINK" 2>/dev/null || true)"
        if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
            sleep 1
            continue
        fi
        # A plain check-then-destroy is still a real TOCTOU even when the
        # destroy step itself is atomic (an `mv`-based claim) -- see
        # libs/payload-invocation/templates/posix-shim.tmpl's matching fix
        # (the downstream tracker) for the full analysis and reproduction
        # history: the staleness verdict above can go stale itself before
        # the destroy runs, letting one racer destroy a FRESH lock another
        # racer already recreated. Serializing the decision-and-destroy via
        # a `mkdir`-based mutex (atomic create-if-absent, same guarantee as
        # `ln -s`) closes that gap: at most one racer can ever be inside
        # this section, and it re-reads staleness there before destroying.
        if ! mkdir "$REAP_MUTEX" 2>/dev/null; then
            sleep 1
            continue
        fi
        owner2="$(readlink "$LOCK_LINK" 2>/dev/null || true)"
        # Unlink only if the link still holds the owner judged stale above
        # and that owner is still not live. An empty value (absent link) or
        # a different value (a newer holder, possibly just released) is never
        # removed: lock creators are not serialized by this mutex, so a live
        # lock could be created between the read and the unlink.
        if [[ -n "$owner2" && "$owner2" == "$owner" ]]; then
            if [[ "$owner2" =~ ^[0-9]+$ ]]; then
                kill -0 "$owner2" 2>/dev/null || rm -f "$LOCK_LINK"
            else
                rm -f "$LOCK_LINK"
            fi
        fi
        rmdir "$REAP_MUTEX" 2>/dev/null || true
    done
fi
trap unlock_provision EXIT INT TERM

resolve_runtime
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    unlock_provision
    trap - EXIT INT TERM
    run_runtime "$@"
fi

bash "$INSTALLER" stamp >&2 || entry_fail "$?" bootstrap-failed
SNAPSHOT="$(cat "$LEGACY_ROOT/payload-dir" 2>/dev/null || true)"
SNAPSHOT_INSTALLER="$SNAPSHOT/scripts/init.sh"
[[ -f "$SNAPSHOT_INSTALLER" ]] || {
    printf '[agent-machines] stamped snapshot installer not found: %s\n' "$SNAPSHOT_INSTALLER" >&2
    entry_fail 127 entrypoint-unavailable
}
bash "$SNAPSHOT_INSTALLER" provision >&2 || entry_fail "$?" bootstrap-failed

resolve_runtime
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    unlock_provision
    trap - EXIT INT TERM
    run_runtime "$@"
fi
printf '[agent-machines] provisioning completed without a resolvable runtime.\n' >&2
entry_fail 1 bootstrap-failed
