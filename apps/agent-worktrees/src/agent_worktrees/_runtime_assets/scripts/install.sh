#!/usr/bin/env bash
# =============================================================================
# install.sh -- Worktree Session Manager -- standardized installer interface
# =============================================================================
# Manages the worktree session infrastructure lifecycle: install, uninstall,
# start, stop, status, update-config, update.
#
# Deploys launcher and finalizer scripts to ~/.agent-worktrees/bin/ and creates
# the project binstub in ~/.local/bin/.
# Shared runtime at ~/.agent-worktrees/; project config at ~/.{project}/.
#
# Usage:
#   bash plugins/agent-worktrees/scripts/install.sh install
#   bash plugins/agent-worktrees/scripts/install.sh install --project-name my-repo
#   bash plugins/agent-worktrees/scripts/install.sh status
#   bash plugins/agent-worktrees/scripts/install.sh update
#   bash plugins/agent-worktrees/scripts/install.sh repair --install-dir <root>
#   bash plugins/agent-worktrees/scripts/install.sh dev --owner <worktree-root>
#   bash plugins/agent-worktrees/scripts/install.sh dev-release --owner <worktree-root>
#
# Options:
#   --project-name N Project name (auto-detected if omitted)
#   --runtime-only   Install/update without project inference or adoption
#   --force          Overwrite config without drift confirmation
#   --remove-config  On uninstall: also delete config and session metadata
#   --machine NAME   Machine name (auto-detected if omitted)
#   --owner PATH     Claiming worktree root for explicit dev/development release
#   --zero-downtime  Deprecated no-op; update now auto-detects and cuts over
#                    a live status-monitor whenever possible
# =============================================================================

set -euo pipefail

# Preserve plugin-specific and global overrides, including an explicitly disabled watchdog.
if [ -z "${AGENT_WORKTREES_INSTALL_DEADLINE_SEC:-}" ] && [ -z "${COPILOT_PLUGIN_INSTALL_DEADLINE_SEC:-}" ]; then
    AGENT_WORKTREES_INSTALL_DEADLINE_SEC=900
fi
export AGENT_WORKTREES_INSTALL_DEADLINE_SEC

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

_aw_prepare_bootstrap_python() (
    # Preparing may download CPython before any installer watchdog exists, so
    # bound it and reap the selector's whole process group on expiry.
    local deadline="${AGENT_WORKTREES_BOOTSTRAP_PREPARE_TIMEOUT_SEC:-600}" child watcher rc=0
    [[ "$deadline" =~ ^[1-9][0-9]*$ ]] || deadline=600
    set -m
    "$BASH" "$SCRIPT_DIR/_bootstrap_python/select.sh" Prepare &
    child=$!
    set +m
    (
        waited=0
        while kill -0 "$child" 2>/dev/null; do
            if [[ "$waited" -ge "$deadline" ]]; then
                kill -- -"$child" 2>/dev/null || kill "$child" 2>/dev/null || :
                for _ in 1 2 3 4 5; do
                    kill -0 -- -"$child" 2>/dev/null || kill -0 "$child" 2>/dev/null || exit 124
                    sleep 1
                done
                kill -KILL -- -"$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null || :
                exit 124
            fi
            sleep 1
            waited=$((waited + 1))
        done
    ) >/dev/null &
    watcher=$!
    wait "$child" || rc=$?
    if ! wait "$watcher"; then
        printf 'ERROR: Preparing the declared bootstrap Python exceeded %ss.\n' "$deadline" >&2
        return 124
    fi
    return "$rc"
)

