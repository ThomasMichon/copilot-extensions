#!/usr/bin/env bash
# Install/update the agent-ssh runtime (Linux / WSL / macOS).
# Usage: ./install.sh [install|update|status|uninstall] [--force] [--install-dir DIR]

set -euo pipefail

_ok()   { printf '  [OK]   %s\n' "$1"; }
_skip() { printf '  [SKIP] %s\n' "$1"; }
_fail() { printf '  [FAIL] %s\n' "$1" >&2; }
_warn() { printf '  [WARN] %s\n' "$1" >&2; }
_step() { printf '  ...    %s\n' "$1"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Resolve a vendored library path (libs/<name>) across multiple layouts.
# Prints the resolved directory path to stdout (nothing else).
# Returns 0 if found, 1 if not. Mirrors plugins/agent-bridge/scripts/
# install.sh's identically-named helper -- needed here because
# ssh-manager, agent-procutil, and venue-copilot are now consumed as
# `uv`-editable canonical references (vendor-pointer-generalization
# effort, Phase 1): a dev checkout has no `$PLUGIN_DIR/libs/<lib>` copy
# at all for any of them.
_resolve_vendored_lib() {
    local lib_name="$1"
    local candidate python reader_dir capture

    # 1. Vendored inside agent-ssh (marketplace install layout)
    candidate="$PLUGIN_DIR/libs/$lib_name"
    if [[ -f "$candidate/pyproject.toml" ]]; then
        cd "$candidate" && pwd
        return 0
    fi
    if [[ -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
        _fail "Source-qualified payload is missing its materialized library: $lib_name"
        return 1
    fi

    # 2. Relative path (git checkout layout: plugins/agent-ssh/../../libs/<name>)
    candidate="$PLUGIN_DIR/../../libs/$lib_name"
    if [[ -f "$candidate/pyproject.toml" ]]; then
        cd "$candidate" && pwd
        return 0
    fi

    # 3. Optional registry lookup uses only prepared Python and bundled support.
    reader_dir="$SCRIPT_DIR"
    [[ -f "$reader_dir/resolve_effective_config.py" ]] ||
        reader_dir="$SCRIPT_DIR/../../agent-index/scripts"
    capture="$SCRIPT_DIR/native_capture.sh"
    [[ -f "$capture" ]] ||
        capture="$SCRIPT_DIR/../../../libs/agent-procutil/src/agent_procutil/native_capture.sh"
    if [[ -f "$HOME/.git-repos" ]]; then
        candidate="$(
            # Only the installer parent owns these transaction locks and settlement.
            trap - EXIT
            exec 5>&- 6>&- 7>&- 8>&- 9>&-
            unset BASH_ENV ENV
            [[ -f "$reader_dir/resolve_effective_config.py" &&
                -f "$reader_dir/config_schema.py" && -f "$reader_dir/config_yaml.py" &&
                -f "$capture" ]] || exit 1
            python="$(_bootstrap_python)" || exit
            . "$capture" || exit
            if capture_native_process 30 "$python" -I -S -B -X utf8 -c '
import pathlib, os, sys
sys.path.insert(0, sys.argv[1])
from resolve_effective_config import _load_yaml_mapping
state, reg = _load_yaml_mapping(pathlib.Path(sys.argv[2]))
if state != "ready":
    raise SystemExit(1)
repo = (reg or {}).get("repos", {}).get("copilot-extensions", {})
if repo:
    p = repo.get("path", os.path.join(reg.get("srcroot", ""), "copilot-extensions"))
    p = os.path.expanduser(p)
    lib = os.path.join(p, "libs", sys.argv[3])
    if os.path.isfile(os.path.join(lib, "pyproject.toml")):
        print(lib)
        raise SystemExit(0)
raise SystemExit(1)
' "$reader_dir" "$HOME/.git-repos" "$lib_name"; then
                printf '%s' "$__native_capture_output"
            else
                exit $?
            fi
        )" 2>/dev/null && {
            echo "$candidate"
            return 0
        }
    fi

    # 4. Common checkout path (repo exists but registry absent/stale)
    candidate="$HOME/src/copilot-extensions/libs/$lib_name"
    if [[ -f "$candidate/pyproject.toml" ]]; then
        cd "$candidate" && pwd
        return 0
    fi

    return 1
}
_resolve_ssh_manager() { _resolve_vendored_lib ssh-manager; }
_resolve_agent_procutil() { _resolve_vendored_lib agent-procutil; }
_resolve_dropin_registry() { _resolve_vendored_lib dropin-registry; }
_resolve_venue_copilot() { _resolve_vendored_lib venue-copilot; }
_resolve_zdd() { _resolve_vendored_lib zdd; }
_resolve_remote_login_shell() { _resolve_vendored_lib remote-login-shell; }
_resolve_fleet_contracts() { _resolve_vendored_lib fleet-contracts; }
_resolve_machine_transport() { _resolve_vendored_lib machine-transport; }
_resolve_plugin_resolve() { _resolve_vendored_lib plugin-resolve; }

_install_agent_ssh_package() {
    local agent_procutil_dir dropin_registry_dir ssh_manager_dir venue_copilot_dir zdd_dir remote_login_shell_dir fleet_contracts_dir machine_transport_dir plugin_resolve_dir
    agent_procutil_dir="$(_resolve_agent_procutil)" || {
        _fail 'Cannot locate agent-procutil library'
        return 1
    }
    dropin_registry_dir="$(_resolve_dropin_registry)" || {
        _fail 'Cannot locate dropin-registry library'
        return 1
    }
    ssh_manager_dir="$(_resolve_ssh_manager)" || {
        _fail 'Cannot locate ssh-manager library'
        return 1
    }
    venue_copilot_dir="$(_resolve_venue_copilot)" || {
        _fail 'Cannot locate venue-copilot library'
        return 1
    }
    zdd_dir="$(_resolve_zdd)" || {
        _fail 'Cannot locate zdd library'
        return 1
    }
    remote_login_shell_dir="$(_resolve_remote_login_shell)" || {
        _fail 'Cannot locate remote-login-shell library'
        return 1
    }
    fleet_contracts_dir="$(_resolve_fleet_contracts)" || {
        _fail 'Cannot locate fleet-contracts library'
        return 1
    }
    machine_transport_dir="$(_resolve_machine_transport)" || {
        _fail 'Cannot locate machine-transport library'
        return 1
    }
    plugin_resolve_dir="$(_resolve_plugin_resolve)" || {
        _fail 'Cannot locate plugin-resolve library'
        return 1
    }
    if [[ -n "${UV_CMD:-}" ]]; then
        local pkg_out
        # One transaction resolves every vendored lib via [tool.uv.sources];
        # each lib's [tool.uv] cache-keys rebuilds it when its source changes.
        if pkg_out=$(INSTALLER_ENGINE_PAYLOAD_DIR_TO_SCRUB="$PLUGIN_DIR" invoke_uv_pip_install_resilient "$UV_CMD" --python "$VENV_PYTHON" "$PLUGIN_DIR" --quiet); then
            return 0
        fi
        [[ -n "$pkg_out" ]] && printf '%s\n' "$pkg_out" >&2
        _fail 'Selected dependency installation failed'
        return 1
    fi
    _fail 'uv is required; unrestricted pip fallback is not supported'
    return 1
}

ACTION="${AGENT_SSH_ACTION:-install}"
FORCE=0
DRY_RUN="${AGENT_SSH_DRY_RUN:-0}"
INSTALL_DIR=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        install|update|status|uninstall|stamp|provision) ACTION="$1"; shift ;;
        --force) FORCE=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --install-dir) INSTALL_DIR="$2"; shift 2 ;;
        *) _fail "unknown argument: $1"; exit 2 ;;
    esac
