#!/usr/bin/env bash
# Install/update the agent-pull-requests runtime.
set -euo pipefail

_ok()   { printf '  [OK]   %s\n' "$1"; }
_skip() { printf '  [SKIP] %s\n' "$1"; }
_fail() { printf '  [FAIL] %s\n' "$1" >&2; }
_warn() { printf '  [WARN] %s\n' "$1" >&2; }
_step() { printf '  ...    %s\n' "$1"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

ACTION="${AGENT_PULL_REQUESTS_ACTION:-install}"
FORCE="${AGENT_PULL_REQUESTS_FORCE:-0}"
INSTALL_DIR="${AGENT_PULL_REQUESTS_INSTALL_DIR:-}"
CELL_ARGS=()
CELL_REQUESTED=0
CELL_CONTEXT=0
CELL_INSTALL_DIR=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        install|update|status|uninstall|stamp|provision) ACTION="$1"; shift ;;
        snapshot-prepare|snapshot-stamp|snapshot-validate|slot-provision|slot-validate|slot-complete|slot-completion-validate)
            ACTION="$1"; CELL_REQUESTED=1; shift ;;
        --context|--durable-home|--expected-marketplace-id|--snapshot-id|--runtime-version|--expected-namespace-generation|--expected-install-generation)
            [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || { _fail "$1 requires a value"; exit 2; }
            [[ "$1" != --context ]] || CELL_CONTEXT=1
            CELL_REQUESTED=1
            CELL_ARGS+=("$1" "$2")
            shift 2 ;;
        --force) FORCE=1; shift ;;
        --install-dir)
            [[ $# -ge 2 ]] || { _fail "--install-dir requires a value"; exit 2; }
            INSTALL_DIR="$2"
            CELL_INSTALL_DIR=1
            shift 2
            ;;
        *) _fail "unknown argument: $1"; exit 2 ;;
    esac
done
if [[ "$CELL_REQUESTED" == 1 ]]; then
    [[ "$CELL_CONTEXT" == 1 ]] || { _fail 'Cell actions require explicit --context; ambient COPILOT_EXTENSIONS_CONTEXT is not authorization'; exit 2; }
    [[ "$CELL_INSTALL_DIR" == 0 && -z "$INSTALL_DIR" ]] || { _fail '--context and --install-dir cannot be combined'; exit 2; }
    [[ "$FORCE" != 1 ]] || { _fail '--force cannot replace an immutable cell slot'; exit 2; }
    cd "${HOME:?Cell installer requires an existing home working directory}"
    exec bash "$SCRIPT_DIR/cell-install.sh" "$ACTION" "${CELL_ARGS[@]}"
fi
if [[ "$ACTION" != status ]]; then
    mode="$(bash "$SCRIPT_DIR/payload-mode.sh")"
    if [[ "$mode" != legacy ]]; then
        _fail 'Governed installation requires explicit --context; use payload init for first touch'
        exit 126
    fi
fi
export AGENT_PULL_REQUESTS_ACTION="$ACTION"
export AGENT_PULL_REQUESTS_FORCE="$FORCE"
export AGENT_PULL_REQUESTS_INSTALL_DIR="$INSTALL_DIR"

__install_lock_link=""
__install_lock_fd=""

_exit_install_lock() {
    if [[ -n "$__install_lock_link" ]]; then
        local __owner
        __owner="$(readlink "$__install_lock_link" 2>/dev/null || true)"
        [[ "$__owner" == "$$" ]] && rm -f "$__install_lock_link"
        __install_lock_link=""
    elif [[ -n "$__install_lock_fd" ]]; then
        flock -u "$__install_lock_fd" 2>/dev/null || true
        eval "exec $__install_lock_fd>&-"
        __install_lock_fd=""
    fi
}

_enter_install_lock() {
    mkdir -p "$INSTALL_DIR" 2>/dev/null || true
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != "1" ]]; then
        __install_lock_fd=8
        { exec 8>"$INSTALL_DIR/.install.lock"; } 2>/dev/null || return 1
        flock -w 300 8 || return 1
        return 0
    fi
    __install_lock_link="$INSTALL_DIR/.install.lock.pid"
    local __owner __live __deadline __now
    __deadline=$(( $(date +%s) + 300 ))
    until ln -s "$$" "$__install_lock_link" 2>/dev/null; do
        if [[ "$(date +%s)" -ge "$__deadline" ]]; then
            __install_lock_link=""
            return 1
        fi
        __owner="$(readlink "$__install_lock_link" 2>/dev/null || true)"
        if [[ -z "$__owner" ]]; then
            # The link vanished after the failed `ln -s` (its holder released
            # it or a reaper removed it), or the path is not a symlink this
            # lock can attribute. Never unlink here: lock creators are not
            # serialized by the reap mutex, so an unlink could delete a live
            # lock taken meanwhile. Retry; an unattributable path fails
            # closed at the deadline.
            sleep 0.1
            continue
        fi
        case "$__owner" in
            *[!0-9]*) __live=0 ;;
            *) if kill -0 "$__owner" 2>/dev/null; then __live=1; else __live=0; fi ;;
        esac
        if [[ "$__live" == 1 ]]; then
            sleep 1
        elif ln -s "$$" "$__install_lock_link.reap" 2>/dev/null; then
            # Serialize stale-owner recovery so two contenders can't both reap
            # and then delete each other's live lock.
            # Unlink only if the link still holds the owner judged stale above
            # and that owner is still not live: a dead owner cannot release its
            # own link and only serialized reapers remove a stale one, so that
            # value is stable under this mutex. An absent link, or one naming a
            # different (possibly just-released) holder, is never removed.
            __now="$(readlink "$__install_lock_link" 2>/dev/null || true)"
            if [[ -n "$__now" && "$__now" == "$__owner" ]]; then
                case "$__now" in
                    *[!0-9]*) rm -f "$__install_lock_link" ;;
                    *) kill -0 "$__now" 2>/dev/null || rm -f "$__install_lock_link" ;;
                esac
            fi
            rm -f "$__install_lock_link.reap"
        else
            # Another contender is reaping. A reap mutex whose owner died
            # mid-reap is deliberately never reclaimed automatically (that
            # would reintroduce the check-then-unlink race); the run fails
            # closed at its deadline until the stale .reap link is removed.
            sleep 0.1
        fi
    done
}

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
            if declare -F _install_self_stage_plugin_name _install_self_stage_directory >/dev/null; then
                __ss_name="$(_install_self_stage_plugin_name)"
            else
                __ss_name="$(sed -n 's/.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$__ss_payload/plugin.json" 2>/dev/null | head -1)"
            fi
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
                if { if declare -F _install_self_stage_directory >/dev/null; then
                         _install_self_stage_directory "$__ss_stage"
                     else
                         mkdir -p "$__ss_stage"
                     fi; } && cp -a "$__ss_payload" "$__ss_stage/"; then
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