_bootstrap_python_candidates() {
    if [[ -n "${COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON:-}" ]]; then
        case "$COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON" in
            /*) printf '%s\n' "$COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON" ;;
            *) printf '%s\n' "ERROR: Bootstrap Python must be an absolute executable." >&2; return 1 ;;
        esac
    elif [[ -f "$SCRIPT_DIR/bootstrap-python-launcher.txt" ]]; then
        [[ -f "$SCRIPT_DIR/_bootstrap_python/select.sh" ]] || {
            printf '%s\n' "ERROR: Declared command bootstrap selector is unavailable; update the owning payload." >&2
            return 1
        }
        # Installer actions may prepare the declared managed Python, so a host whose
        # payload first declares it does not fail with managed-python-not-prepared.
        case "${__aw_action:-status}" in
            uninstall|status|start|stop) "$BASH" "$SCRIPT_DIR/_bootstrap_python/select.sh" ;;
            *) _aw_prepare_bootstrap_python ;;
        esac
    else
        type -ap python3 python
    fi
}

_installer_diagnostics_notice() (
    # Bootstrap fallback also owns and reaps its bounded best-effort writer.
    local writer
    local stop_writer=(kill -s KILL)
    case "${OSTYPE:-}" in
        msys*|cygwin*)
            [[ -x /usr/bin/kill ]] || exit 0
            stop_writer=(/usr/bin/kill -f -s KILL) ;;
    esac
    trap '' PIPE
    "$@" 2>/dev/null &
    writer=$!
    trap '"${stop_writer[@]}" "$writer" 2>/dev/null || :; wait "$writer" 2>/dev/null || :' EXIT
    trap 'exit 0' HUP INT TERM
    sleep 0.1 >/dev/null 2>&1 || :
    exit 0
) 2>/dev/null
_installer_diagnostics_fallback() {
    installer_diagnostics_complete() { :; }
    installer_diagnostics_write() { :; }
    installer_diagnostics_run() { "$@"; }
    installer_diagnostics_present() { _installer_diagnostics_notice "$@"; }
}
_installer_diagnostics_fallback
if [[ -f "$SCRIPT_DIR/installer-diagnostics.sh" ]] &&
    source "$SCRIPT_DIR/installer-diagnostics.sh" >/dev/null 2>&1 &&
    installer_diagnostics_init agent-worktrees >/dev/null 2>&1 &&
    [[ "${COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING:-1}" == 0 &&
       -n "${COPILOT_EXTENSIONS_DIAGNOSTICS_DIRECTORY:-}" ]]; then
    _installer_diagnostics_notice printf 'Installer diagnostics: %s\n' \
        "$COPILOT_EXTENSIONS_DIAGNOSTICS_DIRECTORY" >&2
else
    _installer_diagnostics_fallback
    export COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING=1
    _installer_diagnostics_notice printf '%s\n' \
        'WARNING: installer diagnostics unavailable; continuing with missing diagnostics.' >&2
fi
_installer_exit() {
    local rc=$?
    trap - EXIT
    if declare -F _release_versioned_slot_lease >/dev/null; then
        if ! _release_versioned_slot_lease; then
            if declare -F installer_diagnostics_write >/dev/null; then
                installer_diagnostics_write 'installer lease cleanup failed' || :
            fi
            installer_diagnostics_present printf '%s\n' \
                'WARNING: installer lease cleanup failed; preserving native exit status.' >&2
        fi
    fi
    installer_diagnostics_complete "$rc" || :
    exit "$rc"
}
trap '_installer_exit' EXIT

# A structured caller supplies both the validated context and its exact root.
# Validate them again before any installer staging or runtime mutation.
CONTEXTUAL_INSTALL=false
context_governance_unchanged() {
    return 0
}
__aw_action="${1:-status}"
__aw_install_dir_arg=""
__aw_install_source=""
__aw_source_descriptor=""
__aw_provision_missing_runtime=false
__aw_remove_config=false
__aw_project_name=""
__aw_project_name_index=-1
__aw_runtime_only=false
__aw_args=("$@")
_aw_resolve_installer_project_name() {
    local name="${1:-}" cwd_name
    if [[ -z "$name" ]]; then
        cwd_name="$(basename "$PWD")"
        if [[ "$cwd_name" != agent-worktrees && -f "$HOME/.$cwd_name/config.yaml" ]]; then
            name="$cwd_name"
        fi
    fi
    printf '%s' "$name"
}
__aw_uninstall_native_path() {
    case "$__aw_action:${OSTYPE:-}" in
        uninstall:msys*|uninstall:cygwin*) cygpath -m -- "$1" ;;
        *) printf '%s\n' "$1" ;;
    esac
}
for ((__aw_i = 1; __aw_i < ${#__aw_args[@]}; __aw_i++)); do
    if [[ "${__aw_args[$__aw_i]}" == "--runtime-only" ]]; then
        __aw_runtime_only=true
    elif [[ "${__aw_args[$__aw_i]}" == "--provision-missing-runtime" ]]; then
        __aw_provision_missing_runtime=true
    elif [[ "${__aw_args[$__aw_i]}" == "--install-dir" ]]; then
        ((__aw_i + 1 < ${#__aw_args[@]})) || {
            printf '%s\n' "ERROR: --install-dir requires a value" >&2
            exit 1
        }
        __aw_install_dir_arg="${__aw_args[$((__aw_i + 1))]}"
        case "${OSTYPE:-}" in
            msys*|cygwin*)
                __aw_install_dir_arg="$(cygpath -u "$__aw_install_dir_arg")" || exit 1
                __aw_args[$((__aw_i + 1))]="$__aw_install_dir_arg" ;;
        esac
        ((__aw_i += 1))
    elif [[ "${__aw_args[$__aw_i]}" == --project-name ||
            "${__aw_args[$__aw_i]}" == --machine ||
            "${__aw_args[$__aw_i]}" == --owner ||
            "${__aw_args[$__aw_i]}" == --install-source ||
            "${__aw_args[$__aw_i]}" == --runtime-source-descriptor ||
            "${__aw_args[$__aw_i]}" == --runtime-publication-plan ||
            "${__aw_args[$__aw_i]}" == --runtime-publication-digest ||
            "${__aw_args[$__aw_i]}" == --runtime-publication-python ]]; then
        ((__aw_i + 1 < ${#__aw_args[@]})) || {
            printf 'ERROR: %s requires a value\n' "${__aw_args[$__aw_i]}" >&2
            exit 1
        }
        if [[ "${__aw_args[$__aw_i]}" == --project-name ]]; then
            __aw_project_name="${__aw_args[$((__aw_i + 1))]}"
            __aw_project_name_index=$((__aw_i + 1))
        elif [[ "${__aw_args[$__aw_i]}" == --install-source ]]; then
            __aw_install_source="${__aw_args[$((__aw_i + 1))]}"
        elif [[ "${__aw_args[$__aw_i]}" == --runtime-source-descriptor ]]; then
            __aw_source_descriptor="${__aw_args[$((__aw_i + 1))]}"
        fi
        ((__aw_i += 1))
    elif [[ "$__aw_action" == uninstall ]]; then
        case "${__aw_args[$__aw_i]}" in
            --remove-config) __aw_remove_config=true ;;
            --force|--zero-downtime) ;;
            *) printf 'Unknown option: %s\n' "${__aw_args[$__aw_i]}" >&2; exit 1 ;;
        esac
    fi
done
if $__aw_runtime_only && [[
    ( "$__aw_action" != install && "$__aw_action" != update ) ||
    "$__aw_project_name_index" -ge 0
]]; then
    printf '%s\n' 'ERROR: --runtime-only requires install/update without --project-name' >&2
    exit 1
fi
if [[ "$__aw_action" == uninstall && -z "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
      -z "$__aw_project_name" ]]; then
    __aw_project_name="$(_aw_resolve_installer_project_name "$__aw_project_name")"
    if [[ -n "$__aw_project_name" ]]; then
        if ((__aw_project_name_index >= 0)); then
            __aw_args[$__aw_project_name_index]="$__aw_project_name"
        else
            __aw_args+=(--project-name "$__aw_project_name")
        fi
    fi
fi
if $__aw_provision_missing_runtime && [[ "$__aw_action" != update ||
    -n "${COPILOT_EXTENSIONS_CONTEXT:-}" || -z "$__aw_install_dir_arg" ||
    -z "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ]]; then
    printf '%s\n' 'ERROR: missing-runtime provisioning requires an admitted legacy update with an explicit installation root' >&2
    exit 1
fi
set -- "${__aw_args[@]}"
if [[ "$__aw_action" == publish-runtime-helpers ]]; then
    if [[ -z "${COPILOT_PLUGIN_STAGED_FROM:-}" ||
          -z "${COPILOT_PLUGIN_INSTALL_STAGED:-}" ||
          ( -z "${COPILOT_EXTENSIONS_CONTEXT:-}" && -z "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ) ]]; then
        printf '%s\n' "ERROR: helper publication requires its existing admitted lifecycle" >&2
        exit 1
    fi
fi
# === command-lifecycle: admission before staging ===
if [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
    case "$__aw_action" in
        install|update|provision|stamp|uninstall|repair|dev|dev-release|publish-runtime-helpers)
            __aw_admission_project="${COPILOT_PROJECT_DIR:-$PWD}"
            if [[ -n "${COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT:-}" &&
                  -n "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ]]; then
                __aw_admission_project="$COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"
            fi
            __aw_admission_project="$(cd -P -- "$__aw_admission_project" && pwd)" || exit 1
            export COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT="$__aw_admission_project"
            __aw_admission_root="${__aw_install_dir_arg:-$HOME/.agent-worktrees}"
            [[ "$__aw_admission_root" == /* ]] || {
                printf '%s\n' "ERROR: --install-dir must be absolute" >&2
                exit 1
            }
            __aw_admission_python=""
            while IFS= read -r __aw_candidate_path; do
                case "${OSTYPE:-}" in
                    msys*|cygwin*)
                        if [[ "$__aw_candidate_path" != *.exe && -f "$__aw_candidate_path.exe" ]]; then
                            __aw_candidate_path+=".exe"
                        fi ;;
                esac
                [[ -f "$__aw_candidate_path" && -x "$__aw_candidate_path" ]] || continue
                case "$__aw_candidate_path" in
                    */Microsoft/WindowsApps/*) continue ;;
                esac
                if [[ "$__aw_action" == uninstall ]]; then
                    "$__aw_candidate_path" -I -S -B \
                        "$(__aw_uninstall_native_path "$SCRIPT_DIR/uninstall-state.py")" \
                        --probe-python "$(__aw_uninstall_native_path "$__aw_admission_root")" \
                        >/dev/null 2>&1 || continue
                else
                    "$__aw_candidate_path" -I -S -B -c \
                        'import sys; assert sys.version_info >= (3, 11)' >/dev/null 2>&1 || continue
                fi
                __aw_admission_python="$(cd "$(dirname "$__aw_candidate_path")" && pwd -P)/$(basename "$__aw_candidate_path")"
                break
            done < <(_bootstrap_python_candidates)
            [[ -n "$__aw_admission_python" ]] || {
                printf '%s\n' "ERROR: Attributable runtime admission requires bootstrap Python." >&2
                exit 1
            }
            __aw_admission_source="$PLUGIN_DIR"
            if [[ "$PLUGIN_DIR" != */.copilot/installed-plugins/* &&
                  -n "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" &&
                  -n "${COPILOT_PLUGIN_STAGED_FROM:-}" ]]; then
                __aw_admission_source="$COPILOT_PLUGIN_STAGED_FROM"
            elif [[ -z "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ]]; then
                unset COPILOT_PLUGIN_STAGED_FROM
            fi
            __aw_admission_args=(
                -I -S -B -X utf8 "$(__aw_uninstall_native_path "$PLUGIN_DIR/scripts/command_binding.py")"
                --payload-root "$(__aw_uninstall_native_path "$PLUGIN_DIR")" --plugin-id agent-worktrees
                --legacy-root "$(__aw_uninstall_native_path "$__aw_admission_root")"
                --source-payload-root "$(__aw_uninstall_native_path "$__aw_admission_source")"
                --project-root "$(__aw_uninstall_native_path "$__aw_admission_project")"
            )
            if [[ -n "$__aw_install_source" ]]; then
                case "$__aw_action" in
                    install|update|provision|repair) ;;
                    *) printf '%s\n' 'ERROR: --install-source selects only installation, update, provisioning or independent repair' >&2; exit 1 ;;
                esac
                __aw_selected_source="$("$__aw_admission_python" -I -S -B \
                    "$PLUGIN_DIR/scripts/install_source.py" --install-source "$__aw_install_source" \
                    --component agent-worktrees --payload "$PLUGIN_DIR" |
                    "$__aw_admission_python" -I -S -B -c \
                    'import json,sys; value=json.load(sys.stdin)["source_descriptor"]; assert value is not None, "installation source requires repository provenance"; print(json.dumps(value, sort_keys=True))')" || exit 1
                if [[ -n "$__aw_source_descriptor" ]]; then
                    "$__aw_admission_python" -I -S -B -c \
                        'import json,sys; assert json.loads(sys.argv[1]) == json.loads(sys.argv[2]), "installation source repository changed"' \
                        "$__aw_source_descriptor" "$__aw_selected_source" || exit 1
                fi
                __aw_source_descriptor="$__aw_selected_source"
            fi
            if [[ -n "$__aw_source_descriptor" ]]; then
                __aw_admission_args+=(--source-descriptor "$__aw_source_descriptor")
            fi
            __aw_admission_operation=publish
            [[ "$__aw_action" != uninstall ]] || __aw_admission_operation=teardown
            if [[ -n "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ]]; then
                installer_diagnostics_run "$__aw_admission_python" "${__aw_admission_args[@]}" \
                    --check-lifecycle --lifecycle-operation "$__aw_admission_operation" || exit $?
            else
                __aw_admission_bash="$BASH"
                __aw_admission_bash="$(cd "$(dirname "$__aw_admission_bash")" && pwd -P)/$(basename "$__aw_admission_bash")"
                if [[ "$__aw_action" == stamp ]]; then
                    __aw_admission_args+=(--deferred-runtime)
                elif [[ "$__aw_action" == uninstall ]]; then
                    __aw_admission_args+=(--teardown)
                fi
                if [[ "$__aw_action" == install || "$__aw_action" == update ]]; then
                    __aw_admission_args+=(--human-operation "$__aw_action")
                fi
                installer_diagnostics_run "$__aw_admission_python" "${__aw_admission_args[@]}" --run-lifecycle -- \
                    "$__aw_admission_bash" "$SCRIPT_DIR/install.sh" "${__aw_args[@]}"
                exit $?
            fi
            ;;
    esac
fi
# === end command-lifecycle: admission before staging ===
if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
    __aw_shell_path() {
        case "${OSTYPE:-}" in
            msys*|cygwin*) cygpath -u "$1" ;;
            *) printf '%s\n' "$1" ;;
        esac
    }
    __aw_shell_context="$(__aw_shell_path "$COPILOT_EXTENSIONS_CONTEXT")" || exit 1
    __aw_context_python=""
    for ((__aw_i=0; __aw_i<${#__aw_args[@]}; __aw_i++)); do
        if [[ "${__aw_args[$__aw_i]}" == --runtime-publication-python ]]; then
            if ((__aw_i + 1 >= ${#__aw_args[@]})) || [[ -z "${__aw_args[$((__aw_i+1))]}" ]]; then
                printf '%s\n' "ERROR: --runtime-publication-python requires a value" >&2
                exit 1
            fi
            __aw_context_python="$(__aw_shell_path "${__aw_args[$((__aw_i+1))]}")" || exit 1
        fi
    done
    case "${OSTYPE:-}" in
        msys*|cygwin*)
            if [[ -z "$__aw_context_python" ]]; then
                while IFS= read -r __aw_candidate_path; do
                    if "$__aw_candidate_path" -I -S -B -c 'import sys; assert sys.version_info >= (3,11)' >/dev/null 2>&1; then
                        __aw_context_python="$__aw_candidate_path"; break
                    fi
                done < <(type -ap python3 python)
            fi
            [[ -n "$__aw_context_python" ]] || {
                printf '%s\n' "ERROR: native Windows context validation requires Python 3.11+" >&2
                exit 1
            } ;;
    esac
    __aw_context_query() {
        if [[ -n "$__aw_context_python" ]]; then
            "$__aw_context_python" -I -S -B -X utf8 "$SCRIPT_DIR/installation-context/installation_context.py" "$@"
        else
            "$BASH" "$__aw_context_helper" "$@"
        fi
    }
    __aw_runtime_inputs="${AGENT_WORKTREES_RUNTIME_INPUTS:-$PLUGIN_DIR}"
    if [[ "${COPILOT_PLUGIN_INSTALL_STAGED:-}" != context-install ]]; then
        __aw_runtime_inputs="$PLUGIN_DIR"
    fi
    case "${OSTYPE:-}:$PWD" in
        msys*:*/.copilot/installed-plugins/*|cygwin*:*/.copilot/installed-plugins/*)
            printf 'self-stage failed: Windows shell launch CWD pins the payload; launch from HOME or use install.ps1\n' >&2
            exit 1
            ;;
    esac
    cd "$HOME" || exit 1
    CONTEXTUAL_INSTALL=true
    __aw_origin_payload="$PLUGIN_DIR"
    if [[ "$PLUGIN_DIR" != */.copilot/installed-plugins/* &&
          -n "${COPILOT_PLUGIN_STAGED_FROM:-}" ]]; then
        __aw_origin_payload="$COPILOT_PLUGIN_STAGED_FROM"
    fi
    case "$__aw_action" in
        install|update|status|repair|dev|dev-release|publish-runtime-helpers) ;;
        *)
            printf '%s\n' \
                "ERROR: structured installation context does not support action '$__aw_action'" >&2
            exit 1
            ;;
    esac
    [[ -n "$__aw_install_dir_arg" && "$__aw_install_dir_arg" == /* ]] || {
        printf '%s\n' \
            "ERROR: structured installation context requires an absolute --install-dir" >&2
        exit 1
    }
    [[ -f "$__aw_shell_context" ]] || {
        printf '%s\n' "ERROR: structured installation context is unavailable" >&2
        exit 1
    }
    __aw_context_helper="$SCRIPT_DIR/installation-context/installation-context.sh"
    __aw_json_query="$SCRIPT_DIR/installation-context/json-query.awk"
    [[ -f "$__aw_context_helper" && -f "$__aw_json_query" ]] || {
        printf '%s\n' "ERROR: installation-context validator is unavailable" >&2
        exit 1
    }
    __aw_durable_home="$__aw_shell_context"
    for _ in 1 2 3 4 5; do
        __aw_durable_home="$(dirname -- "$__aw_durable_home")"
    done
    __aw_validated_context="$(
        __aw_context_query validate \
            --context "$__aw_shell_context" \
            --durable-home "$__aw_durable_home" \
            --expected-plugin-id agent-worktrees \
            --expected-payload-root "$__aw_origin_payload"
    )" || exit $?
    __aw_context_root="$(
        LC_ALL=C awk -f "$__aw_json_query" \
            -v mode=get -v query_path=pluginRoot \
            - <<<"$__aw_validated_context"
    )" || {
        printf '%s\n' "ERROR: validated context omitted pluginRoot" >&2
        exit 1
    }
    __aw_context_root="$(__aw_shell_path "$__aw_context_root")" || exit 1
    __aw_context_root="$(cd -P -- "$__aw_context_root" && pwd)"
    __aw_install_root="$(cd -P -- "$__aw_install_dir_arg" && pwd)"
    [[ "$__aw_install_root" == "$__aw_context_root" ]] || {
        printf '%s\n' \
            "ERROR: --install-dir does not match validated installation context" >&2
        exit 1
    }
    __aw_context_value() {
        LC_ALL=C awk -f "$__aw_json_query" -v mode=get -v "query_path=$2" <<<"$1"
    }
    __aw_status_args=(
        status
        --payload-root "$__aw_origin_payload"
        --plugin-id agent-worktrees
        --legacy-root "$HOME/.agent-worktrees"
        --context "$__aw_shell_context"
        --durable-home "$__aw_durable_home"
    )
    __aw_context_status="$(
        __aw_context_query "${__aw_status_args[@]}"
    )" || exit $?
    __aw_status="$(__aw_context_value "$__aw_context_status" status)"
    __aw_reason="$(__aw_context_value "$__aw_context_status" reason)"
    __aw_actual_mode="$(__aw_context_value "$__aw_context_status" actualMode)"
    __aw_status_root="$(__aw_context_value "$__aw_context_status" runtimeRoot)"
    __aw_status_context="$(__aw_context_value "$__aw_context_status" context)"
    __aw_status_root="$(__aw_shell_path "$__aw_status_root")" || exit 1
    __aw_status_context="$(__aw_shell_path "$__aw_status_context")" || exit 1
    if [[ "$__aw_actual_mode" != namespaced ||
          "$__aw_status_root" != "$__aw_install_root" ||
          "$__aw_status_context" != "$__aw_shell_context" ]] ||
       { [[ "$__aw_status" != ready || "$__aw_reason" != namespaced-active ]] &&
         [[ "$__aw_status" != deactivation-required ]]; }; then
        printf '%s\n' \
            "ERROR: installation governance does not authorize this context runtime" >&2
        exit 1
    fi
    __aw_activation_generation="$(
        __aw_context_value "$__aw_context_status" activationGeneration
    )"
    __aw_namespace_generation="$(
        __aw_context_value "$__aw_validated_context" namespaceGeneration
    )"
    __aw_install_generation="$(
        __aw_context_value "$__aw_validated_context" generation
    )"
    [[ "$(
        __aw_context_value "$__aw_context_status" installGeneration
    )" == "$__aw_install_generation" ]] || {
        printf '%s\n' \
            "ERROR: installation receipt generation does not match governance" >&2
        exit 1
    }
    context_publication_allowed() {
        local publication allowed allowed_type publication_root
        if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_PUBLICATION:-}" ]]; then
            local management_python="" management_index
            for ((management_index=0; management_index<${#__aw_args[@]}; management_index++)); do
                if [[ "${__aw_args[$management_index]}" == --runtime-publication-python ]]; then
                    management_python="$(__aw_shell_path "${__aw_args[$((management_index+1))]}")" || return 1
                fi
            done
            [[ -n "$management_python" ]] || {
                printf '%s\n' 'ERROR: Runtime publication management requires explicit --runtime-publication-python' >&2
                return 1
            }
            publication="$("$management_python" -I -S -B -X utf8 \
                "$SCRIPT_DIR/installation-context/installation_context.py" \
                probe-management-publication "${__aw_status_args[@]:1}")" || return 1
            allowed="$(__aw_context_value "$publication" managementPublication)" || return 1
            allowed_type="$(LC_ALL=C awk -f "$__aw_json_query" -v mode=type \
                -v query_path=managementPublication <<<"$publication")" || return 1
            publication_root="$(__aw_context_value "$publication" runtimeRoot)" || return 1
            publication_root="$(__aw_shell_path "$publication_root")" || return 1
            [[ "$allowed_type" == boolean && "$allowed" == true &&
               "$publication_root" == "$__aw_status_root" ]] || {
                printf '%s\n' 'ERROR: Runtime publication management returned an invalid decision' >&2
                return 1
            }
            return
        fi
        publication="$(__aw_context_query probe-plugin-publication "${__aw_status_args[@]:1}")" || {
            printf 'ERROR: Runtime publication refused: %s. Use explicit installation management.\n' \
                "$publication" >&2
            return 1
        }
        allowed="$(__aw_context_value "$publication" $'deployment\034allowPluginPublication')" || return 1
        allowed_type="$(LC_ALL=C awk -f "$__aw_json_query" -v mode=type \
            -v query_path=$'deployment\034allowPluginPublication' <<<"$publication")" || return 1
        publication_root="$(__aw_context_value "$publication" runtimeRoot)" || return 1
        publication_root="$(__aw_shell_path "$publication_root")" || return 1
        [[ "$allowed_type" == boolean && "$allowed" == true &&
           "$publication_root" == "$__aw_status_root" ]] || {
            printf 'ERROR: Runtime publication probe returned an invalid decision: %s\n' \
                "$publication" >&2
            return 1
        }
    }
    if [[ "$__aw_action" != status ]]; then
        context_publication_allowed || exit $?
    fi
    context_governance_unchanged() {
        local current current_status current_reason current_mode current_root
        local current_context current_activation current_namespace current_install
        local current_validated current_validated_install
        current="$(__aw_context_query "${__aw_status_args[@]}")" ||
            return 1
        current_status="$(__aw_context_value "$current" status)"
        current_reason="$(__aw_context_value "$current" reason)"
        current_mode="$(__aw_context_value "$current" actualMode)"
        current_root="$(__aw_context_value "$current" runtimeRoot)"
        current_context="$(__aw_context_value "$current" context)"
        current_root="$(__aw_shell_path "$current_root")" || return 1
        current_context="$(__aw_shell_path "$current_context")" || return 1
        current_activation="$(__aw_context_value "$current" activationGeneration)"
        current_namespace="$(__aw_context_value "$current" namespaceGeneration)"
        current_install="$(__aw_context_value "$current" installGeneration)"
        current_validated="$(
            __aw_context_query validate \
                --context "$__aw_shell_context" \
                --durable-home "$__aw_durable_home" \
                --expected-plugin-id agent-worktrees \
                --expected-payload-root "$__aw_origin_payload"
        )" || return 1
        current_namespace="$(
            __aw_context_value "$current_validated" namespaceGeneration
        )"
        current_validated_install="$(
            __aw_context_value "$current_validated" generation
        )"
        [[ "$current_status" == "$__aw_status" &&
           "$current_reason" == "$__aw_reason" &&
           "$current_mode" == namespaced &&
           "$current_root" == "$__aw_install_root" &&
           "$current_context" == "$__aw_shell_context" &&
           "$current_activation" == "$__aw_activation_generation" &&
           "$current_namespace" == "$__aw_namespace_generation" &&
           "$current_install" == "$__aw_install_generation" &&
           "$current_validated_install" == "$__aw_install_generation" ]]
    }

    # The standard self-stage block is intentionally byte-identical across
    # plugins and stages beneath the legacy root. Context installs stage here
    # instead, inside the selected installation. Only a relocated context child
    # may skip attributable staging.
    if [[ "${COPILOT_PLUGIN_INSTALL_STAGED:-}" != context-install ||
          "$PLUGIN_DIR" == */.copilot/installed-plugins/* ]]; then
        case "${OSTYPE:-}:$PWD" in
            msys*:*/.copilot/installed-plugins/*|cygwin*:*/.copilot/installed-plugins/*)
                printf 'self-stage failed: Windows shell launch CWD pins the payload; launch from HOME or use install.ps1\n' >&2
                exit 1
                ;;
        esac
        cd "$HOME"
        __aw_stage_root="$__aw_install_root/.install-stage"
        __aw_stage="$__aw_stage_root/$(date -u +%Y%m%dT%H%M%S)-$$"
        # Preserve ../../libs references in a self-contained context stage.
        mkdir -p "$__aw_stage/plugins"
        cp -a "$PLUGIN_DIR" "$__aw_stage/plugins/"
        __aw_canonical_libs="$PLUGIN_DIR/../../libs"
        if [[ -d "$__aw_canonical_libs" ]]; then
            __aw_dependency_links="$(find "$__aw_canonical_libs" -type l -print -quit)" ||
                exit $?
            if [[ -L "$__aw_canonical_libs" ||
                  -n "$__aw_dependency_links" ]]; then
                printf '%s\n' "ERROR: canonical context dependencies contain symbolic links" >&2
                exit 1
            fi
            cp -a "$__aw_canonical_libs" "$__aw_stage/libs"
        fi
        __aw_staged_payload="$__aw_stage/plugins/$(basename "$PLUGIN_DIR")"
        for __aw_sibling in "$__aw_stage_root"/*; do
            [[ -d "$__aw_sibling" && "$__aw_sibling" != "$__aw_stage" ]] ||
                continue
            __aw_owner="${__aw_sibling##*-}"
            if [[ "$__aw_owner" =~ ^[0-9]+$ ]] &&
                    kill -0 "$__aw_owner" 2>/dev/null; then
                continue
            fi
            rm -rf "$__aw_sibling" 2>/dev/null || true
        done
        __aw_deadline=480
        __aw_deadline_raw="${AGENT_WORKTREES_INSTALL_DEADLINE_SEC:-${COPILOT_PLUGIN_INSTALL_DEADLINE_SEC:-}}"
        if [[ "$__aw_deadline_raw" =~ ^-?[0-9]+$ ]]; then
            __aw_deadline="$__aw_deadline_raw"
        fi
        export COPILOT_PLUGIN_INSTALL_STAGED=context-install
        export COPILOT_PLUGIN_STAGED_FROM="$__aw_origin_payload"
        export AGENT_WORKTREES_RUNTIME_INPUTS="$__aw_runtime_inputs"
        __aw_watchdog="$(cat <<'CONTEXT_INSTALL_WATCHDOG'
        __aw_staged_entry=$1
        __aw_stage=$2
        __aw_deadline=$3
        __aw_install_root=$4
        shift 4
        set -m
        "$BASH" "$__aw_staged_entry" "$@" &
        __aw_child=$!
        set +m
        __aw_watcher=""
        __aw_stop_context_child() {
            local __aw_signal_rc="$1"
            kill -- -"$__aw_child" 2>/dev/null ||
                kill "$__aw_child" 2>/dev/null || true
            wait "$__aw_child" 2>/dev/null || true
            if [[ -n "$__aw_watcher" ]]; then
                kill "$__aw_watcher" 2>/dev/null || true
                wait "$__aw_watcher" 2>/dev/null || true
            fi
            rm -rf "$__aw_stage"
            trap - INT TERM
            exit "$__aw_signal_rc"
        }
        trap '__aw_stop_context_child 130' INT
        trap '__aw_stop_context_child 143' TERM
        if [[ "$__aw_deadline" -gt 0 ]]; then
            (
                __aw_waited=0
                while kill -0 "$__aw_child" 2>/dev/null; do
                    sleep 1
                    __aw_waited=$((__aw_waited + 1))
                    if [[ "$__aw_waited" -ge "$__aw_deadline" ]]; then
                        : >"$__aw_stage/.watchdog-fired"
                        printf '[%sZ] WATCHDOG-KILL agent-worktrees context install exceeded %ss deadline (child pid %s); killed tree. Stage: %s\n' \
                            "$(date -u +%Y-%m-%dT%H:%M:%S)" \
                            "$__aw_deadline" "$__aw_child" "$__aw_stage" \
                            >>"$__aw_install_root/reconcile.err.log" 2>/dev/null ||
                            true
                        kill -- -"$__aw_child" 2>/dev/null ||
                            kill "$__aw_child" 2>/dev/null || true
                        break
                    fi
                done
            ) &
            __aw_watcher=$!
        else
            __aw_watcher=""
        fi
        if wait "$__aw_child"; then __aw_rc=0; else __aw_rc=$?; fi
        if [[ -n "$__aw_watcher" ]]; then
            kill "$__aw_watcher" 2>/dev/null || true
            wait "$__aw_watcher" 2>/dev/null || true
        fi
        if [[ -e "$__aw_stage/.watchdog-fired" ]]; then
            __aw_rc=124
        fi
        rm -rf "$__aw_stage"
        trap - INT TERM
        exit "$__aw_rc"
CONTEXT_INSTALL_WATCHDOG
        )"
        exec "$BASH" -c "$__aw_watchdog" bash \
            "$__aw_staged_payload/scripts/$(basename "${BASH_SOURCE[0]}")" \
            "$__aw_stage" "$__aw_deadline" "$__aw_install_root" "$@"
    fi
fi

if [[ "$__aw_action" == uninstall ]]; then
    __aw_uninstall_shell="$BASH"
    __aw_uninstall_shell="$(cd "$(dirname "$__aw_uninstall_shell")" && pwd -P)/$(basename "$__aw_uninstall_shell")"
    __aw_uninstall_args=(
        -I -S -B -X utf8 "$(__aw_uninstall_native_path "$SCRIPT_DIR/uninstall-state.py")"
        --payload-root "$(__aw_uninstall_native_path "$PLUGIN_DIR")" --plugin-id agent-worktrees
        --root "$(__aw_uninstall_native_path "$__aw_admission_root")"
        --shell "$(__aw_uninstall_native_path "$__aw_uninstall_shell")"
        --profile "$(__aw_uninstall_native_path "$SCRIPT_DIR/uninstall-profile.json")"
    )
    if $__aw_remove_config; then __aw_uninstall_args+=(--purge); fi
    if [[ -n "$__aw_project_name" && "$__aw_project_name" != agent-worktrees ]]; then
        __aw_uninstall_args+=(--project-name "$__aw_project_name")
    fi
    __aw_uninstall_preflight="$("$__aw_admission_python" "${__aw_uninstall_args[@]}" --check --check-consumers)" || exit $?
    __aw_uninstall_status="$("$__aw_admission_python" -I -S -B -c \
        'import json,sys; status=json.loads(sys.argv[1])["status"]; assert status in ("absent","ready"); sys.stdout.write(status)' \
        "$__aw_uninstall_preflight")" || exit $?
    if [[ "$__aw_uninstall_status" == absent ]] && ! $__aw_remove_config; then
        printf '%s\n' "$__aw_uninstall_preflight"
        exit 0
    fi
fi

# === install-contract:v4 self-stage -- keep byte-identical across plugins ===
# dotfiles #935: a plugin installer reads its own payload (src/, libs/,
# pyproject.toml) to build the venv, so while it runs -- especially if it wedges
# or times out -- it holds the SINGLETON installed-plugins/<mkt>/<plugin> payload
# dir busy (cwd/open handles). A concurrent `copilot plugin update <plugin>` then
# fights it (os error 32 on Windows; POSIX is more forgiving, but the design must
# be uniform): the payload freezes at the old version and reconcile keeps
# reverting the runtime toward it (the version-drift saga). Fix: when running
# from the marketplace payload, copy the WHOLE payload into a UNIQUE
# per-invocation staging dir OUTSIDE the payload and re-exec from there, so the
# singleton is touched only for the fast copy. A stalled run then holds only its
# own throwaway stage dir, never blocking the next invocation or a `copilot
# plugin update`. COPILOT_PLUGIN_STAGED_FROM tells _source_kind the payload was
# really the marketplace (see below). Env-guarded against re-exec loops; the
# stage-dir path (not under installed-plugins) is a second guard. The staging
# parent doubles as a WATCHDOG: it launches the staged child in its OWN session/
# process group and, on a deadline, kills the WHOLE group (POSIX process-group
# kill -- the twin of Windows `taskkill /T`), so a stalled install (the
# session-start-hook failure class) self-terminates instead of leaking forever.
# Best-effort, pid-guarded reap of dead-owner stage dirs (a concurrent or wedged
# installer's dir is never touched -- it uses its own unique dir).
if [[ -z "${COPILOT_PLUGIN_INSTALL_STAGED:-}" ||
    "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" == */.copilot/installed-plugins/* ]]; then
    __ss_self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    __ss_payload="$(cd "$__ss_self_dir/.." && pwd)"
    case "$(printf '%s' "$__ss_payload" | tr '\\' '/')" in
        */.copilot/installed-plugins/*)
            __ss_name="$(sed -n 's/.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$__ss_payload/plugin.json" 2>/dev/null | head -1)"
            if [[ -n "$__ss_name" ]]; then
                case "${OSTYPE:-}:$PWD" in
                    msys*:*/.copilot/installed-plugins/*|cygwin*:*/.copilot/installed-plugins/*)
                        printf 'self-stage failed: Windows shell launch CWD pins the payload; launch from HOME or use install.ps1\n' >&2
                        exit 1
                        ;;
                esac
                # Maintenance keeps HOME as CWD; build inputs are absolute staged paths.
                if ! cd "$HOME"; then
                    printf 'self-stage failed: cannot leave the replaceable payload\n' >&2
                    exit 1
                fi
                __ss_root="$HOME/.$__ss_name/.install-stage"
                __ss_stage="$__ss_root/$(date -u +%Y%m%dT%H%M%S)-$$"
                if mkdir -p "$__ss_stage" && cp -a "$__ss_payload" "$__ss_stage/"; then
                    __ss_staged_payload="$__ss_stage/$(basename "$__ss_payload")"
                    __ss_entry="$__ss_staged_payload/scripts/$(basename "${BASH_SOURCE[0]}")"
                    # Reap prior stage dirs; NEVER touch a live one. Remove only a
                    # sibling whose owner pid (the -<pid> suffix) is DEAD, so a
                    # concurrent or wedged installer's dir is left alone.
                    if [[ -d "$__ss_root" ]]; then
                        for __ss_sib in "$__ss_root"/*; do
                            [[ -d "$__ss_sib" ]] || continue
                            if [[ "$__ss_sib" == "$__ss_stage" ]]; then continue; fi
                            __ss_owner="${__ss_sib##*-}"
                            if [[ "$__ss_owner" =~ ^[0-9]+$ ]] && kill -0 "$__ss_owner" 2>/dev/null; then continue; fi
                            rm -rf "$__ss_sib" 2>/dev/null || true
                        done
                    fi
                    # WATCHDOG deadline: <NAME>_INSTALL_DEADLINE_SEC, else
                    # COPILOT_PLUGIN_INSTALL_DEADLINE_SEC, else 480s; <=0 disables.
                    __ss_deadline=480
                    __ss_dl_var="$(printf '%s' "$__ss_name" | sed 's/[^A-Za-z0-9][^A-Za-z0-9]*/_/g' | tr '[:lower:]' '[:upper:]')_INSTALL_DEADLINE_SEC"
                    __ss_dl_raw="$(printenv "$__ss_dl_var" 2>/dev/null || true)"
                    if [[ -z "$__ss_dl_raw" ]]; then __ss_dl_raw="${COPILOT_PLUGIN_INSTALL_DEADLINE_SEC:-}"; fi
                    if [[ "$__ss_dl_raw" =~ ^-?[0-9]+$ ]]; then __ss_deadline="$__ss_dl_raw"; fi
                    export COPILOT_PLUGIN_INSTALL_STAGED=1
                    export COPILOT_PLUGIN_STAGED_FROM="$__ss_payload"
                    # Launch the staged child in its OWN process group (bash job
                    # control) so `wait` propagates its REAL exit code AND the
                    # watchdog can kill the WHOLE tree via a process-group signal
                    # (the POSIX twin of Windows `taskkill /T`). setsid -w is
                    # avoided: on some util-linux builds it swallows the child's
                    # exit code (returns 0), which would mask a failed install.
                    # Re-exec the watchdog without a payload script descriptor.
                    # Merely changing CWD leaves bash's script handle open on Windows.
                    __ss_watchdog="$(cat <<'INSTALL_WATCHDOG'
                    __ss_entry=$1
                    __ss_name=$2
                    __ss_stage=$3
                    __ss_deadline=$4
                    shift 4
                    set -m
                    bash "$__ss_entry" "$@" &
                    __ss_child=$!
                    set +m
                    __ss_watcher=""
                    __ss_cancel() {
                        local signal_rc="$1"
                        kill -- -"$__ss_child" 2>/dev/null ||
                            kill "$__ss_child" 2>/dev/null || true
                        wait "$__ss_child" 2>/dev/null || true
                        if [[ -n "$__ss_watcher" ]]; then
                            kill "$__ss_watcher" 2>/dev/null || true
                            wait "$__ss_watcher" 2>/dev/null || true
                        fi
                        trap - INT TERM
                        exit "$signal_rc"
                    }
                    trap '__ss_cancel 130' INT
                    trap '__ss_cancel 143' TERM
                    if [[ "$__ss_deadline" -gt 0 ]]; then
                        (
                            __ss_waited=0
                            while kill -0 "$__ss_child" 2>/dev/null; do
                                sleep 1
                                __ss_waited=$((__ss_waited + 1))
                                if [[ "$__ss_waited" -ge "$__ss_deadline" ]]; then
                                    : > "$__ss_stage/.watchdog-fired"
                                    printf '[%sZ] WATCHDOG-KILL %s: install exceeded %ss deadline (child pid %s); killed tree. Slot lacks a completion marker -> will be tossed + retried. Stage: %s\n' \
                                        "$(date -u +%Y-%m-%dT%H:%M:%S)" "$__ss_name" "$__ss_deadline" "$__ss_child" "$__ss_stage" \
                                        >> "$HOME/.$__ss_name/reconcile.err.log" 2>/dev/null || true
                                    kill -- -"$__ss_child" 2>/dev/null || kill "$__ss_child" 2>/dev/null || true
                                    break
                                fi
                            done
                        ) &
                        __ss_watcher=$!
                        if wait "$__ss_child"; then __ss_rc=0; else __ss_rc=$?; fi
                        kill "$__ss_watcher" 2>/dev/null || true
                        wait "$__ss_watcher" 2>/dev/null || true
                        if [[ -e "$__ss_stage/.watchdog-fired" ]]; then exit 124; fi
                        exit "$__ss_rc"
                    fi
                    if wait "$__ss_child"; then exit 0; else exit $?; fi
INSTALL_WATCHDOG
                    )"
                    exec bash -c "$__ss_watchdog" bash \
                        "$__ss_entry" "$__ss_name" "$__ss_stage" "$__ss_deadline" "$@"
                else
                    printf 'self-stage failed; refusing to run from the replaceable payload\n' >&2
                    exit 1
                fi
            else
                printf 'self-stage requires a plugin identity before leaving the payload\n' >&2
                exit 1
            fi
            ;;
    esac
fi
# === end install-contract:v4 self-stage ===

# === install-contract:v4 smoke seam (test-only) -- keep byte-identical ===
# #935 install-flow test hook. When COPILOT_PLUGIN_INSTALL_SMOKE is set, prove
# the self-stage/lock/watchdog behavior WITHOUT a heavy venv build: this
# (post-stage) process records where it runs from + the recorded marketplace
# origin, optionally spawns a grandchild sleeper in the SAME process group (so a
# watchdog test can prove the WHOLE tree is killed), then sleeps to simulate a
# slow/wedged install. Never set in production.
if [[ -n "${COPILOT_PLUGIN_INSTALL_SMOKE:-}" ]]; then
    __sm_self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    __sm_payload="$(cd "$__sm_self_dir/.." && pwd)"
    __sm_name="$(sed -n 's/.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$__sm_payload/plugin.json" 2>/dev/null | head -1)"
    __sm_home="$HOME/.$__sm_name"
    mkdir -p "$__sm_home"
    __sm_sleep=6
    if [[ "${COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP:-}" =~ ^[0-9]+$ ]]; then __sm_sleep="$COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP"; fi
    __sm_grand_pid=0
    if [[ -n "${COPILOT_PLUGIN_INSTALL_SMOKE_GRANDCHILD:-}" ]]; then
        __sm_grand_sleep="$__sm_sleep"
        if [[ "$__sm_grand_sleep" -lt 3600 ]]; then __sm_grand_sleep=3600; fi
        sleep "$__sm_grand_sleep" &
        __sm_grand_pid=$!
    fi
    __sm_staged=false
    if [[ -n "${COPILOT_PLUGIN_INSTALL_STAGED:-}" ]]; then __sm_staged=true; fi
    printf '{"ran_from":"%s","staged_from":"%s","staged":%s,"working_dir":"%s","child_pid":%s,"grandchild_pid":%s}\n' \
        "$__sm_self_dir" "${COPILOT_PLUGIN_STAGED_FROM:-}" "$__sm_staged" "$PWD" "$$" "$__sm_grand_pid" \
        > "$__sm_home/smoke.json"
    sleep "$__sm_sleep"
    exit 0
fi
# === end install-contract:v4 smoke seam ===

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if [[ -z "${UV_HTTP_TIMEOUT:-}" ]]; then export UV_HTTP_TIMEOUT=60; fi


# Ensure ~/.local/bin is on PATH (uv, pip-installed tools live here;
# non-interactive SSH sessions often miss it)
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
    export PATH="$HOME/.local/bin:$PATH"
fi

# ── Parse arguments ──────────────────────────────────────────────────────

ACTION="${1:-status}"
shift || true