done
# Honor an inherited action/flags across the install-contract:v4 self-stage:
# the arg loop above shifts "$@" empty before the self-stage re-execs, so a
# positional action (or --dry-run) would be lost. Carry them through via env.
export AGENT_SSH_ACTION="$ACTION"
export AGENT_SSH_DRY_RUN="$DRY_RUN"

if [[ "$ACTION" == uninstall && "$DRY_RUN" != 1 && -z "${COPILOT_EXTENSIONS_COMMAND_LIFECYCLE:-}" ]]; then
    INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-ssh}"
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    teardown_python="$(_uninstall_python)" || exit 1
    teardown_project="${COPILOT_PROJECT_DIR:-$PWD}"
    export COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT="$teardown_project"
    teardown_arguments=(uninstall --install-dir "$INSTALL_DIR")
    [[ "$FORCE" != 1 ]] || teardown_arguments+=(--force)
    exec "$teardown_python" -I -S -B -X utf8 "$SCRIPT_DIR/command_binding.py" \
        --payload-root "$PLUGIN_DIR" --plugin-id agent-ssh --legacy-root "$INSTALL_DIR" \
        --source-payload-root "$PLUGIN_DIR" --project-root "$teardown_project" \
        --teardown --run-lifecycle -- "$BASH" "$SCRIPT_DIR/install.sh" "${teardown_arguments[@]}"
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

# shellcheck source=/dev/null
. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if [[ -z "${UV_HTTP_TIMEOUT:-}" ]]; then export UV_HTTP_TIMEOUT=60; fi

PKG_SRC_DIR="$PLUGIN_DIR/src/agent_ssh"
INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-ssh}"
VENV_DIR="$INSTALL_DIR/.venv"
LOCAL_BIN="$HOME/.local/bin"
VENV_PYTHON="$VENV_DIR/bin/python"
STUB="$LOCAL_BIN/agent-ssh"
MANIFEST_PATH="$INSTALL_DIR/deploy-manifest.json"

# === install-contract:v3 versioned-venv (agent-ssh: .venv-as-symlink) ===
# Immutable per-version runtime (#581): build into versions/<version> and make the
# `.venv` path a symlink into it, so the binstub + manifest resolve through the
# link. CLI (no daemon). LINK_DIR = stable `.venv`; VENV_DIR = the versions/<v>
# slot. ALWAYS versioned -- the env opt-out (COPILOT_EXT_NO_VERSIONED /
# AGENT_SSH_VERSIONED) and the legacy in-place fork are retired;
# scripts/versioned_runtime.py owns the swap + migration + gc.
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
# Marker-only: retire the `.venv` symlink (uniform-runtime-resolution, #765).
# LINK_PYTHON now points at the versioned slot directly (the link is no longer
# created); LINK_DIR is kept ONLY to derive the `--link-name` for versioned_runtime
# so activate/gc can still find and REMOVE any pre-existing `.venv` link.
LINK_PYTHON="$VENV_PYTHON"

_versioned_activate() {
    _assert_source_runtime_identity || return 1
    # CLI (no daemon): health-gate the slot, swap the `.venv` symlink onto it
    # (first migration moves a legacy real `.venv` aside), gc keeping current +
    # previous-good. Returns non-zero on failure. No-op in legacy mode.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || py="$LINK_DIR/bin/python"
    if [[ ! -x "$py" ]]; then
        if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _fail "Source-qualified runtime interpreter is unavailable; refusing activation: $py"
            return 1
        fi
        return 0
    fi
    if ! "$VENV_PYTHON" -c 'import agent_ssh' 2>/dev/null; then
        _fail "Fresh runtime slot failed its health gate (versions/$SRC_VERSION) -- not activating"
        return 1
    fi
    _versioned_mark_complete || return 1
    _assert_source_runtime_identity || return 1
    local prev
    prev="$("$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" current 2>/dev/null || echo "")"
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
    return 0
}
# === end install-contract:v3 versioned-venv ===

_bootstrap_python() {
    if [[ "${ACTION:-}" == uninstall ]]; then
        . "$SCRIPT_DIR/uninstall-runtime.sh"
        _uninstall_python
        return
    fi
    [[ -n "${SSH_BOOTSTRAP_PYTHON:-}" ]] ||
        _initialize_ssh_bootstrap Inspect || return
    printf '%s\n' "$SSH_BOOTSTRAP_PYTHON"
}

