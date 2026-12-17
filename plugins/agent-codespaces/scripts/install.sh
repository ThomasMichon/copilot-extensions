#!/usr/bin/env bash
# =============================================================================
# install.sh -- Agent Codespaces -- standardized installer interface
# =============================================================================
# Manages the agent-codespaces infrastructure lifecycle: install, uninstall,
# status, update.
#
# Runtime at ~/.agent-codespaces/; binstub at ~/.local/bin/agent-codespaces.
#
# Usage:
#   bash plugins/agent-codespaces/scripts/install.sh install
#   bash plugins/agent-codespaces/scripts/install.sh stamp      # cheap: binstub only, defer runtime to first use
#   bash plugins/agent-codespaces/scripts/install.sh provision  # heavy: build the runtime venv (what the binstub calls on first use)
#   bash plugins/agent-codespaces/scripts/install.sh provision --install-dir DIR
#   bash plugins/agent-codespaces/scripts/install.sh status
#   bash plugins/agent-codespaces/scripts/install.sh update
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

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

REPO_ROOT="$(cd "$PLUGIN_DIR/../.." && pwd)"

# Ensure ~/.local/bin is on PATH
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
    export PATH="$HOME/.local/bin:$PATH"
fi

# -- Parse arguments -------------------------------------------------------

ACTION="${1:-status}"
shift || true

FORCE=false
DRY_RUN=false
INSTALL_DIR=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-dir) INSTALL_DIR="$2"; shift 2 ;;
        --force) FORCE=true; shift ;;
        --dry-run) DRY_RUN=true; shift ;;
        *)       echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

# -- Metadata --------------------------------------------------------------

SERVICE_NAME="Agent Codespaces"
INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-codespaces}"
LOCAL_BIN="$HOME/.local/bin"
VENV_DIR="$INSTALL_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
VENV_BIN="$VENV_DIR/bin/agent-codespaces"

# === install-contract:v3 versioned-venv (agent-codespaces: .venv-as-symlink) ===
# Immutable per-version runtime (#581): build the venv into versions/<version>
# and make the historical `.venv` path a symlink into it, so the binstub and
# deploy-manifest resolve through the link unchanged. agent-codespaces is a CLI
# (its SSH masters are ssh, not python), so no process to drain. LINK_DIR is the
# stable `.venv` path; VENV_DIR is the versions/<v> slot (build + health-gate).
# ALWAYS versioned -- the env opt-out (COPILOT_EXT_NO_VERSIONED /
# AGENT_CODESPACES_VERSIONED) and the legacy in-place fork are retired;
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
# created); LINK_DIR is kept ONLY to derive the `--link-name` so activate/gc can
# still find and REMOVE any pre-existing `.venv` link.
LINK_PYTHON="$VENV_PYTHON"
VENV_BIN="$VENV_DIR/bin/agent-codespaces"

_codespaces_runtime_healthy() {
    local py="$1"
    [[ -x "$py" ]] && "$py" -I -B -m agent_codespaces --help >/dev/null 2>&1
}

_versioned_activate() {
    _assert_source_runtime || return 1
    # CLI (no daemon): health-gate the freshly-built slot, swap the stable `.venv`
    # symlink onto it (first migration moves a legacy real `.venv` aside), then gc
    # old slots keeping current + previous-good. Returns non-zero on failure. No-op
    # in legacy mode.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_DIR/bin/python"
    if [[ ! -x "$py" ]]; then
        _fail "Fresh runtime slot has no interpreter (versions/$SRC_VERSION)"
        return 1
    fi
    if ! _codespaces_runtime_healthy "$py"; then
        _fail "Fresh runtime slot failed its module launch health gate (versions/$SRC_VERSION) -- not activating"
        return 1
    fi
    _versioned_mark_complete || return 1
    local prev
    prev="$("$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" current 2>/dev/null || echo "")"
    # Source manifest inputs are captured before activation.
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        SOURCE_MANIFEST_HASH="$(_payload_hash)" || return 1
        SOURCE_MANIFEST_GIT="$(_git_info "$(dirname "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}")")" || return 1
    fi
    _assert_source_runtime || return 1
    if ! "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" activate "$SRC_VERSION" --replace-nonlink --no-link; then
        _fail "Failed to activate versioned runtime slot (versions/$SRC_VERSION; marker-only, no .venv link)"
        return 1
    fi
    _ok "Runtime version $SRC_VERSION active (marker-only; versions/$SRC_VERSION)"
    local gc_args=(gc --protect-pids)
    [[ -z "$prev" ]] || gc_args+=(--keep "$prev")
    [[ "$SRC_VERSION" == "$SOURCE_VERSION" ]] || gc_args+=(--keep "$SOURCE_VERSION")
    "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" "${gc_args[@]}" 2>&1 | sed 's/^/  gc: /' || true
    return 0
}
# === end install-contract:v3 versioned-venv ===
# ssh-manager dir (contains pyproject.toml): plugin-vendored (marketplace
# layout) or repo-root (git checkout layout).
SSH_MGR_DIR="$PLUGIN_DIR/libs/ssh-manager"
if [[ ! -f "$SSH_MGR_DIR/pyproject.toml" ]]; then
    SSH_MGR_DIR="$REPO_ROOT/libs/ssh-manager"
fi
# credential-relay dir (vendored like ssh-manager): plugin-vendored or repo-root.
CRED_RELAY_DIR="$PLUGIN_DIR/libs/credential-relay"
if [[ ! -f "$CRED_RELAY_DIR/pyproject.toml" ]]; then
    CRED_RELAY_DIR="$REPO_ROOT/libs/credential-relay"
fi
# config-migrate dir (vendored like ssh-manager): plugin-vendored or repo-root.
CFG_MIGRATE_DIR="$PLUGIN_DIR/libs/config-migrate"
if [[ ! -f "$CFG_MIGRATE_DIR/pyproject.toml" ]]; then
    CFG_MIGRATE_DIR="$REPO_ROOT/libs/config-migrate"
fi
# zdd dir (uv-editable canonical reference in a dev checkout, real copy in a
# materialized release payload): plugin-vendored or repo-root.
ZDD_DIR="$PLUGIN_DIR/libs/zdd"
if [[ ! -f "$ZDD_DIR/pyproject.toml" ]]; then
    ZDD_DIR="$REPO_ROOT/libs/zdd"