if [[ -z "${UV_HTTP_TIMEOUT:-}" ]]; then export UV_HTTP_TIMEOUT=60; fi

PKG_SRC_DIR="$PLUGIN_DIR/src/agent_pull_requests"
INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-pull-requests}"
VENV_DIR="$INSTALL_DIR/.venv"
LOCAL_BIN="$HOME/.local/bin"
VENV_PYTHON="$VENV_DIR/bin/python"
MANIFEST_PATH="$INSTALL_DIR/deploy-manifest.json"

# === install-contract:v3 versioned-venv (agent-pull-requests: .venv-as-symlink) ===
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
PACKAGE_VERSION="$SRC_VERSION"
SOURCE_RUNTIME_IDENTITY=""
VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
VENV_PYTHON="$VENV_DIR/bin/python"
LINK_PYTHON="$VENV_PYTHON"

_versioned_activate() {
    _source_runtime_unchanged || return 1
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || py="$LINK_DIR/bin/python"
    if ! "$VENV_PYTHON" -I -B -m agent_pull_requests --help >/dev/null; then
        _fail "Fresh runtime slot failed its health gate (versions/$SRC_VERSION) -- not activating"
        return 1
    fi
    if ! _versioned_mark_complete; then
        return 1
    fi
    local prev
    prev="$("$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" current 2>/dev/null || echo "")"
    _source_runtime_unchanged || return 1
    if ! "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" activate "$SRC_VERSION" --replace-nonlink --no-link; then
        _fail "Failed to activate versioned runtime slot (versions/$SRC_VERSION; marker-only, no .venv link)"
        return 1
    fi
    _ok "Runtime version $SRC_VERSION active (marker-only; versions/$SRC_VERSION)"
    if [[ -n "$prev" ]]; then
        "$VENV_PYTHON" "$vr" --root "$INSTALL_DIR" --link-name ".venv" gc --protect-pids --keep "$prev" 2>&1 | sed 's/^/  gc: /' || true
    else
        "$VENV_PYTHON" "$vr" --root "$INSTALL_DIR" --link-name ".venv" gc --protect-pids 2>&1 | sed 's/^/  gc: /' || true
    fi
}
# === end install-contract:v3 versioned-venv ===