_payload_hash() {
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _assert_source_runtime_identity || return 1
        local py
        py="$(_source_python)" || return 1
        "$py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_source"]["assembly_hash"])' "$SOURCE_RUNTIME_IDENTITY"
        return
    fi
    # Cheap payload fingerprint for the completion marker (#935): sha256 of
    # pyproject.toml + the vendored-lib version set. Detects a dev-checkout that
    # changed the payload WITHOUT bumping the version. Fails on any error.
    local __parts=""
    if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then __parts="$(cat "$PLUGIN_DIR/pyproject.toml")"; fi
    if [[ -d "$PLUGIN_DIR/libs" ]]; then
        local __f
        while IFS= read -r __f; do
            __parts="$__parts"$'\n'"$(cat "$__f")"
        done < <(find "$PLUGIN_DIR/libs" -name pyproject.toml 2>/dev/null | sort)
    fi
    # Fails (no output) when no SHA-256 implementation works: the caller must
    # then refuse to publish a slot without its fingerprint.
    local __d
    if command -v sha256sum >/dev/null 2>&1; then
        __d="$(printf '%s' "$__parts" | sha256sum 2>/dev/null)" || return 1
    elif command -v shasum >/dev/null 2>&1; then
        __d="$(printf '%s' "$__parts" | shasum -a 256 2>/dev/null)" || return 1
    elif command -v openssl >/dev/null 2>&1; then
        __d="$(printf '%s' "$__parts" | openssl dgst -sha256 -r 2>/dev/null)" || return 1
    else
        return 1
    fi
    __d="${__d%% *}"
    [[ "$__d" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$__d"
}

_versioned_slot_clean() {
    _assert_source_runtime_identity || return 1
    [[ "$VERSIONED_RUNTIME" == 1 ]] || {
        printf '%s\n' 'Construction requires a versioned runtime candidate' >&2; return 1;
    }
    local vr="$SCRIPT_DIR/versioned_runtime.py" py helpers
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        py="$(_source_python)" || return 1
    else
        py="$(_bootstrap_python)" || return 1
    fi
    [[ -n "$py" ]] || return 1
    if ! declare -F _runtime_construction_begin >/dev/null; then
        helpers="$("$py" -I "$vr" --root "$INSTALL_DIR" construction-shell --shell sh)" || return 1
        eval "$helpers"
    fi
    _runtime_construction_begin "$py" "$vr" "$INSTALL_DIR" "$SRC_VERSION" \
        "$(_payload_hash)" "$(basename "$LINK_DIR")" || return 1
    _assert_source_runtime_identity
}

_versioned_mark_complete() {
    _assert_source_runtime_identity || return 1
    local actual_hash
    actual_hash="$(_payload_hash)" || return 1
    if [[ -n "${1:-}" && "$1" != "$actual_hash" ]]; then
        printf '%s\n' 'Payload changed during construction; completion refused' >&2
        return 1
    fi
    _runtime_construction_complete "$actual_hash"
}

_source_python() {
    _bootstrap_python
}

_source_runtime_identity() {
    local payload="${1:-$PLUGIN_DIR}" expected="${2:-}" py
    py="$(_source_python)" || return 1
    local args=(-I -B "$SCRIPT_DIR/versioned_runtime_source.py"
        --payload "$payload" --package-version "$PACKAGE_VERSION" --plugin agent-ssh --format json)
    [[ -z "$expected" ]] || args+=(--expected-runtime-version "$expected")
    "$py" "${args[@]}"
}

_initialize_source_runtime() {
    SOURCE_RUNTIME_IDENTITY=""
    [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" || -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]] || return 0
    SOURCE_RUNTIME_IDENTITY="$(_source_runtime_identity)" || return 1
    local py
    py="$(_source_python)" || return 1
    SRC_VERSION="$("$py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_version"])' "$SOURCE_RUNTIME_IDENTITY")" || return 1
    VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
    VENV_PYTHON="$VENV_DIR/bin/python"
    LINK_PYTHON="$VENV_PYTHON"
}

_assert_source_runtime_identity() {
    local payload="${1:-$PLUGIN_DIR}" identity
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" || -e "$payload/runtime-source.json" || -L "$payload/runtime-source.json" ]]; then
        identity="$(_source_runtime_identity "$payload" "$SRC_VERSION")" || return 1
        if [[ "$identity" != "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _fail 'Source runtime identity changed after runtime selection; refusing publication'
            return 1
        fi
    fi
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

# Mirror pip's configured index to uv on a governed box (public PyPI TLS-blocked).
_ensure_uv_index() {
    [[ -n "${UV_INDEX_URL:-}${UV_DEFAULT_INDEX:-}" ]] && return 0
    local support py idx site_prefix=""
    support="$(_ssh_installer_support)" || return
    [[ -f "$support/installer_pip_index.py" ]] || {
        _fail 'The index reader is not prepared; use the owning source-preparation flow.'
        return 1
    }
    if [[ -n "${VIRTUAL_ENV:-}" && -f "$VIRTUAL_ENV/pyvenv.cfg" ]]; then
        site_prefix="$VIRTUAL_ENV"
    elif [[ -n "${CONDA_PREFIX:-}" && -d "$CONDA_PREFIX/conda-meta" ]]; then
        site_prefix="$CONDA_PREFIX"
    fi
    if [[ -n "$site_prefix" && "$site_prefix" != /* ]]; then
        site_prefix="$PWD/$site_prefix"
    fi
    py="$(_bootstrap_python)" || return
    idx="$(cd -- "$PLUGIN_DIR" && "$py" -I -B -X utf8 "$support/installer_pip_index.py" \
        --uv "$UV_CMD" --site-prefix "$site_prefix" </dev/null)" || return
    if [[ -n "$idx" ]]; then export UV_DEFAULT_INDEX="$idx"; _step "uv index derived from pip config (governed-feed bridge)"; fi
}

_create_application_venv() (
    local support
    support="$(_ssh_installer_support)" || return
    . "$support/bootstrap-uv.sh" || return
    unset UV_CONFIG_FILE BASH_ENV ENV
    export UV_NO_CONFIG=1
    invoke_uv_bootstrap_environment "$BASH" --noprofile --norc -c '
        . "$1/installer-engine.sh" || exit
        _warn() { printf "%s\n" "$1" >&2; }
        new_signed_venv "$2" "$3" 3.12
    ' ssh-application-construction "$support" "$UV_CMD" "$VENV_DIR"
)
_resolve_snapshot_installer_engine_source() {
    local ext="$1"
    local local_engine="$SCRIPT_DIR/installer-engine.$ext"
    if [[ -f "$local_engine" ]]; then
        printf '%s\n' "$local_engine"
    else
        printf '%s\n' "$PLUGIN_DIR/../../libs/installer-engine/installer-engine.$ext"
    fi
}

_materialize_snapshot_vendored_libs() {
    local snapshot_dir="$1"
    mkdir -p "$snapshot_dir/libs"
    local lib source destination
    for lib in agent-procutil dropin-registry ssh-manager venue-copilot zdd remote-login-shell fleet-contracts machine-transport plugin-resolve update-driver single-instance-lease configuration-layers cli-core killswitch; do
        source="$(_resolve_vendored_lib "$lib")" || {
            _fail "Cannot locate required snapshot library: $lib"
            return 1
        }
        destination="$snapshot_dir/libs/$lib"
        if [[ "$(cd "$source" && pwd)" == "$(cd "$destination" 2>/dev/null && pwd || printf '%s\n' '')" ]]; then
            continue
        fi
        if ! rm -rf "$destination"; then
            _fail "Failed to remove stale snapshot library path: $destination"
            return 1
        fi
        if ! cp -a "$source" "$destination"; then
            _fail "Failed to copy required snapshot library: $lib"
            return 1
        fi
    done
    local manifest
    for manifest in "$snapshot_dir/pyproject.toml" "$snapshot_dir"/libs/*/pyproject.toml; do
        if ! awk '
        BEGIN { split("agent-procutil dropin-registry ssh-manager venue-copilot zdd remote-login-shell fleet-contracts machine-transport plugin-resolve update-driver single-instance-lease configuration-layers cli-core killswitch", libs, " ") }
        /^\[/ { sources = ($0 ~ /^\[tool\.uv\.sources\][[:space:]]*$/) }
        sources && $0 !~ /^[[:space:]]*#/ {
            for (i in libs) {
                pattern = "path[[:space:]]*=[[:space:]]*\"\\.\\./\\.\\./libs/" libs[i] "\""
                gsub(pattern, "path = \"libs/" libs[i] "\"")
            }
            if ($0 ~ /path[[:space:]]*=[[:space:]]*"/) {
                sub(/,[[:space:]]*editable[[:space:]]*=[[:space:]]*true/, "")
            }
        }
        { print }
        ' "$manifest" > "$manifest.tmp"; then
            _fail 'Failed to materialize snapshot dependency sources'
            return 1
        fi
        mv -f "$manifest.tmp" "$manifest" || return 1
    done
}

_materialize_snapshot_installer_engine() {
    local snapshot_dir="$1"
    mkdir -p "$snapshot_dir/scripts"
    local ext source destination
    for ext in ps1 sh; do
        source="$(_resolve_snapshot_installer_engine_source "$ext")"
        destination="$snapshot_dir/scripts/installer-engine.$ext"
        if [[ "$(cd "$(dirname "$source")" && pwd)/$(basename "$source")" != "$(cd "$(dirname "$destination")" && pwd)/$(basename "$destination")" ]]; then
            cp -f "$source" "$destination"
        fi
    done
    local name support
    support="$(_ssh_installer_support)" || return 1
    for name in installer_pip_index.py installer_dependency_policy.py installer_dependency_config.py \
        resolve_effective_config.py config_schema.py config_yaml.py \
        bootstrap-uv.sh bootstrap-uv.ps1 installer-instance-python-version.txt \
        native_owned.sh native_capture.sh bootstrap-capture.ps1 bootstrap-capture.exe; do
        source="$SCRIPT_DIR/$name"
        if [[ ! -f "$source" ]]; then
            case "$name" in
                native_owned.sh|native_capture.sh)
                    source="$snapshot_dir/libs/agent-procutil/src/agent_procutil/$name"
                    if [[ ! -f "$source" ]]; then
                        source="$SCRIPT_DIR/../../../libs/agent-procutil/src/agent_procutil/$name"
                    fi ;;
                resolve_effective_config.py|config_schema.py|config_yaml.py)
                    source="$SCRIPT_DIR/../../agent-index/scripts/$name" ;;
                *) source="$support/$name" ;;
            esac
        fi
        if [[ ! -f "$source" && "$name" == bootstrap-capture.* ]]; then
            source="$SCRIPT_DIR/_bootstrap_python/$name"
        fi
        [[ -f "$source" ]] || {
            _fail "Snapshot installer support is unavailable: $name"; return 1;
        }
        destination="$snapshot_dir/scripts/$name"
        if [[ "$source" != "$destination" ]]; then
            cp -f "$source" "$destination" || return 1
        fi
    done
    local install_sh="$snapshot_dir/scripts/install.sh"
    if [[ -f "$install_sh" ]]; then
        sed 's|\. "\$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"|. "$SCRIPT_DIR/installer-engine.sh"|g' "$install_sh" > "$install_sh.tmp"
        mv -f "$install_sh.tmp" "$install_sh"
    fi
    local install_ps1="$snapshot_dir/scripts/install.ps1"
    if [[ -f "$install_ps1" ]]; then
        sed "s|\. (Join-Path \$PSScriptRoot '..\\\\..\\\\..\\\\libs\\\\installer-engine\\\\installer-engine.ps1')|. (Join-Path \$PSScriptRoot 'installer-engine.ps1')|g" "$install_ps1" > "$install_ps1.tmp"
        mv -f "$install_ps1.tmp" "$install_ps1"
    fi
}

_snapshot_source_marker() {
    printf '%s\n' "$1/.source-payload-path"
}

_snapshot_version_marker() {
    printf '%s\n' "$1/.snapshot-version"
}

_current_snapshot() {
    cat "$INSTALL_DIR/payload-dir" 2>/dev/null || true
}

_write_stamped_version_marker() {
    printf '%s\n' "$SRC_VERSION" > "$INSTALL_DIR/stamped-version.$$.tmp"
    mv -f "$INSTALL_DIR/stamped-version.$$.tmp" "$INSTALL_DIR/stamped-version"
}

_acquire_stamp_publication_lock() {
    local lock_base="$INSTALL_DIR/.stamp-publication.lock"
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != "1" ]]; then
        exec 8>"$lock_base"
        flock 8
        STAMP_PUBLICATION_LOCK_MODE="flock"
        return 0
    fi
    local lock_dir="${lock_base}.d" owner_file
    owner_file="$lock_dir/owner"
    if mkdir "$lock_dir" 2>/dev/null; then
        if ! printf '%s\n' "$$" > "$owner_file"; then
            rm -rf "$lock_dir" 2>/dev/null || true
            _fail "Failed to initialize stamp-publication lock owner: $owner_file"
            return 1
        fi
        STAMP_PUBLICATION_LOCK_MODE="directory"
        STAMP_PUBLICATION_LOCK_PATH="$lock_dir"
        return 0
    fi
    local owner
    owner="$(cat "$owner_file" 2>/dev/null || true)"
    if [[ -z "$owner" ]]; then
        _fail "stamp-publication lock exists without an owner file; refusing unsafe no-flock recovery: $lock_dir"
        return 1
    fi
    if kill -0 "$owner" 2>/dev/null; then
        _fail "stamp-publication lock already held by pid $owner (no-flock fallback cannot wait safely): $lock_dir"
    else
        _fail "stale stamp-publication lock belongs to dead pid $owner; refusing unsafe no-flock recovery: $lock_dir"
    fi
    return 1
}

_release_stamp_publication_lock() {
    if [[ "${STAMP_PUBLICATION_LOCK_MODE:-}" == "directory" ]]; then
        local owner
        owner="$(cat "${STAMP_PUBLICATION_LOCK_PATH:-}/owner" 2>/dev/null || true)"
        if [[ "$owner" == "$$" ]]; then
            rm -rf "${STAMP_PUBLICATION_LOCK_PATH:-}"
        else
            unset STAMP_PUBLICATION_LOCK_PATH
            unset STAMP_PUBLICATION_LOCK_MODE
            return 0
        fi
        unset STAMP_PUBLICATION_LOCK_PATH
    elif [[ "${STAMP_PUBLICATION_LOCK_MODE:-}" == "flock" ]]; then
        flock -u 8 2>/dev/null || true
        exec 8>&-
    fi
    unset STAMP_PUBLICATION_LOCK_MODE
}

_version_sort_key() {
    awk '
      {
        original = $0
        if (original ~ /^[0-9]+\.[0-9]+\.[0-9]+(-dev[0-9]+)?$/) {
          count = split(original, part, /[.-]/)
          phase = (count == 4) ? 0 : 1
          dev = (count == 4) ? part[4] : "dev0"
          sub(/^dev/, "", dev)
          printf "0:%020d.%020d.%020d.%d.%020d\n", part[1] + 0, part[2] + 0, part[3] + 0, phase, dev + 0
          next
        }
        print "1:" original
      }
    ' <<<"$1"
}

_version_gt() {
    local left right
    left="$(_version_sort_key "$1")"
    right="$(_version_sort_key "$2")"
    [[ "$left" > "$right" ]]
}

_published_snapshot_is_newer() {
    local current_snapshot="$1" source_path="$2" source_version="$3"
    [[ -n "$current_snapshot" && -d "$current_snapshot" ]] || return 1
    [[ -f "$(_snapshot_source_marker "$current_snapshot")" ]] || return 1
    [[ -f "$(_snapshot_version_marker "$current_snapshot")" ]] || return 1
    local current_source current_version
    current_source="$(cat "$(_snapshot_source_marker "$current_snapshot")" 2>/dev/null || true)"
    current_version="$(cat "$(_snapshot_version_marker "$current_snapshot")" 2>/dev/null || true)"
    [[ -n "$current_source" && -n "$current_version" ]] || return 1
    [[ "$current_source" == "$source_path" ]] || return 1
    _version_gt "$current_version" "$source_version"
}

_snapshot_is_reusable() {
    local current_snapshot="$1" source_kind="$2" source_path="$3" source_version="$4"
    [[ "$source_kind" != "local" ]] || return 1
    [[ -n "$current_snapshot" && -d "$current_snapshot" ]] || return 1
    [[ -n "$SOURCE_RUNTIME_IDENTITY" || -f "$current_snapshot/snapshot-provenance.json" ]] || return 1
    local rel
    for rel in \
        "scripts/installer-engine.sh" \
        "scripts/installer-engine.ps1" \
        "libs/agent-procutil/pyproject.toml" \
        "libs/ssh-manager/pyproject.toml" \
        "libs/venue-copilot/pyproject.toml" \
        "libs/zdd/pyproject.toml" \
        "libs/remote-login-shell/pyproject.toml" \
        "libs/fleet-contracts/pyproject.toml" \
        "libs/machine-transport/pyproject.toml" \
        "libs/plugin-resolve/pyproject.toml" \
        "libs/cli-core/pyproject.toml" \
        "libs/killswitch/pyproject.toml"
    do
        [[ -f "$current_snapshot/$rel" ]] || return 1
    done
    [[ -f "$(_snapshot_version_marker "$current_snapshot")" ]] || return 1
    [[ "$(cat "$(_snapshot_version_marker "$current_snapshot")" 2>/dev/null || true)" == "$source_version" ]] || return 1
    [[ -f "$(_snapshot_source_marker "$current_snapshot")" ]] || return 1
    [[ "$(cat "$(_snapshot_source_marker "$current_snapshot")" 2>/dev/null || true)" == "$source_path" ]] || return 1
}

_deploy_binstub() {
    write_simple_binstub \
        "agent-ssh" \
        "agent_ssh" \
        "$INSTALL_DIR" \
        "$LOCAL_BIN" \
        "$INSTALL_DIR/bin" \
        "scripts/install.sh" \
        "AGENT_SSH_NO_SELFPROVISION" \
        "$SCRIPT_DIR/resolve-runtime.ps1" \
        "$SCRIPT_DIR/resolve-runtime.sh" "${1:-}" "${2:-}" "${3:-}"
}

# === install-transaction lock (fail-closed) ===
# Serializes every mutating action of this runtime (stamp/install/update/
# provision): an exclusive lock on $INSTALL_DIR/.install.lock (flock on fd 7, or
# an exact-path PID receipt fallback where flock is unavailable) held for the whole build +
# publish transaction. A concurrent run waits up to the timeout
# (COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC, default 300s) and then FAILS -- it
# never proceeds unlocked. The OS drops the flock if this process dies; a dead
# owner's receipt is reclaimed; legacy dangling PID symlinks remain readable.
__install_lock_link=""
__install_lock_fd=""

_install_lock_timeout() {
    local __t="${COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC:-}"
    case "$__t" in
        ''|*[!0-9]*) __t=300 ;;
    esac
    [[ "$__t" -gt 0 ]] 2>/dev/null || __t=300
    printf '%s' "$__t"
}

_create_install_lock_owner() {
    local __path="$1" __private __result=1
    __private="$(mktemp -d "$INSTALL_DIR/.install-lock-create.XXXXXX")" || return 1
    # link(1), unlike ln(1), creates exactly the named entry, never a child
    # beneath an existing directory or directory symlink (also on BSD/macOS).
    if printf 'copilot-extensions.install-lock-pid:v1:%s\n' "$$" > "$__private/owner" &&
       link "$__private/owner" "$__path" 2>/dev/null; then
        __result=0
    fi
    # The published link is a second, independent directory entry on the same
    # inode: once link(1) above succeeds, admission already happened and must
    # be reported regardless of what happens to this private staging
    # directory next. A concurrent purge is free to reclaim unreferenced
    # staging scratch at any time (it never follows the published link), so a
    # best-effort cleanup failure here must never flip a successful
    # publication back into a reported failure -- that would abandon the
    # mutex this call just admitted, with nothing left to ever release it.
    rm -f "$__private/owner" 2>/dev/null
    rmdir "$__private" 2>/dev/null
    return "$__result"
}

_read_install_lock_owner() {
    local __path="$1" __private __record="" __owner="" __result=1
    if [[ -L "$__path" ]]; then
        # Legacy PID symlinks represent IDs, not references to existing filesystem nodes.
        [[ ! -e "$__path" ]] || return 1
        __private="$(mktemp -d "$INSTALL_DIR/.install-lock-read.XXXXXX")" || return 1
        # Preserve target bytes before command substitution can trim newlines.
        if readlink "$__path" > "$__private/owner" &&
           [[ -L "$__path" && ! -e "$__path" ]] &&
           ! IFS= LC_ALL=C read -r -d '' -n 65 __record < "$__private/owner" &&
           [[ "$__record" == *$'\n' ]]; then
            __owner="${__record%$'\n'}"
            case "$__owner" in
                *[!0-9]*|"") ;;
                *) __result=0 ;;
            esac
        fi
        rm -f "$__private/owner" || __result=1
        rmdir "$__private" || __result=1
        [[ "$__result" != 0 ]] || printf '%s\n' "$__owner"
        return "$__result"
    fi
    [[ -f "$__path" ]] || return 1
    __private="$(mktemp -d "$INSTALL_DIR/.install-lock-read.XXXXXX")" || return 1
    # Capture the inode before opening it. A raced FIFO/device/link remains
    # non-regular in this private snapshot and cannot cause a blocking open.
    if link "$__path" "$__private/owner" 2>/dev/null &&
       [[ -f "$__private/owner" && ! -L "$__private/owner" && ! -L "$__path" &&
          "$__private/owner" -ef "$__path" ]]; then
        # A NUL delimiter reports NUL instead of silently dropping it.
        # Only EOF within the byte bound can yield a complete receipt.
        if ! IFS= LC_ALL=C read -r -d '' -n 65 __record < "$__private/owner" &&
           [[ "$__record" == *$'\n' ]]; then
            __record="${__record%$'\n'}"
            case "$__record" in
                copilot-extensions.install-lock-pid:v1:*)
                    __owner="${__record#copilot-extensions.install-lock-pid:v1:}"
                    case "$__owner" in
                        *[!0-9]*|"") ;;
                        *) __result=0 ;;
                    esac
                    ;;
            esac
        fi
    fi
    rm -f "$__private/owner" || __result=1
    rmdir "$__private" || __result=1
    [[ "$__result" != 0 ]] || printf '%s\n' "$__owner"
    return "$__result"
}