fi
# venue-copilot dir (uv-editable canonical reference in a dev checkout, real
# copy in a materialized release payload): plugin-vendored or repo-root.
VENUE_COPILOT_DIR="$PLUGIN_DIR/libs/venue-copilot"
if [[ ! -f "$VENUE_COPILOT_DIR/pyproject.toml" ]]; then
    VENUE_COPILOT_DIR="$REPO_ROOT/libs/venue-copilot"
fi
# session-liveness-probe dir (uv-editable canonical reference in a dev
# checkout, real copy in a materialized release payload): plugin-vendored or
# repo-root.
SESSION_LIVENESS_PROBE_DIR="$PLUGIN_DIR/libs/session-liveness-probe"
if [[ ! -f "$SESSION_LIVENESS_PROBE_DIR/pyproject.toml" ]]; then
    SESSION_LIVENESS_PROBE_DIR="$REPO_ROOT/libs/session-liveness-probe"
fi
# single-instance-lease dir (uv-editable canonical reference in a dev
# checkout, real copy in a materialized release payload): plugin-vendored or
# repo-root.
SINGLE_INSTANCE_LEASE_DIR="$PLUGIN_DIR/libs/single-instance-lease"
if [[ ! -f "$SINGLE_INSTANCE_LEASE_DIR/pyproject.toml" ]]; then
    SINGLE_INSTANCE_LEASE_DIR="$REPO_ROOT/libs/single-instance-lease"
fi
# remote-login-shell dir (uv-editable canonical reference in a dev checkout,
# real copy in a materialized release payload): plugin-vendored or repo-root.
REMOTE_LOGIN_SHELL_DIR="$PLUGIN_DIR/libs/remote-login-shell"
if [[ ! -f "$REMOTE_LOGIN_SHELL_DIR/pyproject.toml" ]]; then
    REMOTE_LOGIN_SHELL_DIR="$REPO_ROOT/libs/remote-login-shell"
fi
UPDATE_DRIVER_DIR="$PLUGIN_DIR/libs/update-driver"
if [[ ! -f "$UPDATE_DRIVER_DIR/pyproject.toml" ]]; then
    UPDATE_DRIVER_DIR="$REPO_ROOT/libs/update-driver"
fi
# process-telemetry dir (optional consumer-telemetry command route): plugin-
# vendored in a materialized release payload, repo-root in a dev checkout.
PROCESS_TELEMETRY_DIR="$PLUGIN_DIR/libs/process-telemetry"
if [[ ! -f "$PROCESS_TELEMETRY_DIR/pyproject.toml" ]]; then
    PROCESS_TELEMETRY_DIR="$REPO_ROOT/libs/process-telemetry"
fi
CLI_CORE_DIR="$PLUGIN_DIR/libs/cli-core"
if [[ ! -f "$CLI_CORE_DIR/pyproject.toml" ]]; then
    CLI_CORE_DIR="$REPO_ROOT/libs/cli-core"
fi
KILLSWITCH_DIR="$PLUGIN_DIR/libs/killswitch"
if [[ ! -f "$KILLSWITCH_DIR/pyproject.toml" ]]; then
    KILLSWITCH_DIR="$REPO_ROOT/libs/killswitch"
fi

DEPLOY_SOURCE_PATHS=("plugins/agent-codespaces/")
INSTALLER_REL_PATH="plugins/agent-codespaces/scripts/install.sh"

# -- Status output helpers -------------------------------------------------

_ok()      { echo "  [OK]   $*"; }
_changed() { echo "  [->]   $*"; }
_skip()    { echo "  [SKIP] $*"; }
_warn()    { echo "  [WARN] $*"; }
_fail()    { echo "  [FAIL] $*" >&2; }
_step()    { echo "  ...    $*"; }
_header()  { echo ""; echo "=== $* ==="; }

. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"

# -- Helpers ---------------------------------------------------------------

_bootstrap_python() {
    if [[ "${ACTION:-}" == uninstall ]]; then
        _uninstall_python
        return
    fi
    [[ -n "${CODESPACES_BOOTSTRAP_PYTHON:-}" ]] ||
        _initialize_codespaces_bootstrap Inspect || return
    printf '%s\n' "$CODESPACES_BOOTSTRAP_PYTHON"
}

_run_versioned_runtime() {
    local py
    if py="$(_bootstrap_python)" && [[ -n "$py" ]]; then
        "$py" -I -B "$SCRIPT_DIR/versioned_runtime.py" "$@"
        return
    fi
    return 127
}