_bootstrap_python() {
    [[ -n "${PULL_REQUESTS_BOOTSTRAP_PYTHON:-}" ]] ||
        _initialize_pull_requests_bootstrap Inspect || return
    printf '%s\n' "$PULL_REQUESTS_BOOTSTRAP_PYTHON"
}

_create_application_venv() (
    local support
    support="$(_pull_requests_installer_support)" || return
    . "$support/bootstrap-uv.sh" || return
    unset UV_CONFIG_FILE BASH_ENV ENV
    export UV_NO_CONFIG=1
    invoke_uv_bootstrap_environment "$BASH" --noprofile --norc -c '
        . "$1/installer-engine.sh" || exit
        _warn() { printf "%s\n" "$1" >&2; }
        new_signed_venv "$2" "$3" 3.12
    ' pull-requests-application-construction "$support" "$UV_CMD" "$VENV_DIR"
)

_source_runtime_identity() {
    local py
    py="$(_bootstrap_python)" || return 1
    "$py" -I -B "$SCRIPT_DIR/versioned_runtime_source.py" \
        --payload "${1:-$PLUGIN_DIR}" --package-version "$PACKAGE_VERSION" \
        --plugin agent-pull-requests --format json "${@:2}"
}

_initialize_source_runtime() {
    [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" || -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]] || return 0
    SOURCE_RUNTIME_IDENTITY="$(_source_runtime_identity)" || return 1
    if [[ "$SOURCE_RUNTIME_IDENTITY" == '{}' ]]; then
        _fail 'Source runtime identity disappeared during runtime selection'
        return 1
    fi
    local py
    py="$(_bootstrap_python)" || return 1
    SRC_VERSION="$("$py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_version"])' "$SOURCE_RUNTIME_IDENTITY")" || return 1
    VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
    VENV_PYTHON="$VENV_DIR/bin/python"
    LINK_PYTHON="$VENV_PYTHON"
}

_source_runtime_unchanged() {
    [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" || -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]] || return 0
    local identity expected="${SOURCE_RUNTIME_IDENTITY:-}"
    [[ -n "$expected" ]] || expected='{}'
    identity="$(_source_runtime_identity "$PLUGIN_DIR" --expected-runtime-version "$SRC_VERSION")" || return 1
    if [[ "$identity" != "$expected" ]]; then
        _fail 'Source runtime identity changed after runtime selection; refusing publication'
        return 1
    fi
}

_source_manifest_fields() {
    if [[ -z "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _source_runtime_unchanged || return 1
    fi
    [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]] || return 0
    printf '%s' "${SOURCE_RUNTIME_IDENTITY:1:${#SOURCE_RUNTIME_IDENTITY}-2}"
}

_payload_hash() {
    # Use the canonical fingerprint_source() (libs/versioned-runtime), not a
    # bespoke pyproject.toml-only hash: a prior audit (#5472) found exactly
    # this narrower scope on another adopter -- changing src/agent_pull_requests
    # WITHOUT touching pyproject.toml must still be detected as a content
    # change, or an installed slot could wrongly report `reuse` for a
    # genuinely different payload.
    #
    # Returns 0 with EMPTY output only for the two legitimate "nothing to
    # hash yet" cases (no bootstrap Python available on a first-ever
    # install; no declared roots exist at all) -- both already degrade the
    # same way the pre-fix hash did. Any OTHER failure (the fingerprint
    # command itself erroring, e.g. on an unsupported filesystem object)
    # returns NON-ZERO and prints to stderr: a caller must treat that as a
    # hard install failure, never silently proceed as if "no content
    # changed", which would be exactly the stale-slot-reuse this seam
    # exists to prevent.
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py
    py="$(_bootstrap_python)" || py=""
    [[ -n "$py" ]] || { printf ''; return 0; }
    local roots=()
    [[ -f "$PLUGIN_DIR/pyproject.toml" ]] && roots+=("$PLUGIN_DIR/pyproject.toml")
    [[ -d "$PKG_SRC_DIR" ]] && roots+=("$PKG_SRC_DIR")
    if [[ -d "$PLUGIN_DIR/libs" ]]; then
        local __f
        while IFS= read -r __f; do
            roots+=("$__f")
        done < <(find "$PLUGIN_DIR/libs" -name pyproject.toml 2>/dev/null | sort)
    fi
    # This plugin's own dependencies[] on shared libraries are resolved
    # live via [tool.uv.sources] `path = "..."` entries in pyproject.toml
    # (e.g. "../../libs/work-coalescing-singleton") -- never vendored --
    # so those libraries' OWN content is just as much a part of this
    # plugin's actual runtime payload as src/agent_pull_requests is.
    # Fingerprint each referenced library's COMPLETE directory (not just
    # its own pyproject.toml): a shared library's source changing without
    # a version bump here must still be detected as content drift.
    if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then
        local __rel __resolved
        while IFS= read -r __rel; do
            __resolved="$(cd "$PLUGIN_DIR" 2>/dev/null && cd "$__rel" 2>/dev/null && pwd)"
            [[ -n "$__resolved" ]] && roots+=("$__resolved")
        done < <(
            sed -n '/^\[tool\.uv\.sources\]/,/^\[/p' "$PLUGIN_DIR/pyproject.toml" |
            grep -o 'path[[:space:]]*=[[:space:]]*"[^"]*"' |
            sed -n 's/.*"\([^"]*\)".*/\1/p' |
            sort
        )
    fi
    [[ ${#roots[@]} -gt 0 ]] || { printf ''; return 0; }
    # Capture stdout (the hash) and stderr (diagnostics) SEPARATELY: a
    # bare `2>&1` would merge stderr into the returned hash even on
    # success, silently contaminating it if the command ever emits a
    # warning/notice on stderr while still exiting 0.
    local hash rc err_file err_text
    err_file="$(mktemp 2>/dev/null)" || err_file=""
    if [[ -n "$err_file" ]]; then
        hash="$("$py" "$vr" --root "$INSTALL_DIR" fingerprint "${roots[@]}" 2>"$err_file")"
        rc=$?
        err_text="$(cat "$err_file" 2>/dev/null)"
        rm -f "$err_file"
    else
        # mktemp unavailable -- fall back to the old merged-stream
        # behavior rather than failing outright.
        hash="$("$py" "$vr" --root "$INSTALL_DIR" fingerprint "${roots[@]}" 2>&1)"
        rc=$?
        err_text="$hash"
    fi
    if [[ "$rc" -ne 0 ]]; then
        _fail "Failed to compute payload fingerprint: $err_text"
        return 1
    fi
    printf '%s' "$hash"
}

_versioned_slot_clean() {
    _source_runtime_unchanged || return 1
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
    _source_runtime_unchanged
}

_versioned_mark_complete() {
    local actual_hash
    actual_hash="$(_payload_hash)" || return 1
    if [[ -n "${1:-}" && "$1" != "$actual_hash" ]]; then
        printf '%s\n' 'Payload changed during construction; completion refused' >&2
        return 1
    fi
    _source_runtime_unchanged || return 1
    _runtime_construction_complete "$actual_hash"
}

_versioned_is_complete() {
    _source_runtime_unchanged || return 1
    local expect_hash="${1:-}"
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 1
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py
    py="$(_bootstrap_python)" || return 1
    [[ -n "$py" ]] || return 1
    local args=("$vr" --root "$INSTALL_DIR" --link-name "$(basename "$LINK_DIR")" is-complete "$SRC_VERSION")
    if [[ -n "$expect_hash" ]]; then args+=(--expect-hash "$expect_hash"); fi
    "$py" "${args[@]}" >/dev/null 2>&1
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

_git_info() {
    local path="$1" commit branch dirty
    commit=$(git -C "$path" rev-parse --short HEAD 2>/dev/null || echo "unknown")
    branch=$(git -C "$path" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
    dirty="false"
    [[ -n "$(git -C "$path" status --porcelain 2>/dev/null)" ]] && dirty="true"
    echo "$commit $branch $dirty"
}

# shellcheck source=/dev/null
. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"

_install_hook_files() {
    local bin_hook_dir="$INSTALL_DIR/bin"
    mkdir -p "$bin_hook_dir"
    for h in killswitch_mutation.py bootstrap-check.ps1 bootstrap-check.sh bootstrap-killswitch-json-query.awk bootstrap-killswitch-uv.sh bootstrap-killswitch-python-version.txt bootstrap-killswitch-guard.ps1 bootstrap-killswitch-guard.sh; do
        [[ -f "$SCRIPT_DIR/$h" ]] && cp -f "$SCRIPT_DIR/$h" "$bin_hook_dir/$h"
    done
    _ok "Session-start hook: $bin_hook_dir/bootstrap-check.sh"
}

. "$SCRIPT_DIR/installer-bootstrap.sh"
PULL_REQUESTS_BOOTSTRAP_PYTHON=""
PULL_REQUESTS_UV=""
case "$ACTION" in
    install|update|provision) _initialize_pull_requests_bootstrap Prepare || exit $? ;;
    stamp)
        if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" ||
            -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
            _initialize_pull_requests_bootstrap Inspect || exit $?
        fi
        ;;
esac
if [[ -n "$PULL_REQUESTS_BOOTSTRAP_PYTHON" ]]; then
    UV_CMD="$PULL_REQUESTS_UV"
    export COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON="$PULL_REQUESTS_BOOTSTRAP_PYTHON"
fi
if [[ "$ACTION" == install || "$ACTION" == update || "$ACTION" == stamp || "$ACTION" == provision ]]; then
    _initialize_source_runtime || exit 1
fi
if [[ "$ACTION" == uninstall ]]; then
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    uninstall_state_preserving_runtime validate || exit 1
fi
if [[ "$ACTION" == "install" || "$ACTION" == "update" || "$ACTION" == "stamp" || "$ACTION" == "provision" || "$ACTION" == "uninstall" ]]; then
    if ! _enter_install_lock; then
        _fail "Timed out waiting for the install transaction lock: $INSTALL_DIR/.install.lock"
        exit 1
    fi
    trap '_exit_install_lock' EXIT INT TERM
fi
if [[ "$ACTION" == install || "$ACTION" == update || "$ACTION" == stamp || "$ACTION" == provision ]]; then
    _source_runtime_unchanged || exit 1
fi

case "$ACTION" in
    install|update|provision)
        . "$SCRIPT_DIR/installer-instance-reconcile.sh"
        reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        ;;
esac
if [[ "$ACTION" == "stamp" ]]; then
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
    snap_dir="$INSTALL_DIR/snapshots/$SRC_VERSION"
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" && ( -e "$snap_dir" || -L "$snap_dir" ) ]]; then
        snapshot_identity="$(_source_runtime_identity "$snap_dir" --expected-runtime-version "$SRC_VERSION")" || exit 1
        [[ "$snapshot_identity" == "$SOURCE_RUNTIME_IDENTITY" ]] || {
            _fail 'Existing source snapshot identity differs from the selected source; refusing replacement'
            exit 1
        }
    else
    snap_tmp="$snap_dir.tmp-$$"
    rm -rf -- "$snap_tmp"
    mkdir -p "$snap_tmp"
    cp -a "$PLUGIN_DIR/." "$snap_tmp/"
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
        snapshot_identity="$(_source_runtime_identity "$snap_tmp" --expected-runtime-version "$SRC_VERSION")" || exit 1
        [[ "$snapshot_identity" == "$SOURCE_RUNTIME_IDENTITY" ]] || { _fail 'Stamped source snapshot identity changed'; exit 1; }
    else
        rm -rf -- "$snap_tmp/.git" "$snap_tmp/.venv" "$snap_tmp/__pycache__" "$snap_tmp/build" "$snap_tmp/dist" "$snap_tmp/node_modules" "$snap_tmp/tests" "$snap_tmp/.pytest_cache" "$snap_tmp/.mypy_cache"
        rm -f -- "$snap_tmp/snapshot-provenance.json"
    fi
    _source_runtime_unchanged || exit 1
    mkdir -p "$(dirname "$snap_dir")"
    if [[ -z "$SOURCE_RUNTIME_IDENTITY" ]]; then
        printf '%s\n' "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" > "$snap_tmp/.payload-source"
    fi
    fi
    candidate=""
    [[ -n "$SOURCE_RUNTIME_IDENTITY" ]] || candidate="$snap_tmp"
    write_simple_binstub \
        "agent-pull-requests" "agent_pull_requests" "$INSTALL_DIR" "$LOCAL_BIN" "$INSTALL_DIR/bin" "scripts/install.sh" "AGENT_PULL_REQUESTS_NO_SELFPROVISION" \
        "$SCRIPT_DIR/resolve-runtime.ps1" "$SCRIPT_DIR/resolve-runtime.sh" "$candidate" || exit 1
    if [[ -n "${snap_tmp:-}" ]]; then
        rm -rf -- "$snap_dir"
        mv "$snap_tmp" "$snap_dir"
    fi
    _source_runtime_unchanged || exit 1
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
        source_python="$(_bootstrap_python)" || exit 1
        "$source_python" -I -B "$SCRIPT_DIR/versioned_runtime.py" --root "$INSTALL_DIR" \
            publish-redirects --payload-dir "$snap_dir" --version "$SRC_VERSION" \
            --expected-source-identity "$SOURCE_RUNTIME_IDENTITY" || exit 1
    else
        printf '%s\n' "$snap_dir" > "$INSTALL_DIR/payload-dir"
        printf '%s\n' "$SRC_VERSION" > "$INSTALL_DIR/stamped-version"
    fi
    _ok "Snapshot: $snap_dir"
    _install_hook_files
    _ok "Stamped: binstub on PATH; runtime provisions on first use."
    exit 0
fi

if [[ "$ACTION" == "status" ]]; then
    echo '=== agent-pull-requests status ==='
    [[ -x "$LINK_PYTHON" ]] && _ok "Runtime: $VENV_DIR" || _skip "Runtime missing: $VENV_DIR"
    [[ -x "$LOCAL_BIN/agent-pull-requests" ]] && _ok "Binstub: $LOCAL_BIN/agent-pull-requests" || _skip "Binstub missing: $LOCAL_BIN/agent-pull-requests"
    [[ -f "$MANIFEST_PATH" ]] && _ok "Deploy manifest: $MANIFEST_PATH" || _skip "Deploy manifest missing"
    exit 0
fi

if [[ "$ACTION" == "uninstall" ]]; then
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    uninstall_state_preserving_runtime || exit 1
    _ok 'agent-pull-requests runtime removed (durable, unknown and coordination state retained)'
    exit 0
fi

_step 'agent-pull-requests install'

if [[ ! -d "$PKG_SRC_DIR" ]]; then
    _fail "Package source not found at $PKG_SRC_DIR"
    exit 1
fi

UV_CMD="$PULL_REQUESTS_UV"
if [[ -z "$UV_CMD" ]]; then
    _fail 'uv is required but could not be resolved or acquired'
    exit 1
fi
mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
_ok "Directories: $INSTALL_DIR"
_install_hook_files

PAYLOAD_HASH="$(_payload_hash)" || exit 1
_versioned_slot_clean || exit 1
SLOT_ALREADY_COMPLETE="$_RUNTIME_CONSTRUCTION_REUSE"
if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
    if _versioned_is_complete "$PAYLOAD_HASH"; then
        SLOT_ALREADY_COMPLETE=1
        _skip "Runtime slot versions/$SRC_VERSION already matches the current payload"
    elif _versioned_is_complete; then
        _fail "Runtime slot versions/$SRC_VERSION is already complete for different payload content; bump the plugin version instead of rebuilding an immutable slot in place"
        if [[ "$FORCE" -eq 1 ]]; then
            _fail "--force cannot rebuild a complete immutable runtime slot in place"
        fi
        exit 1
    elif [[ -e "$VENV_DIR" ]]; then
        if ! _versioned_slot_clean; then
            exit 1
        fi
    fi
fi

if [[ "$SLOT_ALREADY_COMPLETE" -eq 0 && ( "$FORCE" -eq 1 || ! -x "$VENV_PYTHON" || ! -f "$VENV_DIR/pyvenv.cfg" ) ]]; then
    if ! _create_application_venv; then
        _fail "Venv creation failed -- $VENV_PYTHON not found"
        exit 1
    fi
    _ok 'Venv created'
elif [[ "$SLOT_ALREADY_COMPLETE" -eq 0 ]]; then
    _skip 'Venv already exists'
fi

if [[ "$SLOT_ALREADY_COMPLETE" -eq 0 ]]; then
    export INSTALLER_ENGINE_PAYLOAD_DIR_TO_SCRUB="$PLUGIN_DIR"
    if ! invoke_uv_pip_install_resilient "$UV_CMD" --python "$VENV_PYTHON" "$PLUGIN_DIR" --quiet; then
        _fail 'Failed to install agent-pull-requests package into venv'
        exit 1
    fi
    unset INSTALLER_ENGINE_PAYLOAD_DIR_TO_SCRUB
    _ok 'Package installed: agent-pull-requests'
fi

# Source manifest inputs are captured before activation.
if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
    _source_runtime_unchanged || exit 1
    SOURCE_MANIFEST_GIT="$(_git_info "$(dirname "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}")")" || exit 1
fi
_versioned_activate || exit 1
write_simple_binstub \
    "agent-pull-requests" "agent_pull_requests" "$INSTALL_DIR" "$LOCAL_BIN" "$INSTALL_DIR/bin" "scripts/install.sh" "AGENT_PULL_REQUESTS_NO_SELFPROVISION" \
    "$SCRIPT_DIR/resolve-runtime.ps1" "$SCRIPT_DIR/resolve-runtime.sh"
source_fields="$(_source_manifest_fields)" || exit 1
if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
    (
        _payload_hash() { printf '%s\n' "$PAYLOAD_HASH"; }
        _git_info() { printf '%s\n' "$SOURCE_MANIFEST_GIT"; }
        write_deploy_manifest "agent-pull-requests" "agent-pull-requests" "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$source_fields" "${COPILOT_PLUGIN_STAGED_FROM:-}" "$PACKAGE_VERSION"
    )
else
    write_deploy_manifest "agent-pull-requests" "agent-pull-requests" "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$source_fields" "${COPILOT_PLUGIN_STAGED_FROM:-}" "$PACKAGE_VERSION"
fi

echo ""
if "$LINK_PYTHON" -c 'import agent_pull_requests' 2>/dev/null; then
    _ok 'Verification: module imports successfully'
else
    _fail 'Verification: module import failed'
    exit 1
fi

if [[ -f "$INSTALL_DIR/watch-daemon.lock" || -f "$INSTALL_DIR/agent-pull-requests-watch.lock" || -d "$INSTALL_DIR/watch-state" ]]; then
    if restart_out="$(AGENT_PULL_REQUESTS_HOME="$INSTALL_DIR" "$LINK_PYTHON" -m agent_pull_requests restart --if-running --json)"; then
        if [[ "$restart_out" == *'"restarted": true'* ]]; then
            _ok 'Watch daemon restarted onto updated runtime'
        fi
    else
        _fail 'Watch daemon restart failed after runtime activation'
        exit 1
    fi
fi

case ":$PATH:" in
    *":$LOCAL_BIN:"*) _ok "PATH: $LOCAL_BIN is on PATH" ;;
    *) _step "Add $LOCAL_BIN to your PATH (e.g. in ~/.bashrc): export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

_ok 'agent-pull-requests install'
echo '  Try: agent-pull-requests --version'
exit 0