_exit_install_lock() {
    if [[ -n "$__install_lock_link" ]]; then
        local __owner
        __owner="$(_read_install_lock_owner "$__install_lock_link" 2>/dev/null || true)"
        [[ "$__owner" == "$$" ]] && rm -f "$__install_lock_link"
        __install_lock_link=""
    elif [[ -n "$__install_lock_fd" ]]; then
        flock -u "$__install_lock_fd" 2>/dev/null || true
        eval "exec $__install_lock_fd>&-"
        __install_lock_fd=""
    fi
}

_enter_install_lock() {
    local __timeout="${1:-$(_install_lock_timeout)}"
    mkdir -p "$INSTALL_DIR" 2>/dev/null || return 1
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != "1" ]]; then
        { exec 7>"$INSTALL_DIR/.install.lock"; } 2>/dev/null || return 1
        if ! flock -w "$__timeout" 7; then
            exec 7>&-
            return 1
        fi
        __install_lock_fd=7
        return 0
    fi
    if ! command -v link >/dev/null 2>&1 || ! command -v mktemp >/dev/null 2>&1; then
        _fail "PID-fallback install admission requires link(1) and mktemp; refusing to proceed unlocked"
        return 1
    fi
    local __link="$INSTALL_DIR/.install.lock.pid" __deadline __owner __live __acquired
    __deadline=$(( $(date +%s) + __timeout ))
    # Always attempt admission once before enforcing the deadline: computing
    # the deadline and this loop's own `date +%s` are two separate calls, so a
    # short timeout (e.g. 1s) can straddle a second boundary between them and
    # make a pre-check-only loop condition skip even an uncontended
    # acquisition. Checking the deadline only after the first attempt (below)
    # removes that race.
    while :; do
        __live=0
        if _create_install_lock_owner "$__link.reap"; then
            # Admission and stale cleanup share this mutex; no acquirer may
            # replace the owner between a reaper's read and unlink.
            __acquired=0
            if _create_install_lock_owner "$__link"; then
                __acquired=1
            else
                __owner="$(_read_install_lock_owner "$__link" 2>/dev/null || true)"
                case "$__owner" in
                    *[!0-9]*|"") ;; # Missing or malformed evidence never authorizes deletion.
                    *)
                        if kill -0 "$__owner" 2>/dev/null; then
                            __live=1
                        elif [[ "$(_read_install_lock_owner "$__link" 2>/dev/null || true)" == "$__owner" ]] &&
                             rm -f "$__link" && _create_install_lock_owner "$__link"; then
                            __acquired=1
                        fi
                        ;;
                esac
            fi
            if [[ "$__acquired" == 1 ]]; then
                __install_lock_link="$__link"
            fi
            if ! rm -f "$__link.reap"; then
                _exit_install_lock
                return 1
            fi
            [[ "$__acquired" != 1 ]] || return 0
        fi
        # A dead admission-mutex owner requires explicit repair, never another reaper.
        [[ "$(date +%s)" -lt "$__deadline" ]] || break
        if [[ "$__live" == 1 ]]; then sleep 1; else sleep 0.1; fi
    done
    return 1
}
# === end install-transaction lock ===