_payload_hash() {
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
    if [[ -n "${1:-}" && "$1" != "$actual_hash" ]]; then
        printf '%s\n' 'Payload changed during construction; completion refused' >&2
        return 1
    fi
    _runtime_construction_complete "$actual_hash"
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

_assert_uv() {
    if ! UV_CMD="$(ensure_uv "$INSTALL_DIR")"; then
        _fail "uv is required but acquisition failed. Install uv, then retry."
        return 1
    fi
    # Command substitution cannot propagate ensure_uv's PATH export.
    export PATH="$(dirname "$UV_CMD"):$PATH"
}

# uv pip install the vendored libs (ssh-manager, credential-relay, zdd,
# venue-copilot, session-liveness-probe, single-instance-lease,
# remote-login-shell) then agent-codespaces into the given
# venv python. Non-editable by default; deps
# resolved from pyproject.toml. The vendored libs are force-reinstalled so a
# local code change propagates even without a version bump (uv otherwise skips
# a same-version path dep, leaving the venv stale).
#
# Development generations use the same non-editable installation recipe.
_install_package_into() (
    local py="$1"
    _assert_source_runtime || return 1
    export UV_PROJECT="${UV_PROJECT:-$PLUGIN_DIR}"
    if [[ ! -f "$SSH_MGR_DIR/pyproject.toml" ]]; then
        _fail "ssh-manager source not found at $SSH_MGR_DIR"
        return 1
    fi
    if [[ ! -f "$CRED_RELAY_DIR/pyproject.toml" ]]; then
        _fail "credential-relay source not found at $CRED_RELAY_DIR"
        return 1
    fi
    if [[ ! -f "$CFG_MIGRATE_DIR/pyproject.toml" ]]; then
        _fail "config-migrate source not found at $CFG_MIGRATE_DIR"
        return 1
    fi
    if [[ ! -f "$ZDD_DIR/pyproject.toml" ]]; then
        _fail "zdd source not found at $ZDD_DIR"
        return 1
    fi
    if [[ ! -f "$VENUE_COPILOT_DIR/pyproject.toml" ]]; then
        _fail "venue-copilot source not found at $VENUE_COPILOT_DIR"
        return 1
    fi
    if [[ ! -f "$SESSION_LIVENESS_PROBE_DIR/pyproject.toml" ]]; then
        _fail "session-liveness-probe source not found at $SESSION_LIVENESS_PROBE_DIR"
        return 1
    fi
    if [[ ! -f "$SINGLE_INSTANCE_LEASE_DIR/pyproject.toml" ]]; then
        _fail "single-instance-lease source not found at $SINGLE_INSTANCE_LEASE_DIR"
        return 1
    fi
    if [[ ! -f "$REMOTE_LOGIN_SHELL_DIR/pyproject.toml" ]]; then
        _fail "remote-login-shell source not found at $REMOTE_LOGIN_SHELL_DIR"
        return 1
    fi
    if [[ ! -f "$UPDATE_DRIVER_DIR/pyproject.toml" ]]; then
        _fail "update-driver source not found at $UPDATE_DRIVER_DIR"
        return 1
    fi
    if [[ ! -f "$PROCESS_TELEMETRY_DIR/pyproject.toml" ]]; then
        _fail "process-telemetry source not found at $PROCESS_TELEMETRY_DIR"
        return 1
    fi
    if [[ ! -f "$CLI_CORE_DIR/pyproject.toml" ]]; then
        _fail "cli-core source not found at $CLI_CORE_DIR"
        return 1
    fi
    if [[ ! -f "$KILLSWITCH_DIR/pyproject.toml" ]]; then
        _fail "killswitch source not found at $KILLSWITCH_DIR"
        return 1
    fi
    local packages=(agent-ssh-manager agent-credential-relay agent-config-migrate
        agent-zdd agent-venue-copilot agent-session-liveness-probe
        agent-single-instance-lease agent-remote-login-shell agent-update-driver agent-process-telemetry agent-cli-core agent-killswitch agent-codespaces)
    local sources=("$SSH_MGR_DIR" "$CRED_RELAY_DIR" "$CFG_MIGRATE_DIR"
        "$ZDD_DIR" "$VENUE_COPILOT_DIR" "$SESSION_LIVENESS_PROBE_DIR"
        "$SINGLE_INSTANCE_LEASE_DIR" "$REMOTE_LOGIN_SHELL_DIR" "$UPDATE_DRIVER_DIR" "$PROCESS_TELEMETRY_DIR" "$CLI_CORE_DIR" "$KILLSWITCH_DIR" "$PLUGIN_DIR")
    local i output install_args=(--python "$py")
    for i in "${!packages[@]}"; do
        install_args+=(--reinstall-package "${packages[$i]}" "${sources[$i]}")
    done
    if ! output="$(invoke_uv_pip_install_resilient "$UV_CMD" "${install_args[@]}" --quiet 2>&1)"; then
        _fail "agent-codespaces closure install failed: $output"
        return 1
    fi
)

# Stamp _build_info.py into the INSTALLED site-packages copy (post-install).
_stamp_build_info() {
    local py="$1" pkg_dir ts commit branch src_norm ver
    pkg_dir="$("$py" -c 'import agent_codespaces, os; print(os.path.dirname(agent_codespaces.__file__))' 2>/dev/null || true)"
    [[ -z "$pkg_dir" ]] && { _warn "Could not locate installed agent_codespaces -- build info not stamped"; return; }
    ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    commit="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    src_norm="$(printf '%s' "$PLUGIN_DIR" | tr '\\' '/')"
    ver="$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "$PLUGIN_DIR/pyproject.toml" 2>/dev/null || echo 0.0.0)"
    cat > "$pkg_dir/_build_info.py" <<PYEOF
"""Build provenance -- auto-generated at deploy time. Do not edit."""

from __future__ import annotations

BUILD_INFO: dict[str, str] = {
    "version": "$ver",
    "commit": "$commit",
    "branch": "$branch",
    "build_timestamp": "$ts",
    "source": "$src_norm",
}
PYEOF
}

_ensure_uv_index() {
    [[ -n "${UV_INDEX_URL:-}${UV_DEFAULT_INDEX:-}" ]] && return 0
    local support py idx site_prefix=""
    support="$(_codespaces_installer_support)" || return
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
    idx="$(
        export UV_PROJECT="${UV_PROJECT:-$PLUGIN_DIR}"
        "$py" -I -B -X utf8 "$support/installer_pip_index.py" \
            --uv "$UV_CMD" --site-prefix "$site_prefix" </dev/null
    )" || return
    if [[ -n "$idx" ]]; then
        export UV_DEFAULT_INDEX="$idx"
        _step "uv index derived from pip config (governed-feed bridge)"
    fi
}

_create_application_venv() (
    local support
    support="$(_codespaces_installer_support)" || return
    . "$support/bootstrap-uv.sh" || return
    unset UV_CONFIG_FILE BASH_ENV ENV
    export UV_NO_CONFIG=1
    invoke_uv_bootstrap_environment "$BASH" --noprofile --norc -c '
        . "$1/installer-engine.sh" || exit
        _warn() { printf "%s\n" "$1" >&2; }
        invoke_uv_venv_resilient "$2" "$3" --python 3.12 --managed-python --allow-existing
    ' codespaces-application-construction "$support" "$UV_CMD" "$1"
)

_select_install_runtime_generation() {
    _assert_source_runtime || return 1
    local py
    py="$(_bootstrap_python)" || return 1
    local generation_args=(-I -B "$SCRIPT_DIR/runtime-generation.py" --root "$INSTALL_DIR"
        --version "$SOURCE_VERSION" --payload-hash "$(_payload_hash)")
    [[ -z "${SOURCE_RUNTIME_IDENTITY:-}" ]] || generation_args+=(--source-identity "$SOURCE_RUNTIME_IDENTITY")
    SRC_VERSION="$("$py" "${generation_args[@]}")" || return 1
    VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
    VENV_PYTHON="$VENV_DIR/bin/python"
    LINK_PYTHON="$VENV_PYTHON"
    VENV_BIN="$VENV_DIR/bin/agent-codespaces"
}

