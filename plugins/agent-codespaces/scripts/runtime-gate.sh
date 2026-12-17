#!/usr/bin/env bash
set -euo pipefail
entry_fail() {
    local code="$1" cause="${2:-runtime-selection-failed}"
    local evidence="${BASH_SOURCE[0]%/*}/command-errors/command-errors.sh"
    if [[ -f "$evidence" ]] && . "$evidence" &&
        declare -F command_error_write >/dev/null &&
        command_error_write agent-codespaces agent-codespaces-runtime-gate "$cause" "$code"; then
        :
    else
        printf '%s\n' 'command evidence unavailable (Codespaces entry); inspect command-error discovery' >&2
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
# Launch-plan contract: v1
# A namespace poller may request this, then replay the reported launch while
# every reported admission input is unchanged; never inherit the request.
LAUNCH_PLAN="${COPILOT_EXTENSIONS_LAUNCH_PLAN:-}"
unset COPILOT_EXTENSIONS_LAUNCH_PLAN
LAUNCH_PLAN_EMITTER='import json,os,sys
a=sys.argv[1:];n=int(a[1]);s=a[2:2+n];m=int(a[2+n]);v=a[3+n:3+n+m]
e={k:x for k,x in os.environ.items() if k not in ("COPILOT_EXTENSIONS_BOOT_TRACE_SHIM_START_MS","__PYVENV_LAUNCHER__")}
sys.stdout.write(json.dumps({"contract":"copilot-extensions.launch-plan/v1","runtimeRoot":a[0],"checks":[s]+([v] if v else []),"argv":a[3+n+m:],"cwd":os.getcwd(),"environment":e}))'

READINESS_PROBE=0
SKIP_PROJECT=0
for ARGUMENT in "$@"; do
    if [[ "$SKIP_PROJECT" == 1 ]]; then SKIP_PROJECT=0; continue; fi
    case "$ARGUMENT" in
        --p|--pr|--pro|--proj|--proje|--projec|--project|-p) SKIP_PROJECT=1 ;;
        --p=*|--pr=*|--pro=*|--proj=*|--proje=*|--projec=*|--project=*|-p?*) ;;
        --v|--ve|--ver|--verb|--verbo|--verbos|--verbose) ;;
        -v*)
            SHORT_ARGUMENT="${ARGUMENT#-}"
            while [[ "$SHORT_ARGUMENT" == v* ]]; do SHORT_ARGUMENT="${SHORT_ARGUMENT#v}"; done
            case "$SHORT_ARGUMENT" in
                '') ;;
                p) SKIP_PROJECT=1 ;;
                p?*) ;;
                *) break ;;
            esac
            ;;
        installer-readiness|invocation-contract) READINESS_PROBE=1; break ;;
        *) break ;;
    esac
done