PACKAGE_VERSION="$SRC_VERSION"
. "$SCRIPT_DIR/installer-bootstrap.sh"
case "$ACTION:${DRY_RUN:-0}" in
    install:0|update:0|provision:0) _initialize_ssh_bootstrap Prepare || exit $? ;;
    stamp:*|status:*)
        if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" ||
            -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
            _initialize_ssh_bootstrap Inspect || exit $?
        fi
        ;;
esac
_initialize_source_runtime || exit 1
if [[ "$ACTION" == uninstall ]]; then
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    uninstall_state_preserving_runtime 1 validate || exit 1
fi
case "$ACTION:${DRY_RUN:-0}" in
    uninstall:1) ;;
    install:*|update:*|stamp:*|provision:*|uninstall:*)
        if ! _enter_install_lock; then
            _fail "Could not acquire the install transaction lock ($INSTALL_DIR/.install.lock) within $(_install_lock_timeout)s -- another install is still running; refusing to proceed unlocked"
            exit 1
        fi
        trap '_exit_install_lock' EXIT
        trap '_exit_install_lock; exit 130' INT
        trap '_exit_install_lock; exit 143' TERM
        ;;
esac
_assert_source_runtime_identity || exit 1

case "$ACTION:${DRY_RUN:-0}" in
    install:0|update:0|provision:0)
        . "$SCRIPT_DIR/installer-instance-reconcile.sh"
        reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        ;;