deploy_venv() {
    _assert_source_runtime || return 1
    if [[ -e "$VENV_DIR/.install-complete.json" ]] && ! _codespaces_runtime_healthy "$VENV_PYTHON"; then
        _fail "Completed runtime slot failed its module launch health gate (versions/$SRC_VERSION). Refusing an in-place rebuild; use distinct-generation repair or a new released version."
        return 1
    fi
    _versioned_slot_clean || return 1
    [[ "$_RUNTIME_CONSTRUCTION_REUSE" == 1 ]] && return 0
    _assert_uv || return 1
    _ensure_uv_index || return 1
    mkdir -p "$VENV_DIR"
    _versioned_slot_clean || return 1
    local venv_out
    if ! venv_out="$(_create_application_venv "$VENV_DIR" 2>&1)"; then
        _fail "Venv creation failed: $venv_out"
        return 1
    fi
    if [[ ! -f "$VENV_PYTHON" ]]; then
        _fail "Venv creation failed"
        return 1
    fi
    _ok "Venv ready at $VENV_DIR"
}

deploy_package() {
    _assert_source_runtime || return 1
    [[ "${_RUNTIME_CONSTRUCTION_REUSE:-0}" == 1 ]] && return 0
    _install_package_into "$VENV_PYTHON" || return 1
    _stamp_build_info "$VENV_PYTHON"
    _ok "Package installed into venv"

    # #1643: agent-codespaces is a PURE providers.d marker -- the bridge daemon
    # drives our binstub over a process boundary and NEVER imports agent_codespaces.
    # So we install ONLY into our own venv and drop the providers.d marker; we
    # deliberately do NOT vendor a copy into the agent-bridge venv (the retired
    # issue-#14 sync). agent-bridge's own installer prunes any stale copy and
    # guards against one lingering.
}

# === mutable-dev-slot (#3376/Phase 2) ===
# Copy versioned_runtime.py into the plugin's own root (sibling of versions/),
# so the DEPLOYED agent-codespaces CLI's `dev-release`/`dev-status` verbs can
# shell out to it even when the operator is not standing in a source checkout
# (docs/patterns/mutable-dev-slot.md Runtime accessibility, option 1).
_deploy_versioned_runtime_helper() {
    local name
    for name in versioned_runtime_leases.py versioned_runtime_construction.py versioned_runtime_source.py versioned_runtime_publication.py versioned_runtime.py; do
        if ! _runtime_publication_copy "$SCRIPT_DIR/$name" "$INSTALL_DIR/$name"; then
            _fail "Could not stage $name into $INSTALL_DIR"
            return 1
        fi
    done
}

# The absolute worktree checkout path claiming/releasing the mutable dev slot
# -- the same value + resolution agent-codespaces' own cross-machine CodeSpace
# claims already use as their `owner` (docs/patterns/mutable-dev-slot.md).
# Falls back to this repo checkout's own root when agent-worktrees is
# unavailable (e.g. a bare clone).
_resolve_dev_slot_owner() {
    local out
    if command -v agent-worktrees &>/dev/null; then
        out="$(agent-worktrees get worktree-dir 2>/dev/null || true)"
        [[ -n "$out" ]] && { printf '%s\n' "$out"; return 0; }
    fi
    printf '%s\n' "$REPO_ROOT"
}

do_dev() (
    local force_flag="${1:-}"
    _step 'agent-codespaces dev; explicitly claimed runtime'
    if [[ -z "$SRC_VERSION" ]]; then
        _fail "dev mode requires the versioned-runtime layout (no version in pyproject.toml?)"
        return 1
    fi
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
    local owner dev_version dev_dir dev_python py vr helpers payload_hash
    py="$(_bootstrap_python)" || return 1
    vr="$SCRIPT_DIR/versioned_runtime.py"
    owner="$(_resolve_dev_slot_owner)"
    dev_version="dev-$("$py" -I -c 'import uuid; print(uuid.uuid4().hex)')" || return 1
    dev_dir="$INSTALL_DIR/versions/$dev_version"
    dev_python="$dev_dir/bin/python"

    _assert_uv || return 1
    _ensure_uv_index || return 1
    local prev_version claim_args=(--root "$INSTALL_DIR" dev-claim --owner "$owner")
    prev_version="$(_run_versioned_runtime --root "$INSTALL_DIR" --link-name .venv current 2>/dev/null || true)"
    [[ -n "$prev_version" ]] && claim_args+=(--previous-version "$prev_version")
    [[ "$force_flag" == "--force" ]] && claim_args+=(--force)
    local claim_out claim_rc
    claim_out="$(_run_versioned_runtime "${claim_args[@]}" 2>&1)"; claim_rc=$?
    if [[ $claim_rc -eq 2 ]]; then
        _fail "dev slot is already claimed by a different owner: $claim_out"
        _fail "Pass --force to override, or release it from its current owner first."
        return 1
    elif [[ $claim_rc -ne 0 ]]; then
        _fail "dev-claim failed: $claim_out"
        return 1
    fi
    if [[ -n "$prev_version" ]]; then
        _ok "dev slot claimed by $owner (restores to '$prev_version' on release)"
    else
        _ok "dev slot claimed by $owner"
    fi

    helpers="$("$py" -I "$vr" --root "$INSTALL_DIR" construction-shell --shell sh)" || return 1
    eval "$helpers"
    payload_hash="$(_payload_hash)" || return 1
    _runtime_construction_begin "$py" "$vr" "$INSTALL_DIR" "$dev_version" \
        "$payload_hash" '.venv' "$owner" || return 1
    local venv_out
    if ! venv_out="$(_create_application_venv "$dev_dir" 2>&1)"; then
        _fail "Development venv creation failed: $venv_out"
        return 1
    fi
    [[ -f "$dev_python" && -f "$dev_dir/pyvenv.cfg" ]] || {
        _fail "Development venv is incomplete: $dev_dir"; return 1;
    }
    _install_package_into "$dev_python" || return 1

    if ! _codespaces_runtime_healthy "$dev_python"; then
        _fail "dev slot failed its module launch health gate -- not activating"
        return 1
    fi

    [[ "$(_payload_hash)" == "$payload_hash" ]] || { _fail 'Development payload changed during construction'; return 1; }
    _runtime_construction_complete "$payload_hash" || return 1
    _deploy_versioned_runtime_helper || return 1
    if ! _run_versioned_runtime --root "$INSTALL_DIR" --link-name .venv activate "$dev_version" --no-link --dev-owner "$owner"; then
        _fail "Failed to activate development generation"
        return 1
    fi
    _runtime_construction_finish || return 1
    _ok "Development generation active: $dev_version (copied source: $PLUGIN_DIR)"

    deploy_binstub
    echo ""
    _ok "$SERVICE_NAME dev slot ready. Edit $PLUGIN_DIR and re-run 'dev' to refresh."
    _ok "Release when done: agent-codespaces dev-release"
)
# === end mutable-dev-slot ===

