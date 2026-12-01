#!/usr/bin/env bash

_bridge_installer_support() {
    local scripts
    scripts="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || return
    if grep -Fqx '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"' "$scripts/install.sh"; then
        (CDPATH= cd -- "$scripts/../../../libs/installer-engine" && pwd -P)
    else
        printf '%s\n' "$scripts"
    fi
}

_bridge_uv_install_dir() {
    local directory="${INSTALL_DIR:-$HOME/.agent-bridge}/tool"
    [[ "$directory" == /* ]] || directory="$PWD/$directory"
    printf '%s\n' "$directory"
}

_bridge_find_uv() {
    local candidate version remaining="${PATH}:"
    local -a candidates=()
    while [[ "$remaining" == *:* ]]; do
        [[ "$remaining" == :* ]] || candidates+=("${remaining%%:*}/uv")
        remaining="${remaining#*:}"
    done
    candidates+=("$(_bridge_uv_install_dir)/uv")
    for candidate in "${candidates[@]}"; do
        [[ "$candidate" == /* && -x "$candidate" ]] || continue
        version="$(invoke_uv_bootstrap_environment "$candidate" --version)" || continue
        if [[ "$version" =~ ^uv[[:space:]]+([0-9]+)\.([0-9]+)\.([0-9]+)($|[[:space:]\(+]) ]] &&
            ((10#${BASH_REMATCH[1]} > 0 || 10#${BASH_REMATCH[2]} >= 8)); then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

_bridge_select_bootstrap() (
    local support="$1" operation="$2" uv python
    unset -f uv 2>/dev/null || true
    . "$support/bootstrap-uv.sh" || return
    if ! uv="$(_bridge_find_uv)"; then
        printf '%s\n' 'Prepared uv 0.8.0 or newer is required; run explicit Bridge prerequisite setup.' >&2
        return 1
    fi
    export PATH="${uv%/*}:$PATH"
    python="$(resolve_uv_bootstrap_python "$support/installer-instance-python-version.txt" "$operation" "$uv")" || return
    invoke_uv_bootstrap_environment "$python" -I -S -B -c \
        'import sys; sys.exit(sys.version_info < (3, 10))' </dev/null || return
    printf '%s\n%s\n' "$uv" "$python"
)

_initialize_bridge_bootstrap() {
    local operation="${1:-Inspect}" maximum_seconds="${2:-480}" scripts support capture timeout selection
    [[ "$operation" == Inspect || "$operation" == Prepare ]] || return 2
    [[ "$maximum_seconds" =~ ^[1-9][0-9]*$ ]] || return 2
    scripts="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || return
    support="$(_bridge_installer_support)" || return
    capture="$scripts/native_capture.sh"
    [[ -f "$capture" ]] ||
        capture="$scripts/../../../libs/agent-procutil/src/agent_procutil/native_capture.sh"
    [[ -f "$support/bootstrap-uv.sh" && -f "$support/installer-instance-python-version.txt" &&
        -f "$capture" ]] || {
        printf '%s\n' 'Installer bootstrap support is unavailable; restore the owning payload.' >&2
        return 1
    }
    . "$capture" || return
    timeout=30
    [[ "$operation" != Prepare ]] || timeout=480
    ((maximum_seconds >= timeout)) || timeout="$maximum_seconds"
    selection="$(
        unset BASH_ENV ENV
        export INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-bridge}"
        trap - EXIT
        exec 5>&- 6>&- 7>&- 8>&- 9>&-
        if capture_native_process "$timeout" "$BASH" --noprofile --norc -c '
            . "$1/installer-bootstrap.sh" || exit
            _bridge_select_bootstrap "$2" "$3"
        ' bridge-installer-bootstrap "$scripts" "$support" "$operation"; then
            printf '%s' "$__native_capture_output"
        else
            exit $?
        fi
    )" || return
    [[ "$selection" == *$'\n'* ]] || return 1
    BRIDGE_INSTALLER_UV="${selection%$'\n'*}"
    BRIDGE_BOOTSTRAP_PYTHON="${selection##*$'\n'}"
    [[ "$BRIDGE_INSTALLER_UV" == /* && "$BRIDGE_INSTALLER_UV" != *$'\r'* && -x "$BRIDGE_INSTALLER_UV" &&
        "$BRIDGE_BOOTSTRAP_PYTHON" == /* && "$BRIDGE_BOOTSTRAP_PYTHON" != *$'\n'* &&
        "$BRIDGE_BOOTSTRAP_PYTHON" != *$'\r'* && -x "$BRIDGE_BOOTSTRAP_PYTHON" ]] || return 1
    export PATH="${BRIDGE_INSTALLER_UV%/*}:$PATH"
}