PAYLOAD_ROOT="${AGENT_CODESPACES_PAYLOAD_ROOT:-}"
[[ "$PAYLOAD_ROOT" == /* && -d "$PAYLOAD_ROOT" ]] || {
    printf '[agent-codespaces] owning payload root is unavailable.\n' >&2
    entry_fail 126 entrypoint-unavailable
}

SCRIPT_DIR="$PAYLOAD_ROOT/scripts"
MODE_RUNNER="$SCRIPT_DIR/installation-context/installation-context.sh"
JSON_QUERY="$SCRIPT_DIR/installation-context/json-query.awk"
RUNTIME_RESOLVER="$SCRIPT_DIR/resolve-runtime.sh"
INSTALLER="$SCRIPT_DIR/install.sh"
LEGACY_ROOT="${AGENT_CODESPACES_HOME:-$HOME/.agent-codespaces}" # marketplace-isolation: allow legacy compatibility root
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
    LC_ALL=C awk -f "$JSON_QUERY" -v mode=type -v "query_path=$2" <<<"$1"
}

resolve_runtime() {
    local result
    AGENT_RT_PY=""
    AGENT_RT_ROOT="$RUNTIME_ROOT"
    export AGENT_RT_ROOT
    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"
    # Bash 3.2 does not reliably extend the caller's conditional through source.
    set +e
    # shellcheck source=/dev/null
    . "$RUNTIME_RESOLVER"
    result=$?
    set -e
    if [[ "$result" -eq 0 && -n "${AGENT_RT_ROOT:-}" ]]; then
        RUNTIME_ROOT="$AGENT_RT_ROOT"
    fi
    if [[ "$result" -ne 0 ]]; then
        printf '[agent-codespaces] runtime resolver failed. Re-enable/update the plugin, then retry.\n' >&2
        entry_fail 126
    fi
}

apply_runtime_env() {
    export AGENT_CODESPACES_HOME="$RUNTIME_ROOT"
    export AGENT_CODESPACES_PAYLOAD_ROOT="$PAYLOAD_ROOT"
    if [[ -n "$CONTEXT" ]]; then
        export COPILOT_EXTENSIONS_CONTEXT="$CONTEXT"
    else
        unset COPILOT_EXTENSIONS_CONTEXT
    fi
}

admit_runtime_python() (
    local expected="$1" provider="$SCRIPT_DIR/_bootstrap_python/bootstrap-uv.sh"
    local capture="$SCRIPT_DIR/native_capture.sh" uv
    # Admission owns these descriptors only in its subshell, not the application.
    exec 5>&- 6>&- 7>&- 8>&- 9>&-
    if [[ ! -f "$capture" ]]; then
        capture="$PAYLOAD_ROOT/../../libs/agent-procutil/src/agent_procutil/native_capture.sh"
    fi
    if [[ ! -f "$provider" || ! -f "$capture" ]]; then
        printf '%s\n' '[agent-codespaces] application runtime admission support is unavailable; use explicit setup.' >&2
        entry_fail 126 entrypoint-unavailable
    fi
    uv="$(command -v uv)" || {
        printf '%s\n' '[agent-codespaces] uv is unavailable; prepare the command prerequisites through explicit setup.' >&2
        entry_fail 126 uv-unavailable
    }
    . "$capture"
    if ! capture_native_process 10 "$BASH" -c \
        '. "$1"; resolve_uv_runtime_python "$2" "$3"' \
        codespaces-runtime-admission "$provider" "$expected" "$uv"; then
        printf '%s\n' '[agent-codespaces] application runtime admission failed; use explicit setup.' >&2
        entry_fail 126
    fi
    printf '%s\n' "$__native_capture_output"
)

launch_runtime() {
    [[ "$LAUNCH_PLAN" == v1 ]] || exec "$@"
    exec "$1" -I -S -c "$LAUNCH_PLAN_EMITTER" "$RUNTIME_ROOT" \
        "${#STATUS_ARGS[@]}" "${STATUS_ARGS[@]}" \
        "${#VALIDATE_ARGS[@]}" ${VALIDATE_ARGS[@]+"${VALIDATE_ARGS[@]}"} "$@"
}

run_runtime() {
    AGENT_RT_PY="$(admit_runtime_python "$AGENT_RT_PY")" || exit 126
    apply_runtime_env
    if [[ "$READINESS_PROBE" == 1 ]]; then
        exec "$AGENT_RT_PY" -I -B -X utf8 "$PAYLOAD_ROOT/scripts/versioned_runtime_probe.py" --plugin agent-codespaces --module agent_codespaces -- "$@"
    fi
    if [[ -f "$SCRIPT_DIR/command-errors.pyz" ]]; then
        launch_runtime "$AGENT_RT_PY" "$SCRIPT_DIR/command-errors.pyz" run \
            agent-codespaces agent-codespaces-runtime agent_codespaces -- "$@"
    fi
    printf '%s\n' '[agent-codespaces] command evidence support unavailable; original command continues.' >&2
    exec "$AGENT_RT_PY" -m agent_codespaces "$@"
}

[[ -f "$MODE_RUNNER" && -f "$JSON_QUERY" && -f "$RUNTIME_RESOLVER" &&
   -f "$INSTALLER" ]] || {
    printf '[agent-codespaces] installation-context runtime support is unavailable.\n' >&2
    entry_fail 126 entrypoint-unavailable
}
if ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$RUNTIME_RESOLVER"; then
    printf '[agent-codespaces] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.\n' >&2
    entry_fail 126 entrypoint-unavailable
fi

RUNTIME_ROOT="$LEGACY_ROOT"
CONTEXT=""
VALIDATE_ARGS=()
STATUS_ARGS=(
    status
    --payload-root "$PAYLOAD_ROOT"
    --plugin-id agent-codespaces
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
    printf '[agent-codespaces] installation context could not be resolved: %s\n' \
        "$RESOLUTION" >&2
    entry_fail 126
fi

RESOLUTION_STATUS="$(json_get "$RESOLUTION" "$(json_path status)" 2>/dev/null || true)"
RESOLUTION_REASON="$(json_get "$RESOLUTION" "$(json_path reason)" 2>/dev/null || true)"
ACTUAL_MODE="$(json_get "$RESOLUTION" "$(json_path actualMode)" 2>/dev/null || true)"
DESIRED_MODE="$(json_get "$RESOLUTION" "$(json_path desiredMode)" 2>/dev/null || true)"
INSTALL_GENERATION="$(json_get "$RESOLUTION" "$(json_path installGeneration)" 2>/dev/null || true)"
POLICY_ENABLED="$(json_get "$RESOLUTION" "$(json_path policy enabled)" 2>/dev/null || true)"
LEGACY_TOMBSTONE="$(json_get "$RESOLUTION" "$(json_path legacy tombstone)" 2>/dev/null || true)"
LEGACY_DISPOSITION="$(json_get "$RESOLUTION" "$(json_path legacy disposition)" 2>/dev/null || true)"

if [[ "$RESOLUTION_STATUS" == ready &&
      "$ACTUAL_MODE" == legacy &&
      "$DESIRED_MODE" == legacy ]]; then
    if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        printf '[agent-codespaces] requested installation context is not active.\n' >&2
        entry_fail 126
    fi
elif [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
        "$RESOLUTION_STATUS" == provenance-blocked &&
        "$POLICY_ENABLED" == false &&
        -z "$LEGACY_TOMBSTONE" &&
        "$LEGACY_DISPOSITION" == active ]]; then
    :
elif [[ ( "$RESOLUTION_STATUS" == ready &&
          "$RESOLUTION_REASON" == namespaced-active ) ||
        "$RESOLUTION_STATUS" == deactivation-required ]] &&
     [[ "$ACTUAL_MODE" == namespaced ]]; then
    RUNTIME_ROOT="$(json_get "$RESOLUTION" "$(json_path runtimeRoot)" 2>/dev/null || true)"
    CONTEXT="$(json_get "$RESOLUTION" "$(json_path context)" 2>/dev/null || true)"
    if [[ -z "$RUNTIME_ROOT" || -z "$CONTEXT" ]]; then
        printf '[agent-codespaces] active installation context is incomplete.\n' >&2
        entry_fail 126
    fi
    VALIDATION_DURABLE_HOME="$CONTEXT"
    for _part in 1 2 3 4 5; do
        VALIDATION_DURABLE_HOME="$(dirname -- "$VALIDATION_DURABLE_HOME")"
    done
    VALIDATE_ARGS=(
        validate
        --context "$CONTEXT"
        --durable-home "$VALIDATION_DURABLE_HOME"
        --expected-plugin-id agent-codespaces
        --expected-payload-root "$PAYLOAD_ROOT"
    )
    VALIDATION="$(bash "$MODE_RUNNER" "${VALIDATE_ARGS[@]}")" || {
        printf '[agent-codespaces] installation context validation failed.\n' >&2
        entry_fail 126
    }
    VALIDATED_INSTALL_GENERATION="$(
        json_get "$VALIDATION" "$(json_path generation)" 2>/dev/null || true
    )"
    [[ "$VALIDATED_INSTALL_GENERATION" == "$INSTALL_GENERATION" ]] || {
        printf '[agent-codespaces] installation context generation does not match governance.\n' >&2
        entry_fail 126
    }
else
    printf '[agent-codespaces] installation context blocks invocation: status=%s reason=%s.\n' \
        "${RESOLUTION_STATUS:-invalid}" "${RESOLUTION_REASON:-invalid}" >&2
    entry_fail 126
fi

if [[ -z "$CONTEXT" ]]; then
    RUNTIME_ROOT="$(json_get "$RESOLUTION" "$(json_path legacy root)" 2>/dev/null || true)"
    if [[ "$RUNTIME_ROOT" != /* ]]; then
        printf '[agent-codespaces] installation context is missing the canonical legacy root.\n' >&2
        entry_fail 126
    fi
fi

resolve_runtime
if [[ -n "$AGENT_RT_PY" ]]; then
    run_runtime "$@"
fi

if [[ -n "${AGENT_CODESPACES_NO_SELFPROVISION:-}" ]]; then
    printf '[agent-codespaces] runtime not provisioned (AGENT_CODESPACES_NO_SELFPROVISION set).\n' >&2
    entry_fail 1 python-unavailable
fi

PUBLICATION_ARGS=(
    probe-plugin-publication --payload-root "$PAYLOAD_ROOT"
    --plugin-id agent-codespaces --legacy-root "$RUNTIME_ROOT"
)
if [[ -n "$CONTEXT" ]]; then
    PUBLICATION_ARGS+=(--context "$CONTEXT" --durable-home "$VALIDATION_DURABLE_HOME")
fi
PUBLICATION="" PUBLICATION_RC=0
PUBLICATION="$(bash "$MODE_RUNNER" "${PUBLICATION_ARGS[@]}")" || PUBLICATION_RC=$?
PUBLICATION_ROOT_PATH="$(json_path legacy root)"
[[ -z "$CONTEXT" ]] || PUBLICATION_ROOT_PATH="$(json_path runtimeRoot)"
if [[ "$PUBLICATION_RC" != 0 ||
      "$(json_type "$PUBLICATION" "$(json_path deployment allowPluginPublication)" 2>/dev/null || true)" != boolean ||
      "$(json_get "$PUBLICATION" "$(json_path deployment allowPluginPublication)" 2>/dev/null || true)" != true ||
      "$(json_get "$PUBLICATION" "$PUBLICATION_ROOT_PATH" 2>/dev/null || true)" != "$RUNTIME_ROOT" ||
      "$(json_get "$PUBLICATION" "$(json_path deployment path)" 2>/dev/null || true)" != "$RUNTIME_ROOT/runtime-deployment.json" ]]; then
    printf '[agent-codespaces] Runtime publication refused: %s Use explicit installation management to install or repair this runtime.\n' \
        "$PUBLICATION" >&2
    entry_fail 3
fi
resolve_runtime normal
if [[ -n "$AGENT_RT_PY" ]]; then
    run_runtime "$@"
fi
mkdir -p "$RUNTIME_ROOT"
STATUS_PATH="$RUNTIME_ROOT/.provision-status"
_lock_link=""
_unlock_provision() {
    if [[ -n "$_lock_link" ]]; then
        _owner="$(readlink "$_lock_link" 2>/dev/null || true)"
        [[ "$_owner" == "$$" ]] && rm -f "$_lock_link"
        _lock_link=""
    else
        flock -u 9 2>/dev/null || true
        exec 9>&-
    fi
}
if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != "1" ]]; then
    exec 9>"$RUNTIME_ROOT/.provision.lock"
    flock 9
else
    _lock_link="$RUNTIME_ROOT/.provision.lock.pid"
    until ln -s "$$" "$_lock_link" 2>/dev/null; do
        _owner="$(readlink "$_lock_link" 2>/dev/null || true)"
        case "$_owner" in
            *[!0-9]*|"") _live=0 ;;
            *) if kill -0 "$_owner" 2>/dev/null; then _live=1; else _live=0; fi ;;
        esac
        if [[ -z "$_owner" ]]; then
            # The link vanished after the failed `ln -s` (or is not a
            # symlink): never unlink then -- a live lock could be created
            # between the read and the unlink. Just retry.
            sleep 0.1
        elif [[ "$_live" == 0 && "$(readlink "$_lock_link" 2>/dev/null || true)" == "$_owner" ]]; then
            rm -f "$_lock_link"
        else
            sleep 1
        fi
    done
fi
trap '_unlock_provision' EXIT INT TERM
resolve_runtime
if [[ -n "$AGENT_RT_PY" ]]; then
    _unlock_provision
    trap - EXIT INT TERM
    run_runtime "$@"
fi
printf '%s\n' '[agent-codespaces] runtime not provisioned -- provisioning on first use (may take ~30-120s: acquires uv + builds a venv). Do not kill; extend your timeout.' >&2
printf '::agent-provisioning:: plugin=%s eta_seconds=120 reason=first-use status=%s\n' \
    'agent-codespaces' "$STATUS_PATH" >&2
printf 'provisioning %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$STATUS_PATH" 2>/dev/null || true

apply_runtime_env
set +e
bash "$INSTALLER" provision --install-dir "$RUNTIME_ROOT" >&2
PROVISION_EXIT=$?
set -e
if [[ "$PROVISION_EXIT" -ne 0 ]]; then
    printf 'failed rc=%s %s\n' "$PROVISION_EXIT" "$(date -u +%FT%TZ 2>/dev/null)" > "$STATUS_PATH" 2>/dev/null || true
    printf '[agent-codespaces] provisioning FAILED. See the log above; retry, or run: bash "%s" provision --install-dir "%s"\n' \
        "$INSTALLER" "$RUNTIME_ROOT" >&2
    entry_fail "$PROVISION_EXIT" bootstrap-failed
fi

resolve_runtime
if [[ -n "$AGENT_RT_PY" ]]; then
    printf 'ready %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$STATUS_PATH" 2>/dev/null || true
    _unlock_provision
    trap - EXIT INT TERM
    run_runtime "$@"
fi
printf 'failed rc=1 %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$STATUS_PATH" 2>/dev/null || true
printf '[agent-codespaces] provisioning completed without a resolvable runtime.\n' >&2
entry_fail 1 bootstrap-failed