deploy_binstub() {
    local resolver
    for resolver in resolve-runtime.sh resolve-runtime.ps1; do
        [[ -f "$SCRIPT_DIR/$resolver" ]] || {
            _fail "Required Codespaces runtime helper is unavailable: $resolver"
            return 1
        }
    done
    local stub_path="$LOCAL_BIN/agent-codespaces"
    [[ ! -d "$stub_path" ]] || {
        _fail "Binstub destination must be a file: $stub_path"
        return 1
    }
    mkdir -p "$INSTALL_DIR/bin" || return 1
    for resolver in resolve-runtime.sh resolve-runtime.ps1; do
        [[ ! -d "$INSTALL_DIR/bin/$resolver" ]] || {
            _fail "Runtime helper destination must be a file: $resolver"
            return 1
        }
    done
    local resolver_tmp resolver_path
    for resolver in resolve-runtime.sh resolve-runtime.ps1; do
        resolver_path="$INSTALL_DIR/bin/$resolver"
        resolver_tmp="$(mktemp "$INSTALL_DIR/bin/.$resolver.XXXXXX")" || return 1
        if ! cp -f "$SCRIPT_DIR/$resolver" "$resolver_tmp" ||
           ! { [[ ! -d "$resolver_path" ]] && mv -f "$resolver_tmp" "$resolver_path" &&
               [[ ! -e "$resolver_tmp" && ! -L "$resolver_tmp" && -f "$resolver_path" ]]; }; then
            rm -f -- "$resolver_tmp"
            _fail "Runtime helper publication failed: $resolver_path"
            return 1
        fi
    done
    mkdir -p "$LOCAL_BIN" || return 1
    local stub_tmp
    stub_tmp="$(mktemp "$LOCAL_BIN/.agent-codespaces.XXXXXX")" || return 1
    # Self-provisioning binstub (install-on-first-use). When the runtime venv is
    # present it is a thin exec (fast path). When it is NOT, the shim provisions
    # the runtime on first use -- announcing LOUDLY (never a silent block) with a
    # machine-readable signal so a caller can extend its timeout instead of
    # killing us -- then execs. Concurrent first-invocations are serialized.
    local runtime_root_literal
    printf -v runtime_root_literal '%q' "$INSTALL_DIR"
    if ! {
        printf '#!/usr/bin/env bash\n_root=%s\n' "$runtime_root_literal"
        cat << 'STUB'
# agent-codespaces binstub -- self-provisioning (install-on-first-use).
export PYTHONUTF8=1
_name="agent-codespaces"
export AGENT_CODESPACES_HOME="$_root"
_resolver="$_root/bin/resolve-runtime.sh"
if [[ ! -f "$_resolver" ]] ||
   ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
    printf '[%s] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.\n' "$_name" >&2
    exit 126
fi
_resolve_python() {
    AGENT_RT_ROOT="$_root"
    AGENT_RT_PY=""
    _python=""
    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"
    source "$_resolver"
    if [[ -n "$AGENT_RT_PY" ]]; then
        _python="$AGENT_RT_PY"
        export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"
        export AGENT_CODESPACES_HOME="$AGENT_RT_ROOT"
    fi
}
_resolve_python
# Fast path: runtime already provisioned.
[ -n "$_python" ] && exec "$_python" -m agent_codespaces "$@"
if [[ -n "${AGENT_CODESPACES_NO_SELFPROVISION:-}" ]]; then
    printf '[agent-codespaces] runtime not provisioned (AGENT_CODESPACES_NO_SELFPROVISION set).\n' >&2
    exit 1
fi
_snapshot="$(cat "$_root/payload-dir" 2>/dev/null || true)"
_install="$_snapshot/scripts/install.sh"
if [[ ! -f "$_install" ]]; then
    printf '[%s] cannot self-provision: owning snapshot installer unavailable: %s\n' "$_name" "$_install" >&2
    exit 127
fi
_probe="$_snapshot/scripts/installation-context/plugin-publication-probe.sh"
if [[ ! -f "$_probe" ]]; then
    printf '[%s] Runtime publication refused: snapshot admission helper is unavailable. Re-enable/update the plugin, then retry.\n' "$_name" >&2
    exit 126
fi
bash "$_probe" "$_snapshot" "$_name" "$_root" || exit $?
_resolve_python normal
[ -n "$_python" ] && exec "$_python" -m agent_codespaces "$@"
# --- not provisioned: self-install on first use --------------------------
mkdir -p "$_root"
_status="$_root/.provision-status"
# Announce -- human line (stderr) + machine-readable signal. NEVER silent: a
# caller seeing ::agent-provisioning:: should extend its timeout, not kill us.
printf '%s\n' "[$_name] runtime not provisioned -- provisioning on first use (may take ~30-120s: acquires uv + builds a venv). Do not kill; extend your timeout." >&2
printf '::agent-provisioning:: plugin=%s eta_seconds=120 reason=first-use status=%s\n' "$_name" "$_status" >&2
# Serialize concurrent first-invocations (avoid a thundering-herd double-build).
_lock="$_root/.provision.lock"
exec 9>"$_lock"
command -v flock >/dev/null 2>&1 && flock 9 2>/dev/null
# Re-check under the lock -- another invocation may have finished provisioning.
_resolve_python
[ -n "$_python" ] && exec "$_python" -m agent_codespaces "$@"
printf 'provisioning %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$_status" 2>/dev/null || true
bash "$_install" provision --install-dir "$_root" >&2
_rc=$?
_resolve_python
if [ "$_rc" -eq 0 ] && [ -n "$_python" ]; then
    printf 'ready %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$_status" 2>/dev/null || true
    exec "$_python" -m agent_codespaces "$@"
fi
printf 'failed rc=%s %s\n' "$_rc" "$(date -u +%FT%TZ 2>/dev/null)" > "$_status" 2>/dev/null || true
if [ "$_rc" -eq 0 ]; then
    printf '%s\n' "[$_name] provisioning reported success but no marker-resolved runtime python is available." >&2
    _rc=1
else
    printf '%s\n' "[$_name] provisioning FAILED (rc=$_rc). See the log above; retry, or run: bash \"$_install\" provision" >&2
fi
exit "$_rc"
STUB
    } > "$stub_tmp" || ! chmod +x "$stub_tmp" ||
       ! { [[ ! -d "$stub_path" ]] && mv -f "$stub_tmp" "$stub_path" &&
           [[ ! -e "$stub_tmp" && ! -L "$stub_tmp" && -f "$stub_path" ]]; }; then
        rm -f -- "$stub_tmp"
        _fail "Binstub publication failed: $stub_path"
        return 1
    fi
    _ok "Binstub: $stub_path (self-provisioning)"
}