esac
# Cheap 'stamp': splat the binstub + payload marker, defer the venv build to first
# use (fits a sessionStart hook's grace window). No venv, no uv.
if [[ "$ACTION" == "stamp" ]]; then
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
    SOURCE_PATH="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    SOURCE_KIND="$(_source_kind "$SOURCE_PATH")"
    _acquire_stamp_publication_lock || exit 1
    _assert_source_runtime_identity || exit 1
    trap '_release_stamp_publication_lock; _exit_install_lock' EXIT
    CURRENT_SNAPSHOT="$(_current_snapshot)"
    if _published_snapshot_is_newer "$CURRENT_SNAPSHOT" "$SOURCE_PATH" "$SRC_VERSION"; then
        _skip "Published snapshot $CURRENT_SNAPSHOT is newer than $SRC_VERSION; leaving payload-dir unchanged"
        _deploy_binstub
        exit 0
    fi
    if _snapshot_is_reusable "$CURRENT_SNAPSHOT" "$SOURCE_KIND" "$SOURCE_PATH" "$SRC_VERSION"; then
        _assert_source_runtime_identity "$CURRENT_SNAPSHOT" || exit 1
        if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
            _deploy_binstub || exit 1
        else
            _deploy_binstub "$CURRENT_SNAPSHOT" "${CURRENT_SNAPSHOT##*/}" "$SRC_VERSION" || exit 1
        fi
        if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
            source_python="$(_source_python)" || exit 1
            _assert_source_runtime_identity || exit 1
            "$source_python" -I -B "$SCRIPT_DIR/versioned_runtime.py" --root "$INSTALL_DIR" \
                publish-redirects --payload-dir "$CURRENT_SNAPSHOT" --version "$SRC_VERSION" \
                --expected-source-identity "$SOURCE_RUNTIME_IDENTITY" || exit 1
        else
            printf '%s\n' "$CURRENT_SNAPSHOT" > "$INSTALL_DIR/payload-dir.$$.tmp"
            mv -f "$INSTALL_DIR/payload-dir.$$.tmp" "$INSTALL_DIR/payload-dir"
            _write_stamped_version_marker
        fi
        _ok "Stamped: reused snapshot $CURRENT_SNAPSHOT"
        exit 0
    fi
    SNAPSHOT_DIR="$INSTALL_DIR/snapshots/$SRC_VERSION-$(date -u +%Y%m%dT%H%M%S)-$$"
    SNAPSHOT_TMP="$SNAPSHOT_DIR.tmp-$$"
    rm -rf "$SNAPSHOT_TMP"
    mkdir -p "$SNAPSHOT_TMP"
    shopt -s dotglob nullglob
    for entry in "$PLUGIN_DIR"/*; do
        case "${entry##*/}" in
            .git|__pycache__|.pytest_cache|.venv|tests|snapshot-provenance.json)
                [[ -n "$SOURCE_RUNTIME_IDENTITY" ]] || continue ;;
        esac
        if ! cp -a "$entry" "$SNAPSHOT_TMP/"; then
            shopt -u dotglob nullglob
            rm -rf "$SNAPSHOT_TMP"
            _fail "Failed to copy snapshot payload entry: ${entry##*/}"
            exit 1
        fi
    done
    shopt -u dotglob nullglob
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
        _assert_source_runtime_identity "$SNAPSHOT_TMP" || exit 1
        _assert_source_runtime_identity || exit 1
    else
        _materialize_snapshot_vendored_libs "$SNAPSHOT_TMP" || {
            rm -rf "$SNAPSHOT_TMP"
            exit 1
        }
        _materialize_snapshot_installer_engine "$SNAPSHOT_TMP" || exit 1
        printf '%s\n' "$SOURCE_PATH" > "$(_snapshot_source_marker "$SNAPSHOT_TMP")"
        printf '%s\n' "$SRC_VERSION" > "$(_snapshot_version_marker "$SNAPSHOT_TMP")"
    fi
    CURRENT_SNAPSHOT="$(_current_snapshot)"
    if _published_snapshot_is_newer "$CURRENT_SNAPSHOT" "$SOURCE_PATH" "$SRC_VERSION"; then
        rm -rf "$SNAPSHOT_TMP"
        _skip "Published snapshot $CURRENT_SNAPSHOT is newer than $SRC_VERSION; skipping older snapshot publication"
        _deploy_binstub
        exit 0
    fi
    mv -f "$SNAPSHOT_TMP" "$SNAPSHOT_DIR"
    _assert_source_runtime_identity "$SNAPSHOT_DIR" || exit 1
    _assert_source_runtime_identity || exit 1
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
        _deploy_binstub || exit 1
    else
        _deploy_binstub "$SNAPSHOT_DIR" "${SNAPSHOT_DIR##*/}" "$SRC_VERSION" || exit 1
    fi
    if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
        source_python="$(_source_python)" || exit 1
        "$source_python" -I -B "$SCRIPT_DIR/versioned_runtime.py" --root "$INSTALL_DIR" \
            publish-redirects --payload-dir "$SNAPSHOT_DIR" --version "$SRC_VERSION" \
            --expected-source-identity "$SOURCE_RUNTIME_IDENTITY" || exit 1
    else
        printf '%s\n' "$SNAPSHOT_DIR" > "$INSTALL_DIR/payload-dir.$$.tmp"
        mv -f "$INSTALL_DIR/payload-dir.$$.tmp" "$INSTALL_DIR/payload-dir"
        _write_stamped_version_marker
    fi
    _ok "Stamped: binstub on PATH; runtime provisions on first use."
    exit 0