FORCE=false
REMOVE_CONFIG=false
MACHINE=""
PROJECT_NAME_ARG=""
INSTALL_DIR_ARG=""
INSTALL_SOURCE_ARG=""
OWNER_ARG=""
RUNTIME_PUBLICATION_PLAN=""
RUNTIME_PUBLICATION_DIGEST=""
RUNTIME_PUBLICATION_PYTHON=""
RUNTIME_SOURCE_DESCRIPTOR=""
ZERO_DOWNTIME=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --force)         FORCE=true; shift ;;
        --remove-config) REMOVE_CONFIG=true; shift ;;
        --machine)       MACHINE="$2"; shift 2 ;;
        --project-name)  PROJECT_NAME_ARG="$2"; shift 2 ;;
        --runtime-only)  shift ;;
        --install-dir)   INSTALL_DIR_ARG="$2"; shift 2 ;;
        --install-source) INSTALL_SOURCE_ARG="$2"; shift 2 ;;
        --owner)         OWNER_ARG="$2"; shift 2 ;;
        --runtime-publication-plan) RUNTIME_PUBLICATION_PLAN="$2"; shift 2 ;;
        --runtime-publication-digest) RUNTIME_PUBLICATION_DIGEST="$2"; shift 2 ;;
        --runtime-publication-python) RUNTIME_PUBLICATION_PYTHON="$2"; shift 2 ;;
        --runtime-source-descriptor) RUNTIME_SOURCE_DESCRIPTOR="$2"; shift 2 ;;
        --provision-missing-runtime) shift ;;
        --zero-downtime) ZERO_DOWNTIME=true; shift ;;
        *)               echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done
if [[ -n "$INSTALL_SOURCE_ARG" ]]; then
    case "$ACTION" in
        install|update|provision|repair) ;;
        *) echo "ERROR: --install-source selects only installation, update, provisioning or independent repair" >&2; exit 1 ;;
    esac
fi

# ── Infer project name ──────────────────────────────────────────────────
# Priority: --project-name arg > existing config
# CWD is NOT auto-adopted -- pass --project-name to adopt explicitly.

PROJECT_NAME=""
if ! $__aw_runtime_only; then
    PROJECT_NAME="$(_aw_resolve_installer_project_name "$PROJECT_NAME_ARG")"
fi
# Reserved-name guard: `agent-worktrees` is the runtime's own global command
# (the project-agnostic shim from bin/agent-worktrees, deployed by
# deploy_tool_binstub), never a per-project launcher. Auto-inference above
# already never resolves to it, so reaching here means an EXPLICIT
# --project-name agent-worktrees was passed -- a genuine mistake worth
# flagging, since a project deploy would overwrite the global shim with a
# self-`--project` binstub -- historically the seed of a fork-storm. Never
# treat the reserved runtime name as a project. (echo, not warn(): the output
# helpers are not defined until later in the script.)
if [[ "$PROJECT_NAME" == "agent-worktrees" ]]; then
    echo "  ! Ignoring reserved runtime name 'agent-worktrees' as a project (global command is owned by the tool binstub)" >&2
    PROJECT_NAME=""
fi
# Don't auto-adopt CWD repo -- runtime installs fine without a project.
HAS_PROJECT=false
if [[ -n "$PROJECT_NAME" ]]; then
    HAS_PROJECT=true
    # Validate project name (safe for dotdirs, binstubs, YAML keys)
    if [[ ! "$PROJECT_NAME" =~ ^[A-Za-z0-9._-]+$ ]]; then
        echo "ERROR: Invalid project name '$PROJECT_NAME' -- must match [A-Za-z0-9._-]+" >&2
        exit 1
    fi
fi

# ── Detect REPO_DIR from project config, then CWD ───────────────────────

REPO_DIR=""
if $HAS_PROJECT && [[ "$ACTION" != uninstall ]]; then
    _config_file="$HOME/.$PROJECT_NAME/config.yaml"
    if [[ -f "$_config_file" ]]; then
        # `|| true`: under `set -euo pipefail` a no-match grep exits 1 and
        # aborts the whole installer; a missing key must just yield empty.
        _anchor=$(grep 'anchor:' "$_config_file" 2>/dev/null | head -1 | sed 's/.*anchor:\s*//' || true)
        if [[ -n "$_anchor" ]] && git -C "$_anchor" rev-parse --show-toplevel >/dev/null 2>&1; then
            REPO_DIR="$_anchor"
        fi
    fi
fi
if [[ "$ACTION" != uninstall && -z "$REPO_DIR" ]]; then
    _git_root="$(git -C "$PWD" rev-parse --show-toplevel 2>/dev/null || true)"
    if [[ -n "$_git_root" ]]; then
        REPO_DIR="$_git_root"
    fi
fi

# ── Metadata ─────────────────────────────────────────────────────────────