_write_codespaces_deploy_manifest() {
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        (
            local py fields
            py="$(_bootstrap_python)" || return 1
            fields="$("$py" -I -c 'import json,sys; d=json.loads(sys.argv[1]); d["runtime_version"]=sys.argv[2]; print(json.dumps(d)[1:-1])' \
                "$SOURCE_RUNTIME_IDENTITY" "$SRC_VERSION")" || return 1
            _payload_hash() { printf '%s\n' "$SOURCE_MANIFEST_HASH"; }
            _git_info() { printf '%s\n' "$SOURCE_MANIFEST_GIT"; }
            write_deploy_manifest "agent-codespaces" "agent-codespaces" \
                "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$fields" \
                "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" "$PACKAGE_VERSION"
        )
        return $?
    fi
    _assert_source_runtime || return 1
    local fields="\"runtime_version\": \"$SRC_VERSION\""
    write_deploy_manifest "agent-codespaces" "agent-codespaces" \
        "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$fields" "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" "$PACKAGE_VERSION"
}

# -- Actions ---------------------------------------------------------------

# -- Connection Owner service (config-gated; default on, on-demand) --------
# The persistent per-machine Connection Owner relay daemon (dotfiles#1320/#1333)
# is provisioned as a systemd --user service, but ONLY when connection_owner is
# enabled in config -- default is now ON (the daemon + defer wiring finished
# rolling out; this is the login-triggered convenience, not the only way it
# starts: a tenant (ssh/dispatch) also spins it up itself on-demand if it isn't
# already running, and the daemon exits on its own once idle -- see
# connection_owner.idle_shutdown_after; `Restart=on-failure` below means a
# clean idle-exit is NOT treated as a failure to restart-loop). An explicit
# opt-out -> the unit is ensured ABSENT, so a machine that disabled the feature
# is unchanged (truly inert; on-demand spin-up also respects the disabled
# config). The installed owner binstub resolves the completed runtime on each
# start, then admits that exact interpreter through prepared managed UV.
SYSTEMD_OWNER_UNIT="agent-codespaces-owner.service"