fi

if [[ "$ACTION" == "status" ]]; then
    echo '=== agent-ssh status ==='
    [[ -x "$LINK_PYTHON" ]] && _ok "Runtime: $VENV_DIR" || _skip "Runtime missing: $VENV_DIR"
    [[ -x "$STUB" ]] && _ok "Binstub: $STUB" || _skip "Binstub missing: $STUB"
    [[ -f "$MANIFEST_PATH" ]] && _ok "Deploy manifest: $MANIFEST_PATH" || _skip "Deploy manifest missing"
    exit 0
fi

if [[ "$ACTION" == "uninstall" ]]; then
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    uninstall_state_preserving_runtime "$DRY_RUN" || exit 1
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "agent-ssh uninstall dry run complete -- nothing was changed"
        exit 0
    fi
    _ok 'agent-ssh runtime removed (durable, unknown and coordination state retained)'
    exit 0
fi

_step 'agent-ssh install'

if [[ ! -d "$PKG_SRC_DIR" ]]; then
    _fail "Package source not found at $PKG_SRC_DIR"
    exit 1
fi

UV_CMD="$SSH_INSTALLER_UV"

mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
_ok "Directories: $INSTALL_DIR"

# -- Deploy the session-start hook (version-gated runtime reconcile) --
# hooks.json runs ~/.agent-ssh/bin/bootstrap-check.sh at session start; it
# re-runs this installer only when the deployed version drifts from the payload.
BIN_HOOK_DIR="$INSTALL_DIR/bin"
mkdir -p "$BIN_HOOK_DIR"
for h in killswitch_mutation.py bootstrap-check.ps1 bootstrap-check.sh bootstrap-killswitch-json-query.awk bootstrap-killswitch-uv.sh bootstrap-killswitch-python-version.txt bootstrap-killswitch-guard.ps1 bootstrap-killswitch-guard.sh emit-mesh-pointer.ps1 emit-mesh-pointer.sh; do
    [ -f "$SCRIPT_DIR/$h" ] && cp -f "$SCRIPT_DIR/$h" "$BIN_HOOK_DIR/$h"
