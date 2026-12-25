#!/usr/bin/env bash
# Installation driver contract: logger-first-use-v1
set -euo pipefail

logger_entry_fail() {
    local code="$1" cause="${2:-runtime-selection-failed}"
    local evidence="${BASH_SOURCE[0]%/*}/command-errors/command-errors.sh"
    if [[ -f "$evidence" ]] && . "$evidence" &&
        declare -F command_error_write >/dev/null &&
        command_error_write agent-logger agent-logger-runtime-gate "$cause" "$code"; then
        :
    else
        printf '%s\n' 'command evidence unavailable (Logger entry); inspect command-error discovery' >&2
    fi
    exit "$code"
}
logger_entry_unhandled() {
    local code="$1"
    [[ $- != *e* ]] || logger_entry_fail "$code" explicit-error
}
trap 'logger_entry_unhandled "$?"' ERR

export PYTHONUTF8=1
unset PYTHONPATH PYTHONHOME

PAYLOAD_ROOT="${AGENT_LOGGER_PAYLOAD_ROOT:-}"
[[ "$PAYLOAD_ROOT" == /* && -d "$PAYLOAD_ROOT" ]] || {
    printf '[agent-logger] owning payload root is unavailable.\n' >&2
    logger_entry_fail 126 entrypoint-unavailable
}

SCRIPT_DIR="$PAYLOAD_ROOT/scripts"
MODE_RUNNER="$SCRIPT_DIR/installation-context/installation-context.sh"
JSON_QUERY="$SCRIPT_DIR/installation-context/json-query.awk"
RUNTIME_RESOLVER="$SCRIPT_DIR/resolve-runtime.sh"
INSTALLER="$SCRIPT_DIR/install.sh"
LEGACY_ROOT="${AGENT_LOGGER_HOME:-$HOME/.agent-logger}" # marketplace-isolation: allow legacy compatibility root
COMMAND="${COPILOT_EXTENSIONS_PAYLOAD_COMMAND:-agent-logger}"
MODULE="${COPILOT_EXTENSIONS_PAYLOAD_MODULE:-agent_logger}"
SEP=$'\034'

case "$COMMAND:$MODULE" in
    agent-logger:agent_logger|\
    collate-session:agent_logger.segmenter.collate|\
    read-session-digest:agent_logger.segmenter.read_digest|\
    prepare-session-log:agent_logger.segmenter.prepare_log|\
    ramp-up-session:agent_logger.segmenter.ramp_up|\
    session-sync:agent_logger.sync.engine)
        ;;
    *)
        printf '[agent-logger] unsupported payload dispatch target: %s -> %s\n' \
            "$COMMAND" "$MODULE" >&2
        logger_entry_fail 126 invalid-arguments
        ;;
esac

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
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=type -v "query_path=$2" <<<"$1"
}

json_type_file() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=type -v "query_path=$2" "$1"
}

json_get_file() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=get -v "query_path=$2" "$1"
}

json_len_file() {
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=len -v "query_path=$2" "$1"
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
            home_path="$(
                dscl . -read "/Users/$user" NFSHomeDirectory 2>/dev/null |
                    LC_ALL=C awk '$1 == "NFSHomeDirectory:" { $1 = ""; sub(/^[[:space:]]+/, ""); print; exit }' ||
                    true
            )"
        fi
    fi
    [[ "${home_path#/}" != "$home_path" && -d "$home_path" ]] || return 1
    (cd -P -- "$home_path" && pwd)
}

scoped_identity_suffix() {
    local normalized="$1"
    normalized="$(printf '%s' "$normalized" | tr '\\' '/' | tr '[:upper:]' '[:lower:]')"
    if command -v sha256sum >/dev/null 2>&1; then
        printf '%s' "$normalized" | sha256sum | awk '{print substr($1,1,12)}'
        return 0
    fi
    if command -v shasum >/dev/null 2>&1; then
        printf '%s' "$normalized" | shasum -a 256 | awk '{print substr($1,1,12)}'
        return 0
    fi
    printf '%s' "$normalized" | cksum | awk '{print $1}'
}

apply_runtime_env() {
    export AGENT_LOGGER_HOME="$RUNTIME_ROOT"
    if [[ -n "$CONTEXT" ]]; then
        export COPILOT_EXTENSIONS_CONTEXT="$CONTEXT"
    else
        unset COPILOT_EXTENSIONS_CONTEXT
    fi
    if [[ -n "$INSTALLATION_ID" ]]; then
        export AGENT_LOGGER_INSTALLATION_ID="$INSTALLATION_ID"
        export AGENT_LOGGER_TIMER_NAME="agent-logger-sync-$SERVICE_SUFFIX"
        export AGENT_LOGGER_TASK_NAME="Agent Logger Session Sync - $SERVICE_SUFFIX" # marketplace-isolation: allow cell-derived-suffix
    else
        unset AGENT_LOGGER_INSTALLATION_ID AGENT_LOGGER_TIMER_NAME AGENT_LOGGER_TASK_NAME
    fi
}

resolve_runtime() {
    local result
    AGENT_RT_PY=""
    AGENT_RT_ROOT="$RUNTIME_ROOT"
    export AGENT_RT_ROOT
    if ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$RUNTIME_RESOLVER"; then
        printf '[agent-logger] read-only runtime resolver is unavailable; update or repair the owning payload.\n' >&2
        logger_entry_fail 126 entrypoint-unavailable
    fi
    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"
    set +e
    # shellcheck source=/dev/null
    . "$RUNTIME_RESOLVER"
    result=$?
    set -e
    if [[ "$result" -eq 0 && -n "${AGENT_RT_ROOT:-}" ]]; then
        RUNTIME_ROOT="$AGENT_RT_ROOT"
    fi
    if [[ "$result" -ne 0 ]]; then
        printf '[agent-logger] runtime resolver failed; update the owning installation.\n' >&2
        logger_entry_fail 126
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
        printf '%s\n' '[agent-logger] application runtime admission support is unavailable; use explicit setup.' >&2
        logger_entry_fail 126 entrypoint-unavailable
    fi
    uv="$(command -v uv)" || {
        printf '%s\n' '[agent-logger] uv is unavailable; prepare the command prerequisites through explicit setup.' >&2
        logger_entry_fail 126 uv-unavailable
    }
    . "$capture"
    if ! capture_native_process 10 "$BASH" -c \
        '. "$1"; resolve_uv_runtime_python "$2" "$3"' \
        logger-runtime-admission "$provider" "$expected" "$uv"; then
        printf '%s\n' '[agent-logger] application runtime admission failed; use explicit setup.' >&2
        logger_entry_fail 126 python-unavailable
    fi
    printf '%s\n' "$__native_capture_output"
)

run_runtime() {
    AGENT_RT_PY="$(admit_runtime_python "$AGENT_RT_PY")" || exit 126
    apply_runtime_env
    if [[ -f "$SCRIPT_DIR/command-errors.pyz" ]]; then
        exec "$AGENT_RT_PY" "$SCRIPT_DIR/command-errors.pyz" run agent-logger agent-logger-runtime "$MODULE" -- "$@"
    fi
    printf '[agent-logger] command evidence support unavailable; original command continues.\n' >&2
    exec "$AGENT_RT_PY" -m "$MODULE" "$@"
}

[[ -f "$MODE_RUNNER" && -f "$JSON_QUERY" && -f "$RUNTIME_RESOLVER" && -f "$INSTALLER" ]] || {
    printf '[agent-logger] installation-context runtime support is unavailable.\n' >&2
    logger_entry_fail 126 entrypoint-unavailable
}

PROFILE_HOME="$(profile_home)" || {
    printf '[agent-logger] cannot determine the canonical account home.\n' >&2
    logger_entry_fail 126
}
POLICY="$PROFILE_HOME/.copilot-extensions/installation-mode.json"
POLICY_PRESENT=0
if [[ -e "$POLICY" || -L "$POLICY" ]]; then
    POLICY_PRESENT=1
fi
RUNTIME_ROOT="$LEGACY_ROOT"
CONTEXT=""
INSTALLATION_ID=""
SERVICE_SUFFIX=""
RESOLUTION_STATUS=ready
RESOLUTION_REASON=policy-default-false
ACTUAL_MODE=legacy
DESIRED_MODE=legacy
STATUS_ARGS=(
    status
    --payload-root "$PAYLOAD_ROOT"
    --plugin-id agent-logger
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
    printf '[agent-logger] installation context could not be resolved: %s\n' \
        "$RESOLUTION" >&2
    logger_entry_fail 126
fi

RESOLUTION_STATUS="$(json_get "$RESOLUTION" "$(json_path status)" 2>/dev/null || true)"
RESOLUTION_REASON="$(json_get "$RESOLUTION" "$(json_path reason)" 2>/dev/null || true)"
ACTUAL_MODE="$(json_get "$RESOLUTION" "$(json_path actualMode)" 2>/dev/null || true)"
DESIRED_MODE="$(json_get "$RESOLUTION" "$(json_path desiredMode)" 2>/dev/null || true)"
INSTALL_GENERATION="$(json_get "$RESOLUTION" "$(json_path installGeneration)" 2>/dev/null || true)"
LEGACY_UNTRANSFERRED=0
if [[ "$(json_get "$RESOLUTION" "$(json_path legacy disposition)" 2>/dev/null || true)" = active &&
      "$(json_type "$RESOLUTION" "$(json_path legacy tombstone)" 2>/dev/null || true)" = null ]]; then
    LEGACY_UNTRANSFERRED=1
fi
SIMPLE_POLICY_LEGACY=0
if [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
      "$POLICY_PRESENT" = 0 &&
      "$RESOLUTION_STATUS" = provenance-blocked &&
      "$LEGACY_UNTRANSFERRED" = 1 &&
      "$(json_get "$RESOLUTION" "$(json_path policy state)" 2>/dev/null || true)" = missing &&
      "$(json_get "$RESOLUTION" "$(json_path policy enabled)" 2>/dev/null || true)" = false &&
      "$(json_get "$RESOLUTION" "$(json_path policy reason)" 2>/dev/null || true)" = policy-default-false ]]; then
    SIMPLE_POLICY_LEGACY=1
elif [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
        "$RESOLUTION_STATUS" = provenance-blocked &&
        "$POLICY_PRESENT" = 1 &&
        "$LEGACY_UNTRANSFERRED" = 1 &&
        "$(json_get "$RESOLUTION" "$(json_path policy state)" 2>/dev/null || true)" = valid &&
        "$(json_get "$RESOLUTION" "$(json_path policy enabled)" 2>/dev/null || true)" = false ]]; then
    MARKETPLACES_PATH="$(json_path installationMode marketplaces)"
    MARKETPLACES_TYPE="$(json_type_file "$POLICY" "$MARKETPLACES_PATH" 2>/dev/null || true)"
    ENABLED_PATH="$(json_path installationMode enabled)"
    ENABLED_TYPE="$(json_type_file "$POLICY" "$ENABLED_PATH" 2>/dev/null || true)"
    POLICY_TYPE="$(json_type_file "$POLICY" "" 2>/dev/null || true)"
    MODE_TYPE="$(json_type_file "$POLICY" "$(json_path installationMode)" 2>/dev/null || true)"
    if [[ "$POLICY_TYPE" = object &&
          ( -z "$MODE_TYPE" || "$MODE_TYPE" = object ) &&
          ( -z "$ENABLED_TYPE" ||
            ( "$ENABLED_TYPE" = boolean &&
              "$(json_get_file "$POLICY" "$ENABLED_PATH" 2>/dev/null || true)" = false ) ) &&
          ( -z "$MARKETPLACES_TYPE" ||
          ( "$MARKETPLACES_TYPE" = object &&
            "$(json_len_file "$POLICY" "$MARKETPLACES_PATH" 2>/dev/null || true)" = 0 ) ) ]]; then
        SIMPLE_POLICY_LEGACY=1
    fi
fi

if { [[ "$RESOLUTION_STATUS" = ready &&
        "$ACTUAL_MODE" = legacy &&
        "$DESIRED_MODE" = legacy ]]; } ||
   [[ "$SIMPLE_POLICY_LEGACY" = 1 ]]; then
    if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        printf '[agent-logger] requested installation context is not active.\n' >&2
        logger_entry_fail 126
    fi
    RUNTIME_ROOT="$(json_get "$RESOLUTION" "$(json_path legacy root)" 2>/dev/null || true)"
    if [[ "$RUNTIME_ROOT" != /* ]]; then
        printf '[agent-logger] installation context is missing the canonical legacy root.\n' >&2
        logger_entry_fail 126
    fi
elif { [[ "$RESOLUTION_STATUS" = ready &&
          "$RESOLUTION_REASON" = namespaced-active ]]; } ||
     [[ "$RESOLUTION_STATUS" = deactivation-required ]]; then
    if [[ "$ACTUAL_MODE" != namespaced ]]; then
        printf '[agent-logger] installation context blocks invocation: status=%s reason=%s.\n' \
            "$RESOLUTION_STATUS" "$RESOLUTION_REASON" >&2
        logger_entry_fail 126
    fi
    CONTEXT="$(json_get "$RESOLUTION" "$(json_path context)" 2>/dev/null || true)"
    MARKETPLACE_ID="$(json_get "$RESOLUTION" "$(json_path marketplaceId)" 2>/dev/null || true)"
    if [[ -z "$CONTEXT" || -z "$MARKETPLACE_ID" ]]; then
        printf '[agent-logger] active installation context is incomplete.\n' >&2
        logger_entry_fail 126
    fi
    VALIDATION_DURABLE_HOME="$CONTEXT"
    for _part in 1 2 3 4 5; do
        VALIDATION_DURABLE_HOME="$(dirname -- "$VALIDATION_DURABLE_HOME")"
    done
    VALIDATION="$(
        bash "$MODE_RUNNER" validate \
            --context "$CONTEXT" \
            --durable-home "$VALIDATION_DURABLE_HOME" \
            --expected-plugin-id agent-logger \
            --expected-payload-root "$PAYLOAD_ROOT"
    )" || {
        printf '[agent-logger] installation context validation failed.\n' >&2
        logger_entry_fail 126
    }
    VALIDATED_INSTALL_GENERATION="$(
        json_get "$VALIDATION" "$(json_path generation)" 2>/dev/null || true
    )"
    [[ -z "$INSTALL_GENERATION" || "$VALIDATED_INSTALL_GENERATION" = "$INSTALL_GENERATION" ]] || {
        printf '[agent-logger] installation context generation does not match governance.\n' >&2
        logger_entry_fail 126
    }
    RUNTIME_ROOT="$(json_get "$VALIDATION" "$(json_path pluginRoot)" 2>/dev/null || true)"
    [[ -n "$RUNTIME_ROOT" ]] || {
        printf '[agent-logger] active installation context is missing the plugin root.\n' >&2
        logger_entry_fail 126
    }
    SERVICE_SUFFIX="$(scoped_identity_suffix "$RUNTIME_ROOT")"
    INSTALLATION_ID="$MARKETPLACE_ID/agent-logger"
else
    printf '[agent-logger] installation context blocks invocation: status=%s reason=%s.\n' \
        "${RESOLUTION_STATUS:-invalid}" "${RESOLUTION_REASON:-invalid}" >&2
    logger_entry_fail 126
fi

resolve_runtime
if [[ -n "${AGENT_RT_PY:-}" ]]; then
    run_runtime "$@"
fi

if [[ -n "${AGENT_LOGGER_NO_SELFPROVISION:-}" ]]; then
    printf '[%s] runtime not provisioned (AGENT_LOGGER_NO_SELFPROVISION set).\n' \
        "$COMMAND" >&2
    logger_entry_fail 1 python-unavailable
fi

if [[ -v AGENT_LOGGER_PINNED_CONTEXT ]]; then
    printf '[agent-logger] pinned invocation requires a prepared owning runtime; provision independently.\n' >&2
    logger_entry_fail 126 python-unavailable
fi
if [[ -n "$CONTEXT" || "$RUNTIME_ROOT" != "$HOME/.agent-logger" ||
      -v AGENT_LOGGER_INSTALLATION_ID ]]; then
    printf '[agent-logger] cold namespaced/custom-root provisioning requires explicit installation management.\n' >&2
    logger_entry_fail 126 bootstrap-failed
fi
if [[ -v UPDATE_DRIVER_WITNESS ]]; then
    printf '[agent-logger] nested first-use submission is unsupported; retain the current installation owner.\n' >&2
    logger_entry_fail 126 bootstrap-failed
fi
FIRST_USE="$PAYLOAD_ROOT/libs/update-driver/scripts/first-use.sh"
if [[ ! -f "$FIRST_USE" ]] ||
   ! grep -Fq '# Installation driver lifecycle contract: logger-command-v1' "$FIRST_USE"; then
    printf '[agent-logger] packaged installation driver lacks the Logger command contract.\n' >&2
    logger_entry_fail 126 bootstrap-failed
fi
PROJECT="$(pwd -P)"
bash "$FIRST_USE" "$HOME/.copilot-extensions/update-driver" "$PAYLOAD_ROOT" \
    "$RUNTIME_ROOT" "$PROJECT" --installer-action provision --wait || logger_entry_fail "$?" bootstrap-failed
resolve_runtime
[[ -z "${AGENT_RT_PY:-}" ]] || run_runtime "$@"
printf '[%s] driver completed without a resolvable runtime.\n' "$COMMAND" >&2
logger_entry_fail 1 bootstrap-failed