_publish_owner_assets() {
    local support
    [[ -n "${UV_CMD:-}" ]] || _assert_uv || return 1
    [[ "$UV_CMD" == /* && "$UV_CMD" != *$'\n'* && "$UV_CMD" != *$'\r'* &&
        -f "$UV_CMD" && -x "$UV_CMD" ]] || {
        _fail 'Codespaces owner UV prerequisite is not an absolute executable'; return 1;
    }
    for support in resolve-runtime.sh bootstrap-uv.sh native_owned.sh daemon_instance_runtime.pyz codespaces-owner.sh; do
        [[ -f "$SCRIPT_DIR/$support" ]] || {
            _fail "Codespaces owner support is unavailable: $support"; return 1;
        }
        _runtime_publication_state "$INSTALL_DIR/bin/$support" >/dev/null || return 1
    done
    _runtime_publication_state "$INSTALL_DIR/bin/codespaces-owner-uv" >/dev/null || return 1
    mkdir -p "$INSTALL_DIR/bin" || return 1
    for support in resolve-runtime.sh bootstrap-uv.sh native_owned.sh daemon_instance_runtime.pyz; do
        _runtime_publication_copy "$SCRIPT_DIR/$support" "$INSTALL_DIR/bin/$support" || return 1
    done
    _runtime_publication_write_value "$INSTALL_DIR/bin/codespaces-owner-uv" "$UV_CMD" || return 1
    _runtime_publication_copy "$SCRIPT_DIR/codespaces-owner.sh" "$INSTALL_DIR/bin/codespaces-owner.sh"
}

# Echo "enabled", "disabled", or "unknown" for the merged Connection Owner config.
# Unknown means leave any existing unit untouched: only affirmative disabled removes.
_owner_enabled() {
    local json state
    json="$(/bin/sh "$INSTALL_DIR/bin/codespaces-owner.sh" --status 2>/dev/null)" || {
        echo "unknown"
        return 0
    }
    local query="$SCRIPT_DIR/installation-context/json-query.awk" kind
    kind="$(LC_ALL=C awk -f "$query" -v mode=type -v query_path=enabled <<< "$json" 2>/dev/null)" || kind=""
    [[ "$kind" == boolean ]] || { echo "unknown"; return 0; }
    state="$(LC_ALL=C awk -f "$query" -v mode=get -v query_path=enabled <<< "$json" 2>/dev/null)" || state=""
    case "$state" in
        true) echo "enabled" ;;
        false) echo "disabled" ;;
        *) echo "unknown" ;;
    esac
}

_remove_owner_service() {
    if command -v systemctl &>/dev/null; then
        if [[ -f "$HOME/.config/systemd/user/$SYSTEMD_OWNER_UNIT" ]]; then
            systemctl --user disable --now "$SYSTEMD_OWNER_UNIT" 2>/dev/null || true
            rm -f "$HOME/.config/systemd/user/$SYSTEMD_OWNER_UNIT"
            systemctl --user daemon-reload 2>/dev/null || true
            _changed "Removed Connection Owner service ($SYSTEMD_OWNER_UNIT)"
        fi
    fi
}

_sync_owner_service() {
    # Config-gated provisioning: enabled -> install + (re)start the systemd --user
    # unit; disabled -> ensure it is absent. Idempotent + additive.
    if ! command -v systemctl &>/dev/null; then
        _skip "systemd unavailable -- Connection Owner remains on-demand"
        return 0
    fi
    _publish_owner_assets || return 1
    local owner_state
    owner_state="$(_owner_enabled)"
    if [[ "$owner_state" == "unknown" ]]; then
        _warn "Connection Owner config query failed; leaving any existing systemd unit unchanged"
        return 0
    fi
    if [[ "$owner_state" == "disabled" ]]; then
        _remove_owner_service
        return 0
    fi
    local unit_dir="$HOME/.config/systemd/user"
    mkdir -p "$unit_dir"
    local working_directory="${INSTALL_DIR//%/%%}"
    cat > "$unit_dir/$SYSTEMD_OWNER_UNIT" << EOF
[Unit]
Description=agent-codespaces Connection Owner -- persistent per-machine CodeSpace credential-relay owner
After=network.target

[Service]
Type=simple
ExecStart=/bin/sh bin/codespaces-owner.sh
Restart=on-failure
RestartSec=5
WorkingDirectory=$working_directory/.
Environment=PYTHONUTF8=1

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable "$SYSTEMD_OWNER_UNIT" 2>/dev/null || true
    systemctl --user restart "$SYSTEMD_OWNER_UNIT" 2>/dev/null || true
    _ok "Connection Owner service installed + started ($SYSTEMD_OWNER_UNIT)"
}

do_install() {
    _select_install_runtime_generation || return 1
    _step 'agent-codespaces install'

    # Create directories
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"

    # Deploy venv
    deploy_venv || return 1

    # Deploy package
    deploy_package || return 1

    # Versioned layout (#581): health-gate the slot + swap the `.venv` symlink.
    _versioned_activate || return 1

    # Stage versioned_runtime.py at the root so the deployed CLI's
    # dev-release/dev-status verbs work without a source checkout (#3376).
    _deploy_versioned_runtime_helper

    # Deploy binstub
    deploy_binstub

    # Machine-local config schema migration (idempotent + atomic; never touches
    # repo-committed .agent-codespaces/config.yaml -- that is an adopt concern). Non-fatal.
    PYTHONUTF8=1 "$VENV_PYTHON" -m agent_codespaces config-migrate 2>&1 \
        | sed 's/^/  /' || _warn "Config migration skipped"

    # Write manifest
    _write_codespaces_deploy_manifest

    if _codespaces_runtime_healthy "$LINK_PYTHON"; then
        _ok "Verification: module launches successfully"
    else
        _fail "Verification: module launch failed"
        return 1
    fi

    # Connection Owner daemon (config-gated; default on unless opted out).
    _sync_owner_service

    echo ""
    _ok "$SERVICE_NAME installed"
}

do_uninstall() {
    _header "$SERVICE_NAME Uninstall"
    $DRY_RUN && echo "(dry run -- nothing will be changed)"

    source "$SCRIPT_DIR/uninstall-runtime.sh"
    local preview=0
    $DRY_RUN && preview=1
    uninstall_state_preserving_runtime "$preview" || return 1

    if ! $DRY_RUN; then
        _changed "Owned runtime removed; durable and unknown state retained: $INSTALL_DIR"
    fi

    if $DRY_RUN; then
        echo "$SERVICE_NAME uninstall dry run complete -- nothing was changed"
    else
        _ok "$SERVICE_NAME uninstalled"
    fi
}

do_status() {
    _header "$SERVICE_NAME Status"

    # Install dir
    if [[ -d "$INSTALL_DIR" ]]; then
        _ok "Install dir: $INSTALL_DIR"
    else
        _fail "Not installed ($INSTALL_DIR not found)"
        return
    fi

    # Venv
    if [[ -f "$LINK_PYTHON" ]]; then
        _ok "Runtime: $VENV_DIR"
    else
        _fail "Venv missing"
    fi

    # Package (installed into the venv)
    if "$LINK_PYTHON" -c 'import agent_codespaces' 2>/dev/null; then
        _ok "Package: agent_codespaces importable in venv"
    else
        _fail "Package not importable in venv"
    fi

    # ssh-manager
    if "$LINK_PYTHON" -c 'import ssh_manager' 2>/dev/null; then
        _ok "ssh-manager: importable in venv"
    else
        _fail "ssh-manager not importable in venv"
    fi

    # credential-relay
    if "$VENV_PYTHON" -c 'import credential_relay' 2>/dev/null; then
        _ok "credential-relay: importable in venv"
    else
        _fail "credential-relay not importable in venv"
    fi

    # Console script
    if [[ -x "$VENV_BIN" ]]; then
        _ok "Console script: $VENV_BIN"
    else
        _fail "Console script missing: $VENV_BIN"
    fi

    # Binstub
    local stub_path="$LOCAL_BIN/agent-codespaces"
    if [[ -f "$stub_path" ]]; then
        _ok "Binstub: $stub_path"
    else
        _warn "Binstub not found at $stub_path"
    fi

    # Version (from the installed package)
    if [[ -x "$VENV_BIN" ]]; then
        local ver_info
        ver_info="$("$VENV_BIN" version 2>/dev/null || true)"
        [[ -n "$ver_info" ]] && _ok "Version: $ver_info"
    fi

    # Deploy manifest + source footprint (local checkout vs marketplace)
    local manifest="$INSTALL_DIR/deploy-manifest.json"
    if [[ -f "$manifest" ]]; then
        local _kind _ver _dep
        _kind=$(grep -o '"kind": *"[^"]*"' "$manifest" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        _ver=$(grep -o '"version": *"[^"]*"' "$manifest" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        [[ -n "$_kind" ]] && _ok "Source: $_kind ($_ver)"
        _dep=$(grep -o '"deployed_at": *"[^"]*"' "$manifest" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        [[ -n "$_dep" ]] && _ok "Deployed: $_dep"
    fi

    # gh CLI
    if command -v gh &>/dev/null; then
        _ok "gh CLI: $(command -v gh)"
    else
        _warn "gh CLI not found"
    fi

    # ssh
    if command -v ssh &>/dev/null; then
        _ok "ssh: $(command -v ssh)"
    else
        _warn "ssh not found"
    fi
}

do_update() {
    _select_install_runtime_generation || return 1
    _step 'agent-codespaces update'

    if [[ ! -d "$INSTALL_DIR" ]]; then
        _warn "Not installed -- running full install"
        do_install
        return
    fi

    # Re-deploy venv
    deploy_venv || return 1

    # Re-deploy package
    deploy_package || return 1

    # Versioned layout (#581): health-gate the slot + swap the `.venv` symlink.
    _versioned_activate || return 1

    # Stage versioned_runtime.py at the root so the deployed CLI's
    # dev-release/dev-status verbs work without a source checkout (#3376).
    _deploy_versioned_runtime_helper

    # Re-deploy binstub
    deploy_binstub

    # Machine-local config schema migration (idempotent + atomic; never touches
    # repo-committed .agent-codespaces/config.yaml -- that is an adopt concern). Non-fatal.
    PYTHONUTF8=1 "$VENV_PYTHON" -m agent_codespaces config-migrate 2>&1 \
        | sed 's/^/  /' || _warn "Config migration skipped"

    # Update manifest
    _write_codespaces_deploy_manifest

    # Connection Owner daemon (config-gated; default on unless opted out).
    _sync_owner_service

    _ok "$SERVICE_NAME updated"
}

# Cheap "splat the binstub, defer the runtime" install (fits a sessionStart hook's
# grace window): create dirs, record the payload path so the smart binstub can
# find this installer, and deploy the self-provisioning binstub -- NO venv, NO uv.
# The runtime then builds itself on the binstub's first use.
do_stamp() {
    _step 'agent-codespaces stamp; runtime deferred to first use'
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN"
    _assert_source_runtime || return 1
    deploy_binstub || return 1
    # Record the REAL payload dir so the binstub can find this installer on first
    # use. Under the install-contract:v4 self-stage, $PLUGIN_DIR is an ephemeral
    # per-invocation staging copy that gets reaped -- COPILOT_PLUGIN_STAGED_FROM
    # holds the true (installed-plugins) payload path; prefer it.
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _stamp_source_snapshot || return 1
    else
        printf '%s\n' "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" > "$INSTALL_DIR/payload-dir"
    fi
    _ok "Stamped: binstub on PATH; runtime provisions on first use."
}

# The heavy runtime build (venv + package + activate + manifest), WITHOUT
# rewriting the binstub -- this is what the self-provisioning binstub invokes on
# first use, so it must not touch the running shim.
do_provision() {
    _select_install_runtime_generation || return 1
    _step 'agent-codespaces provision'
    mkdir -p "$INSTALL_DIR"
    deploy_venv || return 1
    deploy_package || return 1
    _versioned_activate || return 1
    PYTHONUTF8=1 "$VENV_PYTHON" -m agent_codespaces config-migrate 2>&1 \
        | sed 's/^/  /' || _warn "Config migration skipped"
    _write_codespaces_deploy_manifest
    if _codespaces_runtime_healthy "$LINK_PYTHON"; then
        _ok "Verification: module launches successfully"
    else
        _fail "Verification: module launch failed"
        return 1
    fi
    # Connection Owner daemon (config-gated; default on unless opted out).
    _sync_owner_service
    _ok "$SERVICE_NAME runtime provisioned"
}

# -- Dispatch --------------------------------------------------------------

source "$SCRIPT_DIR/source-runtime.sh"
PACKAGE_VERSION="$SRC_VERSION"
SOURCE_RUNTIME_IDENTITY=""
. "$SCRIPT_DIR/installer-bootstrap.sh"
CODESPACES_BOOTSTRAP_PYTHON=""
CODESPACES_UV=""
case "$ACTION" in
    install|update|provision|dev) _initialize_codespaces_bootstrap Prepare || exit $? ;;
    stamp)
        if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" ||
            -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
            _initialize_codespaces_bootstrap Inspect || exit $?
        fi
        ;;
esac
if [[ -n "$CODESPACES_BOOTSTRAP_PYTHON" ]]; then
    UV_CMD="$CODESPACES_UV"
    export COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON="$CODESPACES_BOOTSTRAP_PYTHON"
fi
if [[ "$ACTION" == uninstall ]]; then
    source "$SCRIPT_DIR/uninstall-runtime.sh"
    uninstall_state_preserving_runtime 1 validate || exit 1
fi
source "$SCRIPT_DIR/install-transaction.sh"
if codespaces_requires_install_transaction "$ACTION" "$DRY_RUN"; then
    enter_codespaces_install_transaction || exit 1
    trap 'exit_codespaces_install_transaction' EXIT
fi
case "$ACTION" in
    install|update|provision|stamp|dev)
        _initialize_source_runtime || exit 1
        if [[ "$ACTION" == dev && -n "$SOURCE_RUNTIME_IDENTITY" ]]; then
            _fail "A source-qualified payload cannot select a mutable development slot"
            exit 1
        fi
        _assert_source_runtime || exit 1
        ;;
esac
case "$ACTION" in
    install|update|provision)
        . "$SCRIPT_DIR/installer-instance-reconcile.sh"
        reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        ;;
esac
case "$ACTION" in
    install)   do_install ;;
    stamp)     do_stamp ;;
    provision) do_provision ;;
    uninstall) do_uninstall ;;
    status)    do_status ;;
    update)    do_update ;;
    dev)       do_dev "${2:-}" ;;
    *)
        echo "Usage: $0 {install|stamp|provision|uninstall|status|update|dev}" >&2
        exit 1
        ;;
esac