done
_ok "Session-start hook: $BIN_HOOK_DIR/bootstrap-check.sh"

_versioned_slot_clean || exit 1
if [[ "$_RUNTIME_CONSTRUCTION_REUSE" != 1 ]]; then
_ensure_uv_index || exit 1
if [[ "$FORCE" -eq 1 || ! -x "$VENV_PYTHON" ]]; then
    _versioned_slot_clean
    _create_application_venv || {
        _fail "Failed to create managed venv at $VENV_DIR"
        exit 1
    }
    if [[ ! -x "$VENV_PYTHON" ]]; then
        _fail "Venv creation failed -- $VENV_PYTHON not found"
        exit 1
    fi
    _ok 'Venv created'
else
    _skip 'Venv already exists'
fi

if ! (cd -- "$PLUGIN_DIR" && _install_agent_ssh_package); then
    _fail 'Failed to install agent-ssh package into venv'
    exit 1
fi
_ok 'Package installed: agent-ssh'

fi

# Versioned layout (#581): health-gate the slot + swap the `.venv` symlink.
# Source manifest inputs are captured before activation.
if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
    _assert_source_runtime_identity || exit 1
    SOURCE_MANIFEST_HASH="$(_payload_hash)" || exit 1
    SOURCE_MANIFEST_PATH="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    if [[ -f "$(_snapshot_source_marker "$PLUGIN_DIR")" ]]; then
        SOURCE_MANIFEST_PATH="$(cat "$(_snapshot_source_marker "$PLUGIN_DIR")")" || exit 1
    fi
    SOURCE_MANIFEST_GIT="$(_git_info "$(dirname "$SOURCE_MANIFEST_PATH")")" || exit 1
fi
if [[ "$DRY_RUN" == 0 && ( "$ACTION" == install || "$ACTION" == update ) &&
      -z "${SOURCE_RUNTIME_IDENTITY:-}${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
    "$VENV_PYTHON" -I -B -m agent_ssh.legacy_payload "$INSTALL_DIR" "$PLUGIN_DIR" || exit 1
fi
_versioned_activate || exit 1

if [[ -z "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then _assert_source_runtime_identity || exit 1; fi
_deploy_binstub

SOURCE_PATH="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
    SOURCE_PATH="$SOURCE_MANIFEST_PATH"
elif [[ -f "$(_snapshot_source_marker "$PLUGIN_DIR")" ]]; then
    SOURCE_PATH="$(cat "$(_snapshot_source_marker "$PLUGIN_DIR")" 2>/dev/null || printf '%s\n' "$SOURCE_PATH")"
fi
SOURCE_FIELDS=""
if [[ -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
    SOURCE_FIELDS="${SOURCE_RUNTIME_IDENTITY#\{}"
    SOURCE_FIELDS="${SOURCE_FIELDS%\}}"
fi
if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN:-}" ]]; then
    if ! manifest_json="$(
        _payload_hash() { printf '%s\n' "$SOURCE_MANIFEST_HASH"; }
        _git_info() { printf '%s\n' "$SOURCE_MANIFEST_GIT"; }
        render_deploy_manifest "agent-ssh" "agent-ssh" "$INSTALL_DIR" "$PLUGIN_DIR" \
            "$VENV_DIR" "$SOURCE_FIELDS" "$SOURCE_PATH" "$PACKAGE_VERSION"
    )"; then
        _fail "Source deploy manifest rendering failed: $manifest_json"
        exit 1
    fi
    py="$(_source_python)" || exit 1
    if ! printf '%s\n' "$manifest_json" |
        "$py" -I -B -X utf8 "$PLUGIN_DIR/scripts/command_binding.py" \
            --payload-root "$PLUGIN_DIR" --source-payload-root "$SOURCE_PATH" \
            --plugin-id agent-ssh --legacy-root "$INSTALL_DIR" \
            --project-root "${COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT:-$PWD}" \
            --publish-legacy --write-manifest >/dev/null; then
        _fail 'Command ownership validation refused SSH source manifest publication.'
        exit 1
    fi
    _ok "Deploy manifest written (source: $(_source_kind "$SOURCE_PATH"))"
elif [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
    (
        _payload_hash() { printf '%s\n' "$SOURCE_MANIFEST_HASH"; }
        _git_info() { printf '%s\n' "$SOURCE_MANIFEST_GIT"; }
        write_deploy_manifest "agent-ssh" "agent-ssh" "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$SOURCE_FIELDS" "$SOURCE_PATH" "$PACKAGE_VERSION"
    )
else
    _assert_source_runtime_identity || exit 1
    write_deploy_manifest "agent-ssh" "agent-ssh" "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$SOURCE_FIELDS" "$SOURCE_PATH" "$PACKAGE_VERSION"
fi

echo ''
if "$LINK_PYTHON" -c 'import agent_ssh' 2>/dev/null; then
    _ok 'Verification: module imports successfully'
else
    _fail 'Verification: module import failed'
    exit 1
fi

case ":$PATH:" in
    *":$LOCAL_BIN:"*) _ok "PATH: $LOCAL_BIN is on PATH" ;;
    *) _step "Add $LOCAL_BIN to your PATH (e.g. in ~/.bashrc): export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

_ok 'agent-ssh install'
echo '  Try: agent-ssh version'
exit 0