SERVICE_NAME="Worktree Session Manager"
INSTALL_DIR="${INSTALL_DIR_ARG:-$HOME/.agent-worktrees}"
if [[ "$INSTALL_DIR" != /* ]]; then
    echo "ERROR: --install-dir must be absolute" >&2
    exit 1
fi
BIN_DIR="$INSTALL_DIR/bin"
LOCAL_BIN="$HOME/.local/bin"
SERVICE_YAML="$SCRIPT_DIR/service.yaml"

if $HAS_PROJECT; then
    PROJECT_DIR="$HOME/.$PROJECT_NAME"
    WORKTREES_DIR="$PROJECT_DIR/worktrees"
else
    PROJECT_DIR=""
    WORKTREES_DIR=""
fi

DEPLOY_SOURCE_PATHS=("plugins/agent-worktrees/")
INSTALLER_REL_PATH="plugins/agent-worktrees/scripts/install.sh"

# Legacy scripts (pre-Python) -- for cleanup during migration
LEGACY_SCRIPTS=(
    launch-session.ps1
    finalize-session.ps1
    finalize-session.sh
    worktree-status.ps1
    worktree-cleanup.ps1
    status-writer.sh
)

# Legacy alias binstubs that earlier versions deployed into BIN_DIR and/or
# LOCAL_BIN. They were removed from source (commit 688d74e) because they
# collide with worktree-manager and duplicate `agent-worktrees <subcommand>`,
# but already-deployed copies linger and cause confusion (e.g. invoking the
# flag-only `mark-complete` alias instead of `push-changes`/`finalize`).
# Pruned on every install/update. Bare name + .cmd/.ps1 variants are removed.
LEGACY_BINSTUBS=(
    mark-worktree-complete
    cleanup-worktrees
    mark-session-complete
)

# Python runtime paths (shared across projects)
LIB_DIR="$INSTALL_DIR/lib"
VENV_DIR="$INSTALL_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
VENV_BIN="$VENV_DIR/bin/agent-worktrees"

# === install-contract:v3 versioned-venv (agent-worktrees: .venv-as-symlink) ===
# Immutable per-version runtime (#581): build the venv into versions/<version>
# and make the historical `.venv` path a symlink into it, so the binstub,
# wrappers, and deploy-manifest resolve through the link unchanged. agent-worktrees
# is a CLI (no daemon), so no process to drain. LINK_DIR is the stable `.venv` path;
# VENV_DIR is the versions/<v> slot (build + health-gate). ALWAYS versioned -- the
# env opt-out (COPILOT_EXT_NO_VERSIONED / AGENT_WORKTREES_VERSIONED) and the legacy
# in-place fork are retired; scripts/versioned_runtime.py owns the swap + migration + gc.
LINK_DIR="$VENV_DIR"
LINK_PYTHON="$VENV_PYTHON"
VERSIONED_RUNTIME=1
SRC_VERSION=""
if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then
    SRC_VERSION="$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "$PLUGIN_DIR/pyproject.toml" | head -n1)"
fi
if [[ -z "$SRC_VERSION" ]]; then
    echo "[FAIL] Cannot determine plugin version from pyproject.toml (required for the versioned runtime)." >&2
    exit 1
fi
VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
VENV_PYTHON="$VENV_DIR/bin/python"
VENV_BIN="$VENV_DIR/bin/agent-worktrees"

# Layered project config deliberately omits machine paths. During marketplace
# update the cwd is the installed payload, so resolve the adopted repo's anchor
# from the canonical global repo registry through the previous-good runtime.
if $HAS_PROJECT && [[ "$ACTION" != uninstall && -z "$REPO_DIR" && -x "$LINK_PYTHON" ]]; then
    _registry_anchor="$(PYTHONPATH= "$LINK_PYTHON" -c '
import sys
from agent_worktrees.repos import find_repo
entry = find_repo(sys.argv[1])
print((entry.local_path() if entry else "") or "")
' "$PROJECT_NAME" 2>/dev/null || true)"
    if [[ -n "$_registry_anchor" ]] &&
            git -C "$_registry_anchor" rev-parse --show-toplevel >/dev/null 2>&1; then
        REPO_DIR="$_registry_anchor"
    fi
fi

_versioned_activate_inner() {
    local publish="${1:-none}"
    case "$publish" in
        none|resolvers|wrappers) ;;
        *) err "Invalid runtime publication mode: $publish"; return 1 ;;
    esac
    _assert_source_runtime || return 1
    # CLI (no daemon): health-gate the freshly-built slot, publish the
    # `current-version` marker (junction-free, `--no-link`: no `.venv` symlink is
    # laid; the marker is the SINGLE source of truth and any stale legacy link is
    # removed -- #1106), then gc old slots keeping current + previous-good.
    # Returns non-zero on failure. No-op in legacy mode.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_PYTHON"
    if [[ ! -f "$py" || ! -x "$py" ]]; then
        err "Runtime interpreter missing for versions/$SRC_VERSION -- refusing activation"
        return 1
    fi
    # A bare `import agent_worktrees` is NOT a sufficient health check: the
    # `agent_worktrees` directory merely EXISTING makes it importable as a PEP
    # 420 namespace package even when it holds zero `.py` files (e.g. an
    # interrupted/partial `uv pip install` that never actually placed the
    # package). That false pass let a broken slot get marked complete and
    # activated with no working CLI. Importing the `__main__` submodule
    # instead forces Python to resolve a real `__main__.py` and walk its full
    # transitive import chain (config, project_state, the internal `libs/*`
    # packages, etc.), so a partial install that dropped any of those pieces
    # fails the gate here instead of silently activating.
    #
    # `import agent_worktrees.__main__` alone only exercises __main__'s EAGER
    # imports -- the CLI defers ~35 submodules behind `_LAZY_DISPATCH_TABLE`/
    # `_load_full_command_surface()`, so a slot missing one of those would
    # still pass and only fail on its first real invocation. Call
    # `_load_full_command_surface()` too so the completion marker means the
    # complete CLI is importable, not just its entry point.
    #
    # Run with `-I` (isolated mode: ignores PYTHONPATH/other PYTHON* env vars
    # AND excludes the working directory / script dir from sys.path) so a
    # stale checkout's `src` dir or another on-disk `agent_worktrees` copy
    # can't satisfy the import while $VENV_PYTHON points at the partial slot
    # under test -- the explicit `PYTHONPATH=` clear below is kept as
    # defense-in-depth.
    local health_out
    if ! health_out="$(PYTHONPATH= "$VENV_PYTHON" -I -c 'import agent_worktrees.__main__ as m; m._load_full_command_surface()' 2>&1)"; then
        err "Fresh runtime slot failed its health gate (versions/$SRC_VERSION) -- not activating"
        [[ -n "$health_out" ]] && err "  $health_out"
        # Quarantine readiness but retain immutable completion evidence.
        # Resolution rejects the markerless slot; admission refuses rebuilding.
        local stale_marker="$VENV_DIR/.install-complete.json"
        if [[ -f "$stale_marker" ]]; then
            if ! mv -f "$stale_marker" "$VENV_DIR/.install-complete.failed.json"; then
                err "Could not quarantine completion marker -- refusing activation"
                return 1
            fi
            ok "Quarantined completion marker (versions/$SRC_VERSION); repair requires a distinct generation"
        fi
        return 1
    fi
    # Determine the just-superseded slot by calling the CANONICAL resolver
    # (resolve-runtime.sh) directly, rather than reimplementing its tiered
    # marker/last-known-good/newest-slot validity logic here: reading
    # `current`/last-known-good as raw strings only checks
    # for EMPTINESS, not whether the resolver actually considers that slot
    # valid/complete -- a nonempty but incomplete marker or last-known-good
    # value makes the resolver reject it and fall through to a further tier,
    # while this heuristic would have stopped at the first nonempty value and
    # protected the WRONG (or no) slot. Calling the resolver directly is
    # authoritative by construction: it IS the exact code path a real
    # resolve()/launch would use, so whatever slot it returns here is exactly
    # what a plan resolved moments earlier would have pinned.
    #
    # MUST run BEFORE _versioned_mark_complete: marking $SRC_VERSION
    # complete makes IT a valid tier-3 candidate too: if
    # both the marker and last-known-good are invalid at this exact moment,
    # a resolve AFTER mark-complete could have the newest-slot scan pick the
    # brand-new $SRC_VERSION itself (its own version number sorts newest)
    # instead of the actually-previously-pinned older slot, leaving that real
    # prev undetected and unprotected.
    local prev=""
    local _saved_rt_root="${AGENT_RT_ROOT-}"
    local _saved_rt_follow="${AGENT_RT_FOLLOW-}"
    local _had_rt_follow="${AGENT_RT_FOLLOW+1}"
    local _resolver_src="$SCRIPT_DIR/resolve-runtime.sh"
    if [[ -f "$_resolver_src" ]]; then
        AGENT_RT_ROOT="$INSTALL_DIR"
        # Probe this root's own slot, never a migrated footprint it follows.
        AGENT_RT_FOLLOW=0
        # install.sh runs under `set -euo pipefail`; resolve-runtime.sh has
        # bare (non-&&/||-guarded) commands that can return non-zero on a
        # normal miss (e.g. an invalid marker), which would abort THIS script
        # under -e once sourced in-process. Suspend -e for the source call
        # only, best-effort; never let a resolver hiccup fail the install.
        set +e
        # shellcheck source=resolve-runtime.sh
        . "$_resolver_src"
        set -e
        if [[ -n "${AW_PY-}" ]]; then
            # AW_PY = .../versions/<ver>/{bin/python,Scripts/python.exe}; the
            # version is two directory levels up from the interpreter.
            prev="$(basename "$(dirname "$(dirname "$AW_PY")")")"
        fi
        if [[ -n "$_saved_rt_root" ]]; then
            AGENT_RT_ROOT="$_saved_rt_root"
        else
            unset AGENT_RT_ROOT
        fi
        if [[ -n "$_had_rt_follow" ]]; then
            AGENT_RT_FOLLOW="$_saved_rt_follow"
        else
            unset AGENT_RT_FOLLOW
        fi
    fi
    _versioned_mark_complete || return $?
    # Touch the just-superseded slot's mtime IMMEDIATELY after resolving it,
    # BEFORE activate() runs (see #4451): installs run
    # concurrently by design, so a delay here (activate + status-monitor-
    # restart + last-known-good write all used to run first) leaves a window
    # where a CONCURRENT installer can activate the NEXT generation and run
    # its own gc -- which protects only ITS OWN $prev (the version we are
    # about to activate, not the one before it) -- reaping this $prev before
    # this invocation's own touch/gc ever runs. Touching as early as possible
    # minimizes that exposure window. `gc`'s --min-age-days floor measures a
    # slot's age from its directory mtime (~= install time, versioned_runtime
    # .py's _slot_age_days), NOT from when it stopped being current. Without
    # this touch, a slot installed more than --min-age-days ago (the common
    # case -- most versions live for days between releases) gets ZERO
    # protection from the floor the moment it's superseded. Resetting $prev's
    # mtime here makes the floor measure what it needs to: time-since-
    # superseded, so a plan resolved against it moments before this
    # activation survives the immediately-following gc. Best-effort; a touch
    # failure never blocks activation.
    if [[ -n "$prev" ]]; then
        touch "$INSTALL_DIR/versions/$prev" 2>/dev/null || true
    fi
    local monitor_was_live=0
    if ! $CONTEXTUAL_INSTALL && PYTHONPATH= "$VENV_PYTHON" - <<'PY' >/dev/null 2>&1; then
from agent_worktrees.status_monitor_cutover import monitor_live_now
raise SystemExit(0 if monitor_live_now() else 1)
PY
        monitor_was_live=1
    fi
    _assert_source_runtime || return 1
    # Publication can fail; do not commit selectors until helpers are usable.
    # No selector rollback is needed, so a competing activation is preserved.
    case "$publish" in
        wrappers) deploy_wrappers || return 1 ;;
        resolvers) deploy_runtime_resolvers || return 1 ;;
        none) ;;
    esac
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        SOURCE_RUNTIME_MANIFEST="$(_build_deploy_manifest_json)" || return 1
    fi
    _assert_source_runtime || return 1
    if ! "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" activate "$SRC_VERSION" --no-link; then
        err "Failed to activate runtime version (marker -> versions/$SRC_VERSION)"
        return 1
    fi
    ok "Runtime version $SRC_VERSION active (marker -> versions/$SRC_VERSION)"
    # Graceful status-monitor cutover: now that the new slot is active, ask the
    # newly-activated runtime to cut over a live resident monitor in-process
    # (or, for a pre-cutover daemon with no routed control endpoint yet, fall
    # back once to the legacy restart path). Incomplete transitions fail the update.
    if ! $CONTEXTUAL_INSTALL; then
        if ! AGENT_WORKTREES_MONITOR_WAS_LIVE="$monitor_was_live" \
            PYTHONPATH= \
            "$VENV_PYTHON" - <<'PY' 2>&1 | sed 's/^/  → monitor: /'; then
from agent_worktrees.status_monitor_cutover import installer_after_update
raise SystemExit(installer_after_update())
PY
            err "Status-monitor transition incomplete; runtime slot retained"
            return 1
        fi
    fi
    # #742: record the just-activated version as `last-known-good` so a future
    # marker-absent resolution (resolve-runtime.sh tier 2) prefers it over a
    # newest-slot guess. Atomic (temp + rename); best-effort, never fatal.
    if printf '%s\n' "$SRC_VERSION" > "$INSTALL_DIR/last-known-good.tmp.$$" 2>/dev/null; then
        mv -f "$INSTALL_DIR/last-known-good.tmp.$$" "$INSTALL_DIR/last-known-good" 2>/dev/null \
            || rm -f "$INSTALL_DIR/last-known-good.tmp.$$" 2>/dev/null
    fi
    local -a gc_keep_args=()
    [[ -n "$prev" ]] && gc_keep_args+=(--keep "$prev")
    # --min-age-days is a recency floor protecting a STORED (not-running)
    # path-pinned reference -- launch-session.ps1/.sh's `resolve` bakes the
    # runtime interpreter's path into a plan BEFORE this activation runs;
    # if that plan hasn't launched its pane yet, its baked path names a
    # slot that is neither `current` nor `--keep`-protected nor attributable
    # to a live process (the resolving process already exited). 0.05 days
    # (~72min) matches agent-mcp's init.sh precedent for the same class of
    # not-yet-live reference. See #4432 for the concrete failure this closes.
    "$VENV_PYTHON" "$vr" --root "$INSTALL_DIR" --link-name ".venv" gc --protect-pids "${gc_keep_args[@]}" --min-age-days 0.05 2>&1 | sed 's/^/  → gc: /' || true
    return 0
}
# === end install-contract:v3 versioned-venv ===

_versioned_activate() {
    # Thin wrapper: releases the exclusive build lease (if one is held --
    # harmless no-op otherwise, e.g. when _test_slot_already_complete skipped
    # the build entirely) regardless of how _versioned_activate_inner
    # returns, so a lease acquired in deploy_venv is held through package
    # deployment and completion-marker publication and ALWAYS released
    # afterward -- never leaked past this run (#5439).
    #
    # `_versioned_activate_inner` as a bare command would trip `set -e` on
    # its nonzero return (e.g. a genuine health-gate failure) and exit the
    # whole installer BEFORE `local rc=$?`/`_release_versioned_slot_lease`
    # next ever ran -- the release would be skipped entirely on exactly
    # the failure path this wrapper exists to cover. `&& rc=0 || rc=$?` is
    # itself a compound command, exempt from errexit.
    local rc
    _versioned_activate_inner "${1:-none}" && rc=0 || rc=$?
    _release_versioned_slot_lease
    return "$rc"
}


# ── Status output helpers ────────────────────────────────────────────────

ok()      { echo "  ✓ $*"; }
changed() { echo "  → $*"; }
skipped() { echo "  ○ $*"; }
warn()    { echo "  ! $*"; }
err()     { echo "  ✗ $*" >&2; }
_step()   { echo "  ...    $*"; }
header()  { echo ""; echo "═══ $* $(printf '═%.0s' $(seq 1 $((56 - ${#1}))))"; }

_bootstrap_python() {
    # A python to run the stdlib-only versioned_runtime.py helper BEFORE the slot
    # venv exists (e.g. the pre-build toss). An explicit prepared interpreter
    # excludes every fallback; legacy callers prefer the current link, then PATH.
    #
    # Pass "exclude-venv-dir" when the caller is about to INSPECT $VENV_DIR
    # itself (the slot-clean liveness census, and the lease's own resident
    # helper process, which must never itself run from inside the slot
    # being censused) -- using that slot's own interpreter would make the
    # calling process itself show up as "a live process running from this
    # slot", permanently self-reporting an incomplete slot with a stale
    # python as still in use on every retry. Compares REAL
    # (symlink-resolved) paths rather than the LINK_DIR/VENV_DIR variable
    # strings: `.venv` can physically resolve into the target slot
    # mid-migration even when the two variables hold different literal
    # strings. This exclusion covers EVERY candidate, including the
    # python3/python PATH fallback below -- not just the explicit
    # $LINK_DIR/bin/python candidate -- since an installer launched with
    # the target venv's own bin/ on PATH could otherwise still resolve
    # straight back into $VENV_DIR and defeat the whole exclusion.
    local exclude_venv_dir="${1:-}" use_link_python=1 venv_real=""
    if [[ "$exclude_venv_dir" == "exclude-runtime-root" ]]; then
        use_link_python=0
        if [[ -d "$INSTALL_DIR" ]]; then
            venv_real="$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P)" || return 1
        else
            local runtime_parent="$INSTALL_DIR" runtime_suffix=""
            while [[ ! -d "$runtime_parent" ]]; do
                runtime_suffix="/$(basename "$runtime_parent")$runtime_suffix"
                runtime_parent="$(dirname "$runtime_parent")"
            done
            runtime_parent="$(cd "$runtime_parent" 2>/dev/null && pwd -P)" || return 1
            venv_real="$runtime_parent$runtime_suffix"
        fi
    elif [[ "$exclude_venv_dir" == "exclude-venv-dir" ]] && [[ -d "$VENV_DIR" ]]; then
        venv_real="$(cd "$VENV_DIR" 2>/dev/null && pwd -P)"
        if [[ -d "$LINK_DIR" ]]; then
            local link_real
            link_real="$(cd "$LINK_DIR" 2>/dev/null && pwd -P)"
            [[ -n "$link_real" && -n "$venv_real" && "$link_real" == "$venv_real" ]] && use_link_python=0
        fi
    fi
    if [[ -n "${COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON:-}" ]]; then
        use_link_python=0
    fi
    if [[ "$use_link_python" == 1 ]] && [[ -x "$LINK_DIR/bin/python" ]]; then
        echo "$LINK_DIR/bin/python"
        return 0
    fi
    local __resolved __resolved_bin_real
    while IFS= read -r __resolved; do
        [[ -n "$__resolved" ]] || continue
        case "$__resolved" in
            */Microsoft/WindowsApps/*) continue ;;
        esac
        if [[ -n "$venv_real" ]]; then
            # The executable resolved via PATH lives in $VENV_DIR's bin/
            # (one level under the directory venv_real points at), not AT
            # venv_real itself -- compare with a prefix match, not equality.
            __resolved_bin_real="$(cd "$(dirname "$__resolved")" 2>/dev/null && pwd -P)"
            [[ -n "$__resolved_bin_real" &&
               ( "$__resolved_bin_real" == "$venv_real" || "$__resolved_bin_real" == "$venv_real"/* ) ]] && continue
        fi
        local __probe_root="$venv_real" __probe_candidate="$__resolved"
        case "${OSTYPE:-}" in
            msys*|cygwin*)
                [[ -z "$__probe_root" ]] || __probe_root="$(cygpath -m "$__probe_root")" || continue
                __probe_candidate="$(cygpath -m "$__probe_candidate")" || continue ;;
        esac
        __resolved="$("$__resolved" -I -B -X utf8 -c \
            'import sys
from pathlib import Path
assert sys.version_info >= (3, 11)
if sys.argv[1]:
    boundary = Path(sys.argv[1]).resolve()
    for value in (sys.argv[2], sys.executable, sys.prefix, sys.base_prefix,
                  getattr(sys, "_base_executable", sys.executable)):
        assert not Path(value).resolve().is_relative_to(boundary)
print(sys.executable)' "$__probe_root" "$__probe_candidate" 2>/dev/null)" \
            || continue
        case "${OSTYPE:-}" in
            msys*|cygwin*)
                __resolved="${__resolved%$'\r'}"
                __resolved="$(cygpath -u "$__resolved")" || continue ;;
        esac
        echo "$__resolved"
        return 0
    done < <(
        if [[ -n "${COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON:-}" ]]; then
            case "$COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON" in
                /*) printf '%s\n' "$COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON" ;;
                *) printf '%s\n' "ERROR: Bootstrap Python must be an absolute executable." >&2; return 1 ;;
            esac
        else
            type -ap python3 python
        fi
    )
    return 1
}

_deploy_python_runtime() {
    local base uv_path result_dir result_path parsed origin_payload runtime_inputs
    runtime_inputs="$PLUGIN_DIR"
    local mode_args=()
    case "$ACTION" in
        repair|dev|dev-release)
            mode_args=(--mode "$ACTION")
            runtime_inputs="${__aw_runtime_inputs:-$PLUGIN_DIR}"
            ;;
    esac
    [[ -z "$OWNER_ARG" ]] || mode_args+=(--owner "$OWNER_ARG")
    [[ -z "$INSTALL_SOURCE_ARG" ]] || mode_args+=(--install-source "$INSTALL_SOURCE_ARG")
    [[ "$ACTION" != update || "${AGENT_WORKTREES_TARGETED_UPDATE:-}" == "1" ]] || mode_args+=(--recover-adopted-manager)
    base="$(_bootstrap_python exclude-venv-dir)" || {
        err "The Python-owned installer requires a base Python 3.11+ outside the target slot"
        return 1
    }
    if [[ "$ACTION" == repair || "$ACTION" == dev || "$ACTION" == dev-release ||
          ! -f "$VENV_DIR/.install-complete.json" ]]; then
        _ensure_uv || return 1
        _ensure_uv_index
    fi
    uv_path="$(command -v uv || true)"
    [[ -n "$uv_path" ]] || uv_path="$INSTALL_DIR/tool/uv"
    case "${OSTYPE:-}" in
        msys*|cygwin*)
            if [[ "$uv_path" != *.exe && -f "$uv_path.exe" ]]; then uv_path="$uv_path.exe"; fi ;;
    esac
    origin_payload="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    if $CONTEXTUAL_INSTALL; then context_publication_allowed || return $?; fi
    result_dir="$INSTALL_DIR/.installer-inputs"
    mkdir -p "$result_dir"
    result_path="$(mktemp "$result_dir/result-$$-XXXXXX")" || return 1
    local runtime_rc=0
    _assert_source_runtime || return 1
    local source_pin="${SOURCE_RUNTIME_IDENTITY:-}"
    [[ -n "$source_pin" ]] || source_pin='{}'
    if [[ "$ACTION" != dev-release ]]; then
        local publisher scope=resolvers
        [[ "$ACTION" != install && "$ACTION" != update ]] || scope=wrappers
        publisher="$BASH"
        case "${OSTYPE:-}" in
            msys*|cygwin*) [[ "$publisher" == *.exe || ! -f "$publisher.exe" ]] || publisher+=".exe" ;;
        esac
        publisher="$("$base" -I -X utf8 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$publisher")" || return 1
        local frontend
        frontend="$("$base" -I -X utf8 -c 'import json,sys; print(json.dumps({"shell":"sh","executable":sys.argv[1],"scope":sys.argv[2]}))' "$publisher" "$scope")" || return 1
        mode_args+=(--frontend "$frontend")
    fi
    "$base" -I -B -X utf8 "$SCRIPT_DIR/runtime_install.py" \
        --root "$INSTALL_DIR" --plugin "$runtime_inputs" \
        --payload "$origin_payload" --uv "$uv_path" --base-python "$base" \
        --result "$result_path" --expected-source-identity "$source_pin" \
        "${mode_args[@]}" || runtime_rc=$?
    if [[ "$runtime_rc" != 0 ]]; then
        local refusal_detail=''
        if [[ "$runtime_rc" == 1 ]]; then
            refusal_detail="$("$base" -I -X utf8 -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        result = json.load(stream)
    refusal = result.get("installation_refused")
    if (
        isinstance(result.get("runtime_version"), str) and result["runtime_version"]
        and isinstance(refusal, dict)
        and set(refusal) == {"version", "settled", "publication_committed", "error"}
        and type(refusal["version"]) is int and refusal["version"] == 1
        and refusal["settled"] is True
        and type(refusal["publication_committed"]) is bool
        and isinstance(refusal["error"], str) and refusal["error"].strip()
    ):
        error = refusal["error"]
        committed = str(refusal["publication_committed"]).lower()
        print(f"{error} (publication_committed={committed}).")
except (OSError, ValueError, TypeError, AttributeError):
    pass
' "$result_path" 2>/dev/null)" || refusal_detail=''
        fi
        rm -f -- "$result_path"
        err "Python runtime lifecycle failed (exit $runtime_rc).${refusal_detail:+ $refusal_detail}"
        return "$runtime_rc"
    fi
    parsed="$("$base" -I -X utf8 -c '
import json, sys
result = json.load(open(sys.argv[1], encoding="utf-8"))
assert result.get("deployment_manifest_published") is True, \
    "Python runtime lifecycle did not publish its installed deployment evidence"
print(result["runtime_version"])
print(result["runtime_python"])
print(1 if result.get("helpers_published") is True else 0)
' "$result_path")" || {
        rm -f -- "$result_path"
        return 1
    }
    case "${OSTYPE:-}" in
        msys*|cygwin*) parsed="${parsed//$'\r'/}" ;;
    esac
    rm -f -- "$result_path"
    PYTHON_RUNTIME_MANIFEST_PUBLISHED=1
    PYTHON_RUNTIME_HELPERS_PUBLISHED="$(printf '%s\n' "$parsed" | sed -n '3p')"
    SRC_VERSION="$(printf '%s\n' "$parsed" | sed -n '1p')"
    VENV_PYTHON="$(printf '%s\n' "$parsed" | sed -n '2p')"
    case "${OSTYPE:-}" in
        msys*|cygwin*) VENV_PYTHON="$(cygpath -u "$VENV_PYTHON")" ;;
    esac
    VENV_DIR="$(dirname "$(dirname "$VENV_PYTHON")")"
    LINK_DIR="$VENV_DIR"
    LINK_PYTHON="$VENV_PYTHON"
    ok "Python runtime $SRC_VERSION ready and transition settled"
}

_payload_hash() {
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _assert_source_runtime || return 1
        local source_py
        source_py="$(_bootstrap_python exclude-runtime-root)" || return 1
        "$source_py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_source"]["assembly_hash"])' "$SOURCE_RUNTIME_IDENTITY"
        return
    fi
    # Payload fingerprint for the completion marker (#935, hardened #2609,
    # #5472): sha256 of pyproject.toml + the vendored-lib manifests + every
    # actual source file under src/ (this plugin's own package), libs/*/src/
    # (its PROMOTED/materialized path-dependencies), and -- #5472 -- every
    # [tool.uv.sources] `path = "../../libs/<lib>"` DEV-CHECKOUT dependency's
    # own complete directory, which otherwise lives entirely outside
    # $PLUGIN_DIR and is invisible to the libs/ scan. #2609: hashing only the
    # manifests missed any content change that didn't also bump the version
    # string or touch a dependency list -- exactly a plugin bug fix landing
    # in .py source with no pyproject.toml edit -- so `update`/`update
    # --force` reported "already at latest" and left the venv silently stale
    # even though the marketplace payload had genuinely changed. #5472 found
    # the same narrower-scope gap on another adopter for its OWN dev-checkout
    # path dependencies specifically. Deterministic (sorted relative paths)
    # and content-based. Fails with no output on any hashing error, which the
    # completion-marker check treats as "unknown, force a rebuild" and the
    # marker writer as "do not publish".
    # Stream the identical byte sequence; repeated string concatenation makes
    # completion revalidation quadratic in the full materialized source size.
    local -a __hash
    if command -v sha256sum >/dev/null 2>&1; then
        __hash=(sha256sum)
    elif command -v shasum >/dev/null 2>&1; then
        __hash=(shasum -a 256)
    elif command -v openssl >/dev/null 2>&1; then
        __hash=(openssl dgst -sha256 -r)
    else
        return 1
    fi
    local __d
    __d="$(
    set -o pipefail
    {
    if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then printf '%s' "$(cat "$PLUGIN_DIR/pyproject.toml")"; fi
    if [[ -d "$PLUGIN_DIR/libs" ]]; then
        local __f
        while IFS= read -r __f; do
            printf '\n%s' "$(cat "$__f")"
        done < <(find "$PLUGIN_DIR/libs" -name pyproject.toml 2>/dev/null | sort)
    fi
    local __src_roots=("$PLUGIN_DIR/src")
    if [[ -d "$PLUGIN_DIR/libs" ]]; then
        local __libdir
        while IFS= read -r __libdir; do
            [[ -d "$__libdir/src" ]] && __src_roots+=("$__libdir/src")
        done < <(find "$PLUGIN_DIR/libs" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort)
    fi
    local __root
    for __root in "${__src_roots[@]}"; do
        [[ -d "$__root" ]] || continue
        while IFS= read -r __f; do
            printf '\n%s\n%s' "${__f#"$PLUGIN_DIR"}" "$(cat "$__f" 2>/dev/null)"
        done < <(find "$__root" -type d \( -name '*.egg-info' -o -name '*.dist-info' \) -prune -o -type f ! -name '*.pyc' ! -name '*.pyo' ! -path '*/__pycache__/*' -print 2>/dev/null | sort)
    done
    # #5472: [tool.uv.sources] `path = "../../libs/<lib>"` dev-checkout
    # dependencies live OUTSIDE $PLUGIN_DIR entirely and are invisible to the
    # libs/ scan above, which only sees the PROMOTED/materialized copy under
    # $PLUGIN_DIR/libs (tools/materialize_main.py rewrites these same
    # dependencies' paths to "libs/<lib>" at promotion time, so a release
    # build's own copy stays covered). A shared library's source changing in
    # a dev checkout, without a version bump here, must still be detected as
    # content drift -- resolve and fingerprint each declared root's complete
    # directory too, skipping any that the libs/ scan already covered.
    if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then
        local __rel __resolved
        while IFS= read -r __rel; do
            __resolved="$(cd "$PLUGIN_DIR" 2>/dev/null && cd "$__rel" 2>/dev/null && pwd)"
            [[ -n "$__resolved" ]] || continue
            [[ "$__resolved" == "$PLUGIN_DIR/libs"/* ]] && continue
            [[ -f "$__resolved/pyproject.toml" ]] && printf '\n%s' "$(cat "$__resolved/pyproject.toml")"
            [[ -d "$__resolved/src" ]] || continue
            while IFS= read -r __f; do
                printf '\n%s\n%s' "${__f#"$__resolved"}" "$(cat "$__f" 2>/dev/null)"
            done < <(find "$__resolved/src" -type d \( -name '*.egg-info' -o -name '*.dist-info' \) -prune -o -type f ! -name '*.pyc' ! -name '*.pyo' ! -path '*/__pycache__/*' -print 2>/dev/null | sort)
        done < <(
            sed -n '/^\[tool\.uv\.sources\]/,/^\[/p' "$PLUGIN_DIR/pyproject.toml" |
            grep -o 'path[[:space:]]*=[[:space:]]*"[^"]*"' |
            sed -n 's/.*"\([^"]*\)".*/\1/p' |
            sort
        )
    fi
    } | "${__hash[@]}" 2>/dev/null
    )" || return 1
    __d="${__d%% *}"
    [[ "$__d" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$__d"
}

# fd holding the exclusive build-lease lock for this process's lifetime (set
# by _acquire_versioned_slot_lease; cleared by _release_versioned_slot_lease,
# or automatically by the OS the instant this process exits/crashes).
_VERSIONED_SLOT_LEASE_FD=""
# pid of the resident python helper holding a real fcntl.flock for us when
# the `flock` CLI isn't available (e.g. stock macOS), and the write-end fd
# of the pipe feeding its stdin -- see
# _acquire_versioned_slot_lease_python_fallback. The helper blocks reading
# that stdin pipe for as long as this fd stays open; closing it (release)
# is what lets the helper see EOF, exit, and have the kernel release its
# flock.
_VERSIONED_SLOT_LEASE_PY_PID=""
_VERSIONED_SLOT_LEASE_PY_STDIN_FD=""
# Lock directory held by the mkdir-based last-resort fallback (see
# _acquire_versioned_slot_lease_mkdir_fallback) -- used only when BOTH
# `flock` and a bootstrap python are unavailable.
_VERSIONED_SLOT_LEASE_MKDIR_DIR=""
# An EXIT trap (registered once, unconditionally) is the only reliable way
# to guarantee the lease is released on EVERY post-acquisition exit path --
# a dirty-slot/uv/package build failure, a governance check failure, or any
# other `exit 1` between acquiring the lease and reaching
# `_versioned_activate`'s own release-on-every-outcome wrapper all bypass
# that wrapper entirely (an `exit` terminates the whole script before the
# caller's next line, let alone `_versioned_activate`, ever runs).
# `_release_versioned_slot_lease` is already idempotent/safe to call with
# nothing held, so registering it unconditionally at entry -- rather than only
# once a lease is actually acquired -- is simplest and cannot double-release
# anything. The flock/fcntl strengthening layers are released by the kernel
# on process exit regardless; the universal mkdir gate has no such
# auto-release, so without this trap a process that exits abnormally here
# leaves it for a later contender's bounded stale-reclaim to clear instead.
# The early _installer_exit trap composes lease release with diagnostic
# completion and preserves the installer result even when either cleanup fails.
# Human-readable reason the most recent _acquire_versioned_slot_lease call
# failed, so callers can tell genuine contention (another live process
# already holds the lease) apart from a persistent lease-machinery failure
# (lease file/FIFO couldn't be created, helper didn't respond, ...) --
# conflating the two would send an operator chasing a retry loop instead of
# the real, persistent failure. "contention" is the one reserved value with
# special meaning; anything else is a literal description of what broke.
_VERSIONED_SLOT_LEASE_FAILURE_REASON=""

_versioned_slot_lease_path() {
    printf '%s/.build-lease-%s.lock' "$INSTALL_DIR" "$SRC_VERSION"
}

_acquire_versioned_slot_lease_mkdir_fallback() {
    # The UNIVERSAL cross-mode gate: every acquirer, regardless of whether
    # `flock`/python end up available to it, contends on this ONE `mkdir`
    # first (#5439: two concurrent invocations with DIFFERENT flock/python
    # visibility -- e.g. the full launcher's PATH vs. the confined
    # first-use binstub's restricted PATH -- must not each silently pick a
    # different, non-communicating lock primitive and both build the same
    # slot). `flock`/fcntl are layered ON TOP of this gate purely as an
    # optional crash-safety strengthening (see _acquire_versioned_slot_lease),
    # never as an alternate gate of their own.
    #
    # `mkdir` is POSIX-atomic and needs neither `flock` nor python, making
    # it the correct universal primitive. This is a BOUNDED retry loop: the
    # reclaim sentinel below adds exactly ONE extra, FLAT identity-bound
    # staleness check of its own (never a deeper, recursive chain of
    # sentinels guarding sentinels) so that a crash mid-reclaim can still
    # be recovered from, rather than an unbounded chain of narrowing TOCTOU
    # windows (a nested dotlock where each reclaim tier needs its OWN new
    # staleness primitive is exactly that trap -- this reuses the same
    # pid-liveness primitive one level down instead of inventing a new
    # one). The happy path (no earlier attempt, no stale lock) is a single
    # atomic `mkdir` with zero ambiguity; the only residual race is "is the
    # recorded holder still alive", and losing that race just means
    # looping and retrying (bounded by the loop), never a permanent
    # deadlock or false acquisition.
    local lock_file="$1"
    local lock_dir="${lock_file}.d" attempt holder_pid
    local reclaim_dir="${lock_file}.reclaiming"
    # _VERSIONED_SLOT_LEASE_MKDIR_SINGLE_ATTEMPT (set only by
    # _wait_for_versioned_slot_lease, via bash's dynamic scoping of `local`
    # across callees) collapses this to exactly one attempt with no
    # internal sleep: the normal 10-attempt/~10s-worst-case retry below is
    # itself an UNBOUNDED nested wait from a caller that is ALREADY polling
    # on its own bounded deadline -- without this, a short caller-configured
    # budget (e.g. 2s) could take ~10s or more per poll, blowing well past
    # the configured wait before the caller's own deadline check ever runs
    # again.
    local attempts="1 2 3 4 5 6 7 8 9 10"
    if [[ -n "${_VERSIONED_SLOT_LEASE_MKDIR_SINGLE_ATTEMPT:-}" ]]; then
        attempts="1"
    fi
    for attempt in $attempts; do
        if mkdir "$lock_dir" 2>/dev/null; then
            printf '%s' "$$" > "$lock_dir/pid" 2>/dev/null || true
            _VERSIONED_SLOT_LEASE_MKDIR_DIR="$lock_dir"
            return 0
        fi
        if [[ ! -d "$lock_dir" ]]; then
            # mkdir failed for a reason OTHER than "the dir already
            # exists" (permission denied, parent directory missing, ...)
            # -- a genuine, persistent machinery failure, not contention;
            # retrying would not help.
            _VERSIONED_SLOT_LEASE_FAILURE_REASON="could not create the lease lock directory ($lock_dir)"
            return 1
        fi
        holder_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
        if [[ -n "$holder_pid" ]] && ! kill -0 "$holder_pid" 2>/dev/null; then
            # Holder's process is dead -- reclaim. This is itself a
            # second check-then-act gap: two contenders can both observe
            # the SAME dead pid and both decide to reclaim, and a bare
            # `rm -rf` + retry-`mkdir` sequence lets one of them wipe out
            # the OTHER's freshly-created, perfectly valid lock (#5439) --
            # both then believe they hold the lease.
            #
            # `mkdir` on a SEPARATE, short-lived sentinel directory is the
            # atomic gate for "permission to reclaim": only ONE contender
            # can ever win it at a time, so only one of them ever touches
            # `lock_dir`. Re-reading the holder pid again AFTER winning the
            # sentinel (not just trusting the read from before the
            # sentinel) closes the remaining gap where the original holder
            # released normally, or a third contender already reclaimed
            # and republished, between our first read and winning the
            # sentinel. The sentinel itself records ITS OWN pid the instant
            # it's created, the same way `lock_dir` does -- so if THIS
            # process is killed mid-reclaim (after winning the sentinel but
            # before clearing it), a later contender can apply the exact
            # same identity-bound staleness test to the sentinel as it does
            # to the main lock: a recorded pid that's provably dead means
            # genuinely safe to clear, never a guess. This is what makes
            # the sentinel itself crash-recoverable rather than a
            # permanent, un-reclaimable deadlock the one time it matters.
            if mkdir "$reclaim_dir" 2>/dev/null; then
                printf '%s' "$$" > "$reclaim_dir/pid" 2>/dev/null || true
                local recheck_pid
                recheck_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
                if [[ -n "$recheck_pid" && "$recheck_pid" == "$holder_pid" ]] && ! kill -0 "$holder_pid" 2>/dev/null; then
                    rm -rf "$lock_dir" 2>/dev/null || true
                fi
                rm -rf "$reclaim_dir" 2>/dev/null || true
            else
                # Someone else already holds the sentinel -- either a live
                # concurrent reclaimer (normal, just retry next loop
                # iteration) or one that was killed between creating it and
                # clearing it. Apply the SAME identity-bound test used for
                # the main lock above: only ever clear it when its
                # recorded pid is read successfully and that process is
                # provably dead, never on a guess (an empty/missing pid
                # read -- e.g. the reclaimer was killed in the sliver of
                # time between winning the sentinel and writing its own
                # pid into it -- is treated as "can't yet prove it's
                # stale", not as license to clear it; the bounded retry
                # loop keeps revisiting it on the next iteration instead).
                local reclaim_holder_pid
                reclaim_holder_pid="$(cat "$reclaim_dir/pid" 2>/dev/null || true)"
                if [[ -n "$reclaim_holder_pid" ]] && ! kill -0 "$reclaim_holder_pid" 2>/dev/null; then
                    rm -rf "$reclaim_dir" 2>/dev/null || true
                fi
            fi
            continue
        fi
        if [[ -z "${_VERSIONED_SLOT_LEASE_MKDIR_SINGLE_ATTEMPT:-}" ]]; then
            sleep 1
        fi
    done
    _VERSIONED_SLOT_LEASE_FAILURE_REASON="contention"
    return 1
}

_release_versioned_slot_lease_mkdir_fallback() {
    if [[ -n "$_VERSIONED_SLOT_LEASE_MKDIR_DIR" ]]; then
        rm -rf "$_VERSIONED_SLOT_LEASE_MKDIR_DIR" 2>/dev/null || true
        _VERSIONED_SLOT_LEASE_MKDIR_DIR=""
    fi
}

_acquire_versioned_slot_lease_python_fallback() {
    # Used only when the `flock` CLI is unavailable. Hand-rolling a dotlock
    # protocol in pure shell (create-if-absent, detect-and-reclaim stale
    # owners, ...) runs into the exact class of TOCTOU race flock/fcntl
    # exist specifically to avoid -- every userspace "is it safe to
    # reclaim?" check is itself a second check-then-act window one level
    # down, however narrow. Delegate to Python's fcntl.flock instead: the
    # SAME real kernel advisory lock the `flock` CLI path above uses, with
    # none of those races, and Python is already a hard dependency here
    # (versioned_runtime.py). A resident helper process holds the lock
    # (acquired non-blocking, so it fails fast like `flock -n`) for exactly
    # as long as this shell holds open its write end of a FIFO the helper
    # blocks reading -- closing that fd (release) or this process exiting
    # for any reason closes the pipe, the helper sees EOF on its blocking
    # read and exits, and the kernel releases its flock automatically.
    #
    # `coproc` would give the same keep-alive shape with less code, but
    # `coproc` is a bash-4.0+ reserved word (and its dynamic-FD array needs
    # 4.1+) while stock macOS -- the one platform this fallback exists
    # for -- ships bash 3.2. Bash parses `coproc` at script-LOAD time, so
    # using it here would fail the ENTIRE installer with a syntax error on
    # exactly the host this path is supposed to support. A pair of FIFOs
    # plus a literal fd number (no dynamic `{fd}` allocation either) is
    # bash-3.2-safe. The second FIFO carries the helper's OK/LOCKED status
    # back via a blocking `read` (no polling): it unblocks the instant the
    # helper opens its own write end.
    #
    # Returns 0 (helper pid + keep-alive fd recorded), 1 (lock held by
    # another process), or 2 (no bootstrap python resolvable at all --
    # distinct from 1 so the caller can treat a fresh, nothing-installed-
    # yet machine differently from genuine contention).
    local lock_file="$1" py tmp_dir in_fifo out_fifo pid line
    # exclude-venv-dir: this helper process holds the lease/flock, but it
    # still runs an actual python.exe -- if that interpreter were resolved
    # from inside $VENV_DIR, the helper itself would show up as "a live
    # process running from this slot" the next time _versioned_slot_clean
    # censuses it, same as the direct census call above.
    py="$(_bootstrap_python exclude-venv-dir)" || return 2
    [[ -n "$py" ]] || return 2
    tmp_dir="$(mktemp -d 2>/dev/null)" || {
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="could not create a temp dir for the lease fallback"
        return 1
    }
    in_fifo="$tmp_dir/in"
    out_fifo="$tmp_dir/out"
    if ! mkfifo "$in_fifo" "$out_fifo" 2>/dev/null; then
        rm -rf "$tmp_dir"
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="could not create the lease fallback's FIFOs"
        return 1
    fi

    # Open OUR OWN read-write fd on out_fifo FIRST, before the helper ever
    # starts. A read-write open of a FIFO never blocks (unlike a read-only
    # open, which waits for a writer) -- so the `read -t 10` below is
    # bounded by its own timeout even if the helper never reaches the
    # point of opening its write end at all (e.g. python itself fails to
    # start, or `import fcntl` raises before `out = open(...)` runs). Without
    # this, `read ... <"$out_fifo"` would perform its OWN blocking
    # read-only open before `read`'s timeout ever started counting, and a
    # helper that never starts would hang the installer forever.
    if ! exec 7<>"$out_fifo"; then
        rm -rf "$tmp_dir"
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="could not open the lease status FIFO"
        return 1
    fi

    "$py" -c '
import errno, fcntl, sys
out = open(sys.argv[2], "w")
f = open(sys.argv[1], "a")
try:
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as e:
    # Only the standard nonblocking-contention errnos mean "someone else
    # holds it" -- anything else (ENOLCK: kernel lock table full, a
    # filesystem/mount that does not support locking, ...) is a genuine,
    # persistent failure of the locking primitive itself, not contention,
    # and must not tell an operator to just retry.
    if e.errno in (errno.EAGAIN, errno.EACCES):
        out.write("LOCKED\n")
    else:
        out.write("ERROR:%s\n" % (e,))
    out.close()
    sys.exit(1)
out.write("OK\n")
out.close()
sys.stdin.read()  # block until the parent closes fd 9 (release)
' "$lock_file" "$out_fifo" <"$in_fifo" &
    pid=$!

    # A fixed fd number is required here (bash 3.2 has no dynamic `{fd}`
    # allocation); this function runs at most once per process lifetime
    # (guarded by the caller), so fd 9 can't collide with another live
    # lease in this same process.
    if ! exec 9>"$in_fifo"; then
        exec 7>&- || true
        rm -rf "$tmp_dir"
        kill "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="could not open the lease keep-alive FIFO"
        return 1
    fi

    # The status read's own timeout defaults to 10s, but
    # _wait_for_versioned_slot_lease (via bash's dynamic scoping of `local`
    # across callees) caps it to whatever of its own wall-clock budget
    # actually remains -- otherwise this blocking read alone could consume
    # up to 10s beyond a much shorter caller-configured deadline.
    local read_timeout="${_VERSIONED_SLOT_LEASE_PY_READ_TIMEOUT:-10}"
    case "$read_timeout" in (*[!0-9]*|'') read_timeout=10 ;; esac
    if ! IFS= read -r -t "$read_timeout" -u 7 line; then
        line=""
    fi
    exec 7>&- || true
    rm -rf "$tmp_dir"

    if [[ "$line" == "OK" ]]; then
        _VERSIONED_SLOT_LEASE_PY_PID="$pid"
        _VERSIONED_SLOT_LEASE_PY_STDIN_FD=9
        return 0
    fi
    exec 9>&- || true
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    if [[ "$line" == "LOCKED" ]]; then
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="contention"
    elif [[ "$line" == ERROR:* ]]; then
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="${line#ERROR:}"
    else
        _VERSIONED_SLOT_LEASE_FAILURE_REASON="the lease helper did not respond (timed out or failed to start)"
    fi
    return 1
}

_acquire_versioned_slot_lease() {
    # Acquire an exclusive lock for building THIS version's slot, held for
    # the remainder of this process's lifetime. A slot-clean liveness check
    # alone is check-then-act: two concurrent installer invocations could
    # both observe a clean slot (neither has started its external build
    # yet) and then both build into it -- this lease is what actually
    # serializes them (#5439). Returns 0 if acquired (or a no-op in legacy
    # mode); 1 if another live process already holds it, or the lease
    # machinery itself is unusable.
    #
    # The mkdir-based gate (_acquire_versioned_slot_lease_mkdir_fallback) is
    # ALWAYS the first and authoritative acquisition, regardless of
    # flock/python availability: two concurrent processes can have
    # DIFFERENT visibility of those (e.g. the full launcher's PATH vs. the
    # plugin's own first-use binstub's restricted PATH), so a tier picked
    # per-process rather than one shared gate would let each side acquire a
    # different, non-communicating lock and both build the same slot.
    # `flock` (or, lacking that, a resident Python fcntl.flock helper) is
    # layered ON TOP of the already-held gate purely as an optional
    # crash-safety strengthening -- a kernel-held lock is released by the
    # OS the instant ITS holder exits/crashes, giving a later contender
    # faster, more certain proof that a reported holder is really gone than
    # the gate's own pid-liveness heuristic alone. Failing to strengthen is
    # NOT itself a failure: the gate alone is already sufficient mutual
    # exclusion. `_VERSIONED_SLOT_LEASE_FAILURE_REASON` distinguishes
    # genuine contention from a persistent lease-machinery failure for the
    # caller's error message. Idempotent: a second call while already held
    # is a no-op success.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    [[ -n "$_VERSIONED_SLOT_LEASE_MKDIR_DIR" ]] && return 0
    _VERSIONED_SLOT_LEASE_FAILURE_REASON=""
    local lease_path
    lease_path="$(_versioned_slot_lease_path)"

    if ! _acquire_versioned_slot_lease_mkdir_fallback "$lease_path"; then
        return 1
    fi

    if command -v flock >/dev/null 2>&1; then
        # A literal fd number is required here (not the dynamic `{fd}`
        # allocation syntax, bash 4.1+): this function runs at most once
        # per process lifetime (guarded above), so fd 8 can't collide with
        # another live lease in this same process. The bare `exec 8>...`
        # MUST be wrapped in a `{ ...; }` group before attaching its own
        # `2>/dev/null`: a bare exec with no command makes EVERY listed
        # redirection permanent for the rest of this shell (the exact
        # footgun documented in bin/agent-worktrees) -- attaching
        # `2>/dev/null` directly to it would silently null ALL subsequent
        # stderr for the rest of the install, not just this exec's own
        # failure message. The group scopes the stderr suppression to
        # just the exec's own potential error while still leaving fd 8
        # itself open in the current shell (groups run in-place, not a
        # subshell).
        if { exec 8>"$lease_path"; } 2>/dev/null; then
            if flock -n 8 2>/dev/null; then
                _VERSIONED_SLOT_LEASE_FD=8
            else
                # flock explicitly REFUSED: hard kernel evidence of a live
                # writer, not a benign "couldn't strengthen". A surviving
                # CHILD of a crashed original holder (e.g. a `uv`/package-
                # install process that inherited this fd) can still hold
                # the kernel lock even after our mkdir gate reclaim
                # succeeded -- the gate's pid-liveness check only tracks
                # the ORIGINAL holder's own pid, never any children it may
                # have spawned. Silently proceeding here would build into
                # a slot that process is still actively using. Release the
                # gate we just took and fail closed rather than silently
                # tolerating this the way a mere machinery failure is
                # tolerated below.
                exec 8>&- || true
                _release_versioned_slot_lease_mkdir_fallback
                _VERSIONED_SLOT_LEASE_FAILURE_REASON="contention"
                return 1
            fi
        fi
        # The fd-open itself failing (couldn't even attempt flock) is
        # tolerated -- the universal gate alone is already sufficient.
    else
        _acquire_versioned_slot_lease_python_fallback "$lease_path" >/dev/null 2>&1
        local fallback_rc=$?
        if [[ "$fallback_rc" -eq 1 && "$_VERSIONED_SLOT_LEASE_FAILURE_REASON" == "contention" ]]; then
            # Same hard-evidence case as the primary flock path above,
            # reached via the no-flock resident-helper fallback instead.
            _release_versioned_slot_lease_mkdir_fallback
            return 1
        fi
        # Any OTHER fallback outcome (rc 2 no bootstrap python, or a
        # machinery failure such as "couldn't create the FIFOs") is
        # tolerated the same way a flock open failure is above -- the
        # universal gate alone remains sufficient.
        _VERSIONED_SLOT_LEASE_FAILURE_REASON=""
    fi
    return 0
}

_release_versioned_slot_lease() {
    # Safe to call unconditionally (no-op) when no lease was acquired -- e.g.
    # _test_slot_already_complete skipped the build entirely this run.
    # Release order matters: the strengthening layer (flock fd / python
    # helper) first, the universal mkdir gate LAST, so the gate stays held
    # for the entire time this process could still be building -- never a
    # window where the gate is gone but a strengthening layer still is (or
    # vice versa in a way that matters).
    if [[ -n "$_VERSIONED_SLOT_LEASE_FD" ]]; then
        exec 8>&- || true
        _VERSIONED_SLOT_LEASE_FD=""
    fi
    if [[ -n "$_VERSIONED_SLOT_LEASE_PY_PID" ]]; then
        # Closing bash's held write-end of the helper's stdin pipe is the
        # release: the helper sees EOF on its blocking stdin.read(), exits,
        # and the kernel releases its fcntl.flock automatically -- exactly
        # like closing the `flock` fd does on the primary path above.
        if [[ -n "$_VERSIONED_SLOT_LEASE_PY_STDIN_FD" ]]; then
            eval "exec ${_VERSIONED_SLOT_LEASE_PY_STDIN_FD}>&-" 2>/dev/null || true
            _VERSIONED_SLOT_LEASE_PY_STDIN_FD=""
        fi
        wait "$_VERSIONED_SLOT_LEASE_PY_PID" 2>/dev/null || true
        _VERSIONED_SLOT_LEASE_PY_PID=""
    fi
    # The universal gate is released LAST (see the ordering note above).
    _release_versioned_slot_lease_mkdir_fallback
}

_wait_for_versioned_slot_lease() {
    # Bounded join for genuine lease contention (phase-3-runtime-admission,
    # #5472/#5788): polls for the lease on a real wall-clock deadline
    # (AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC) instead of refusing on the
    # first contention observation, so a concurrent first build that
    # finishes within the budget is picked up automatically rather than
    # requiring an operator (or an unattended resumed launch) to re-run
    # manually. The caller's OWN post-acquisition
    # _test_slot_already_complete re-check (already required by #5439) is
    # what lets a finished winner be reused here rather than raced. Only
    # genuine contention is retried -- any OTHER _acquire_versioned_slot_lease
    # failure (lease machinery itself unusable) returns immediately, since
    # waiting out a persistent, non-transient failure would just convert a
    # fast, actionable error into a slow, identical one. Returns 0 iff the
    # lease was ultimately acquired.
    local wait_seconds="${AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC:-180}"
    local poll_seconds="${AGENT_WORKTREES_SLOT_LEASE_POLL_SEC:-1}"
    case "$wait_seconds" in (*[!0-9]*|'') wait_seconds=180 ;; esac
    case "$poll_seconds" in (*[!0-9]*|'') poll_seconds=1 ;; esac
    # Reject (fall back to the default) a value whose sheer DIGIT COUNT
    # risks silent wraparound once it enters arithmetic expansion below --
    # digit-only validation alone does not make that conversion safe (an
    # astronomically oversized operator typo would otherwise still "parse"
    # but wrap into an arbitrary, possibly-small or negative result,
    # defeating the bounded-wait guarantee this function exists to provide).
    case "$wait_seconds" in (??????????*) wait_seconds=180 ;; esac
    case "$poll_seconds" in (??????????*) poll_seconds=1 ;; esac
    # Force base-10 interpretation: digit-only validation above still
    # accepts a zero-padded value (e.g. "08"), which bash's arithmetic
    # context and `[[ -gt ]]` would otherwise read as octal and abort on
    # (08/09 are not valid octal digits).
    wait_seconds=$((10#$wait_seconds))
    poll_seconds=$((10#$poll_seconds))
    [[ "$poll_seconds" -gt 0 ]] || poll_seconds=1
    # A clamp independent of digit count: even a 9-digit value that
    # survives both checks above without wrapping is still an implausible
    # wait and worth capping at something sane (1 year) rather than
    # trusting it outright.
    if [[ "$wait_seconds" -gt 31536000 ]]; then wait_seconds=31536000; fi
    [[ "$wait_seconds" -ge 0 ]] || return 1

    local start_epoch now_epoch elapsed remaining attempted=0
    start_epoch="$(date +%s)"
    while :; do
        now_epoch="$(date +%s)"
        elapsed=$((now_epoch - start_epoch))
        remaining=$((wait_seconds - elapsed))
        # A zero (or already-elapsed) budget still gets exactly ONE
        # attempt -- "wait up to 0 seconds" means "don't wait on
        # contention", never "don't even try the lease at all".
        if [[ "$attempted" -eq 1 && "$remaining" -le 0 ]]; then
            return 1
        fi
        local read_timeout="$remaining"
        if [[ "$read_timeout" -lt 1 ]]; then read_timeout=1; fi
        if [[ "$read_timeout" -gt 10 ]]; then read_timeout=10; fi
        # Every _acquire_versioned_slot_lease call below forces TWO
        # dynamically-scoped locals (visible to the mkdir fallback and the
        # no-flock Python fallback via bash's dynamic scoping of `local`
        # across callees): the mkdir fallback's own default retry loop is
        # up to ~10 nested one-second sleeps, and the no-flock fallback's
        # status read blocks up to 10 seconds on its own -- either would
        # otherwise let a single attempt silently blow straight through a
        # short caller-configured budget (e.g.
        # AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC=2) before this function's own
        # deadline check ever runs again. Collapsing each attempt (and
        # bounding the helper's own internal wait) to the remaining budget
        # keeps the caller's wall-clock deadline authoritative end to end.
        local _VERSIONED_SLOT_LEASE_MKDIR_SINGLE_ATTEMPT=1
        local _VERSIONED_SLOT_LEASE_PY_READ_TIMEOUT="$read_timeout"
        attempted=1
        if _acquire_versioned_slot_lease; then return 0; fi
        [[ "$_VERSIONED_SLOT_LEASE_FAILURE_REASON" == "contention" ]] || return 1

        # Re-measure: the attempt above may itself have consumed real
        # time (e.g. the no-flock fallback's bounded status read).
        now_epoch="$(date +%s)"
        elapsed=$((now_epoch - start_epoch))
        remaining=$((wait_seconds - elapsed))
        if [[ "$remaining" -le 0 ]]; then
            return 1
        fi
        # Cap this poll's sleep to whatever budget remains, so the final
        # iteration can never itself overshoot the configured deadline.
        local sleep_for="$poll_seconds"
        if [[ "$sleep_for" -gt "$remaining" ]]; then
            sleep_for="$remaining"
        fi
        sleep "$sleep_for"
    done
}

_versioned_slot_clean() {
    _assert_source_runtime || return 1
    [[ "$VERSIONED_RUNTIME" == 1 ]] || {
        printf '%s\n' 'Construction requires a versioned runtime candidate' >&2; return 1;
    }
    local vr="$SCRIPT_DIR/versioned_runtime.py" py helpers
    py="$(_bootstrap_python)" || return 1
    [[ -n "$py" ]] || return 1
    if ! declare -F _runtime_construction_begin >/dev/null; then
        helpers="$("$py" -I "$vr" --root "$INSTALL_DIR" construction-shell --shell sh)" || return 1
        eval "$helpers"
    fi
    _runtime_construction_begin "$py" "$vr" "$INSTALL_DIR" "$SRC_VERSION" \
        "$(_payload_hash)" "$(basename "$LINK_DIR")" || return 1
    _assert_source_runtime
}

_versioned_mark_complete() {
    _assert_source_runtime || return 1
    local actual_hash
    actual_hash="$(_payload_hash)" || return 1
    if [[ -z "$actual_hash" ]]; then
        err "Runtime input fingerprint unavailable -- refusing completion publication"
        return 1
    fi
    if [[ -n "${1:-}" && "$1" != "$actual_hash" ]]; then
        printf '%s\n' 'Payload changed during construction; completion refused' >&2
        return 1
    fi
    _runtime_construction_complete "$actual_hash"
}

_test_slot_already_complete() {
    # "Create forward, never touch an already-activated slot" gate (#2174): an
    # already-completed slot whose content hash still matches the current
    # payload must be a true no-op -- deploy_venv/deploy_package must never
    # reinstall into it. Without this, `update` unconditionally reinstalled
    # into VENV_DIR on every invocation, including the CURRENTLY ACTIVE, live
    # slot (current-version / last-known-good already point at it, and a
    # long-lived process such as the status-monitor daemon may be running out
    # of it) -- an in-place reinstall then collides with any file the running
    # interpreter holds open. Returns 0 (true) only when the exact target
    # version's slot is present, healthy (has a valid completion marker), and
    # its recorded payload hash matches the CURRENT source tree -- i.e.
    # nothing to do. No-op (1/false, forcing the normal build path) in legacy
    # mode or when the bootstrap python / versioned_runtime.py helper is
    # unavailable, so a missing prerequisite never silently skips a real
    # build.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 1
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py
    py="$(_bootstrap_python)" || return 1
    [[ -n "$py" ]] || return 1
    local ph
    ph="$(_payload_hash)" || return 1
    [[ -n "$ph" ]] || return 1
    "$py" "$vr" --root "$INSTALL_DIR" --link-name "$(basename "$LINK_DIR")" is-complete "$SRC_VERSION" --expect-hash "$ph" >/dev/null 2>&1
}

# === install-contract:v4 source-kind -- keep byte-identical across plugins ===
# A runtime footprint's source is inferred from where the installer runs.
# Vendored under the Copilot CLI installed-plugins dir => marketplace;
# anything else (a git checkout) => local. #935: when the installer self-staged
# out of the marketplace payload, its live path is a throwaway stage dir, so
# infer the kind from the ORIGINAL payload path the self-stage prologue recorded
# in COPILOT_PLUGIN_STAGED_FROM (else the current path).
_source_kind() {
    case "$(printf '%s' "${COPILOT_PLUGIN_STAGED_FROM:-$1}" | tr '\\' '/')" in
        */.copilot/installed-plugins/*) printf 'marketplace' ;;
        *) printf 'local' ;;
    esac
}
# === end install-contract:v4 source-kind ===

# ── Machine detection ────────────────────────────────────────────────────

resolve_machine() {
    if [[ -n "$MACHINE" ]]; then
        echo "$MACHINE"
        return
    fi
    local hn
    hn="$(hostname | tr '[:upper:]' '[:lower:]')"
    # Use lowercase hostname as-is. If hostname differs from the desired
    # machine key, set MACHINE explicitly before running the installer.
    echo "$hn"
}

detect_platform() {
    # Match machine_transport's execution-root classification, not a shared host kernel.
    if [[ -f /.dockerenv || -f /run/.containerenv ]] ||
        grep -Eq '/docker|/kubepods|containerd|/lxc|libpod' /proc/1/cgroup 2>/dev/null; then
        echo "linux"
    elif uname -r 2>/dev/null | grep -qi microsoft ||
        grep -qi microsoft /proc/version 2>/dev/null; then
        echo "wsl"
    else
        echo "linux"
    fi
}

# ── Projects registry ────────────────────────────────────────────────────

PROJECTS_YAML="$INSTALL_DIR/projects.yaml"

register_project() {
    # Thin wrapper: the projects.yaml write lives in ONE place -- the Python
    # `register-project-entry` subcommand (installer.register_project). Both
    # platform installers call it rather than reimplementing the registry logic.
    # Must be called after deploy_venv (requires the installed package).
    if [[ ! -x "$VENV_PYTHON" ]]; then
        skipped "Projects registry: venv not ready"
        return
    fi

    local platform
    platform="$(detect_platform)"
    # Positional project name (NOT --project: main() pre-pops a global
    # --project flag before argparse reaches this subcommand).
    local -a args=("$PROJECT_NAME")
    [[ -n "$REPO_DIR" ]] && args+=(--repo-dir "$REPO_DIR")
    if [[ "$platform" == "wsl" || "$platform" == "linux" ]]; then
        args+=(--wsl-state adopted)
        [[ -n "${WSL_DISTRO_NAME:-}" ]] && args+=(--wsl-distro "$WSL_DISTRO_NAME")
        [[ -n "$REPO_DIR" ]] && args+=(--wsl-path "$REPO_DIR")
    fi
    AGENT_WORKTREES_PAYLOAD_ROOT="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" \
        PYTHONPATH= "$VENV_PYTHON" -m agent_worktrees \
        register-project-entry "${args[@]}"
}

# ── Helpers ──────────────────────────────────────────────────────────────

deploy_package() {
    _assert_source_runtime || return 1
    if [[ ! -f "$PLUGIN_DIR/pyproject.toml" ]]; then
        err "Plugin source not found: $PLUGIN_DIR"
        return 1
    fi
    if [[ ! -x "$VENV_PYTHON" ]]; then
        err "Venv Python missing -- create the venv first"
        return 1
    fi

    # Purge stale in-tree build artifacts before building. A setuptools build
    # writes ``build/lib/...`` (and ``*.egg-info``) into the source tree; on the
    # NEXT deploy an isolated build still copies the *whole* source dir --
    # including that stale ``build/lib`` -- and setuptools repackages the OLD
    # code from it instead of the fresh ``src/`` tree. Symptom: the venv reports
    # the new version yet imports old code (a version/code mismatch). Removing
    # these forces a clean rebuild from ``src/`` on every deploy. Covers the
    # plugin and its vendored libs.
    local _art
    for _art in \
        "$PLUGIN_DIR/build" \
        "$PLUGIN_DIR"/src/*.egg-info \
        "$PLUGIN_DIR"/libs/*/build \
        "$PLUGIN_DIR"/libs/*/src/*.egg-info; do
        [[ -e "$_art" ]] && rm -rf "$_art"
    done

    # Vendored config-schema-migration lib (agent-config-migrate / module
    # config_migrate). Install it first so the package's dependency is satisfied
    # from the local path on every deploy (install and update). It lives inside
    # the plugin folder, so the path is identical in the git-checkout and
    # marketplace layouts.
    local cfg_migrate_dir="$PLUGIN_DIR/libs/config-migrate"
    if [[ -f "$cfg_migrate_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-config-migrate \
                "$cfg_migrate_dir" --quiet; then
            err "config-migrate library install failed"
            return 1
        fi
    fi

    # Vendored plugin-resolution lib (agent-plugin-resolve / module
    # plugin_resolve). Install it first so the package's dependency is satisfied
    # from the local path (mirrors config-migrate above).
    local plugin_resolve_dir="$PLUGIN_DIR/libs/plugin-resolve"
    if [[ -f "$plugin_resolve_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-plugin-resolve \
                "$plugin_resolve_dir" --quiet; then
            err "plugin-resolve library install failed"
            return 1
        fi
    fi

    # Vendored zero-downtime cutover lib (agent-zdd / module zdd). Install it
    # before the main package so the bare `python -m pip` fallback path on
    # Windows (which ignores `[tool.uv.sources]`) never tries to resolve this
    # unpublished dependency from the package index.
    local zdd_dir="$PLUGIN_DIR/libs/zdd"
    if [[ -f "$zdd_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-zdd \
                "$zdd_dir" --quiet; then
            err "zdd library install failed"
            return 1
        fi
    fi

    # Vendored remote-login-shell lib (agent-remote-login-shell / module
    # remote_login_shell, copilot-extensions#5207). Same materialized-release
    # guard as zdd above.
    local remote_login_shell_dir="$PLUGIN_DIR/libs/remote-login-shell"
    if [[ ! -f "$remote_login_shell_dir/pyproject.toml" ]]; then
        remote_login_shell_dir="$(cd "$PLUGIN_DIR/../.." && pwd)/libs/remote-login-shell"
    fi
    if [[ -f "$remote_login_shell_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-remote-login-shell \
                "$remote_login_shell_dir" --quiet; then
            err "remote-login-shell library install failed"
            return 1
        fi
    fi

    # Vendored machine-transport lib (agent-machine-transport / module
    # machine_transport); local release payload or canonical dev source.
    # Installed after remote-login-shell since machine-transport itself
    # depends on remote-login-shell.
    local machine_transport_dir="$PLUGIN_DIR/libs/machine-transport"
    if [[ ! -f "$machine_transport_dir/pyproject.toml" ]]; then
        machine_transport_dir="$(cd "$PLUGIN_DIR/../.." && pwd)/libs/machine-transport"
    fi
    if [[ -f "$machine_transport_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-machine-transport \
                "$machine_transport_dir" --quiet; then
            err "machine-transport library install failed"
            return 1
        fi
    fi

    # Vendored update-telemetry lib (agent-update-telemetry / module
    # update_telemetry). Same materialized-release guard as machine-transport
    # above; stdlib-only, so it has no ordering constraint of its own.
    local update_telemetry_dir="$PLUGIN_DIR/libs/update-telemetry"
    if [[ -f "$update_telemetry_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-update-telemetry \
                "$update_telemetry_dir" --quiet; then
            err "update-telemetry library install failed"
            return 1
        fi
    fi

    # Vendored process-telemetry lib (agent-process-telemetry / module
    # process_telemetry). Optional consumer-telemetry command route; inert
    # without its local admission file. Same materialized-release guard.
    local process_telemetry_dir="$PLUGIN_DIR/libs/process-telemetry"
    if [[ -f "$process_telemetry_dir/pyproject.toml" ]]; then
        if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-process-telemetry \
                "$process_telemetry_dir" --quiet; then
            err "process-telemetry library install failed"
            return 1
        fi
    fi

    # Shared PR filter semantics must resolve locally, never from an index.
    local pr_filters_dir="$PLUGIN_DIR/libs/pr-filters"
    if [[ ! -f "$pr_filters_dir/pyproject.toml" ]]; then
        pr_filters_dir="$(cd "$PLUGIN_DIR/../.." && pwd)/libs/pr-filters"
    fi
    if [[ ! -f "$pr_filters_dir/pyproject.toml" ]]; then
        err "Required pr-filters library source is unavailable"
        return 1
    fi
    if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-pr-filters \
            "$pr_filters_dir" --quiet; then
        err "pr-filters library install failed"
        return 1
    fi

    if ! "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --reinstall-package agent-worktrees "$PLUGIN_DIR" --quiet; then
        err "Package install failed"
        return 1
    fi

    # Retire the legacy file-copy dir FIRST so a stale PYTHONPATH=.../lib cannot
    # make the probe resolve to the old copy (or shadow it at runtime).
    rm -rf "$LIB_DIR"

    # Stamp build info into the installed copy (PYTHONPATH cleared for the probe).
    local pkg_dir
    pkg_dir="$(PYTHONPATH= "$VENV_PYTHON" -c 'import agent_worktrees, os; print(os.path.dirname(agent_worktrees.__file__))' 2>/dev/null || true)"
    if [[ -n "$pkg_dir" ]]; then
        local _repo_root _commit _branch _ts _src_norm _ver
        _repo_root="$(cd "$PLUGIN_DIR/../.." && pwd)"
        _commit="$(git -C "$_repo_root" rev-parse HEAD 2>/dev/null || echo unknown)"
        _branch="$(git -C "$_repo_root" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        _ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        _src_norm="$(echo "$PLUGIN_DIR" | tr '\\' '/')"
        _ver="$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "$PLUGIN_DIR/pyproject.toml" 2>/dev/null || echo 0.0.0)"
        if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _ver="$SRC_VERSION"
            _commit="$("$VENV_PYTHON" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_source"]["source_commit"])' "$SOURCE_RUNTIME_IDENTITY")" || return 1
            _branch="source"
        fi
        cat > "$pkg_dir/_build_info.py" <<PYEOF
"""Build provenance -- auto-generated at deploy time. Do not edit."""

from __future__ import annotations

BUILD_INFO: dict[str, str] = {
    "version": "$_ver",
    "commit": "$_commit",
    "branch": "$_branch",
    "build_timestamp": "$_ts",
    "source": "$_src_norm",
}
PYEOF
    else
        warn "Could not locate installed agent_worktrees -- build info not stamped"
    fi

    _assert_source_runtime || return 1
    ok "Package installed into venv"
}

deploy_venv() {
    # Create venv via uv (--allow-existing handles re-install). Deps come from
    # pyproject at package install time -- no ad-hoc pyyaml here.
    if ! _wait_for_versioned_slot_lease; then
        # Another live process still holds the exclusive build lease for
        # this exact version after the caller's full bounded wait
        # (AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC, default 180s) -- we do not
        # race it. _VERSIONED_SLOT_LEASE_FAILURE_REASON distinguishes
        # genuine, still-unresolved contention from any OTHER failure of
        # the authoritative universal mkdir gate (could not create the
        # lease lock directory, ...) -- never attribute the latter to
        # "another process". (The optional flock/fcntl strengthening
        # layers tolerate their own failures and never surface here.)
        if [[ -n "$_VERSIONED_SLOT_LEASE_FAILURE_REASON" && "$_VERSIONED_SLOT_LEASE_FAILURE_REASON" != "contention" ]]; then
            err "Could not acquire the build lease for runtime slot ($SRC_VERSION): $_VERSIONED_SLOT_LEASE_FAILURE_REASON"
        else
            err "Another process is still building this runtime slot ($SRC_VERSION) after waiting -- refusing to race it. Re-run update once the other build finishes, or raise AGENT_WORKTREES_SLOT_LEASE_WAIT_SEC if builds routinely take longer."
        fi
        return 1
    fi
    _versioned_slot_clean || return 1
    [[ "$_RUNTIME_CONSTRUCTION_REUSE" == 1 ]] && return 2

    # Re-check completeness NOW, under the just-acquired lease: a concurrent
    # process may have already finished building AND activating this exact
    # slot while we were waiting for the lease (#5439) -- the pre-lease
    # check every caller already does is a check-then-act gap on its own.
    # Without this re-check we'd still act on our stale "incomplete, must
    # build" observation and overwrite a slot that may already be the
    # published, possibly-running one. Returns 2 (distinct from the 0
    # success / 1 failure a caller already branches on) so a caller can
    # skip `deploy_package` too -- there is genuinely nothing left to do.
    if _test_slot_already_complete; then
        return 2
    fi
    if [[ "$VERSIONED_RUNTIME" == 1 && "$SRC_VERSION" != dev &&
          ( -e "$VENV_DIR/.install-complete.json" ||
            -e "$VENV_DIR/.install-complete.failed.json" ) ]]; then
        err "Completed runtime slot $SRC_VERSION cannot be rebuilt in place. Publish a new version or use the owned dev-slot workflow; repair requires a distinct healthy generation."
        return 1
    fi
    local slot_clean=0
    _versioned_slot_clean && slot_clean=1
    if [[ "$slot_clean" -ne 1 ]]; then
        # "Still in use" is typically a transient file-handle race (a just-
        # exited process hasn't released the slot yet) -- retry briefly
        # before giving up.
        local _i
        for _i in 1 2 3; do
            sleep 0.75
            _versioned_slot_clean && { slot_clean=1; break; }
        done
    fi
    if [[ "$slot_clean" -ne 1 ]]; then
        # A still-dirty slot after retries means another process may
        # genuinely own (or still be building into) $VENV_DIR right now.
        # Building into it here races that writer and risks a corrupted,
        # partially-overlapping venv -- fail instead of racing it, leaving
        # the previously-installed, working version in place (#5416).
        err "Runtime slot still in use after retries -- refusing to build into a possibly-contended slot: $VENV_DIR. Re-run update once the prior process has exited."
        return 1
    fi
    if ! uv venv "$VENV_DIR" --python 3.12 --allow-existing 2>/dev/null; then
        if ! uv venv "$VENV_DIR" --allow-existing 2>/dev/null; then
            err "Failed to create venv at $VENV_DIR"
            return 1
        fi
    fi
    ok "Venv created at $VENV_DIR"
}

_deploy_venv_and_package() {
    # Shared by every call site that builds+installs the runtime. The
    # completeness check happens EXACTLY ONCE, inside `deploy_venv` itself,
    # under the lease it just acquired (#5439): a concurrent process
    # could finish building AND activating this exact slot in the window
    # between an outer, pre-lease check and actually acquiring the lease,
    # so a check made before the lease can never be authoritative on its
    # own -- it must be re-verified (or, as here, verified for the only
    # time) under the lease's protection. There is deliberately no second,
    # OUTER pre-check as a "fast path": `_test_slot_already_complete`
    # hashes the full payload tree, which is NOT cheap enough to pay
    # twice on every call (confirmed directly: real-world runs under
    # ~15s for this payload) -- paying it exactly once, protected, is
    # simultaneously correct and no slower than before.
    #
    # `deploy_venv` as a bare command would trip `set -e` on ANY nonzero
    # return (rc 1 failure, or the intentional rc-2 "already complete"
    # signal) and exit the whole installer BEFORE `rc=$?` next line ever
    # ran -- a bare simple command's exit status is exactly what errexit
    # watches, regardless of what follows it. `deploy_venv && rc=0 ||
    # rc=$?` is itself a compound (`&&`/`||`) command, which is exempt.
    local rc
    deploy_venv && rc=0 || rc=$?
    if [[ "$rc" -eq 2 ]]; then
        skipped "Slot $SRC_VERSION already complete and unchanged -- skipping venv/package (re)install"
        return 0
    fi
    [[ "$rc" -eq 0 ]] || exit 1
    deploy_package || exit 1
}

# --- self-provisioning helpers (runtime-self-provisioning pattern) -----------
# These let the LIGHTWEIGHT, agent-bootstrappable half of agent-worktrees (the
# in-worktree tools -- worktree/branch/change/session mgmt, esp. PR ops) come up
# standalone in a confined host (Copilot app / cloud agent) where the full
# launcher install never ran. The session-launcher half is out of scope here (it
#   relocates to the Worktree Manager -- see the installer-configurator effort Phase 6).

# Vendor a standalone uv into the runtime tool dir when uv is absent (pristine or
# governed box) instead of dead-ending; add it to PATH for this run.
_ensure_uv() {
    command -v uv >/dev/null 2>&1 && return 0
    local tooldir="$INSTALL_DIR/tool"
    if [[ -x "$tooldir/uv" ]]; then export PATH="$tooldir:$PATH"; return 0; fi
    changed "uv not found -- vendoring a standalone uv into $tooldir"
    mkdir -p "$tooldir"
    local url="https://astral.sh/uv/install.sh" script="$tooldir/uv-install.sh" got=""
    if command -v curl >/dev/null 2>&1; then curl -LsSf "$url" -o "$script" 2>/dev/null && got=1; fi
    if [[ -z "$got" ]] && command -v wget >/dev/null 2>&1; then wget -qO "$script" "$url" 2>/dev/null && got=1; fi
    if [[ -z "$got" ]] && command -v python3 >/dev/null 2>&1; then
        python3 - "$url" "$script" <<'PY' 2>/dev/null && got=1
import sys, urllib.request
urllib.request.urlretrieve(sys.argv[1], sys.argv[2])
PY
    fi
    if [[ -n "$got" && -s "$script" ]]; then
        env UV_INSTALL_DIR="$tooldir" UV_UNMANAGED_INSTALL="$tooldir" INSTALLER_NO_MODIFY_PATH=1 sh "$script" >/dev/null 2>&1 || true
    fi
    [[ -x "$tooldir/bin/uv" && ! -x "$tooldir/uv" ]] && ln -sf "$tooldir/bin/uv" "$tooldir/uv" 2>/dev/null || true
    if [[ -x "$tooldir/uv" ]]; then export PATH="$tooldir:$PATH"; ok "Vendored uv into $tooldir"; return 0; fi
    err "uv is required but not found, and vendoring failed (no reachable uv installer). Install uv, then retry."
    return 1
}

# Mirror pip's configured index to uv on a governed box (public PyPI TLS-blocked):
# uv does not read pip.conf, so derive index-url from pip config / the pip.conf
# files and export it. Preserve uv's own configured index; the pip-derived value
# is only a fallback. No-op where pip has no index (e.g. pristine -- the index
# then arrives via env / the clean-room fixture).
_ensure_uv_index() {
    [[ -n "${UV_INDEX_URL:-}${UV_DEFAULT_INDEX:-}" ]] && return 0
    local uv_config configured
    local -a uv_configs
    if [[ -n "${UV_CONFIG_FILE:-}" ]]; then
        uv_configs=("$UV_CONFIG_FILE")
    else
        uv_configs=("${XDG_CONFIG_HOME:-$HOME/.config}/uv/uv.toml" /etc/uv/uv.toml /etc/xdg/uv/uv.toml)
    fi
    for uv_config in "${uv_configs[@]}"; do
        [[ -n "$uv_config" && -f "$uv_config" ]] || continue
        configured="$(awk '
            /^[[:space:]]*index-url[[:space:]]*=/ { print 1; exit }
            /^[[:space:]]*\[\[index\]\][[:space:]]*(#.*)?$/ { in_index=1; next }
            /^[[:space:]]*\[/ { in_index=0 }
            in_index && /^[[:space:]]*default[[:space:]]*=[[:space:]]*true[[:space:]]*(#.*)?$/ { print 1; exit }
        ' "$uv_config")"
        if [[ "$configured" == "1" ]]; then
            return 0
        fi
    done
    local idx=""
    if command -v pip >/dev/null 2>&1; then idx="$(pip config get global.index-url 2>/dev/null | tr -d '[:space:]' || true)"; fi
    if [[ -z "$idx" ]] && command -v pip3 >/dev/null 2>&1; then idx="$(pip3 config get global.index-url 2>/dev/null | tr -d '[:space:]' || true)"; fi
    if [[ -z "$idx" ]]; then
        local f
        for f in "${PIP_CONFIG_FILE:-}" "$HOME/.config/pip/pip.conf" "$HOME/.pip/pip.conf" /etc/pip.conf /etc/xdg/pip/pip.conf; do
            [[ -n "$f" && -f "$f" ]] || continue
            idx="$(sed -n 's/^[[:space:]]*index-url[[:space:]]*=[[:space:]]*//p' "$f" | head -n1 | tr -d '[:space:]')"
            [[ -n "$idx" ]] && break
        done
    fi
    if [[ -n "$idx" ]]; then export UV_DEFAULT_INDEX="$idx"; changed "uv index derived from pip config (governed-feed bridge)"; fi
}

# Deploy ONLY the primary `agent-worktrees` TOOL binstub (the self-provisioning
# POSIX-sh resolver shim in bin/agent-worktrees + its .cmd/.ps1 parity stubs) into
# ~/.local/bin -- NOT the per-project launcher binstubs (those are a full-install /
# adopt concern). This is what makes the tools callable standalone: the full
# install only deploys this under $HAS_PROJECT, so a runtime-only / confined host
# would otherwise have no `agent-worktrees` on PATH.
_runtime_file_id() {
        [[ ! -L "$1" && -O "$1" ]] || return 1
        stat -c '%d:%i' "$1" 2>/dev/null || stat -f '%d:%i' "$1" 2>/dev/null
}

_runtime_file_state() {
        local before after digest
        [[ ! -L "$1" && -f "$1" && -O "$1" ]] || return 1
        before="$(stat -c '%d:%i:%f:%u:%g:%h:%s:%y' "$1" 2>/dev/null)" ||
            before="$(stat -f '%d:%i:%p:%u:%g:%l:%z:%m' "$1" 2>/dev/null)" || return 1
        if command -v sha256sum >/dev/null 2>&1; then
            digest="$(sha256sum < "$1")" || return 1
        elif command -v shasum >/dev/null 2>&1; then
            digest="$(shasum -a 256 < "$1")" || return 1
        else
            digest="$(openssl dgst -sha256 -r < "$1")" || return 1
        fi
        after="$(stat -c '%d:%i:%f:%u:%g:%h:%s:%y' "$1" 2>/dev/null)" ||
            after="$(stat -f '%d:%i:%p:%u:%g:%l:%z:%m' "$1" 2>/dev/null)" || return 1
        [[ "$before" == "$after" && "${digest%% *}" =~ ^[0-9a-f]{64}$ ]] || return 1
        printf '%s:%s' "$after" "${digest%% *}"
}

_publish_runtime_file() {
            local source="$1" destination="$2" executable="${3:-1}"
            local parent="${2%/*}" name="${2##*/}" tmp directory directory_id created_id planned mode
            if [[ "${ACTION:-}" == publish-runtime-helpers && -n "${RUNTIME_PUBLICATION_COPIES:-}" ]]; then
                case "${OSTYPE:-}" in
                    msys*|cygwin*)
                        source="$(cygpath -m "$source")" || return 1
                        destination="$(cygpath -m "$destination")" || return 1 ;;
                esac
                printf '%s\0%s\0%s\0%s\0' "$source" "$destination" "$executable" 0 >> "$RUNTIME_PUBLICATION_COPIES"
                return $?
            fi
            [[ ! -d "$destination" ]] || {
                err "Runtime file target is a directory: $destination"; return 1;
            }
            directory="$(mktemp -d "$parent/.$name.publication.XXXXXXXX")" || return 1
            directory_id="$(_runtime_file_id "$directory")" || return 1
            tmp="$directory/$name"
            (umask 077; set -C; : > "$tmp") || return 1
            created_id="$(_runtime_file_id "$tmp")" || return 1
            cp "$source" "$tmp" || {
                err "Runtime file staging failed; retained $directory"; return 1;
            }
            if [[ "$executable" == 1 ]]; then
                chmod +x "$tmp" || return 1
            else
                mode="$(stat -c '%a' "$source" 2>/dev/null)" ||
                    mode="$(stat -f '%Lp' "$source" 2>/dev/null)" || return 1
                [[ "$mode" =~ ^[0-7]+$ ]] || return 1
                chmod "$mode" "$tmp" || return 1
            fi
            [[ "$(_runtime_file_id "$tmp")" == "$created_id" &&
               "$(_runtime_file_id "$directory")" == "$directory_id" ]] || return 1
            planned="$(_runtime_file_state "$tmp")" || return 1
            if ! mv -f "$tmp" "$parent/"; then
                err "Runtime file publication failed; retained $directory"; return 1
            fi
            if [[ "$(_runtime_file_state "$destination")" != "$planned" ||
                  -e "$tmp" || -L "$tmp" ]]; then
                err "Runtime file lost its created physical state; retained $directory"
                return 1
            fi
            [[ "$(_runtime_file_id "$directory")" == "$directory_id" ]] || return 1
            rmdir "$directory" || { err "Runtime file staging directory retained: $directory"; return 1; }
}

deploy_tool_binstub() {
    [[ "${PYTHON_RUNTIME_HELPERS_PUBLISHED:-0}" != 1 ]] || return 0
    _assert_source_runtime || return 1
    mkdir -p "$LOCAL_BIN" || return 1
    local stub stub_src
    for stub in update_controller_probe.py installation-context/shell-caller-owned.ps1 installation-context/daemon_instance_runtime.pyz; do
        mkdir -p "$(dirname "$BIN_DIR/$stub")" || return 1
        _publish_runtime_file "$SCRIPT_DIR/$stub" "$BIN_DIR/$stub" || return 1
    done
    for stub in agent-worktrees-update-entry.sh agent-worktrees-update-entry.ps1 agent-worktrees-update-json.awk agent-worktrees agent-worktrees.cmd agent-worktrees.ps1; do
        stub_src="$PLUGIN_DIR/bin/$stub"
        [[ "$stub" != agent-worktrees-update-json.awk ]] || stub_src="$SCRIPT_DIR/installation-context/json-query.awk"
        if [[ -f "$stub_src" ]]; then
            _publish_runtime_file "$stub_src" "$LOCAL_BIN/$stub" || return 1
            ok "Tool binstub: $LOCAL_BIN/$stub"
        fi
    done
}

deploy_runtime_resolvers() {
    _assert_source_runtime || return 1
    # Payload-local shims resolve only through these runtime-owned helpers.
    # Install them in the lean provision path as well as the full wrapper path,
    # using create-as-caller + atomic rename so ownership and mode are correct
    # even when replacing a stale helper.
    mkdir -p "$BIN_DIR" || return 1
    local resolver src
    for resolver in resolve-runtime.ps1 resolve-runtime.sh; do
        src="$SCRIPT_DIR/$resolver"
        if [[ ! -f "$src" ]]; then
            err "Runtime resolver source not found: $src"
            return 1
        fi
    done
    for resolver in resolve-runtime.ps1 resolve-runtime.sh; do
        src="$SCRIPT_DIR/$resolver"
        _publish_runtime_file "$src" "$BIN_DIR/$resolver" || return 1
        ok "Runtime resolver: $resolver"
    done
    if [[ -f "$PLUGIN_DIR/bin/terminal-launch.ps1" ]]; then
        _publish_runtime_file "$PLUGIN_DIR/bin/terminal-launch.ps1" "$BIN_DIR/terminal-launch.ps1" 0 || return 1
        mkdir -p "$INSTALL_DIR/scripts" || return 1
        for dep in daemon_instances.ps1 daemon_instance_runtime.pyz; do
            if [[ -f "$SCRIPT_DIR/$dep" ]]; then
                _publish_runtime_file "$SCRIPT_DIR/$dep" "$INSTALL_DIR/scripts/$dep" 0 || return 1
            fi
        done
        ok "Runtime terminal host: terminal-launch.ps1"
    fi
}

deploy_wrappers() {
    # The interactive mux launch-session/pane-wrapper scripts are no longer
    # deployed here: Phase 3b Sub-slice 2a Step 2 (efforts/active/worktree-
    # manager-control-plane/phase-3b-mux-relocation.md) completed the cutover
    # to the relocated Worktree Manager copy as the one true implementation;
    # agent-worktrees' own cmd_launch resolves that install live (or the
    # direct, non-mux fallback) instead of an in-plugin copy.
    mkdir -p "$BIN_DIR" || return 1

    deploy_runtime_resolvers || return 1

    # Deploy hook scripts, including the consolidated pre/post client and its fallback modules.
    for script in hook_resident_selection.py resident-handover.ps1 resident-handover.sh versioned_runtime.py versioned_runtime_leases.py versioned_runtime_construction.py versioned_runtime_source.py versioned_runtime_readiness.py versioned_runtime_publication.py killswitch_mutation.py session-conduct.ps1 session-conduct.sh session-machine.ps1 session-machine.sh bootstrap-killswitch-json-query.awk bootstrap-killswitch-uv.sh bootstrap-killswitch-python-version.txt bootstrap-killswitch-guard.ps1 bootstrap-killswitch-guard.sh bootstrap-check.ps1 bootstrap-check.sh project-hooks.ps1 project-hooks.sh register-nudge.ps1 register-nudge.sh register-session.ps1 register-session.sh deregister-session.ps1 deregister-session.sh footprint-paths.ps1 anchor-hygiene-check.ps1 anchor-hygiene-check.sh provision-check.ps1 provision-check.sh statelessness_guard.py guarded_anchor_map.py cross_repo_guard.py posix_heredoc_parser.py anchor_shell_parser.py anchor_registry.py anchor_write_guard.py pr_supersede_guard.py registry_root.py nudge_status.py bind_nudge.py hook_runtime.py hook_process_identity.py hook_pre_relevance.py hook_pre_policy.py hook_policy_process.py hook_lifecycle_runtime.py hook_native_tool.py hook_telemetry.py native_source_context.py pretool_killswitch.py hook_client.py path_first_guidance.py session_catalog_consolidator.py session_dynamic_guidance.py managed_session.py tool_call_forms.py managed-session.ps1 managed-session.sh execution_platform.py managed_project_identity.py remote_identity.py hook-read-policy.json versioned_runtime_native.ps1 pre-tool-hook.ps1 post-tool-hook.ps1 hook-facts.ps1 terminal_probe.py bind-nudge.sh bind-nudge.ps1; do
        local script_src="$SCRIPT_DIR/$script"
        if [[ "$script" == native_source_context.py ]]; then
            script_src="$PLUGIN_DIR/src/agent_worktrees/$script"
        fi
        if [[ -f "$script_src" ]]; then
            _publish_runtime_file "$script_src" "$BIN_DIR/$script" || return 1
            ok "Hook: $script"
        fi
    done

    # Deploy the session-conduct data fragments (scripts/conduct/*.md) that the
    # session-conduct sessionStart hook emits as additionalContext, cwd-gated.
    # Replaces the per-project *.instructions.md deploy for these generic
    # fragments (dotfiles#1053 / effort instructions-to-hooks).
    if [[ -d "$SCRIPT_DIR/conduct" ]]; then
        mkdir -p "$BIN_DIR/conduct" || return 1
        for frag in "$SCRIPT_DIR/conduct"/*.md; do
            [[ -f "$frag" ]] || continue
            _publish_runtime_file "$frag" "$BIN_DIR/conduct/$(basename "$frag")" 0 || return 1
            ok "Conduct: $(basename "$frag")"
        done
    fi

    # Deploy normalized setup and optional machine-settings reconciliation.
    # Mirrors installer.py deploy_wrappers().
    mkdir -p "$INSTALL_DIR/scripts" || return 1
    for setup in \
        default-setup.ps1 \
        native-seed-boundary.ps1 \
        native-seed-process.ps1 \
        native-seed-process.cs \
        native-seed-reply.sh \
        native-seed-boundary.sh \
        native-seed-setup.sh \
        default-setup.sh \
        launch-command.ps1 \
        launch-command.sh \
        reconcile-machine-settings.ps1 \
        reconcile-machine-settings.sh; do
        local setup_src="$SCRIPT_DIR/$setup"
        if [[ -f "$setup_src" ]]; then
            _publish_runtime_file "$setup_src" "$INSTALL_DIR/scripts/$setup" || return 1
            ok "Session script: $setup"
        fi
    done
}

remove_legacy_scripts() {
    local removed=0
    for script in "${LEGACY_SCRIPTS[@]}"; do
        if [[ -f "$BIN_DIR/$script" ]]; then
            rm -f "$BIN_DIR/$script"
            ((removed++)) || true
        fi
    done
    if [[ $removed -gt 0 ]]; then
        changed "Removed $removed legacy script(s) from $BIN_DIR"
    fi
}

remove_legacy_binstubs() {
    # Sweep legacy alias binstubs from both runtime BIN_DIR and user LOCAL_BIN,
    # covering bare (bash), .cmd (Windows) and .ps1 variants.
    local removed=0
    for name in "${LEGACY_BINSTUBS[@]}"; do
        for dir in "$BIN_DIR" "$LOCAL_BIN"; do
            for f in "$dir/$name" "$dir/$name.cmd" "$dir/$name.ps1"; do
                if [[ -f "$f" ]]; then
                    rm -f "$f"
                    ((removed++)) || true
                fi
            done
        done
    done
    if [[ $removed -gt 0 ]]; then
        changed "Removed $removed legacy binstub(s)"
    fi
}

reconcile_binstubs() {
    # Reconcile project binstubs in ~/.local/bin against projects.yaml: deploy
    # for every registered project and remove signature-matched stubs for
    # deregistered ones. Delegates to the Python implementation (single,
    # cross-platform source of truth) so it runs regardless of project context.
    if [[ "${AGENT_WORKTREES_DEFER_LOCAL_INTEGRATION:-}" == "1" ]]; then
        return 0
    fi
    if [[ ! -x "$VENV_PYTHON" ]]; then
        return 0
    fi
    AGENT_WORKTREES_PAYLOAD_ROOT="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" \
        PYTHONUTF8=1 \
        "$VENV_PYTHON" -m agent_worktrees reconcile-binstubs 2>&1 |
        while IFS= read -r line; do echo "  $line"; done || \
        warn "Binstub reconciliation skipped"
}

deploy_binstub() {
    mkdir -p "$LOCAL_BIN"
    # Reserved-name guard (belt-and-suspenders with the PROJECT_NAME resolution
    # above): the project-form is written to $LOCAL_BIN/$PROJECT_NAME, which for
    # the reserved runtime name IS the global shim path. Never overwrite the
    # global `agent-worktrees` command with a self-`--project` project binstub.
    if [[ "$PROJECT_NAME" == "agent-worktrees" ]]; then
        warn "Refusing to deploy project binstub for reserved runtime name 'agent-worktrees' (global command owned by deploy_tool_binstub)"
        return 0
    fi
    # Leave runtime resolution to the installed user-side command.
    local tmp
    tmp="$(mktemp "$LOCAL_BIN/$PROJECT_NAME.XXXXXX")"
    cat > "$tmp" <<'BINSTUB_HEAD'
#!/usr/bin/env bash
# agent-worktrees project binstub
BINSTUB_HEAD
    cat >> "$tmp" <<BINSTUB_BODY
export PYTHONUTF8=1
export AGENT_WORKTREES_LAUNCH_ID="$PROJECT_NAME-\$\$-\$RANDOM-\$(date +%s)"
exec "$LOCAL_BIN/agent-worktrees" --project "$PROJECT_NAME" "\$@"
BINSTUB_BODY
    chmod +x "$tmp"
    mv -f "$tmp" "$LOCAL_BIN/$PROJECT_NAME"
    ok "Binstub: $LOCAL_BIN/$PROJECT_NAME"

    # The `agent-worktrees` tool binstub is deployed unconditionally by
    # deploy_tool_binstub in the install/update actions (project or not), so it
    # is not re-deployed here.
}

deploy_global_config() {
    # Scaffold the global machine-wide config (~/.agent-worktrees/config.yaml),
    # the user-owned base tier. Created once when missing, then NEVER
    # overwritten -- not even with --force (which targets installer-owned
    # artifacts). Only a deliberate schema migration should rewrite it.
    local machine="$1"
    local platform="$2"
    local global_path="$INSTALL_DIR/config.yaml"

    if [[ -f "$global_path" ]]; then
        skipped "Global config exists at $global_path (user-owned, left as-is)"
        return 0
    fi
    local src_root=""
    [[ -n "$REPO_DIR" ]] && src_root="$(dirname "$REPO_DIR")"

    cat > "$global_path" <<EOF
# ~/.agent-worktrees/config.yaml
# GLOBAL machine-wide agent-worktrees config (lowest precedence tier).
#
# Machine-wide defaults shared across every project on this machine. Per-repo
# settings layer on top: <anchor>/.agent-worktrees/config.yaml (the repo's own
# config) then ~/.<project>/config.yaml (machine-local override).

srcroot: $src_root
machine: $machine
platform: $platform

# Copilot backend profiles -- machine-wide (Tab to cycle in the picker).
# User-authored; uncomment and edit. Example:
# copilot_profiles:
#   - name: cloud
#     label: "Cloud (GitHub)"
EOF
    changed "Written global config: $global_path"
    return 0
}

deploy_config() {
    local machine="$1"
    local platform="$2"
    local config_path="$PROJECT_DIR/config.yaml"

    # Global machine-wide config first (lowest tier).
    deploy_global_config "$machine" "$platform"

    if [[ -f "$config_path" ]] && ! $FORCE; then
        skipped "Config exists at $config_path (use --force to overwrite)"
        return 1
    fi

    if [[ -z "$REPO_DIR" ]]; then
        skipped "Config generation skipped (no repo detected -- create config.yaml manually)"
        return 1
    fi

    local worktree_root="$REPO_DIR.worktrees"

    cat > "$config_path" <<EOF
# ~/.$PROJECT_NAME/config.yaml
# Machine-local config for $PROJECT_NAME (overrides + machine paths only).
# Machine-wide defaults -> ~/.agent-worktrees/config.yaml.
# Repo settings may live in-repo -> <anchor>/.agent-worktrees/config.yaml.

repo_name: $PROJECT_NAME

repos:
  $PROJECT_NAME:
    anchor: $REPO_DIR
    # worktree_root defaults to $worktree_root -- a sibling
    # <anchor>.worktrees dir, matching Copilot CLI's /worktree layout.
    # Uncomment and set an absolute path to override.
    remote: origin
EOF
    changed "Written config: $config_path"
    return 0
}

_build_deploy_manifest_json() {
    _assert_source_runtime || return 1
    local machine platform kind ver commit branch dirty stable_plugin
    local manifest_venv="$LINK_DIR"
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then manifest_venv="$VENV_DIR"; fi
    machine="$(resolve_machine)"
    platform="$(detect_platform)"
    stable_plugin="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    local manifest_plugin="$stable_plugin"
    case "${OSTYPE:-}" in
        msys*|cygwin*)
            manifest_plugin="$(cygpath -m "$stable_plugin")" || return 1
            manifest_venv="$(cygpath -m "$manifest_venv")" || return 1 ;;
    esac
    kind="$(_source_kind "$stable_plugin")"
    ver="$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "$PLUGIN_DIR/pyproject.toml" 2>/dev/null || echo 0.0.0)"

    commit="null"; branch="null"; dirty="false"
    if [[ "$kind" == "local" ]]; then
        local repo_root c b
        repo_root="$(cd "$stable_plugin/../.." && pwd)"
        c="$(git -C "$repo_root" rev-parse --short HEAD 2>/dev/null || echo unknown)"
        b="$(git -C "$repo_root" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        commit="\"$c\""; branch="\"$b\""
        [[ -n "$(git -C "$repo_root" status --porcelain -- plugins/agent-worktrees/ 2>/dev/null)" ]] && dirty="true"
    fi

    # Content fingerprint (#2174): a `marketplace` deploy never has a git
    # `commit` to compare against (it isn't a git checkout the launcher's
    # repo_dir can `git log`), so the staleness check falls back to comparing
    # this fingerprint against a fresh one of the current payload dir. Reuse
    # the canonical Python implementation (`update_stage.fingerprint`) via the
    # just-deployed venv rather than reimplementing the hash in bash, so the
    # two sides can never drift apart. Best-effort: a failure here must never
    # fail the deploy -- the staleness check already treats a missing
    # fingerprint as "unknown" and behaves exactly as it did before this field
    # existed.
    local payload_fingerprint="null"
    if [[ -x "$VENV_PYTHON" ]]; then
        local fp
        fp="$("$VENV_PYTHON" -c "
from agent_worktrees.update_stage import fingerprint
from pathlib import Path
print(fingerprint(Path('$manifest_plugin')))
" 2>/dev/null || true)"
        case "${OSTYPE:-}" in
            msys*|cygwin*) fp="${fp%$'\r'}" ;;
        esac
        [[ -n "$fp" ]] && payload_fingerprint="\"$fp\""
    fi

    local manifest_json
    manifest_json="$(cat <<EOF
{
  "schema_version": 3,
  "service": "agent-worktrees",
  "deployed_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "deployed_by": "${machine}-${platform}",
  "source": {
    "kind": "$kind",
    "path": "$manifest_plugin",
    "repo": "copilot-extensions",
    "plugin": "agent-worktrees",
    "version": "$ver",
    "commit": $commit,
    "branch": $branch,
    "dirty": $dirty,
    "payload_fingerprint": $payload_fingerprint
  },
  "venv": "$manifest_venv",
  "runtime": "python"
}
EOF
    )"
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        manifest_json="$(printf '%s\n' "$manifest_json" | "$VENV_PYTHON" -I -c '
import json,sys
manifest = json.load(sys.stdin)
manifest.update(json.loads(sys.argv[1]))
print(json.dumps(manifest))
' "$SOURCE_RUNTIME_IDENTITY")" || return 1
    fi
    printf '%s\n' "$manifest_json"
}

write_deploy_manifest() {
    if [[ "${PYTHON_RUNTIME_MANIFEST_PUBLISHED:-}" == 1 ]]; then
        ok "Deploy manifest published by the retained Python lifecycle"
        return 0
    fi
    local manifest_path="$INSTALL_DIR/deploy-manifest.json" manifest_json
    local stable_plugin="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        [[ -n "${SOURCE_RUNTIME_MANIFEST:-}" ]] || {
            err "Source manifest was not prepared before activation"
            return 1
        }
        manifest_json="$SOURCE_RUNTIME_MANIFEST"
    else
        manifest_json="$(_build_deploy_manifest_json)" || return 1
    fi
    if $CONTEXTUAL_INSTALL; then
        printf '%s\n' "$manifest_json" > "$manifest_path.tmp.$$"
        mv -f "$manifest_path.tmp.$$" "$manifest_path"
    elif [[ ! -x "$VENV_PYTHON" ]]; then
        err "Runtime interpreter required for owned deploy-manifest publication."
        return 1
    elif ! printf '%s\n' "$manifest_json" |
        "$VENV_PYTHON" -B -E -X utf8 "$PLUGIN_DIR/scripts/command_binding.py" \
            --payload-root "$PLUGIN_DIR" --plugin-id agent-worktrees --legacy-root "$INSTALL_DIR" \
            --publish-legacy --write-manifest --source-payload-root "$stable_plugin" \
            --project-root "$__aw_admission_project" >/dev/null; then
        err "Command ownership validation refused deploy-manifest publication."
        return 1
    fi
    ok "Deploy manifest written (source: $(_source_kind "$stable_plugin"))"
}

show_deploy_status() {
    local manifest_path="$INSTALL_DIR/deploy-manifest.json"
    if [[ ! -f "$manifest_path" ]]; then
        skipped "No deploy manifest (deploy with updated installer to create one)"
        return
    fi

    local commit branch deployed_at is_dirty
    commit="$(python3 -c "import json; m=json.load(open('$manifest_path')); print(m.get('commit','unknown')[:10] if m.get('commit') else 'unknown')")"
    branch="$(python3 -c "import json; m=json.load(open('$manifest_path')); print(m.get('branch','unknown') or 'unknown')")"
    deployed_at="$(python3 -c "import json; m=json.load(open('$manifest_path')); print(m.get('deployed_at','unknown'))")"
    is_dirty="$(python3 -c "import json; m=json.load(open('$manifest_path')); print(str(m.get('dirty',False)).lower())")"

    if [[ "$is_dirty" == "true" ]]; then
        changed "Deployed from $branch @ $commit (DIRTY)"
    else
        ok "Deployed from $branch @ $commit"
    fi
    ok "Deployed at $deployed_at"

    # Staleness check
    local deployed_commit
    deployed_commit="$(python3 -c "import json; m=json.load(open('$manifest_path')); print(m.get('commit','') or '')")"
    if [[ -n "$deployed_commit" && -n "$REPO_DIR" ]]; then
        local stale_count
        stale_count="$(git -C "$REPO_DIR" log --oneline "$deployed_commit..HEAD" -- "${DEPLOY_SOURCE_PATHS[@]}" 2>/dev/null | wc -l)" || stale_count=0
        if [[ "$stale_count" -eq 0 ]]; then
            ok "Up to date (no source changes since deploy)"
        else
            changed "Stale -- $stale_count commit(s) behind HEAD"
        fi
    fi
}

deploy_tabby_profile() {
    local platform="$1"
    local machine="${2:-}"
    local tabby_template="$PLUGIN_DIR/terminal/tabby-template.yaml"
    local machines_yaml="${REPO_DIR:+$REPO_DIR/machines.yaml}"
    local tabby_config="$HOME/.config/tabby/config.yaml"

    # Skip on WSL -- Tabby is a native Linux desktop app
    if [[ "$platform" == "wsl" ]]; then
        skipped "Tabby profile: skipped on WSL"
        return
    fi

    # Skip if Tabby config dir doesn't exist (not installed / never launched)
    if [[ ! -d "$HOME/.config/tabby" ]]; then
        skipped "Tabby profile: ~/.config/tabby not found (Tabby not installed?)"
        return
    fi

    if [[ ! -f "$tabby_template" ]]; then
        err "Tabby template not found: $tabby_template"
        return 1
    fi

    # Warn if Tabby is running -- it overwrites config.yaml from memory on exit
    if pgrep -x tabby >/dev/null 2>&1; then
        echo "  ⚠ Tabby is running -- close it before updating, or changes will be overwritten"
    fi

    "$VENV_PYTHON" -c "
import sys, yaml, copy
from pathlib import Path

template_path = sys.argv[1]
config_path = sys.argv[2]
machines_path = sys.argv[3]
self_machine = sys.argv[4] if len(sys.argv) > 4 else ''
project_name = sys.argv[5] if len(sys.argv) > 5 else 'my-project'

template = yaml.safe_load(Path(template_path).read_text())
local_profile = template['profile']
scheme = template['colorScheme']

# Substitute project placeholders in the local profile
display_name = ' '.join(w.capitalize() for w in project_name.split('-'))
def _sub(obj):
    if isinstance(obj, str):
        return obj.replace('__PROJECT__', project_name).replace('__PROJECT_TITLE__', display_name)
    if isinstance(obj, dict):
        return {k: _sub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sub(v) for v in obj]
    return obj
local_profile = _sub(local_profile)

# Load existing config or create minimal structure
if Path(config_path).exists():
    try:
        config = yaml.safe_load(Path(config_path).read_text()) or {}
    except yaml.YAMLError:
        print('  ⚠ Tabby config is malformed -- skipping profile merge', file=sys.stderr)
        sys.exit(0)
else:
    config = {}

changed = False
profiles = config.setdefault('profiles', [])

def upsert_profile(prof):
    \"\"\"Insert or update a profile by id, returning True if changed.\"\"\"
    idx = next((i for i, p in enumerate(profiles) if p.get('id') == prof['id']), None)
    if idx is not None:
        if profiles[idx] != prof:
            profiles[idx] = prof
            return True
    else:
        profiles.append(prof)
        return True
    return False

# Local project profile (insert at front)
existing_idx = next((i for i, p in enumerate(profiles) if p.get('id') == local_profile['id']), None)
if existing_idx is not None:
    if profiles[existing_idx] != local_profile:
        profiles[existing_idx] = local_profile
        changed = True
else:
    profiles.insert(0, local_profile)
    changed = True

# Generate remote SSH profiles from machines.yaml
env_labels = {'windows': 'Windows', 'wsl': 'WSL', 'linux': 'Linux'}

if Path(machines_path).exists():
    try:
        machines_data = yaml.safe_load(Path(machines_path).read_text()) or {}
    except yaml.YAMLError:
        machines_data = {}

    for key, entry in (machines_data.get('machines') or {}).items():
        if key == self_machine:
            continue
        ssh = entry.get('ssh') or {}
        if not ssh.get('ready', False):
            continue
        display_name = entry.get('display_name', key)

        for env in ssh.get('environments', []):
            alias = env.get('alias', '')
            env_name = env.get('name', '')
            env_label = env_labels.get(env_name, env_name)
            shell = env.get('shell', 'bash')

            # Plain SSH profile
            ssh_id = f'ssh:{key}-{env_name}'
            ssh_profile = {
                'id': ssh_id,
                'type': 'local',
                'name': f'{display_name} ({env_label})',
                'icon': 'fa-terminal',
                'color': '#F6A821',
                'isBuiltin': False,
                'options': {
                    'command': 'ssh',
                    'args': [alias],
                    'cwd': '',
                    'env': {},
                },
            }
            if upsert_profile(ssh_profile):
                changed = True

            # Project launcher profile -- SSH + run binstub
            binstub = f'{project_name}.cmd' if shell == 'pwsh' else project_name
            launcher_id = f'{project_name}:{key}-{env_name}'
            launcher_label = display_name if env_label == 'Linux' else f'{display_name} {env_label}'
            # Title-case the project name for display
            display_project = project_name.replace('-', ' ').title()
            launcher_profile = {
                'id': launcher_id,
                'type': 'local',
                'name': f'{display_project} ({launcher_label})',
                'icon': 'fa-flask',
                'color': '#F6A821',
                'isBuiltin': False,
                'options': {
                    'command': 'ssh',
                    'args': ['-t', alias, binstub],
                    'cwd': '',
                    'env': {},
                },
            }
            if upsert_profile(launcher_profile):
                changed = True

# Set global color scheme to Example Research
terminal = config.setdefault('terminal', {})
current_scheme = terminal.get('colorScheme', {})
if current_scheme.get('name') != scheme['name'] or current_scheme.get('foreground') != scheme['foreground']:
    terminal['colorScheme'] = scheme
    changed = True

if changed:
    Path(config_path).write_text(yaml.dump(config, default_flow_style=False, sort_keys=False, allow_unicode=True))
    print('changed')
else:
    print('ok')
" "$tabby_template" "$tabby_config" "$machines_yaml" "$machine" "$PROJECT_NAME"

    local result=$?
    if [[ $result -ne 0 ]]; then
        err "Tabby profile merge failed"
        return 1
    fi

    # Verify: check local profile + color scheme + SSH profiles
    local status
    status=$("$VENV_PYTHON" -c "
import sys, yaml
from pathlib import Path

project_name = sys.argv[2]
local_id = f'local:{project_name}'

config = yaml.safe_load(Path(sys.argv[1]).read_text()) or {}
profiles = config.get('profiles', [])
ids = {p.get('id', '') for p in profiles}
has_local = local_id in ids
has_ssh = any(pid.startswith('ssh:') for pid in ids)
scheme_name = config.get('terminal', {}).get('colorScheme', {}).get('name', '')
if has_local and scheme_name == 'Example Research':
    if has_ssh:
        print('ok_with_ssh')
    else:
        print('ok_local_only')
else:
    print('err')
" "$tabby_config" "$PROJECT_NAME")

    local display_project
    display_project="$(echo "$PROJECT_NAME" | tr '-' ' ' | sed 's/\b\(.\)/\u\1/g')"

    case "$status" in
        ok_with_ssh)
            ok "Tabby profile: $display_project + remote SSH profiles"
            ;;
        ok_local_only)
            ok "Tabby profile: $display_project (no remote SSH profiles generated)"
            ;;
        *)
            err "Tabby profile merge verification failed"
            ;;
    esac
}

remove_tabby_profile() {
    local tabby_config="$HOME/.config/tabby/config.yaml"

    if [[ ! -f "$tabby_config" ]]; then
        return
    fi

    "$VENV_PYTHON" -c "
import sys, yaml
from pathlib import Path

config_path = sys.argv[1]
project_name = sys.argv[2]
config = yaml.safe_load(Path(config_path).read_text()) or {}

profiles = config.get('profiles', [])
original_len = len(profiles)
local_id = f'local:{project_name}'
launcher_prefix = f'{project_name}:'
# Remove local profile, SSH profiles, and project launcher profiles
config['profiles'] = [
    p for p in profiles
    if p.get('id') != local_id
    and not (p.get('id', '').startswith('ssh:'))
    and not (p.get('id', '').startswith(launcher_prefix))
]

if len(config['profiles']) < original_len:
    Path(config_path).write_text(yaml.dump(config, default_flow_style=False, sort_keys=False, allow_unicode=True))
    print('removed')
else:
    print('absent')
" "$tabby_config" "$PROJECT_NAME"

    local result
    result=$?
    if [[ $result -eq 0 ]]; then
        changed "Removed Tabby $PROJECT_NAME profiles (local + SSH)"
    fi
}

check_tabby_profile() {
    local tabby_config="$HOME/.config/tabby/config.yaml"

    if [[ ! -f "$tabby_config" ]]; then
        skipped "Tabby: not installed or never launched"
        return
    fi

    local status
    status=$("$VENV_PYTHON" -c "
import sys, yaml
from pathlib import Path

project_name = sys.argv[2]
local_id = f'local:{project_name}'
launcher_prefix = f'{project_name}:'

config = yaml.safe_load(Path(sys.argv[1]).read_text()) or {}
profiles = config.get('profiles', [])
ids = {p.get('id', '') for p in profiles}
has_local = local_id in ids
has_ssh = any(pid.startswith('ssh:') for pid in ids)
has_launchers = any(pid.startswith(launcher_prefix) for pid in ids)
ssh_count = sum(1 for pid in ids if pid.startswith('ssh:'))
launcher_count = sum(1 for pid in ids if pid.startswith(launcher_prefix))
scheme_name = config.get('terminal', {}).get('colorScheme', {}).get('name', '')

if has_local and scheme_name == 'Example Research':
    if has_ssh and has_launchers:
        print(f'ok:{ssh_count}:{launcher_count}')
    elif has_ssh:
        print(f'ssh_only:{ssh_count}')
    else:
        print('local_only')
elif has_local:
    print('profile_only')
else:
    print('missing')
" "$tabby_config" "$PROJECT_NAME" 2>/dev/null)

    local display_project
    display_project="$(echo "$PROJECT_NAME" | tr '-' ' ' | sed 's/\b\(.\)/\u\1/g')"

    case "$status" in
        ok:*)
            local ssh_n launcher_n
            ssh_n="$(echo "$status" | cut -d: -f2)"
            launcher_n="$(echo "$status" | cut -d: -f3)"
            ok "Tabby: $display_project + ${ssh_n} SSH + ${launcher_n} launcher profiles"
            ;;
        ssh_only:*)
            local ssh_n
            ssh_n="$(echo "$status" | cut -d: -f2)"
            changed "Tabby: $display_project + ${ssh_n} SSH profiles (no launchers)"
            ;;
        local_only)
            changed "Tabby: $display_project local only (no remote SSH profiles)"
            ;;
        profile_only)
            changed "Tabby: $display_project present, but color scheme differs"
            ;;
        missing)
            err "Tabby profile: $display_project not found"
            ;;
        *)
            skipped "Tabby: could not check profile"
            ;;
    esac
}

deploy_git_hooks_path() {
    if [[ -z "$REPO_DIR" ]]; then return; fi
    local current
    current="$(git -C "$REPO_DIR" config --local core.hooksPath 2>/dev/null)" || true
    if [[ "$current" == "tools/hooks" ]]; then
        ok "Git hooksPath = tools/hooks"
        return
    fi
    if [[ -n "$current" ]]; then
        echo "  ⚠ Git core.hooksPath already set to '$current' -- not overwriting" >&2
        echo "    To update manually: git -C $REPO_DIR config --local core.hooksPath tools/hooks" >&2
        return
    fi
    git -C "$REPO_DIR" config --local core.hooksPath tools/hooks
    changed "Set git core.hooksPath = tools/hooks"
}

resolve_executable_command_path() {
    # Resolve only an executable file from PATH. Bash's `command -v` may return
    # an alias or function, neither of which a Python subprocess can execute.
    local command_name="$1"
    local resolved
    resolved="$(type -P -- "$command_name" 2>/dev/null || true)"
    if [[ -z "$resolved" || ! -f "$resolved" || ! -x "$resolved" ]]; then
        return 1
    fi
    if [[ "$resolved" != /* ]]; then
        resolved="$(cd "$(dirname "$resolved")" && pwd -P)/$(basename "$resolved")"
    fi
    printf '%s\n' "$resolved"
}

deploy_copilot_plugin() {
    # Install agent-worktrees from the copilot-extensions marketplace.
    # Ensures the marketplace is registered, installs or updates the plugin,
    # then removes any stale _direct install.
    #
    # When running from inside the installed-plugins directory (i.e.
    # invoked by cmd_update after it already ran 'copilot plugin update'),
    # skip the update call to avoid replacing files under our own feet.

    local copilot_path
    if ! copilot_path="$(resolve_executable_command_path copilot)"; then
        if command -v copilot >/dev/null 2>&1; then
            err "Copilot CLI resolves only to a non-executable shell command; an executable PATH command is required"
            return 1
        fi
        warn "Copilot CLI not found - skipping plugin install"
        return
    fi

    local running_from_installed=false
    if [[ "$(_source_kind "$PLUGIN_DIR")" == marketplace ]]; then
        running_from_installed=true
    fi

    # 1. Register marketplace if not present
    if ! "$copilot_path" plugin marketplace list 2>/dev/null | grep -q 'copilot-extensions'; then
        local add_out
        add_out=$("$copilot_path" plugin marketplace add ThomasMichon/copilot-extensions 2>&1) || {
            warn "Failed to register marketplace: $add_out"
            return
        }
        changed "Registered copilot-extensions marketplace"
    fi

    # 2. Parse current plugin state
    local plugin_list has_marketplace=false has_direct=false
    plugin_list=$("$copilot_path" plugin list 2>/dev/null)
    if echo "$plugin_list" | grep -q 'agent-worktrees@copilot-extensions'; then
        has_marketplace=true
    fi
    if echo "$plugin_list" | grep 'agent-worktrees' | grep -qv '@'; then
        has_direct=true
    fi

    # 3. Install or update marketplace plugin
    local out
    if $running_from_installed; then
        ok "Copilot plugin updated (marketplace)"
    elif $has_marketplace; then
        out=$("$copilot_path" plugin update agent-worktrees@copilot-extensions 2>&1) || {
            warn "Plugin update failed: $out"
        }
        ok "Copilot plugin updated (marketplace)"
    else
        out=$("$VENV_PYTHON" -m agent_worktrees.activation_preservation \
            agent-worktrees@copilot-extensions \
            --copilot "$copilot_path" 2>&1) || {
            warn "Plugin install failed: $out"
            return
        }
        changed "Copilot plugin installed (agent-worktrees@copilot-extensions)"
    fi

    # 4. Remove stale _direct install if marketplace is now present
    if $has_direct; then
        if "$copilot_path" plugin list 2>/dev/null | grep -q 'agent-worktrees@copilot-extensions'; then
            "$copilot_path" plugin uninstall agent-worktrees >/dev/null 2>&1 || true
            changed "Removed stale _direct plugin install"
        fi
    fi
}

assert_path() {
    case ":$PATH:" in
        *":$LOCAL_BIN:"*) ok "$LOCAL_BIN is on PATH" ;;
        *)
            err "$LOCAL_BIN is not on PATH"
            echo "    Add to ~/.bashrc: export PATH=\"\$HOME/.local/bin:\$PATH\""
            ;;
    esac
}

ensure_copilot_experimental() {
    # Ensure experimental: true in Copilot CLI settings.json.
    # The CLI gates extension loading on this flag -- COPILOT_FEATURE_FLAGS
    # alone is not sufficient. Both are required.
    local settings_file="$HOME/.copilot/settings.json"
    [[ -f "$settings_file" ]] || return 0

    if command -v python3 >/dev/null 2>&1; then
        local result
        result=$(python3 -c "
import json, sys
try:
    with open('$settings_file') as f:
        d = json.load(f)
    if d.get('experimental', False):
        print('already_on')
        sys.exit(0)
    d['experimental'] = True
    with open('$settings_file', 'w') as f:
        json.dump(d, f, indent=2)
        f.write('\n')
    print('updated')
except Exception as e:
    print(f'error: {e}', file=sys.stderr)
    print('error')
" 2>/dev/null) || result="error"
        case "$result" in
            already_on) ok "Copilot experimental mode enabled" ;;
            updated)    changed "Copilot experimental mode enabled (required for extensions)" ;;
            *)          warn "Could not update $settings_file" ;;
        esac
    fi
}

# ── Actions ──────────────────────────────────────────────────────────────

. "$SCRIPT_DIR/source-runtime.sh"
if [[ "$ACTION" == publish-runtime-helpers ]]; then
    [[ -n "$RUNTIME_PUBLICATION_PYTHON" && -n "$RUNTIME_PUBLICATION_PLAN" &&
       -n "$RUNTIME_PUBLICATION_DIGEST" ]] || exit 1
    case "${OSTYPE:-}" in
        msys*|cygwin*) RUNTIME_PUBLICATION_PYTHON="$(cygpath -u "$RUNTIME_PUBLICATION_PYTHON")" || exit 1 ;;
    esac
    _bootstrap_python() { printf '%s\n' "$RUNTIME_PUBLICATION_PYTHON"; }
fi
if [[ "$ACTION" != uninstall ]]; then
    _initialize_source_runtime || exit 1
    _assert_source_runtime || exit 1
fi

if ! $CONTEXTUAL_INSTALL; then
    case "$ACTION" in
        install|update|provision|stamp|uninstall|repair|dev|dev-release|publish-runtime-helpers)
            "$__aw_admission_python" "${__aw_admission_args[@]}" \
                --check-lifecycle --lifecycle-operation "$__aw_admission_operation" || exit $?
            ;;
    esac
fi

case "$ACTION" in
    install|update|provision)
        . "$SCRIPT_DIR/installer-instance-reconcile.sh"
        reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        ;;
esac
case "$ACTION" in
    publish-runtime-helpers)
        publication="$("$RUNTIME_PUBLICATION_PYTHON" -I -B -X utf8 "$SCRIPT_DIR/runtime_install.py" \
            --root "$INSTALL_DIR" --plugin "$PLUGIN_DIR" \
            --inspect-helper-publication "$RUNTIME_PUBLICATION_PLAN" \
            --publication-digest "$RUNTIME_PUBLICATION_DIGEST")" || exit 1
        fields="$(printf '%s' "$publication" | "$RUNTIME_PUBLICATION_PYTHON" -I -X utf8 -c \
            'import json,sys; d=json.load(sys.stdin); print(d["scope"]); print(d["python"]); print(d["copies"])')" || exit 1
        fields="${fields//$'\r'/}"
        scope="${fields%%$'\n'*}"; fields="${fields#*$'\n'}"
        VENV_PYTHON="${fields%%$'\n'*}"; RUNTIME_PUBLICATION_COPIES="${fields#*$'\n'}"
        case "${OSTYPE:-}" in
            msys*|cygwin*)
                VENV_PYTHON="$(cygpath -u "$VENV_PYTHON")" || exit 1
                RUNTIME_PUBLICATION_COPIES="$(cygpath -u "$RUNTIME_PUBLICATION_COPIES")" || exit 1 ;;
        esac
        case "$scope" in
            resolvers) deploy_runtime_resolvers || exit 1 ;;
            wrappers) deploy_wrappers || exit 1 ;;
            *) exit 1 ;;
        esac
        if ! $CONTEXTUAL_INSTALL; then
            [[ -f "$SCRIPT_DIR/installation-context/json-query.awk" ]] || { err "Update source reader is missing"; exit 1; }
            for stub in agent-worktrees-update-entry.sh agent-worktrees-update-entry.ps1 agent-worktrees agent-worktrees.cmd agent-worktrees.ps1; do
                [[ -f "$PLUGIN_DIR/bin/$stub" ]] || { err "Required tool binstub missing: $stub"; exit 1; }
            done
            deploy_tool_binstub || exit 1
        fi
        "$RUNTIME_PUBLICATION_PYTHON" -I -B -X utf8 "$SCRIPT_DIR/runtime_install.py" \
            --root "$INSTALL_DIR" --plugin "$PLUGIN_DIR" \
            --complete-helper-publication "$RUNTIME_PUBLICATION_PLAN" \
            --publication-digest "$RUNTIME_PUBLICATION_DIGEST" || exit 1
        ;;
    dev|dev-release)
        case "$ACTION" in
            dev) _step 'agent-worktrees dev; explicitly claimed runtime' ;;
            dev-release) _step 'agent-worktrees dev-release; restore before releasing claim' ;;
        esac
        _deploy_python_runtime || exit $?
        write_deploy_manifest
        ;;
    repair)
        _step 'agent-worktrees repair; distinct runtime generation'
        _deploy_python_runtime || exit 1
        write_deploy_manifest
        ;;
    stamp)
        # Cheap 'stamp' (runtime-self-provisioning pattern): splat the
        # self-provisioning tool binstub + record the payload dir, deferring the
        # venv build to the binstub's first use. No venv, no uv -- fits a
        # sessionStart hook's grace window. Only the TOOLS half; no launcher.
        _step 'agent-worktrees stamp; runtime deferred to first use'
        mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
        if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _stamp_source_snapshot || exit 1
        else
            printf '%s\n' "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" > "$INSTALL_DIR/payload-dir"
        fi
        deploy_tool_binstub
        ok "Stamped: agent-worktrees tool binstub on PATH; runtime provisions on first use."
        ;;

    provision)
        # Lean runtime build (runtime-self-provisioning pattern): acquire uv,
        # build+activate the versioned venv slot (writes the `current-version`
        # marker the bin/agent-worktrees shim resolves), and ensure the tool
        # binstub is present. Deliberately does NOT deploy wrappers, hooks,
        # guards, terminal integration, the copilot plugin, or reconcile project
        # binstubs -- those belong to the full launcher `install`, which is out of
        # scope for the confined-host tools half. Invoked by the binstub on first
        # use (see bin/agent-worktrees).
        _step 'agent-worktrees provision; tools only, no launcher/hooks'
        command -v git >/dev/null 2>&1 || { err "Missing prerequisite: git"; exit 1; }
        mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$LOCAL_BIN"
        _deploy_python_runtime || exit 1
        deploy_tool_binstub
        write_deploy_manifest
        ok "Runtime provisioned (marker -> versions/$SRC_VERSION); agent-worktrees tools ready."
        ;;

    install)
        _step 'agent-worktrees install'

        machine="$(resolve_machine)"
        platform="$(detect_platform)"
        echo "  Machine:  $machine"
        echo "  Platform: $platform"
        if $HAS_PROJECT; then
            echo "  Project:  $PROJECT_NAME"
            if [[ -n "$REPO_DIR" ]]; then
                echo "  Repo:     $REPO_DIR"
            fi
        else
            echo "  Project:  (none - runtime only; pass --project-name to adopt a repo)"
        fi

        # Prereq checks. A cell-local first use has no earlier legacy
        # `provision` pass, so it must acquire uv here just as the lean
        # self-provisioning path does.
        command -v git >/dev/null 2>&1 || {
            err "Missing prerequisite: git"
            exit 1
        }

        # Create only installation-local paths for a structured context.
        if $CONTEXTUAL_INSTALL; then
            mkdir -p "$INSTALL_DIR" "$BIN_DIR"
        else
            mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$LOCAL_BIN"
            if $HAS_PROJECT; then
                mkdir -p "$PROJECT_DIR" "$WORKTREES_DIR"
            fi
        fi

        # -- Shared runtime (venv first: package install targets the venv) --
        _deploy_python_runtime || exit 1
        if $CONTEXTUAL_INSTALL; then
            remove_legacy_scripts
            write_deploy_manifest
            ok "Context runtime installed at $INSTALL_DIR"
            exit 0
        fi
        write_deploy_manifest
        remove_legacy_scripts
        remove_legacy_binstubs
        # Deploy the self-provisioning `agent-worktrees` TOOL binstub
        # unconditionally (project or not). A bare / runtime-only `install`
        # (no --project-name, e.g. the Worktree Manager core-install path) must
        # still leave `agent-worktrees` callable on PATH; the per-project
        # deploy_binstub below only runs under $HAS_PROJECT, so relying on it
        # left a project-less install with no tool binstub at all.
        deploy_tool_binstub
        reconcile_binstubs
        if [[ -z "$INSTALL_SOURCE_ARG" ]]; then
            deploy_copilot_plugin
            ensure_copilot_experimental
        fi
        assert_path

        # -- Project-specific (only when adopting) --
        if $HAS_PROJECT; then
            deploy_config "$machine" "$platform" || true
            register_project
            reconcile_binstubs
            deploy_tabby_profile "$platform" "$machine"
            deploy_git_hooks_path

            if [[ -n "$REPO_DIR" ]]; then
                PYTHONUTF8=1 \
                    "$VENV_PYTHON" -m agent_worktrees --project "$PROJECT_NAME" deploy-instructions --machine "$machine" 2>&1 \
                    | sed 's/^/  /' || warn "Instruction file deployment skipped"
            fi
        fi

        # Machine-local config schema migration (idempotent + atomic; never
        # touches repo-committed config -- that is an adopt concern). Stamps or
        # upgrades ~/.agent-worktrees/{config,repos,projects}.yaml. Non-fatal.
        PYTHONUTF8=1 "$VENV_PYTHON" -m agent_worktrees config-migrate 2>&1 \
            | sed 's/^/  /' || warn "Config migration skipped"

        echo ""
        ok "Installation complete"
        echo "  Runtime dir: $INSTALL_DIR"
        if $HAS_PROJECT; then
            echo "  Project dir: $PROJECT_DIR"
            echo "  Usage:       $PROJECT_NAME"
        fi
        echo "  Runtime:     Python ($VENV_PYTHON)"
        ;;

    uninstall)
        header "Uninstalling $SERVICE_NAME"
        "$__aw_admission_python" "${__aw_uninstall_args[@]}" --check --check-consumers || exit $?

        if $HAS_PROJECT; then
            __aw_project_python="$("$__aw_admission_python" -I -S -B -X utf8 \
                "$(__aw_uninstall_native_path "$SCRIPT_DIR/uninstall-state.py")" \
                --project-python "$(__aw_uninstall_native_path "$INSTALL_DIR")" "$PROJECT_NAME")" || exit $?
            VENV_PYTHON="$("$__aw_admission_python" -I -S -B -X utf8 -c \
                'import json,sys; sys.stdout.write(json.loads(sys.argv[1]) or "")' "$__aw_project_python")" || exit $?
            case "${OSTYPE:-}" in
                msys*|cygwin*)
                    VENV_PYTHON="${VENV_PYTHON%$'\r'}"
                    if [[ -n "$VENV_PYTHON" ]]; then
                        VENV_PYTHON="$(cygpath -u "$VENV_PYTHON")" || exit $?
                    fi ;;
            esac
        fi

        # Remove Tabby profile (before venv removal -- needs Python)
        if $HAS_PROJECT && [[ -n "$VENV_PYTHON" ]]; then
            remove_tabby_profile
        fi

        # Remove project binstub
        if $HAS_PROJECT && [[ -x "$VENV_PYTHON" ]]; then
            AGENT_WORKTREES_PAYLOAD_ROOT="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" \
                PYTHONUTF8=1 "$VENV_PYTHON" -m agent_worktrees \
                reconcile-binstubs --remove "$PROJECT_NAME" 2>&1 |
                while IFS= read -r line; do echo "  $line"; done || \
                warn "Project binstub preserved (ownership check failed)"
        fi

        "$__aw_admission_python" "${__aw_uninstall_args[@]}" --remove-runtime || exit $?
        changed "Removed finite owned runtime content"

        # ~/.tmux.conf is intentionally left alone: agent-worktrees no longer
        # owns it (sessions are configured per-session at launch), so uninstall
        # must not delete a file that may now be the user's own.
        if [[ -f "$HOME/.tmux.conf" ]]; then
            skipped "Left ~/.tmux.conf in place (no longer managed by agent-worktrees)"
        fi

        if $REMOVE_CONFIG; then
            if $HAS_PROJECT; then
                rm -rf "$PROJECT_DIR"
                changed "Removed project dir $PROJECT_DIR (config + session metadata)"
            fi
            rm -rf "$INSTALL_DIR"
            changed "Removed runtime dir $INSTALL_DIR"
        else
            if $HAS_PROJECT; then
                skipped "Config and session metadata preserved at $PROJECT_DIR"
            fi
            echo "    Use --remove-config to delete everything"
        fi

        ok "Uninstall complete"
        ;;

    start)
        header "Starting $SERVICE_NAME"
        skipped "Not a daemon -- invoke with: agent-worktrees"
        ;;

    stop)
        header "Stopping $SERVICE_NAME"
        skipped "Not a daemon -- Ctrl+C or close the terminal to end a session"
        ;;

    status)
        header "$SERVICE_NAME Status"

        # Venv
        if [[ -x "$VENV_PYTHON" ]]; then
            ok "Venv Python: $VENV_PYTHON"
        else
            err "Venv Python missing: $VENV_PYTHON"
        fi

        # Package (installed in the venv)
        if PYTHONPATH= "$VENV_PYTHON" -c 'import agent_worktrees' 2>/dev/null; then
            ok "Package importable in venv"
        else
            err "Package not importable in venv"
        fi

        # Interactive mux launch (relocated to Worktree Manager since Phase
        # 3b Sub-slice 2a Step 2; no in-plugin wrapper is deployed anymore).
        wm_root="${WORKTREE_MANAGER_ROOT:-$HOME/.worktree-manager}"
        if [[ -f "$wm_root/current-version" ]]; then
            ok "Interactive launch: Worktree Manager found at $wm_root"
        else
            skipped "Interactive launch: no Worktree Manager found; direct non-mux fallback"
        fi

        # Tool binstubs
        for stub in agent-worktrees; do
            if [[ -f "$LOCAL_BIN/$stub" ]]; then
                ok "Binstub installed at $LOCAL_BIN/$stub"
            else
                err "Binstub missing at $LOCAL_BIN/$stub"
            fi
        done

        if $HAS_PROJECT; then
            # Project binstub
            if [[ -f "$LOCAL_BIN/$PROJECT_NAME" ]]; then
                ok "Binstub installed at $LOCAL_BIN/$PROJECT_NAME"
            else
                err "Binstub missing at $LOCAL_BIN/$PROJECT_NAME"
            fi

            # Config (project dir)
            if [[ -f "$PROJECT_DIR/config.yaml" ]]; then
                ok "Config at $PROJECT_DIR/config.yaml"
            else
                err "Config missing at $PROJECT_DIR/config.yaml"
            fi

            # Tabby terminal profile
            check_tabby_profile

            # Active sessions
            if [[ -d "$WORKTREES_DIR" ]]; then
                total=$(find "$WORKTREES_DIR" -name '*.yaml' 2>/dev/null | wc -l)
                # `|| true`: a no-match `grep -l` exits 1 and, under pipefail,
                # would abort the script; treat "no active worktrees" as 0.
                active=$(grep -l 'status: active' "$WORKTREES_DIR"/*.yaml 2>/dev/null | wc -l || true)
                ok "$active active session(s), $total total"
            fi
        else
            skipped "Project status skipped (no project specified)"
        fi

        assert_path

        # Git hooks
        if [[ -n "$REPO_DIR" ]] && $HAS_PROJECT; then
            hooks_path="$(git -C "$REPO_DIR" config --local core.hooksPath 2>/dev/null)" || true
            if [[ "$hooks_path" == "tools/hooks" ]]; then
                ok "Git hooksPath = tools/hooks"
            elif [[ -n "$hooks_path" ]]; then
                echo "  ! Git hooksPath = $hooks_path (expected tools/hooks)"
            else
                err "Git core.hooksPath not set -- run 'update' to configure"
            fi
        else
            skipped "Git hooks check skipped (no repo detected)"
        fi

        show_deploy_status
        ;;

    update-config)
        header "Updating $SERVICE_NAME Config"

        if ! $HAS_PROJECT; then
            err "No project specified -- pass --project-name"
            exit 1
        fi

        if [[ ! -f "$PROJECT_DIR/config.yaml" ]]; then
            err "Config not found -- run 'install' first"
            exit 1
        fi

        if $FORCE; then
            machine="$(resolve_machine)"
            platform="$(detect_platform)"
            deploy_config "$machine" "$platform"
        else
            skipped "Config is machine-generated -- use --force to regenerate"
            echo "    Current: $PROJECT_DIR/config.yaml"
        fi
        ;;

    update)
        _step 'agent-worktrees update'

        if $CONTEXTUAL_INSTALL; then
            mkdir -p "$INSTALL_DIR" "$BIN_DIR"
            _deploy_python_runtime || exit 1
            remove_legacy_scripts
            write_deploy_manifest
            ok "Context runtime updated at $INSTALL_DIR"
            exit 0
        fi

        if $__aw_provision_missing_runtime; then
            if ! git --version >/dev/null 2>&1; then
                err "Missing prerequisite: git"
                exit 1
            fi
            if [[ -L "$BIN_DIR" || ( -e "$BIN_DIR" && ! -d "$BIN_DIR" ) ]]; then
                err "Runtime bin is not an ordinary directory"
                exit 1
            fi
            mkdir -p "$BIN_DIR"
        fi
        if [[ ! -d "$BIN_DIR" ]]; then
            err "Not installed -- run 'install' first"
            exit 1
        fi

        # -- Shared runtime (venv first: package install targets the venv) --
        _deploy_python_runtime || exit 1
        if [[ "${AGENT_WORKTREES_TARGETED_UPDATE:-}" == "1" ]]; then
            deploy_tool_binstub
            write_deploy_manifest
            ok "Targeted engine runtime update complete"
            exit 0
        fi
        remove_legacy_scripts
        remove_legacy_binstubs
        # Deploy the tool binstub unconditionally (see the install action) so a
        # project-less `update` also keeps `agent-worktrees` on PATH.
        deploy_tool_binstub
        reconcile_binstubs
        if [[ -z "$INSTALL_SOURCE_ARG" ]]; then
            deploy_copilot_plugin
            ensure_copilot_experimental
        fi

        # -- Project-specific (only when a project is known) --
        if $HAS_PROJECT; then
            register_project
            reconcile_binstubs
            deploy_tabby_profile "$(detect_platform)" "$(resolve_machine)"
            deploy_git_hooks_path

            if [[ -n "$REPO_DIR" ]]; then
                update_machine="$(resolve_machine)"
                PYTHONUTF8=1 \
                    "$VENV_PYTHON" -m agent_worktrees --project "$PROJECT_NAME" deploy-instructions --machine "$update_machine" 2>&1 \
                    | sed 's/^/  /' || warn "Instruction file deployment skipped"
            fi
        fi

        # Machine-local config schema migration (idempotent + atomic; never
        # touches repo-committed config -- that is an adopt concern). Stamps or
        # upgrades ~/.agent-worktrees/{config,repos,projects}.yaml. Non-fatal.
        PYTHONUTF8=1 "$VENV_PYTHON" -m agent_worktrees config-migrate 2>&1 \
            | sed 's/^/  /' || warn "Config migration skipped"

        ok "Update complete"
        ;;

    *)
        echo "Usage: $0 {install|stamp|provision|uninstall|start|stop|status|update-config|update} [--project-name NAME] [--install-dir DIR] [--force] [--remove-config] [--machine NAME]" >&2
        exit 1
        ;;
esac
