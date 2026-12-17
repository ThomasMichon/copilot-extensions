#!/usr/bin/env bash
# =============================================================================
# install.sh -- Agent Bridge -- plugin installer for Linux/WSL
# =============================================================================
# Manages the agent-bridge service lifecycle: install, uninstall, start, stop,
# status, update.
#
# Runtime lives at ~/.agent-bridge/ (venv, config, DB, auth).
# Binstub goes to ~/.local/bin/agent-bridge.
#
# On first install, detects and migrates from a legacy project-service
# installer (services/agent-bridge/) if present, preserving config, auth,
# and DB.
#
# Usage:
#   bash plugins/agent-bridge/scripts/install.sh install
#   bash plugins/agent-bridge/scripts/install.sh status
#   bash plugins/agent-bridge/scripts/install.sh update
#
# Options:
#   --purge    On uninstall: also delete config, DB, and auth token
#   --force    On install/update: bypass the downgrade guard and install an
#              older version over a newer one (see #1790). The sanctioned
#              update path is the marketplace flow
#              (`test-chamber services agent-bridge update`), NOT a raw
#              checkout installer -- the guard exists to stop a stale checkout
#              silently downgrading (and de-featuring) the running daemon.
#              It never overrides the completed-slot refusal (#5472): a
#              published versions/<v> slot is not rebuilt in place.
#   --require-graceful-cutover
#              On update: require a live local versioned predecessor and
#              confirmed graceful cutover; never fall back to drain/stop/start.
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

_scoped_identity_suffix() {
    local normalized="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        printf '%s' "$normalized" | sha256sum | awk '{print substr($1,1,12)}'
        return 0
    fi
    if command -v shasum >/dev/null 2>&1; then
        printf '%s' "$normalized" | shasum -a 256 | awk '{print substr($1,1,12)}'
        return 0
    fi
    printf '%s' "$normalized" | cksum | awk '{printf "%012x\n", $1}'
}

_normalize_install_dir() {
    # Root identity is needed before Python or its UV prerequisite can be prepared.
    local raw="$1" user entry name password uid gid gecos home shell part rest prefix="/" normalized index working
    local expand_home=false
    if [[ "$raw" == "~" || "$raw" == "~/"* ]]; then
        home="$HOME"
        rest="${raw:1}"
        expand_home=true
    elif [[ "$raw" == "~"* ]]; then
        user="${raw#\~}"
        user="${user%%/*}"
        home=""
        if command -v getent >/dev/null 2>&1; then
            entry="$(getent passwd "$user" 2>/dev/null)" || entry=""
            if [[ -n "$entry" ]]; then
                IFS=: read -r name password uid gid gecos home shell <<< "$entry"
            fi
        elif command -v dscacheutil >/dev/null 2>&1; then
            home="$(dscacheutil -q user -a name "$user" 2>/dev/null | sed -n 's/^dir: //p')"
        fi
        if [[ -n "$home" ]]; then
            rest="${raw:$((${#user} + 1))}"
            expand_home=true
        fi
    fi
    if [[ "$expand_home" == true ]]; then
        while [[ "$home" == */ ]]; do home="${home%/}"; done
        raw="${home}${rest}"
        [[ -n "$raw" ]] || raw="/"
    fi
    case "$raw" in
        /*) ;;
        *)
            working="$(builtin pwd -P && builtin printf .)" || return
            working="${working%$'\n.'}"
            raw="${working%/}/$raw"
            ;;
    esac
    [[ "$raw" != //* || "$raw" == ///* ]] || prefix="//"
    local -a parts=("")
    rest="$raw/"
    while [[ "$rest" == */* ]]; do
        part="${rest%%/*}"
        rest="${rest#*/}"
        case "$part" in
            ""|.) ;;
            ..) if ((${#parts[@]} > 1)); then unset "parts[$((${#parts[@]} - 1))]"; fi ;;
            *) parts+=("$part") ;;
        esac
    done
    normalized="$prefix"
    for ((index=1; index<${#parts[@]}; index++)); do
        ((index == 1)) || normalized+="/"
        normalized+="${parts[$index]}"
    done
    printf '%s\n' "$normalized"
}

LEGACY_INSTALL_DIR="$HOME/.agent-bridge"
INSTALL_DIR="$LEGACY_INSTALL_DIR"
VENV_DIR="$INSTALL_DIR/venv"
LOCAL_BIN="$HOME/.local/bin"
BINSTUB="$LOCAL_BIN/agent-bridge"
PID_FILE="$INSTALL_DIR/agent-bridge.pid"
# Effective listen port. A host is 9280; only a WSL guest (which shares the
# Windows host's TCP port namespace) uses 9281 -- matching
# agent_bridge.models.default_port(). Prefer the deployed config's explicit
# port (source of truth: honors an operator override AND catches config drift
# where the running service is on a non-default port), else the WSL-guest
# discriminator ("am I a WSL guest?", not "am I non-Windows?").
_cfg_yaml="${AGENT_BRIDGE_CONFIG_DIR:-$INSTALL_DIR}/config.yaml"
PORT=""
if [[ -f "$_cfg_yaml" ]]; then
    PORT="$(sed -n 's/^[[:space:]]*port:[[:space:]]*\([0-9]\{1,\}\).*/\1/p' "$_cfg_yaml" | head -1)"
fi
if [[ -z "$PORT" ]]; then
    if [[ -n "${WSL_DISTRO_NAME:-}" ]] || grep -qiE 'microsoft|wsl' /proc/sys/kernel/osrelease 2>/dev/null; then
        PORT=9281
    else
        PORT=9280
    fi
fi
RELAY_PORT=9857   # integrated credential relay (in-process with the bridge)
SYSTEMD_UNIT="agent-bridge.service"
# `python -I -c "$_NEW_SESSION_PY" <python> <args...>` runs `<python> <args...>`
# in a new session (setsid, then exec in place, so $! stays the service's pid;
# not under COPILOT_EXTENSIONS_TEST_CONTAINED=1, whose runner owns the tree).
# It needs only the runtime interpreter, so it also works without setsid(1).
_NEW_SESSION_PY=$'import os, sys\nif os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1":\n    try:\n        os.setsid()\n    except (AttributeError, OSError):\n        pass\nos.execv(sys.argv[1], sys.argv[1:])'

# === install-contract:v3 versioned-venv (agent-bridge: venv-as-symlink) ===
# Immutable per-version runtime (#581): build the venv into versions/<version>
# and make the historical `venv` path a symlink into it, so the binstub, systemd
# unit, deploy-manifest, and `agent-bridge deploy` cutover -- all of which
# reference `venv` -- resolve through the link unchanged. LINK_DIR is the stable
# `venv` path (runtime-facing, never a versions/<v> absolute a `gc` could
# remove); VENV_DIR is redirected to the versions/<v> slot (build + health-gate).
# ALWAYS versioned -- the env opt-out (COPILOT_EXT_NO_VERSIONED /
# AGENT_BRIDGE_VERSIONED) and the legacy in-place fork are retired; a symlink is
# not a reparse point, so the model needs no opt-out. The stdlib-only
# scripts/versioned_runtime.py owns the swap + legacy migration + gc.
LINK_DIR="$VENV_DIR"
VERSIONED_RUNTIME=1
SRC_VERSION=""
if [[ -f "$PLUGIN_DIR/pyproject.toml" ]]; then
    SRC_VERSION="$(grep -m1 '^version' "$PLUGIN_DIR/pyproject.toml" | sed 's/.*"\(.*\)".*/\1/')"
fi
if [[ -z "$SRC_VERSION" ]]; then
    echo "[FAIL] Cannot determine plugin version from pyproject.toml (required for the versioned runtime)." >&2
    exit 1
fi
PACKAGE_VERSION="$SRC_VERSION"
VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
# === end install-contract:v3 versioned-venv ===

# The transaction's payload fingerprint, fixed once before admission by
# _guard_published_slot and carried to the completion marker and deploy
# manifest (see _payload_hash). Never inherited from the environment.
PAYLOAD_HASH=""
PAYLOAD_HASH_FIXED=0

# Ensure ~/.local/bin is on PATH
if [[ ":$PATH:" != *":$LOCAL_BIN:"* ]]; then
    export PATH="$LOCAL_BIN:$PATH"
fi

# -- Parse arguments ---------------------------------------------------------

ACTION="${1:-status}"
shift || true

PURGE=false
DRY_RUN=false
REQUIRE_GRACEFUL_CUTOVER=0
# Bypass the downgrade guard (#1790). Env var lets the marketplace/ZDD paths
# opt in without threading a flag; the CLI flag is the interactive escape hatch.
FORCE="${AGENT_BRIDGE_ALLOW_DOWNGRADE:-false}"
[[ "$FORCE" == "1" ]] && FORCE=true

while [[ $# -gt 0 ]]; do
    case "$1" in
        --purge) PURGE=true; shift ;;
        --force) FORCE=true; shift ;;
        --require-graceful-cutover) REQUIRE_GRACEFUL_CUTOVER=1; shift ;;
        --dry-run) DRY_RUN=true; shift ;;
        --install-dir)
            [[ $# -ge 2 ]] || { echo "[FAIL] Missing value for --install-dir" >&2; exit 1; }
            INSTALL_DIR="$2"
            shift 2
            ;;
        *)       echo "[FAIL] Unknown option: $1" >&2; exit 1 ;;
    esac
done

if [[ "$REQUIRE_GRACEFUL_CUTOVER" -eq 1 && "$ACTION" != update ]]; then
    echo "[FAIL] --require-graceful-cutover requires update" >&2
    exit 1
fi

. "$SCRIPT_DIR/installer-bootstrap.sh"
BRIDGE_BOOTSTRAP_PYTHON=""
BRIDGE_INSTALLER_UV=""
INSTALL_DIR="$(_normalize_install_dir "$INSTALL_DIR" && builtin printf .)" || exit $?
INSTALL_DIR="${INSTALL_DIR%$'\n.'}"

PUBLISH_GLOBAL_BINSTUBS=true
SERVICE_SUFFIX=""
if [[ "$INSTALL_DIR" != "$LEGACY_INSTALL_DIR" ]]; then
    PUBLISH_GLOBAL_BINSTUBS=false
    SERVICE_SUFFIX="$(_scoped_identity_suffix "$INSTALL_DIR")"
    SYSTEMD_UNIT="agent-bridge-${SERVICE_SUFFIX}.service"
fi

export AGENT_BRIDGE_INSTALL_DIR="$INSTALL_DIR"
export AGENT_BRIDGE_CONFIG_DIR="$INSTALL_DIR"
export AGENT_BRIDGE_CONNECT_LOG="$INSTALL_DIR/logs/connect.log"
PID_FILE="$INSTALL_DIR/agent-bridge.pid"
_cfg_yaml="$INSTALL_DIR/config.yaml"
PORT=""
if [[ -f "$_cfg_yaml" ]]; then
    PORT="$(sed -n 's/^[[:space:]]*port:[[:space:]]*\([0-9]\{1,\}\).*/\1/p' "$_cfg_yaml" | head -1)"
fi
if [[ -z "$PORT" ]]; then
    if [[ -n "${WSL_DISTRO_NAME:-}" ]] || grep -qiE 'microsoft|wsl' /proc/sys/kernel/osrelease 2>/dev/null; then
        PORT=9281
    else
        PORT=9280
    fi
fi
LINK_DIR="$INSTALL_DIR/venv"
VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"

# Stable, documented contract (ThomasMichon/copilot-extensions#5066): a file
# containing a single epoch-seconds expiry, present for the duration of a
# live-service update/cutover lifecycle (do_update/do_start) -- any downstream
# consumer (a local liveness watchdog, a diagnostic tool) can check
# `[[ -f "$INSTALL_DIR/update-in-progress" ]] && (( $(cat ...) > $(date +%s) ))`
# without needing any plugin-specific caller-side wrapping.
UPDATE_MARKER="${INSTALL_DIR}/update-in-progress"
UPDATE_MARKER_TTL_DEFAULT=1200  # 20 min -- generous past any observed real cutover
UPDATE_MARKER_REFCOUNT="${UPDATE_MARKER}.refcount"
UPDATE_MARKER_REFCOUNT_LOCK="${UPDATE_MARKER}.refcount.lock"
# Process-local: true once THIS invocation holds a refcount slot (see
# _write_update_marker). Lets a nested call -- do_update calls do_start
# internally via _update_lifecycle_start, both wanting to manage the SAME
# marker within the SAME process -- extend the outer scope's existing
# lifecycle instead of acquiring (and later releasing) a second slot for
# what is really one logical holder.
_UPDATE_MARKER_HELD=false

# -- Helpers -----------------------------------------------------------------

_ok()   { echo "  [OK]   $*"; }
_skip() { echo "  [SKIP] $*"; }
_fail() { echo "  [FAIL] $*" >&2; }
_step() { echo "  ...    $*"; }
_warn() { echo "  [WARN] $*" >&2; }

# Reference-counted, not single-owner: do_update holding the marker for a
# long cutover and a separate, brief do_start both legitimately want it
# live at once, and a single-owner/last-writer-wins scheme would let the
# SHORT invocation's own exit delete the marker while the LONG one is
# still mid-transition (review finding) -- the marker must stay present
# until every concurrent holder has released its own slot, not just the
# most recent one. The refcount file + its own dedicated flock (fd 9,
# separate from the main install lock so a brief do_start never needs to
# content for -- or risk reentering -- that longer-held lock) make
# increment/decrement atomic across processes.
#
# `mkdir -p` first: on a fresh or deleted install root, $INSTALL_DIR itself
# may not exist yet at the point either live-service lifecycle starts (its
# own provisioning step is what would normally create it) -- the marker
# must not fail BEFORE that provisioning ever gets a chance to run.
_write_update_marker() {
    if [[ "$_UPDATE_MARKER_HELD" == true ]]; then
        return 0
    fi
    local ttl="${1:-${UPDATE_MARKER_TTL_DEFAULT}}"
    mkdir -p "$(dirname "${UPDATE_MARKER}")"
    exec 9>"${UPDATE_MARKER_REFCOUNT_LOCK}"
    flock -w 10 9 || true   # best-effort: proceed even if briefly uncontended-but-slow
    local count tmp
    count="$(cat "${UPDATE_MARKER_REFCOUNT}" 2>/dev/null || echo 0)"
    [[ "$count" =~ ^[0-9]+$ ]] || count=0
    if (( count == 0 )); then
        # First holder: stamp a fresh marker. A later joiner deliberately
        # does NOT refresh the expiry -- the TTL is a safety-net backstop,
        # not a per-holder renewal lease.
        tmp="$(mktemp "${UPDATE_MARKER}.XXXXXX")"
        echo "$(( $(date +%s) + ttl ))" > "${tmp}"
        mv -f "${tmp}" "${UPDATE_MARKER}"
    fi
    tmp="$(mktemp "${UPDATE_MARKER_REFCOUNT}.XXXXXX")"
    echo "$(( count + 1 ))" > "${tmp}"
    mv -f "${tmp}" "${UPDATE_MARKER_REFCOUNT}"
    exec 9>&-
    _UPDATE_MARKER_HELD=true
}
# Releases this invocation's own refcount slot; only the holder that takes
# the count to zero actually removes the marker file, so it stays present
# for the full duration of whichever concurrent transition runs longest.
# Best-effort: a read/write race here is never fatal to the caller's own
# exit (the TTL remains the backstop if the refcount file itself is ever
# lost or corrupted).
_clear_update_marker() {
    [[ "$_UPDATE_MARKER_HELD" == true ]] || return 0
    _UPDATE_MARKER_HELD=false
    { exec 9>"${UPDATE_MARKER_REFCOUNT_LOCK}"; } 2>/dev/null || return 0
    flock -w 10 9 || true
    local count tmp
    count="$(cat "${UPDATE_MARKER_REFCOUNT}" 2>/dev/null || echo 0)"
    [[ "$count" =~ ^[0-9]+$ ]] || count=0
    (( count > 0 )) && (( count-- ))
    if (( count <= 0 )); then
        rm -f "${UPDATE_MARKER}" "${UPDATE_MARKER_REFCOUNT}"
    else
        tmp="$(mktemp "${UPDATE_MARKER_REFCOUNT}.XXXXXX")"
        echo "${count}" > "${tmp}"
        mv -f "${tmp}" "${UPDATE_MARKER_REFCOUNT}"
    fi
    exec 9>&-
}

. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"

_scrub_payload_build_artifacts() {
    local extra_dir="${1:-}"
    rm -rf "$PLUGIN_DIR/build" "$PLUGIN_DIR"/*.egg-info            "$PLUGIN_DIR"/src/*.egg-info 2>/dev/null || true
    local lib_dir
    for lib_dir in "$PLUGIN_DIR"/libs/*/; do
        [[ -d "$lib_dir" ]] || continue
        rm -rf "${lib_dir}build" "${lib_dir}"*.egg-info                "${lib_dir}"src/*.egg-info 2>/dev/null || true
    done
    if [[ -n "$extra_dir" && "$extra_dir" != "$PLUGIN_DIR" ]]; then
        rm -rf "$extra_dir/build" "$extra_dir"/*.egg-info                "$extra_dir"/src/*.egg-info 2>/dev/null || true
    fi
}

_uv_pip_install_resilient() {
    local scrub_dir="$1"; shift
    local INSTALLER_ENGINE_BEFORE_ATTEMPT=_scrub_payload_build_artifacts
    local INSTALLER_ENGINE_BEFORE_ATTEMPT_ARGUMENT="$scrub_dir"
    local out rc=0
    if out="$(invoke_uv_pip_install_resilient uv "$@" 2>&1)"; then
        _scrub_payload_build_artifacts "$scrub_dir"
        printf '%s\n' "$out"
        return 0
    else
        rc=$?
    fi
    printf '%s\n' "$out" >&2
    return "$rc"
}

# A venv is only healthy when BOTH its python binary and pyvenv.cfg exist --
# checking the binary alone treats a #6852-corrupted slot (python present,
# pyvenv.cfg missing) as already healthy and never rebuilds it.
_venv_healthy() {
    [[ -x "$1/bin/python" && -f "$1/pyvenv.cfg" ]]
}

_create_application_venv() (
    local support
    [[ -n "${BRIDGE_INSTALLER_UV:-}" ]] || _initialize_bridge_bootstrap Inspect || return
    support="$(_bridge_installer_support)" || return
    . "$support/bootstrap-uv.sh" || return
    unset UV_CONFIG_FILE BASH_ENV ENV
    export UV_NO_CONFIG=1
    invoke_uv_bootstrap_environment "$BASH" --noprofile --norc -c '
        . "$1/installer-engine.sh" || exit
        _warn() { printf "%s\n" "$1" >&2; }
        new_signed_venv "$2" "$3" 3.12
    ' bridge-application-construction "$support" "$BRIDGE_INSTALLER_UV" "$VENV_DIR"
)

# === install-contract:v3 versioned-venv helpers (agent-bridge) ===
_versioned_activate() {
    # Swap the stable `venv` symlink to this version's freshly-built slot, moving
    # a legacy real `venv` aside on first migration (--replace-nonlink). No-op in
    # legacy mode. The caller must have stopped/cut over any daemon holding the
    # old venv first.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || py="$LINK_DIR/bin/python"
    if ! "$py" "$vr" --root "$INSTALL_DIR" --link-name "venv" activate "$SRC_VERSION" --replace-nonlink --no-link; then
        _fail "Failed to activate versioned runtime slot (versions/$SRC_VERSION; marker-only, no venv link)"
        return 1
    fi
    _ok "Runtime version $SRC_VERSION active (venv -> versions/$SRC_VERSION)"
}

_versioned_current() {
    # The version the `venv` link currently points at (empty for a legacy real
    # venv or a fresh box).
    [[ "$VERSIONED_RUNTIME" == 1 ]] || { echo ""; return 0; }
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$LINK_DIR/bin/python"
    [[ -x "$py" ]] || py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || { echo ""; return 0; }
    "$py" "$vr" --root "$INSTALL_DIR" --link-name "venv" current 2>/dev/null || echo ""
}

_versioned_gc() {
    # Prune old version slots, keeping current + the given previous-good +
    # live-pid-pinned slots. Best-effort. No-op in legacy mode.
    local keep_prev="${1:-}"
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$LINK_DIR/bin/python"
    [[ -x "$py" ]] || py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || return 0
    if [[ -n "$keep_prev" ]]; then
        "$py" "$vr" --root "$INSTALL_DIR" --link-name "venv" gc --protect-pids --keep "$keep_prev" 2>&1 | sed 's/^/  ...    gc: /' || true
    else
        "$py" "$vr" --root "$INSTALL_DIR" --link-name "venv" gc --protect-pids 2>&1 | sed 's/^/  ...    gc: /' || true
    fi
}

_rt_python() {
    # The versioned-slot interpreter, resolved exactly as the binstub, hooks and
    # service launcher do -- via the deployed `bin/resolve-runtime.sh`
    # (current-version marker -> last-known-good -> newest complete slot).
    #
    # `_versioned_activate` runs with `--no-link`, so there is NO `venv` symlink
    # to resolve through: activate actively removes a stale one. Anything that
    # reached for `$LINK_DIR/bin/agent-bridge` was therefore unreachable, and
    # `do_start` failed on every install (#765 uniform-runtime-resolution).
    #
    # Prints the interpreter path; returns 1 when no runtime is installed, so
    # callers degrade deliberately instead of binding a PATH python.
    local resolver="$INSTALL_DIR/bin/resolve-runtime.sh"
    local py=""
    if [[ -f "$resolver" ]]; then
        # Command substitution already subshells; sourcing cannot leak here.
        py="$(AGENT_RT_ROOT="$INSTALL_DIR"; . "$resolver" >/dev/null 2>&1; printf '%s' "${AGENT_RT_PY:-}")"
    fi
    # Mid-install the resolver may not be deployed yet -- fall back to the slot
    # this run just built.
    [[ -n "$py" && -x "$py" ]] || py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || return 1
    printf '%s' "$py"
}

_bridge_cli() {
    # Run the agent-bridge CLI out of the resolved slot. Mirrors the binstub's
    # `exec "$AGENT_RT_PY" -m agent_bridge "$@"`.
    local py
    py="$(_rt_python)" || return 127
    "$py" -m agent_bridge "$@"
}

_bootstrap_python() {
    [[ -n "${BRIDGE_BOOTSTRAP_PYTHON:-}" ]] ||
        _initialize_bridge_bootstrap Inspect || return
    printf '%s\n' "$BRIDGE_BOOTSTRAP_PYTHON"
}

_initialize_source_runtime() {
    [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" || -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]] || return 0
    local py
    py="$(_bootstrap_python)" || {
        _fail "Source runtime selection requires a bootstrap Python interpreter"
        return 1
    }
    SOURCE_RUNTIME_IDENTITY="$("$py" -I -B "$SCRIPT_DIR/versioned_runtime_source.py" \
        --payload "$PLUGIN_DIR" --package-version "$PACKAGE_VERSION" --plugin agent-bridge --format json)" || return 1
    SRC_VERSION="$("$py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_version"])' "$SOURCE_RUNTIME_IDENTITY")" || return 1
    VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
}

_uv_source_paths() {
    # The [tool.uv.sources] `path = "..."` dependencies one pyproject.toml ($1)
    # declares, resolved relative to that project's own directory (as uv
    # resolves them when installing it). Prints one directory per line; only
    # directories holding a pyproject.toml.
    local pp="$1" base rel resolved
    base="$(cd "$(dirname "$pp")" 2>/dev/null && pwd)" || return 0
    while IFS= read -r rel; do
        resolved="$(cd "$base" 2>/dev/null && cd "$rel" 2>/dev/null && pwd)" || continue
        [[ -f "$resolved/pyproject.toml" ]] && printf '%s\n' "$resolved"
    done < <(
        sed -n '/^\[tool\.uv\.sources\]/,/^\[/p' "$pp" 2>/dev/null |
        grep -o 'path[[:space:]]*=[[:space:]]*"[^"]*"' |
        sed -n 's/.*"\([^"]*\)".*/\1/p'
    )
    return 0
}

_payload_lib_roots() {
    # Every shared-library directory OUTSIDE $PLUGIN_DIR that this installer
    # installs into the runtime slot: the libraries it installs explicitly
    # (resolved through _resolve_vendored_lib, exactly as the build does) plus
    # the transitive closure of [tool.uv.sources] path dependencies of the
    # plugin and of those libraries (resolved live by `uv pip install`, e.g.
    # "../../libs/<lib>" in a checkout). Directories under $PLUGIN_DIR (a
    # materialized/vendored libs/ copy) are covered by the plugin scan in
    # _compute_payload_hash and are not repeated. One directory per line.
    local plugin_real lib dir pp key real i=0
    plugin_real="$(cd "$PLUGIN_DIR" 2>/dev/null && pwd)" || return 0
    local candidates=() pending=("$plugin_real/pyproject.toml")
    for lib in ssh-manager credential-relay zdd single-instance-lease config-migrate; do
        if dir="$(_resolve_vendored_lib "$lib")" && [[ -n "$dir" ]]; then
            candidates+=("$dir")
            pending+=("$dir/pyproject.toml")
        fi
    done
    for pp in "$plugin_real"/libs/*/pyproject.toml; do
        [[ -f "$pp" ]] && pending+=("$pp")
    done
    local visited=$'\n'
    while (( i < ${#pending[@]} )); do
        pp="${pending[$i]}"
        i=$((i + 1))
        [[ -f "$pp" ]] || continue
        key="$(cd "$(dirname "$pp")" 2>/dev/null && pwd)" || continue
        case "$visited" in *$'\n'"$key"$'\n'*) continue ;; esac
        visited+="$key"$'\n'
        while IFS= read -r dir; do
            candidates+=("$dir")
            pending+=("$dir/pyproject.toml")
        done < <(_uv_source_paths "$pp")
    done
    local seen=$'\n'
    for dir in "${candidates[@]+"${candidates[@]}"}"; do
        real="$(cd "$dir" 2>/dev/null && pwd)" || continue
        [[ "$real" == "$plugin_real" || "$real" == "$plugin_real"/* ]] && continue
        case "$seen" in *$'\n'"$real"$'\n'*) continue ;; esac
        seen+="$real"$'\n'
        printf '%s\n' "$real"
    done
    return 0
}

_payload_tree_digests() {
    # "<sha256>  <label>/<relpath>" for every installable file under $1,
    # labeled with prefix $2. Caches and build artifacts (which the build itself
    # writes into these trees) are excluded; $3 names a never-installed tests/
    # tree to skip: `top` (<dir>/tests) or `lib` (<dir>/<lib>/tests).
    local dir="$1" label="$2" tests="${3:-}"
    [[ -d "$dir" ]] || return 0
    local prune=()
    case "$tests" in
        top) prune=(-path ./tests -prune -o) ;;
        lib) prune=(-path './*/tests' -prune -o) ;;
    esac
    (
        cd "$dir" || exit 1
        find . ${prune[@]+"${prune[@]}"} -type f \
            ! -path '*/__pycache__/*' ! -path '*/.venv/*' ! -path '*/venv/*' \
            ! -path '*/.pytest_cache/*' ! -path '*/.mypy_cache/*' ! -path '*/.ruff_cache/*' \
            ! -path '*/.git/*' ! -path '*/node_modules/*' \
            ! -path '*/build/*' ! -path '*/dist/*' ! -path '*.egg-info/*' \
            ! -name '*.pyc' -print0 2>/dev/null \
          | LC_ALL=C sort -z \
          | xargs -0 -r sha256sum 2>/dev/null
    ) | sed "s#^\\([0-9a-f]*\\) [ *]\\./#\\1  $label/#"
}

_compute_payload_hash() {
    # Content fingerprint of EVERY source this installer installs into the
    # runtime slot (#935/#776/ce#811, #5472): sha256 over the sorted
    # "<per-file sha256>  <label>" list for pyproject.toml, src/, the
    # plugin-local libs/, and each shared library resolved outside $PLUGIN_DIR
    # (_payload_lib_roots), whose files are labeled "libs/<lib>/<relpath>" so
    # the value does not depend on where the checkout lives. Caches, build
    # artifacts and each library's own top-level tests/ (never installed) are
    # excluded, so building or testing never changes the value. Empty on error.
    # LC_ALL=C: identical-content files (e.g. empty __init__.py) tie on the
    # digest and are ordered by path, which must not depend on the caller's
    # locale (an interactive shell vs a service manager).
    (
        cd "$PLUGIN_DIR" 2>/dev/null || exit 0
        {
            [[ -f pyproject.toml ]] && sha256sum pyproject.toml 2>/dev/null
            # The declared project `readme`, embedded in installed metadata.
            [[ -f README.md ]] && sha256sum README.md 2>/dev/null
            [[ -f runtime-source.json ]] && sha256sum runtime-source.json
            _payload_tree_digests "$PLUGIN_DIR/src" src
            _payload_tree_digests "$PLUGIN_DIR/libs" libs lib
            local __lib
            while IFS= read -r __lib; do
                _payload_tree_digests "$__lib" "libs/$(basename "$__lib")" top
            done < <(_payload_lib_roots)
        } | LC_ALL=C sort | sha256sum 2>/dev/null | awk '{print $1}'
    ) || true
}

_payload_hash() {
    # The payload fingerprint admission, the completion marker and the deploy
    # manifest (installer-engine's write_deploy_manifest) all read. A completed
    # slot is reused only when this matches its marker, so _guard_published_slot
    # fixes it ONCE per transaction, before admission, and every later reader
    # gets that same value. After a build it is recomputed only to VERIFY the
    # sources did not change mid-build (_payload_unchanged_since_admission); a
    # mismatch fails the install instead of publishing either value.
    # Before it is fixed (no transaction yet), it is computed on demand.
    if [[ "${PAYLOAD_HASH_FIXED:-0}" == 1 ]]; then
        printf '%s' "${PAYLOAD_HASH:-}"
    else
        _compute_payload_hash
    fi
}

_payload_unchanged_since_admission() {
    # Post-build check that the slot holds the bytes admission hashed: the
    # build reads the sources AFTER PAYLOAD_HASH was fixed, so an edit landing
    # in between would put new bytes in the slot under a marker (and deploy
    # manifest) naming the old hash, and a later install of the old sources
    # would wrongly reuse it. Recomputes the hash directly (bypassing the
    # fixed _payload_hash value) and returns non-zero, after reporting it,
    # when it differs; the caller must then fail without publishing the
    # marker or manifest, or activating. Nothing to verify when no slot was
    # built (reuse) or no hash was admitted.
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" || -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
        local py identity
        py="$(_bootstrap_python)" || return 1
        identity="$("$py" -I -B "$SCRIPT_DIR/versioned_runtime_source.py" \
            --payload "$PLUGIN_DIR" --package-version "$PACKAGE_VERSION" --plugin agent-bridge \
            --expected-runtime-version "$SRC_VERSION" --format json)" || return 1
        if [[ "$identity" != "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _fail "Source runtime identity changed after runtime selection; refusing publication"
            return 1
        fi
    fi
    [[ "${1:-}" != source-only ]] || return 0
    [[ "${SLOT_ADMISSION:-}" != reuse ]] || return 0
    [[ "${PAYLOAD_HASH_FIXED:-0}" == 1 && -n "${PAYLOAD_HASH:-}" ]] || return 0
    local fresh
    fresh="$(_compute_payload_hash)"
    [[ "$fresh" != "$PAYLOAD_HASH" ]] || return 0
    _fail "Install sources changed during the build (payload hash $PAYLOAD_HASH at admission, ${fresh:-unavailable} now); refusing to publish runtime slot versions/$SRC_VERSION -- re-run the install"
    return 1
}

_versioned_slot_clean() {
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
    if [[ "$_RUNTIME_CONSTRUCTION_REUSE" == 1 ]]; then SLOT_ADMISSION=reuse; else SLOT_ADMISSION=construct; fi
}

_versioned_mark_complete() {
    local actual_hash
    local retention_option=""
    actual_hash="$(_payload_hash)" || return 1
    if [[ -n "${1:-}" && "$1" != "$actual_hash" ]]; then
        printf '%s\n' 'Payload changed during construction; completion refused' >&2
        return 1
    fi
    if [[ "${_RUNTIME_CONSTRUCTION_REUSE:-0}" != 1 ]]; then
        retention_option=--retain-helpers
    fi
    _runtime_construction_complete "$actual_hash" ${retention_option:+"$retention_option"}
}

_slot_admission() {
    # Classify the target numbered slot (versions/$SRC_VERSION) through the
    # shared versioned_runtime `check-admission` primitive, BEFORE anything
    # drains the daemon or touches the slot (#5472). Prints one of:
    #   construct              -- absent, or no completion marker: build as before
    #   reuse                  -- published with exactly this payload
    #   content-conflict       -- published with DIFFERENT payload content
    #   health-repair-required -- published evidence is malformed
    #   unverified             -- a completion marker exists but the payload
    #                             hash / admission could not be computed
    # Only construct/reuse may proceed: a published slot is immutable, so new
    # content needs a new version, never an in-place rebuild. A helper failure
    # with no completion marker on disk stays `construct`, so an incomplete
    # slot is still rebuilt exactly as before.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || { echo construct; return 0; }
    local fallback=construct
    if [[ -e "$VENV_DIR/.install-complete.json" || -L "$VENV_DIR/.install-complete.json" ]]; then
        fallback=unverified
    fi
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local ph
    ph="$(_payload_hash)"
    if [[ -z "$ph" || ! -f "$vr" ]]; then echo "$fallback"; return 0; fi
    local candidates=() py decision
    [[ -x "$VENV_DIR/bin/python" ]] && candidates+=("$VENV_DIR/bin/python")
    if py="$(_bootstrap_python)"; then candidates+=("$py"); fi
    for py in "${candidates[@]+"${candidates[@]}"}"; do
        if decision="$("$py" "$vr" --root "$INSTALL_DIR" --link-name "$(basename "$LINK_DIR")" check-admission "$SRC_VERSION" --payload-hash "$ph" 2>/dev/null)" \
                && [[ -n "$decision" ]]; then
            echo "$decision"
            return 0
        fi
    done
    echo "$fallback"
}

_slot_admission_refusal() {
    # The actionable refusal for a published same-version slot (#5472). There is
    # no override (--force included, matching the other runtime installers):
    # repair or new content always requires a distinct, newly versioned slot.
    local admission="$1"
    if [[ "$admission" == content-conflict ]]; then
        _fail "Runtime slot versions/$SRC_VERSION is already complete for different payload content; bump the plugin version instead of rebuilding an immutable slot in place"
    else
        _fail "Runtime slot versions/$SRC_VERSION carries completion evidence that could not be verified ($admission); bump the plugin version instead of rebuilding an immutable slot in place (repair requires a distinct generation)"
    fi
    _fail "Refused before draining, stopping, or rebuilding anything; the running agent-bridge service was left untouched."
}

_guard_published_slot() {
    # Returns 0 when the target slot is published with this exact payload AND
    # already active (the caller no-ops: no drain, no stop, no rebuild); returns
    # 1 when the caller should proceed (absent/incomplete slot, or a matching
    # but inactive one); EXITS 1 when the slot is published with different or
    # unverifiable content (#5472).
    local admission
    # Fix the transaction's payload fingerprint ONCE, before admission; the
    # completion marker and deploy manifest carry this same value (#5472).
    PAYLOAD_HASH="$(_compute_payload_hash)"
    PAYLOAD_HASH_FIXED=1
    admission="$(_slot_admission)"
    SLOT_ADMISSION="$admission"
    case "$admission" in
        construct) return 1 ;;
        reuse)
            if [[ "$(_versioned_current)" == "$SRC_VERSION" ]]; then
                _ok "agent-bridge $SRC_VERSION content matched -- reusing the immutable runtime slot."
                return 0
            fi
            return 1 ;;
        *)
            _slot_admission_refusal "$admission"
            exit 1 ;;
    esac
}
# === end install-contract:v3 versioned-venv helpers ===

_get_pid() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE")"
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
        rm -f "$PID_FILE"
    fi
    return 1
}

_active_port() {
    # Resolve the daemon's LIVE port from the routing table ($INSTALL_DIR/active.json).
    # Post-#694 a primary daemon binds an OS-assigned ephemeral port and advertises the
    # actual bound port there (the `agent-bridge` CLI client already resolves it the same
    # way). Health probes MUST use it, or a dynamic-port daemon looks dead on the pinned
    # $PORT and a routine redeploy health-gate false-fails a healthy daemon and can
    # self-inflict an outage (dotfiles #856). Echoes the live port, or nothing when there
    # is no routing table (fresh install / pinned-port deployment) so callers fall back to $PORT.
    local aj="$INSTALL_DIR/active.json"
    [[ -f "$aj" ]] || return 1
    local py=""
    py="$(_route_python)" || return 1
    "$py" -I -B - "$aj" <<'PYEOF' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    p = int((d.get("active") or {}).get("port") or 0)
except Exception:
    p = 0
if p > 0:
    print(p)
else:
    sys.exit(1)
PYEOF
}

_active_is_forward() {
    # Whether the routing table points at a host bridge this machine only
    # forwards to (a venue launcher wrote it): marked "forwarded", or the older
    # launcher form with a port but no bind/daemon pid/generation. Never start a
    # local daemon over it -- it would take the route over from the host.
    # Fails closed: a routing table no interpreter can read counts as a forward.
    local aj="$INSTALL_DIR/active.json" py=""
    [[ -f "$aj" ]] || return 1
    py="$(_route_python)" || return 0
    "$py" -I -B - "$aj" <<'PYEOF' 2>/dev/null
import json, sys
try:
    a = json.load(open(sys.argv[1])).get("active") or {}
    port = int(a.get("port") or 0)
except Exception:
    sys.exit(1)
fwd = (
    a.get("forwarded") is True
    or (a.get("pid") is None and "generation" not in a and "bind" not in a)
)
sys.exit(0 if port > 0 and fwd else 1)
PYEOF
}

_route_python() {
    # Quiet route probes must not depend on a healthy incumbent application slot.
    local py=""
    py="$(_bootstrap_python 2>/dev/null)" || return 1
    [[ -f "$py" && -x "$py" ]] || return 1
    printf '%s' "$py"
}

_active_signature() {
    local aj="$INSTALL_DIR/active.json" py=""
    [[ -f "$aj" ]] || return 1
    py="$(_route_python)" || return 1
    "$py" -I -B - "$aj" <<'PYEOF' 2>/dev/null
import json, sys
try:
    a = json.load(open(sys.argv[1])).get("active") or {}
    port = int(a.get("port") or 0)
except Exception:
    sys.exit(1)
is_forward = a.get("forwarded") is True or (
    a.get("pid") is None and "generation" not in a and "bind" not in a
)
if port <= 0 or is_forward:
    sys.exit(1)
print(json.dumps({
    "bind": a.get("bind"),
    "port": port,
    "pid": a.get("pid"),
    "generation": a.get("generation"),
}, sort_keys=True, separators=(",", ":")))
PYEOF
}

_update_lifecycle_still_targets_predecessor() {
    # $2 == allow-absent: after this update stopped the pinned predecessor, its
    # graceful shutdown clears its own route, so an absent route still means "ours".
    local pinned="${1:-}" allow_absent="${2:-}" current=""
    if _active_is_forward; then
        _step "Forwarded host bridge route appeared during update -- skipping drain/stop/start"
        return 1
    fi
    # An empty pin is the legacy fixed-port predecessor with no route: it must
    # stay empty. allow-absent relaxes only a pinned predecessor that exited.
    current="$(_active_signature 2>/dev/null || true)"
    if [[ "$allow_absent" == allow-absent && -n "$pinned" && -z "$current" ]]; then
        return 0
    fi
    if [[ "$current" != "$pinned" ]]; then
        _step "Active route changed during update -- skipping drain/stop/start"
        return 1
    fi
    return 0
}

_pinned_base_url() {
    # The validated predecessor's own endpoint (its _active_signature JSON; empty =
    # the fixed $PORT daemon), so the drain targets exactly it and never follows a
    # route rewritten after validation -- e.g. to a venue forward.
    local pinned="${1:-}" py=""
    if [[ -z "$pinned" ]]; then
        [[ -n "${PORT:-}" ]] || return 1
        echo "http://127.0.0.1:${PORT}"
        return 0
    fi
    py="$(_route_python)" || return 1
    "$py" -I -B -c 'import json, sys
a = json.loads(sys.argv[1])
port = int(a["port"])
bind = a.get("bind") or "127.0.0.1"
bind = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
print(("http://[%s]:%d" if ":" in bind else "http://%s:%d") % (bind, port))' "$pinned" 2>/dev/null
}

_update_lifecycle_drain_stop() {
    local pinned="${1:-}" timeout="${2:-120}" base=""
    if ! _update_lifecycle_still_targets_predecessor "$pinned"; then
        return 1
    fi
    if base="$(_pinned_base_url "$pinned")" && [[ -n "$base" ]]; then
        # AGENT_BRIDGE_BASE_URL overrides the routing table for the drain client.
        ( export AGENT_BRIDGE_BASE_URL="$base"; _drain_service "$timeout" )
    else
        _warn "Cannot pin the drain to the validated bridge -- skipping drain"
    fi
    # The drain can block for its full timeout; a venue forward may publish or
    # bind meanwhile. Re-check right before stopping so the stop's last-resort
    # $PORT cleanup never kills it.
    if ! _update_lifecycle_still_targets_predecessor "$pinned" allow-absent; then
        return 1
    fi
    do_stop
}

_update_lifecycle_start() {
    local pinned="${1:-}" message="${2:-Starting service...}"
    _UPDATE_START_SKIPPED=0
    if ! _update_lifecycle_still_targets_predecessor "$pinned" allow-absent; then
        _UPDATE_START_SKIPPED=1
        return 1
    fi
    _step "$message"
    do_start
}

_active_host() {
    # The daemon's LIVE bind address from the routing table, mirroring
    # install.ps1's endpoint resolution: default loopback, and treat a wildcard
    # bind as loopback (you cannot connect TO 0.0.0.0). A daemon bound to a
    # specific non-loopback address is otherwise unreachable on 127.0.0.1, so a
    # loopback-only probe would miss a healthy daemon and start a duplicate.
    local aj="$INSTALL_DIR/active.json"
    local host="" py=""
    if [[ -f "$aj" ]]; then
        if py="$(_route_python)"; then
            host="$(
                "$py" -I -B - "$aj" 2>/dev/null <<'PYEOF'
import json, re, sys
try:
    active = json.load(open(sys.argv[1])).get("active") or {}
    bind = str(active.get("bind") or "").strip()
except Exception:
    bind = ""
if bind.startswith("[") and bind.endswith("]"):
    bind = bind[1:-1]
# A wildcard is not connectable; fall back to loopback.
if bind in ("", "0.0.0.0", "::", "*"):
    bind = "127.0.0.1"
# Emit only a plain host literal. Anything else is not a usable endpoint,
# and a corrupt active.json must not reach the URL verbatim.
if not re.fullmatch(r"[A-Za-z0-9._:-]+", bind):
    bind = "127.0.0.1"
# An IPv6 literal needs brackets to be a valid URL authority.
if ":" in bind:
    bind = "[" + bind + "]"
print(bind)
PYEOF
            )"
        fi
    fi
    [[ -n "$host" ]] || host="127.0.0.1"
    printf '%s' "$host"
}
_health_check() {
    local retries=5 port
    for i in $(seq 1 $retries); do
        # Re-resolve each iteration: during a stop-restart active.json initially
        # advertises the old (now-stopped) daemon until the new one publishes.
        port="$(_active_port || true)"
        [[ -n "$port" ]] || port="$PORT"
        if curl -sf "http://127.0.0.1:${port}/health" > /dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

# Wait until the port is free (no listener). Returns 0 once clear, 1 on timeout.
_wait_port_free() {
    local retries=10
    for i in $(seq 1 $retries); do
        if ! ss -tlnp 2>/dev/null | grep -q ":${PORT} " && \
           ! curl -sf "http://127.0.0.1:${PORT}/health" > /dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# Best-effort graceful drain before a stop: give in-flight turns a chance to
# settle so a routine update does not hard-kill an active session (Phase 1
# zero-downtime). Bounded by --timeout and --force so an update never blocks
# indefinitely. Non-fatal -- the stop that follows is the backstop.
_drain_service() {
    local timeout="${1:-120}"
    # Drain the RUNNING daemon, resolved through the versioned-slot marker.
    _rt_python >/dev/null 2>&1 || return 0
    _step "Draining in-flight sessions (up to ${timeout}s)..."
    if _bridge_cli drain --timeout "$timeout" --force \
            > /dev/null 2>&1; then
        _ok "Drain window complete"
    else
        _warn "Drain reported busy sessions -- proceeding with swap"
    fi
}

# Resolve a vendored library path (libs/<name>) across multiple layouts.
# Prints the resolved directory path to stdout (nothing else).
# Returns 0 if found, 1 if not.
_resolve_vendored_lib() {
    local lib_name="$1"
    local candidate python reader_dir capture

    # 1. Vendored inside agent-bridge (marketplace install layout)
    candidate="$PLUGIN_DIR/libs/$lib_name"
    if [[ -f "$candidate/pyproject.toml" ]]; then
        cd "$candidate" && pwd
        return 0
    fi
    if [[ -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
        _fail "Source-qualified payload is missing its materialized library: $lib_name"
        return 1
    fi

    # 2. Relative path (git checkout layout: plugins/agent-bridge/../../libs/<name>)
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

# Resolve the ssh-manager / credential-relay vendored libs (thin wrappers).
_resolve_ssh_manager() { _resolve_vendored_lib ssh-manager; }
_resolve_credential_relay() { _resolve_vendored_lib credential-relay; }
# zero-downtime cutover primitives (module ``zdd``), extracted from this plugin.
_resolve_zdd() { _resolve_vendored_lib zdd; }
# single-instance lease + supersession self-retire + reconcile-set reaper
# (module ``single_instance_lease``), extracted from this plugin.
_resolve_single_instance_lease() { _resolve_vendored_lib single-instance-lease; }
# config schema versioning + migration (module ``config_migrate``).
_resolve_config_migrate() { _resolve_vendored_lib config-migrate; }

# Check if ssh-manager is already importable in the venv.
# Returns 0 if the key symbols can be imported successfully.
_ssh_manager_installed() {
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'from ssh_manager import SSHProfileSource, get_default_manager' 2>/dev/null
}

# Check if credential-relay is already importable in the venv.
_credential_relay_installed() {
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'from credential_relay import RelayBuilder' 2>/dev/null
}

# Check if the zdd cutover lib is already importable in the venv.
_zdd_installed() {
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'from zdd.cutover import CutoverOrchestrator' 2>/dev/null
}

# Check if the single-instance-lease lib is already importable in the venv.
_single_instance_lease_installed() {
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'from single_instance_lease import SingleInstance' 2>/dev/null
}

# Check if config-migrate is already importable in the venv.
_config_migrate_installed() {
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'from config_migrate import migrate_file' 2>/dev/null
}

# #1643: venue providers (agent-codespaces / agent-containers) are PURE
# providers.d markers -- the daemon drives their binstubs over a PROCESS BOUNDARY
# (the `agent-<sibling> namespace-* / relay-profile / relay-launch-env` CLIs, run
# from each sibling's OWN immutable venv) and NEVER imports a provider package. So
# a provider package inside the bridge venv is ALWAYS a stale vendored leftover
# (retired #892 vendoring model) that causes version skew and breaks dispatch
# (#1631/#1643). This actively prunes any such copy and GUARDS against one
# lingering, so the bridge venv stays provider-free.
# Sibling CLI binstubs remain owned by their own installers (~/.agent-<sibling>).
_install_sibling_plugins() {
    _step "Sibling plugins not vendored -- process-boundary CLI seams (#892/#1643)"
    _remove_vendored_providers
}

# Prune any stale venue-provider package from EVERY agent-bridge venv and fail if
# one is still importable afterward (the #1643 guard). Two venvs can carry a stale
# copy: the runtime slot being built ($VENV_DIR, still unpublished) and the
# retired legacy top-level ~/.agent-bridge/venv (the install-contract-v3
# leftover that agent-codespaces' old installer vendored into). We prune both:
# uv-uninstall first (clean dist-info removal), then belt-and-suspenders remove
# any raw-copied dirs, then probe importability from each venv's OWN interpreter.
# A `venv` SYMLINK is not a legacy venv: it targets an already-published slot,
# which is create-once (#5472) and must never be rewritten; activation removes
# the stale link instead.
_remove_vendored_providers() {
    local pys=() py pkg mod purelib leak
    [[ -x "$VENV_DIR/bin/python" ]] && pys+=("$VENV_DIR/bin/python")
    if [[ ! -L "$INSTALL_DIR/venv" && -x "$INSTALL_DIR/venv/bin/python" ]]; then  # runtime-resolution: allow legacy-venv cleanup (prune, not launch)
        pys+=("$INSTALL_DIR/venv/bin/python")  # runtime-resolution: allow legacy-venv cleanup (prune, not launch)
    fi
    if [[ ${#pys[@]} -eq 0 ]]; then
        _step "No bridge venv yet -- nothing to prune (#1643)"
        return 0
    fi
    for py in "${pys[@]}"; do
        for pkg in agent-codespaces agent-containers; do
            uv pip uninstall --python "$py" "$pkg" >/dev/null 2>&1 || true
        done
        # Belt-and-suspenders: drop any raw-copied package dir / dist-info left
        # behind by the retired vendoring (no uv metadata to uninstall).
        purelib="$("$py" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true)"
        if [[ -n "$purelib" && -d "$purelib" ]]; then
            for mod in agent_codespaces agent_containers; do
                rm -rf "$purelib/$mod" 2>/dev/null || true
                rm -rf "$purelib/$mod"-*.dist-info "$purelib/${mod//_/-}"-*.dist-info 2>/dev/null || true
            done
        fi
        # Guard: this venv's interpreter MUST NOT import a provider.
        leak="$("$py" -c 'import importlib.util,sys; bad=[m for m in ["agent_codespaces","agent_containers"] if importlib.util.find_spec(m)]; sys.stdout.write(",".join(bad)); sys.exit(1 if bad else 0)' 2>/dev/null)" && continue
        _fail "Provider package(s) still importable from $py after prune: $leak (#1643)"
        return 1
    done
    _ok "Bridge venv(s) provider-free (pure providers.d, #1643)"
}

# Sibling plugin binstubs (e.g. agent-codespaces) are owned by their own
# installer (~/.agent-codespaces), not by agent-bridge. Uninstall leaves them.
_remove_sibling_binstubs() {
    _step "Leaving sibling CLI binstubs in place (owned by their own installers)"
}

_git_info() {
    local path="$1"
    local commit branch dirty
    commit=$(git -C "$path" rev-parse --short HEAD 2>/dev/null || echo "unknown")
    branch=$(git -C "$path" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
    dirty="false"
    if [[ -n "$(git -C "$path" status --porcelain 2>/dev/null)" ]]; then
        dirty="true"
    fi
    echo "$commit $branch $dirty"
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

_write_deploy_manifest() {
    local source_path="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    local fields="${SOURCE_RUNTIME_IDENTITY:-}"
    fields="${fields#\{}"
    fields="${fields%\}}"
    write_deploy_manifest "agent-bridge" "agent-bridge" "$INSTALL_DIR" "$PLUGIN_DIR" "$VENV_DIR" "$fields" "$source_path" "$PACKAGE_VERSION"
}

_write_service_binstub() {
    local service_uv launcher="$INSTALL_DIR/bin/start-agent-bridge" staged
    service_uv="$(command -v uv)" || return 1
    [[ "$service_uv" == /* && -x "$service_uv" ]] || return 1
    _runtime_publication_state "$launcher" >/dev/null || return 1
    _runtime_publication_stage "$launcher" staged || return 1
    printf '%s\n_uv_directory=%q\n' '#!/usr/bin/env bash' "${service_uv%/*}" \
        > "$staged" || return 1
    cat >> "$staged" << 'SERVICE' || return 1
set -euo pipefail
[[ -z "$_uv_directory" ]] || export PATH="$_uv_directory:$PATH"
root="$(CDPATH= cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
export AGENT_RT_ROOT="$root"
AGENT_RT_RESOLVE_TRACE_MODE=read-only
if ! . "$root/bin/resolve-runtime.sh"; then
    printf '[agent-bridge] service runtime resolver failed.\n' >&2
    exit 126
fi
[[ -n "$AGENT_RT_PY" ]] || {
    printf '[agent-bridge] service runtime unavailable; use explicit installation management.\n' >&2
    exit 126
}
[[ -f "$root/bin/native_owned.sh" && -f "$root/bin/daemon_instance_runtime.pyz" ]] || {
    printf '[agent-bridge] service custody support unavailable; use explicit installation management.\n' >&2
    exit 126
}
. "$root/bin/native_owned.sh"
selection="$(mktemp -d -t agent-bridge-selector.XXXXXXXX)" || exit 1
_selection_owner=$BASHPID
_unlink_selection_files() {
    [[ "$BASHPID" == "$_selection_owner" && -n "$selection" ]] || return 0
    rm -f -- "$selection/lifetime" "$selection/readiness" \
        "$selection/selector.log" "$selection/python" || return 1
    rmdir -- "$selection" || return 1
    selection=''
}
trap _unlink_selection_files EXIT
_canonical_selection="$(CDPATH= cd -P -- "$selection" && pwd -P)" || exit 1
selection="$_canonical_selection"
exec {_selection_result}<>"$selection/python" {_selection_log}<>"$selection/selector.log"
start_native_owned_process "$selection" "$selection/selector.log" 300 \
    "$BASH" -c '. "$1"; resolve_uv_runtime_python "$2" > "$3"' \
    service-selector "$root/bin/bootstrap-uv.sh" "$AGENT_RT_PY" \
    "/proc/self/fd/$_selection_result" || exit 1
_unlink_selection_files || exit 1
trap - EXIT
wait_native_owned_process 300 || exit 1
cat <&"$_selection_log" >&2
[[ "$__native_owned_code" == 0 ]] || exit "$__native_owned_code"
python="$(cat <&"$_selection_result")"
exec {_selection_result}>&- {_selection_log}>&-
[[ "$python" == "$AGENT_RT_PY" ]] || exit 1
export PYTHONUTF8=1
unset PYTHONHOME PYTHONPATH
app_root="${AGENT_RT_ROOT:-$root}"
export AGENT_BRIDGE_INSTALL_DIR="$app_root"
export AGENT_BRIDGE_CONFIG_DIR="$app_root"
export AGENT_BRIDGE_CONNECT_LOG="$app_root/logs/connect.log"
cd -- "$app_root"
exec "$python" -I -B -c '
import os
import sys
sys.path.insert(0, sys.argv[2])
from agent_procutil.native_child import NativeChildCustody
NativeChildCustody(int(sys.argv[1])).retire()
os.close(8)
os.execv(sys.argv[3], sys.argv[3:])
' "$__native_owned_pid" "$root/bin/daemon_instance_runtime.pyz" \
    "$python" -m agent_bridge start "$@"
SERVICE
    chmod +x "$staged" || return 1
    _runtime_publication_commit_file "$launcher" "$staged"
}

_install_systemd_unit() {
    # Only install systemd unit if systemd is available and we have user units
    if ! command -v systemctl &>/dev/null; then
        _skip "systemd not available -- skipping unit installation"
        return
    fi
    _write_service_binstub || return 1

    local unit_dir="$HOME/.config/systemd/user"
    mkdir -p "$unit_dir"

    # Keep the unit independent of an immutable slot and admit its interpreter
    # through uv before executing any application Python.
    local unit_root="${INSTALL_DIR//\\/\\\\}"
    unit_root="${unit_root//\"/\\\"}"
    unit_root="${unit_root//%/%%}"
    local working_directory="${INSTALL_DIR//%/%%}"

    cat > "$unit_dir/$SYSTEMD_UNIT" << EOF
[Unit]
Description=Agent-Bridge -- inter-agent communication service
After=network.target

[Service]
Type=simple
# KillMode=process: on stop/restart, signal ONLY the main daemon process, not
# the whole cgroup. This lets a survivable Session Host (session_host_enabled)
# and its Copilot --acp child outlive an agent-bridge restart so the new daemon
# can reattach (effort agent-bridge-version-mux, #1759; fixes #1780 -- the
# default KillMode=control-group cgroup-kills the host). The daemon's own
# lifespan shutdown gracefully stops SSH masters, the credential relay, and
# non-host sessions, so nothing else leaks. This is the systemd analog of the
# Windows Job Object breakaway.
KillMode=process
ExecStart=/bin/bash bin/start-agent-bridge
ExecStopPost=/bin/sleep 2
Restart=on-failure
RestartSec=5
WorkingDirectory=$working_directory/.
Environment="AGENT_BRIDGE_INSTALL_DIR=$unit_root"
Environment="AGENT_BRIDGE_CONFIG_DIR=$unit_root"
Environment="AGENT_BRIDGE_CONNECT_LOG=$unit_root/logs/connect.log"
Environment=PYTHONUTF8=1

[Install]
WantedBy=default.target
EOF

    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable "$SYSTEMD_UNIT" 2>/dev/null || true
    _ok "systemd user unit installed and enabled"
}

_migration_check() {
    local old_manifest="$INSTALL_DIR/deploy-manifest.json"
    [[ -f "$old_manifest" ]] || return 0

    if grep -q '"installer_path".*services/agent-bridge' "$old_manifest" 2>/dev/null; then
        _step "Migrating from legacy project-service installer"
        _step "  Preserving config, auth, and DB"

        # Stop old instance
        if pid=$(_get_pid); then
            _step "  Stopping running instance (pid=$pid)"
            kill "$pid" 2>/dev/null || true
            sleep 2
            rm -f "$PID_FILE"
        fi

        # Stop old systemd unit if managed by the legacy installer
        if systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
            systemctl --user stop "$SYSTEMD_UNIT" 2>/dev/null || true
        fi

        _ok "Migration from legacy project-service installer detected"
    fi
}

# -- Actions -----------------------------------------------------------------

# --- self-provisioning helpers (runtime-self-provisioning pattern) -----------
# Vendor a standalone uv into the runtime tool dir when uv is absent (pristine or
# governed box) instead of dead-ending; add it to PATH for this run.
_ensure_uv() {
    if ensure_uv "$INSTALL_DIR" tool 1 >/dev/null; then
        return 0
    fi
    _fail "uv is required but not found, and vendoring failed (no reachable uv installer). Install uv, then retry."
    return 1
}

_ensure_uv_index() {
    [[ -n "${UV_INDEX_URL:-}${UV_DEFAULT_INDEX:-}" ]] && return 0
    local support py idx site_prefix=""
    support="$(_bridge_installer_support)" || return
    [[ -f "$support/installer_pip_index.py" ]] || {
        _fail 'The index reader is not prepared; use the owning source-preparation flow.'
        return 1
    }
    if [[ -n "${VIRTUAL_ENV:-}" && -f "$VIRTUAL_ENV/pyvenv.cfg" ]]; then
        site_prefix="$VIRTUAL_ENV"
    elif [[ -n "${CONDA_PREFIX:-}" && -d "$CONDA_PREFIX/conda-meta" ]]; then
        site_prefix="$CONDA_PREFIX"
    fi
    [[ -n "${BRIDGE_INSTALLER_UV:-}" ]] || _initialize_bridge_bootstrap Inspect || return
    py="$(_bootstrap_python)" || return
    idx="$("$py" -I -B -X utf8 "$support/installer_pip_index.py" \
        --uv "$BRIDGE_INSTALLER_UV" --site-prefix "$site_prefix" </dev/null)" || return
    if [[ -n "$idx" ]]; then export UV_DEFAULT_INDEX="$idx"; _step "uv index derived from pip config (governed-feed bridge)"; fi
}

# Deploy the self-provisioning binstub (install-on-first-use). Fast path execs the
# venv console script; otherwise it provisions on first use -- announcing (a human
# line + a machine-readable ::agent-provisioning:: signal so a caller can extend
# its timeout), observing the canonical queued installer rather than owning it.
deploy_binstub() {
    [[ -f "$SCRIPT_DIR/bootstrap-uv.sh" && -f "$SCRIPT_DIR/native_owned.sh" &&
        -f "$SCRIPT_DIR/daemon_instance_runtime.pyz" ]] || {
        _fail "Service runtime admission support is unavailable; update the owning installation"
        return 1
    }
    mkdir -p "$INSTALL_DIR/bin" || return 1
    if $PUBLISH_GLOBAL_BINSTUBS; then
        mkdir -p "$LOCAL_BIN" || return 1
    fi
    # Co-deploy the canonical marker-only resolver so the binstub resolves the
    # interpreter the ONE uniform way (uniform-runtime-resolution, #765).
    for r in resolve-runtime.sh resolve-runtime.ps1 bootstrap-uv.sh native_owned.sh daemon_instance_runtime.pyz; do
        if [[ -f "$SCRIPT_DIR/$r" ]]; then
            _runtime_publication_copy "$SCRIPT_DIR/$r" "$INSTALL_DIR/bin/$r" || return 1
        fi
    done
    # Native service callers use the Python resolver without a payload or PATH.
    mkdir -p "$INSTALL_DIR/scripts" || return 1
    for r in versioned_runtime.py versioned_runtime_leases.py versioned_runtime_construction.py versioned_runtime_source.py versioned_runtime_identity.py versioned_runtime_publication.py; do
        _runtime_publication_copy "$SCRIPT_DIR/$r" "$INSTALL_DIR/scripts/$r" || return 1
    done
    if ! $PUBLISH_GLOBAL_BINSTUBS; then
        _ok "Scoped install keeps the global compatibility binstub unchanged"
        return 0
    fi

    printf '#!/usr/bin/env bash\n_root=%q\n_source=%q\n_qualified_source=%q\n' \
        "$INSTALL_DIR" "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" "${SOURCE_RUNTIME_IDENTITY:+1}" > "$BINSTUB"
    cat >> "$BINSTUB" << 'STUB'
set -euo pipefail
export PYTHONUTF8=1
unset PYTHONPATH PYTHONHOME
_snap="$(cat "$_root/payload-dir" 2>/dev/null || true)"
_payload="$_snap"
# Prefer the exact publisher for old snapshots lacking canonical source proof.
if [[ -z "$_qualified_source" && ( -z "$_snap" || ! -f "$_snap/snapshot-provenance.json" ) ]]; then
    _payload=""
    if [[ -f "$_source/scripts/runtime-gate.sh" ]]; then _payload="$_source"; fi
fi
if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]] ||
   ! grep -Fq '# Installation driver contract: bridge-first-use-v1' "$_payload/scripts/runtime-gate.sh"; then
    if [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        _resolver="$_root/bin/resolve-runtime.sh"
        if [[ -f "$_resolver" ]] &&
           grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
            AGENT_RT_ROOT="$_root"
            AGENT_RT_RESOLVE_TRACE_MODE=ready
            AGENT_RT_PY=""
            if ! . "$_resolver"; then
                printf '[agent-bridge] runtime resolver failed. Re-enable/update the owning plugin, then retry.\n' >&2
                exit 126
            fi
            if [[ -n "$AGENT_RT_PY" ]]; then
                _app_root="${AGENT_RT_ROOT:-$_root}"
                export AGENT_BRIDGE_INSTALL_DIR="$_app_root"
                export AGENT_BRIDGE_CONFIG_DIR="$_app_root"
                export AGENT_BRIDGE_CONNECT_LOG="$_app_root/logs/connect.log"
                unset AGENT_BRIDGE_INSTALLATION_ID
                exec "$AGENT_RT_PY" -m agent_bridge "$@"
            fi
        fi
    fi
    printf '[agent-bridge] retained runtime gate lacks the queued command contract. Re-enable/update the owning plugin, then retry.\n' >&2
    exit 126
fi
export AGENT_BRIDGE_INSTALL_DIR="$_root"
export AGENT_BRIDGE_CONFIG_DIR="$_root"
export AGENT_BRIDGE_PAYLOAD_ROOT="$_payload"
exec bash "$_payload/scripts/runtime-gate.sh" "$@"
STUB
    chmod +x "$BINSTUB"
    _ok "Binstub: $BINSTUB (self-provisioning)"
}

# Cheap "splat the binstub, defer the runtime" install (fits a sessionStart hook's
# grace window): record the REAL payload path + deploy the self-provisioning
# binstub -- NO venv, NO uv. The runtime builds itself on the binstub's first use.
do_stamp() {
    _step 'agent-bridge stamp; runtime deferred to first use'
    mkdir -p "$INSTALL_DIR"
    if $PUBLISH_GLOBAL_BINSTUBS; then
        mkdir -p "$LOCAL_BIN"
    fi
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _payload_unchanged_since_admission source-only || return 1
        local py snapshot
        py="$(_bootstrap_python)" || return 1
        snapshot="$("$py" -I -B "$SCRIPT_DIR/versioned_runtime_source.py" \
            --payload "$PLUGIN_DIR" --package-version "$PACKAGE_VERSION" --plugin agent-bridge \
            --expected-runtime-version "$SRC_VERSION" \
            --expected-source-identity "$SOURCE_RUNTIME_IDENTITY" \
            --snapshot-root "$INSTALL_DIR")" || return 1
        [[ -n "$snapshot" ]] || {
            _fail "Source snapshot publisher returned no path"; return 1;
        }
        _payload_unchanged_since_admission source-only || return 1
        publish_legacy_snapshot_source "$snapshot" "$SCRIPT_DIR" \
            "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" agent-bridge "$INSTALL_DIR" \
            "${COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT:-${COPILOT_PROJECT_DIR:-$PWD}}" \
            "$(basename -- "$snapshot")" "$SRC_VERSION" || return 1
        "$py" -I -B "$SCRIPT_DIR/versioned_runtime.py" --root "$INSTALL_DIR" \
            publish-redirects --payload-dir "$snapshot" --version "$SRC_VERSION" \
            --expected-source-identity "$SOURCE_RUNTIME_IDENTITY" || return 1
    else
        printf '%s\n' "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" > "$INSTALL_DIR/payload-dir"
    fi
    deploy_binstub
    if $PUBLISH_GLOBAL_BINSTUBS; then
        _ok "Stamped: binstub on PATH; runtime provisions on first use."
    else
        _ok "Stamped: scoped runtime metadata recorded; payload-local commands provision on first use."
    fi
}

# Cross-process install serialization (ce#776/#777 follow-up; ce#802 review): a
# second install/update of the same version must not rebuild the venv over an
# in-flight one (the racing rebuild that yields a DOA slot, dotfiles#1612). An
# exclusive lock on $INSTALL_DIR/.install.lock -- flock on fd 8, or a pid-symlink
# fallback where flock is unavailable -- is held for the whole build. It FAILS
# CLOSED: a run never proceeds unlocked. Returns 0 when acquired, 75 when another
# install held it for the whole wait (COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC,
# default 150s; the caller reports "blocked by lock", never success), and 1 on a
# lock fault. The OS drops the flock when this process exits; a dead owner's pid
# symlink is reaped. The direct (nohup) daemon start closes fd 8 (8>&-) so a
# launched daemon never inherits and holds the lock; systemd-launched and
# python-cutover (close_fds) daemons don't.
__install_lock_link=""
__install_lock_fd=""

_install_lock_timeout() {
    local __t="${COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC:-}"
    case "$__t" in
        ''|*[!0-9]*) __t=150 ;;
    esac
    [[ "$__t" -gt 0 ]] 2>/dev/null || __t=150
    printf '%s' "$__t"
}

_exit_install_lock() {
    # Runs from EXIT traps: never fail, even if the lock state was never set.
    if [[ -n "${__install_lock_link:-}" ]]; then
        local __owner
        __owner="$(readlink "$__install_lock_link" 2>/dev/null || true)"
        [[ "$__owner" == "$$" ]] && rm -f "$__install_lock_link"
        __install_lock_link=""
    elif [[ -n "${__install_lock_fd:-}" ]]; then
        flock -u "$__install_lock_fd" 2>/dev/null || true
        exec 8>&-
        __install_lock_fd=""
    fi
    return 0
}

_enter_install_lock() {
    local __timeout
    __timeout="$(_install_lock_timeout)"
    mkdir -p "$INSTALL_DIR" 2>/dev/null || return 1
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != "1" ]]; then
        { exec 8>"$INSTALL_DIR/.install.lock"; } 2>/dev/null || return 1
        # Only a lock conflict maps to 75; any other flock failure is a fault.
        local __frc=0
        flock -E 75 -w "$__timeout" 8 || __frc=$?
        if [[ "$__frc" -ne 0 ]]; then
            exec 8>&-
            [[ "$__frc" -eq 75 ]] && return 75
            return 1
        fi
        __install_lock_fd=8
        return 0
    fi
    # No flock binary (macOS, minimal images): take the same flock(2) lock on
    # .install.lock through Python, so this run still excludes flock-based and
    # PowerShell (FileShare.None) installers. The lock belongs to fd 8's open
    # file description and outlives the short-lived Python process.
    local __py=""
    if [[ "${COPILOT_EXT_NO_PYFLOCK:-}" != "1" ]]; then
        if ! __py="$(_bootstrap_python)" || [[ -z "$__py" || ! -f "$__py" || ! -x "$__py" ]]; then
            _fail "Prepared bootstrap Python is unavailable or invalid; run explicit installer preparation before retrying no-flock locking"
            return 1
        fi
        { exec 8>"$INSTALL_DIR/.install.lock"; } 2>/dev/null || return 1
        local __prc=0
        "$__py" -I -B -c '
import sys, time
try:
    import fcntl
except ImportError:
    sys.exit(3)
deadline = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(75)
        time.sleep(0.25)
    except OSError:
        sys.exit(1)
' "$__timeout" || __prc=$?
        if [[ "$__prc" -eq 0 ]]; then
            __install_lock_fd=8
            return 0
        fi
        exec 8>&-
        [[ "$__prc" -eq 3 ]] || { [[ "$__prc" -eq 75 ]] && return 75; return 1; }
    fi
    # Last resort, no flock(2) available at all: a pid symlink. It excludes
    # only other installers that also lack flock(2).
    local __link="$INSTALL_DIR/.install.lock.pid" __deadline __owner __live __now __held=0
    __deadline=$(( $(date +%s) + __timeout ))
    until ln -s "$$" "$__link" 2>/dev/null; do
        if [[ "$(date +%s)" -ge "$__deadline" ]]; then
            # Contention only when another install was actually seen holding
            # the lock; a path that could never be created or attributed is a
            # lock fault.
            [[ "$__held" -eq 1 ]] && return 75
            return 1
        fi
        __owner="$(readlink "$__link" 2>/dev/null || true)"
        if [[ -z "$__owner" ]]; then
            # The link vanished after the failed `ln -s`, or the path is not a
            # symlink this lock can attribute. Never unlink here: creators are
            # not serialized by the reap mutex. Retry; an unattributable path
            # fails closed at the deadline.
            __held=0
            sleep 0.1
            continue
        fi
        case "$__owner" in
            *[!0-9]*) __live=0 ;;
            *) if kill -0 "$__owner" 2>/dev/null; then __live=1; else __live=0; fi ;;
        esac
        # Contention means the latest look found a live holder; a stale owner
        # whose recovery cannot proceed is a fault at the deadline.
        __held="$__live"
        if [[ "$__live" == 1 ]]; then
            sleep 1
        elif ln -s "$$" "$__link.reap" 2>/dev/null; then
            # `ln -s` into a directory at the reap path creates a child and
            # succeeds without taking the mutex, so two contenders could both
            # "recover". Only our own pid link at the reap path is the mutex.
            if [[ ! -L "$__link.reap" || "$(readlink "$__link.reap" 2>/dev/null || true)" != "$$" ]]; then
                [[ -L "$__link.reap/$$" ]] && rm -f "$__link.reap/$$"
                return 1
            fi
            # Serialized stale-owner recovery: unlink only while the link still
            # holds the exact owner judged stale and that owner is still dead.
            __now="$(readlink "$__link" 2>/dev/null || true)"
            if [[ -n "$__now" && "$__now" == "$__owner" ]]; then
                case "$__now" in
                    *[!0-9]*) rm -f "$__link" ;;
                    *) kill -0 "$__now" 2>/dev/null || rm -f "$__link" ;;
                esac
            fi
            rm -f "$__link.reap"
        else
            # Another contender is reaping. A reap mutex whose owner died
            # mid-reap is never reclaimed automatically; the run fails closed
            # at its deadline until the stale .reap link is removed.
            sleep 0.1
        fi
    done
    # `ln -s` into an existing directory creates a child and succeeds: accept
    # only our own pid link at the lock path itself.
    if [[ ! -L "$__link" || "$(readlink "$__link" 2>/dev/null || true)" != "$$" ]]; then
        [[ -L "$__link/$$" ]] && rm -f "$__link/$$"
        return 1
    fi
    __install_lock_link="$__link"
    return 0
}

_require_install_lock() {
    # Acquire the install lock for this run or exit: 75 (blocked by lock) when
    # another install held it the whole wait, 1 on a lock fault. Never proceeds
    # unlocked and never reports a skipped run as success.
    local __rc=0
    _enter_install_lock || __rc=$?
    if [[ "$__rc" -eq 75 ]]; then
        _fail "Another agent-bridge install held the install lock ($INSTALL_DIR/.install.lock) for $(_install_lock_timeout)s -- this run changed nothing (blocked by lock); rerun once it finishes"
        exit 75
    elif [[ "$__rc" -ne 0 ]]; then
        _fail "Could not acquire the install transaction lock ($INSTALL_DIR/.install.lock) -- refusing to proceed unlocked"
        exit 1
    fi
    trap '_lifecycle_finish "$?"; _exit_install_lock' EXIT
}

_install_slot_build() {
    # Build the target slot from scratch for do_install: venv, vendored libs,
    # the agent-bridge package. Only for an absent or incomplete slot -- a
    # completed slot is never rebuilt in place (#5472).
    # #935: toss an INCOMPLETE prior slot first so we never `uv venv
    # --allow-existing` over a half-built corpse (the current/active slot is
    # never tossed). No-op in legacy mode.
    # Create venv via uv
    if ! _venv_healthy "$VENV_DIR"; then
        if [[ -x "$VENV_DIR/bin/python" ]]; then
            _warn "Existing venv python present but pyvenv.cfg is missing at $VENV_DIR/pyvenv.cfg (shared interpreter race, #6852) -- rebuilding"
            rm -rf "$VENV_DIR"
        fi
        _step "Creating venv via uv..."
        if ! _create_application_venv; then
            _fail "Failed to create venv at $VENV_DIR"
            exit 1
        fi
        _ok "Venv created"
    else
        _skip "Venv already exists"
    fi

    # Install package via uv (ssh-manager library first, then agent-bridge)
    _step "Installing agent-bridge package..."
    local ssh_manager_dir
    if ssh_manager_dir="$(_resolve_ssh_manager)"; then
        if ! _uv_pip_install_resilient "$ssh_manager_dir" --python "$VENV_DIR/bin/python" \
                --reinstall-package agent-ssh-manager --refresh-package agent-ssh-manager \
                "$ssh_manager_dir" --quiet; then
            _fail "ssh-manager install failed"
            exit 1
        fi
    elif _ssh_manager_installed; then
        _step "ssh-manager already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate ssh-manager library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        exit 1
    fi
    # credential-relay (the relay framework agent-bridge runs in its daemon).
    local cred_relay_dir
    if cred_relay_dir="$(_resolve_credential_relay)"; then
        if ! _uv_pip_install_resilient "$cred_relay_dir" --python "$VENV_DIR/bin/python" \
                --reinstall-package agent-credential-relay --refresh-package agent-credential-relay \
                "$cred_relay_dir" --quiet; then
            _fail "credential-relay install failed"
            exit 1
        fi
    elif _credential_relay_installed; then
        _step "credential-relay already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate credential-relay library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        exit 1
    fi
    # zdd (zero-downtime cutover primitives: routing table + orchestrator).
    local zdd_dir
    if zdd_dir="$(_resolve_zdd)"; then
        if ! _uv_pip_install_resilient "$zdd_dir" --python "$VENV_DIR/bin/python" \
                --reinstall-package agent-zdd --refresh-package agent-zdd \
                "$zdd_dir" --quiet; then
            _fail "zdd install failed"
            exit 1
        fi
    elif _zdd_installed; then
        _step "zdd already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate zdd library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        exit 1
    fi
    # single-instance-lease (one active daemon per host: lease + self-retire + reaper).
    local sil_dir
    if sil_dir="$(_resolve_single_instance_lease)"; then
        if ! _uv_pip_install_resilient "$sil_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-single-instance-lease --refresh-package agent-single-instance-lease "$sil_dir" --quiet; then
            _fail "single-instance-lease install failed"
            exit 1
        fi
    elif _single_instance_lease_installed; then
        _step "single-instance-lease already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate single-instance-lease library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        exit 1
    fi
    # config-migrate (config schema versioning + migration).
    local cfg_migrate_dir
    if cfg_migrate_dir="$(_resolve_config_migrate)"; then
        if ! _uv_pip_install_resilient "$cfg_migrate_dir" --python "$VENV_DIR/bin/python" \
                --reinstall-package agent-config-migrate --refresh-package agent-config-migrate \
                "$cfg_migrate_dir" --quiet; then
            _fail "config-migrate install failed"
            exit 1
        fi
    elif _config_migrate_installed; then
        _step "config-migrate already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate config-migrate library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        exit 1
    fi
    # --refresh-package agent-procutil / agent-plugin-resolve /
    # agent-dropin-registry / agent-plugin-activation / agent-remote-login-shell:
    # none of these has a
    # dedicated install call of its own (all resolved transitively while
    # installing agent-bridge below), so they never get an explicit
    # cache-bust anywhere else. uv's local-path build cache is keyed by
    # source path, not source content -- a stale wheel from a prior build can
    # silently be served instead of a fresh one. This is the confirmed root
    # cause behind ThomasMichon/copilot-extensions#2863 (agent-dispatch's
    # identical exposure) and directly implicated in a live LAUNCH_ACP
    # "session host exited early" incident on the same host during the same
    # outage window -- session_host/launcher.py imports agent_procutil at
    # module level, so a stale build there crashes every headless-spawn
    # session host launch.
    if ! _uv_pip_install_resilient "" --python "$VENV_DIR/bin/python" \
            --reinstall-package agent-bridge --refresh-package agent-bridge \
            --reinstall-package agent-procutil --refresh-package agent-procutil \
            --reinstall-package agent-copilot-driver-core --refresh-package agent-copilot-driver-core \
            --reinstall-package agent-configuration-layers --refresh-package agent-configuration-layers \
            --reinstall-package agent-repository-policy --refresh-package agent-repository-policy \
            --reinstall-package agent-venue-copilot --refresh-package agent-venue-copilot \
            --reinstall-package agent-cli-core --refresh-package agent-cli-core \
            --reinstall-package agent-killswitch --refresh-package agent-killswitch \
            --reinstall-package agent-plugin-resolve --refresh-package agent-plugin-resolve \
            --reinstall-package agent-dropin-registry --refresh-package agent-dropin-registry \
            --reinstall-package agent-plugin-activation --refresh-package agent-plugin-activation \
            --reinstall-package agent-remote-login-shell --refresh-package agent-remote-login-shell \
            --reinstall-package agent-machine-transport --refresh-package agent-machine-transport \
            --reinstall-package agent-worktree-identity --refresh-package agent-worktree-identity \
            --reinstall-package agent-process-telemetry --refresh-package agent-process-telemetry \
            --reinstall-package agent-update-driver --refresh-package agent-update-driver \
            "$PLUGIN_DIR" --quiet; then
        _fail "Package install failed"
        exit 1
    fi
    _ok "Package installed"

    # Prune any stale vendored provider copy + guard (#1643) while the slot is
    # still unpublished: a completed slot is create-once (#5472), so nothing
    # may rewrite it after its marker is published or it is activated.
    _install_sibling_plugins || exit 1
}

do_install() {
    _step "agent-bridge install"

    # Prerequisite: uv (self-acquired if absent).
    _ensure_uv || exit 1

    # Guard against a stale checkout downgrading an existing healthy install
    # (#1790). No-op on first install (no installed version to compare).
    _downgrade_guard

    # Serialize concurrent installers (ce#776/#777 follow-up): wait for any
    # in-flight install; on timeout defer -- it lands the version.
    _require_install_lock
    _payload_unchanged_since_admission source-only || exit 1

    # Immutable-slot admission (#5472, ce#776/#777): a published same-version
    # slot whose content matches and is already active is a no-op; one whose
    # content differs (or whose evidence cannot be verified) is refused --
    # non-zero, no --force override -- before anything is touched. An absent or
    # incomplete slot builds exactly as before.
    if _guard_published_slot; then
        _write_deploy_manifest
        return 0
    fi
    _versioned_slot_clean || exit 1
    [[ "${SLOT_ADMISSION:-}" == reuse ]] || _ensure_uv_index || return
    _migration_check

    mkdir -p "$INSTALL_DIR"
    if $PUBLISH_GLOBAL_BINSTUBS; then
        mkdir -p "$LOCAL_BIN"
    fi

    # A completed slot that already holds exactly this payload (just not the
    # active one) is activated as-is: never recreate its venv, reinstall into
    # it, or prune it (#5472). Only an absent/incomplete slot is built.
    if [[ "${SLOT_ADMISSION:-}" == reuse ]]; then
        _skip "Runtime slot versions/$SRC_VERSION is already complete for this payload -- activating it without rebuilding"
    else
        _install_slot_build
    fi

    # The build read the sources after PAYLOAD_HASH was fixed: publish nothing
    # (marker, manifest) and activate nothing unless they still hash to it.
    # Like a refused marker publication, the slot stays incomplete and the
    # next build's --clean-incomplete tosses it.
    _payload_unchanged_since_admission || exit 1

    # Versioned layout (#581): health-gate the freshly-built slot in isolation,
    # then swap the stable `venv` symlink onto it. Everything below resolves
    # through `venv` (the link). No-op in legacy mode.
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        if ! _runtime_healthy; then
            _fail "Fresh runtime slot failed its health gate (versions/$SRC_VERSION) -- not activating"
            exit 1
        fi
        _payload_unchanged_since_admission source-only || exit 1
        _versioned_mark_complete || exit 1
        _versioned_activate || exit 1
    fi

    # Machine-local config schema migration (idempotent + atomic; never touches
    # repo config). Non-fatal.
    if PYTHONUTF8=1 "$VENV_DIR/bin/python" -m agent_bridge config migrate 2>/dev/null; then
        :
    else
        _step "Config migration skipped"
    fi

    # Create binstub
    deploy_binstub

    # Generate default config
    "$VENV_DIR/bin/python" -c \
        "from agent_bridge.config import load_config, write_default_config; write_default_config(load_config())" \
        2>/dev/null || true
    _ok "Default config generated"

    # Install systemd unit
    _install_systemd_unit

    # Write deploy manifest
    _write_deploy_manifest

    _ok "agent-bridge installed"
    echo "  Install dir: $INSTALL_DIR"
    if $PUBLISH_GLOBAL_BINSTUBS; then
        echo "  Binstub:     $BINSTUB"
    else
        echo "  Binstub:     global compatibility wrapper unchanged (scoped install)"
    fi
    echo "  Config:      agent-bridge config show"
    echo "  API:         http://127.0.0.1:$PORT"

    # Start service and verify health
    _step "Starting service after install..."
    do_start
}

do_uninstall() {
    echo ""
    echo "=== agent-bridge uninstall ==="
    $DRY_RUN && echo "(dry run -- nothing will be changed)"
    echo ""

    . "$SCRIPT_DIR/uninstall-runtime.sh"
    _finite_runtime_uninstall --check || return 1
    _bridge_uninstall_preflight || return 1
    if $DRY_RUN; then
        if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null; then
            echo "[dry-run] would stop agent-bridge (pid=$(cat "$PID_FILE"))"
        else
            _skip "agent-bridge not running"
        fi
    else
        _bridge_uninstall_stop_owned || return 1
    fi

    # systemd unit
    if command -v systemctl &>/dev/null && [[ -f "$HOME/.config/systemd/user/$SYSTEMD_UNIT" ]]; then
        if $DRY_RUN; then
            echo "[dry-run] would disable + remove systemd unit: $SYSTEMD_UNIT"
        else
            if [[ "${_bridge_uninstall_unit_state:-}" == loaded ]]; then
                systemctl --user disable "$SYSTEMD_UNIT" 2>/dev/null || true
            fi
            rm -f "$HOME/.config/systemd/user/$SYSTEMD_UNIT"
            systemctl --user daemon-reload 2>/dev/null || true
            _ok "systemd unit removed"
        fi
    fi

    $DRY_RUN || _remove_sibling_binstubs

    if $PURGE; then
        if $DRY_RUN; then
            echo "[dry-run] would PURGE config/DB/auth at: $INSTALL_DIR"
        else
            _warn "Purging config, DB, and auth"
            _finite_runtime_uninstall --remove-runtime || return 1
            remove_install_runtime_content "$INSTALL_DIR" || return 1
        fi
    else
        _remove_bridge_runtime_code || return 1
        _skip "Preserved config/DB at $INSTALL_DIR (use --purge to remove)"
    fi

    if $DRY_RUN; then
        echo "agent-bridge uninstall dry run complete -- nothing was changed"
    else
        _ok "agent-bridge uninstalled"
    fi
}

_bridge_uninstall_tool() {
    local python helper="$SCRIPT_DIR/installer_engine_stop.py"
    [[ -f "$helper" && ! -L "$helper" ]] || helper="$SCRIPT_DIR/../../../libs/installer-engine/installer_engine_stop.py"
    python="$(_uninstall_external_python "$INSTALL_DIR")" || return 1
    "$python" -I -B "$helper" "$@" --root "$INSTALL_DIR" --plugin agent-bridge
}

_bridge_uninstall_preflight() {
    local unit="$HOME/.config/systemd/user/$SYSTEMD_UNIT" properties
    _bridge_uninstall_unit_state=unloaded
    if [[ -e "$unit" || -L "$unit" ]]; then
        _bridge_uninstall_tool check-unit --unit "$unit" || return 1
        if command -v systemctl >/dev/null 2>&1; then
            properties="$(systemctl --user show --all --no-pager --property=LoadState,ActiveState,FragmentPath,DropInPaths,ExecStart,WorkingDirectory -- "$SYSTEMD_UNIT")" || return 1
            _bridge_uninstall_unit_state="$(printf '%s\n' "$properties" |
                _bridge_uninstall_tool check-effective-unit --unit "$unit")" || return 1
            case "$_bridge_uninstall_unit_state" in
                loaded|unloaded) ;;
                *) _fail "Effective Bridge service ownership was not admitted"; return 1 ;;
            esac
        else
            _fail "Cannot verify effective Bridge service ownership without systemctl"
            return 1
        fi
    fi
    _bridge_uninstall_processes >/dev/null
}

_bridge_uninstall_processes() {
    _bridge_uninstall_admission="$(_bridge_uninstall_tool capture --pid-file "$PID_FILE")" || return 1
    _bridge_uninstall_tool pids --admission "$_bridge_uninstall_admission"
}

_bridge_uninstall_stop_owned() {
    if [[ -z "${_bridge_uninstall_admission:-}" ]]; then
        _bridge_uninstall_processes >/dev/null || return 1
    fi
    if command -v systemctl >/dev/null 2>&1 && [[ -f "$HOME/.config/systemd/user/$SYSTEMD_UNIT" ]]; then
        case "${_bridge_uninstall_unit_state:-}" in
            loaded) systemctl --user stop "$SYSTEMD_UNIT" || return 1 ;;
            unloaded) ;;
            *) _fail "Bridge service ownership was not admitted"; return 1 ;;
        esac
    fi
    _bridge_uninstall_tool stop --admission "$_bridge_uninstall_admission"
}

_remove_bridge_runtime_code() {
    if $DRY_RUN; then
        echo "[dry-run] would remove owned runtime code at: $INSTALL_DIR"
        return 0
    fi
    _finite_runtime_uninstall --remove-runtime
}

_remove_bridge_helper_files() {
    local directory="$1" name
    shift
    [[ -d "$directory" && ! -L "$directory" ]] || { _fail "Refusing linked runtime helpers"; return 1; }
    for name in "$@"; do
        [[ -e "$directory/$name" || -L "$directory/$name" ]] || continue
        [[ -f "$directory/$name" && ! -L "$directory/$name" ]] || {
            _fail "Refusing linked/non-file runtime helper"; return 1;
        }
    done
    for name in "$@"; do rm -f -- "$directory/$name" || return 1; done
}

do_start() {
    if pid=$(_get_pid); then
        _warn "agent-bridge is already running (pid=$pid)"
        return 0
    fi

    # The PID file only exists when THIS script started the daemon. The binstub,
    # the sessionStart hook and the launcher all start it too, so a healthy
    # daemon routinely leaves no PID file. Ask the daemon itself before
    # spawning: `active.json` is the authoritative liveness signal (same one
    # `agent-bridge status` uses).
    #
    # Without this the installer starts a duplicate, the singleton guard
    # correctly refuses it ("Another daemon is already running ... not starting
    # a duplicate"), the child exits, `kill -0` fails, and a routine update
    # reports failure over a perfectly healthy bridge (exit 1).
    # Keyed on active.json, NOT on $PORT: a live daemon always publishes its
    # bound port there (post-#694), while a bare probe of the configured port
    # would also match an unrelated listener -- or, with a dynamic port, the
    # meaningless port 0.
    # The response must identify itself as ours: `active.json` can be stale and
    # its port reused by an unrelated service that also serves /health, and
    # silently skipping the start would leave no daemon running at all. Bounded
    # by explicit timeouts so a half-open listener cannot hang the installer
    # before it ever reaches the normal start path.
    local live_port live_host
    if live_port="$(_active_port)" && [[ -n "$live_port" ]]; then
        live_host="$(_active_host)"
        if curl -sf --connect-timeout 2 --max-time 5 \
                "http://${live_host}:${live_port}/health" 2>/dev/null |
                grep -q '"service"[[:space:]]*:[[:space:]]*"agent-bridge"'; then
            _ok "agent-bridge is already running and healthy (${live_host}:${live_port})"
            return 0
        fi
    fi

    if _active_is_forward; then
        _skip "this machine reaches a host bridge through a forward (active.json); not starting a local daemon"
        return 0
    fi

    local rt_py
    if ! rt_py="$(_rt_python)"; then
        _fail "agent-bridge not installed. Run: install.sh install"
        exit 1
    fi

    # Mark the live-service start lifecycle as in-progress (ce#5066), past
    # every "nothing to do" early return above -- a local liveness watchdog
    # should only ever see this during an actual start attempt, never while
    # an already-healthy daemon or a forward route is correctly left alone.
    _write_update_marker
    trap '_lifecycle_finish "$?"; _clear_update_marker; _exit_install_lock' EXIT

    _step "Starting agent-bridge..."

    # Prefer systemd if available
    if command -v systemctl &>/dev/null && [[ -f "$HOME/.config/systemd/user/$SYSTEMD_UNIT" ]]; then
        local systemd_start_rc=0
        systemctl --user start "$SYSTEMD_UNIT" || systemd_start_rc=$?
        sleep 2
        if systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
            if _health_check; then
                _ok "agent-bridge started via systemd (port=$PORT)"
            else
                _warn "agent-bridge started via systemd but health check failed"
            fi
            return 0
        fi
        _warn "systemd start did not activate the service (rc=$systemd_start_rc) -- falling back to direct start"
    fi

    # Direct start -- launch the resolved slot interpreter in a session of its
    # own, so an installer deadline that kills the installer's session never
    # takes the service with it. Close fd 8 (8>&-) so a daemon launched during
    # do_install/do_update never inherits and holds the install lock (ce#802).
    nohup "$rt_py" -I -c "$_NEW_SESSION_PY" "$rt_py" -m agent_bridge start \
        > "$INSTALL_DIR/agent-bridge.log" 2>&1 8>&- &
    local pid=$!
    echo "$pid" > "$PID_FILE"
    sleep 2

    if kill -0 "$pid" 2>/dev/null; then
        if _health_check; then
            _ok "agent-bridge started (pid=$pid, port=$PORT)"
        else
            _warn "agent-bridge started (pid=$pid) but health check failed"
        fi
    else
        _fail "agent-bridge failed to start -- check $INSTALL_DIR/agent-bridge.log"
        rm -f "$PID_FILE"
        exit 1
    fi
}

_listener_pid() {
    local port="$1" listeners
    if ! command -v ss >/dev/null 2>&1; then
        _fail "Cannot inspect TCP listeners: ss is unavailable"
        return 1
    fi
    if ! listeners="$(ss -tlnp)"; then
        _fail "Cannot inspect TCP listeners with ss"
        return 1
    fi
    printf '%s\n' "$listeners" | awk -v port="$port" '
        !found && $4 ~ (":" port "$") && match($0, /pid=[0-9]+/) {
            print substr($0, RSTART + 4, RLENGTH - 4)
            found = 1
        }
    '
}

do_stop() {
    local stopped=false
    # Try systemd first
    if command -v systemctl &>/dev/null; then
        if systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
            _step "Stopping agent-bridge via systemd..."
            systemctl --user stop "$SYSTEMD_UNIT" 2>/dev/null || true
            _wait_port_free || _warn "Port $PORT still in use after stop"
            _ok "agent-bridge stopped (systemd)"
            rm -f "$PID_FILE"
            return
        fi
    fi

    # Direct stop via PID
    if pid=$(_get_pid); then
        _step "Stopping agent-bridge (pid=$pid)..."
        kill "$pid" 2>/dev/null || true
        _wait_port_free || _warn "Port $PORT still in use after stop"
        rm -f "$PID_FILE"
        stopped=true
    else
        # Last resort: find orphan by port binding (PID file lost)
        local port_pid
        port_pid="$(_listener_pid "$PORT")" || return 1
        if [[ -n "$port_pid" ]]; then
            _step "Stopping orphaned agent-bridge (pid=$port_pid, found by port)..."
            kill "$port_pid" 2>/dev/null || true
            _wait_port_free || _warn "Port $PORT still in use after stop"
            stopped=true
        else
            _skip "agent-bridge is not running"
        fi
    fi

    # Also ensure the integrated credential relay is down. It runs in-process
    # with the bridge, but free its port explicitly to catch an orphaned relay.
    local relay_pid
    relay_pid="$(_listener_pid "$RELAY_PORT")" || return 1
    if [[ -n "$relay_pid" ]]; then
        _warn "Credential relay port $RELAY_PORT still in use -- killing (pid=$relay_pid)"
        kill "$relay_pid" 2>/dev/null || true
    fi
    if $stopped; then
        _ok "agent-bridge stopped"
    fi
}

do_status() {
    local running=false

    # Check systemd
    if command -v systemctl &>/dev/null && systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
        _ok "agent-bridge is running (systemd)"
        running=true
    elif pid=$(_get_pid); then
        _ok "agent-bridge is running (pid=$pid)"
        running=true
    else
        _step "agent-bridge is not running"
    fi

    if $running; then
        if _health_check; then
            _ok "Health check passed (port $PORT)"
        else
            _warn "Process running but health check failed"
        fi
    fi

    # Install state -- the currently-active runtime (via the version marker).
    if _rt_python >/dev/null 2>&1; then
        local version
        version=$(_bridge_cli version 2>/dev/null || echo "unknown")
        _ok "Installed: $version"
    else
        _step "Not installed"
    fi

    # Runtime source footprint (local checkout vs marketplace)
    if [[ -f "$INSTALL_DIR/deploy-manifest.json" ]]; then
        local _kind _ver
        _kind=$(grep -o '"kind": *"[^"]*"' "$INSTALL_DIR/deploy-manifest.json" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        _ver=$(grep -o '"version": *"[^"]*"' "$INSTALL_DIR/deploy-manifest.json" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        [[ -n "$_kind" ]] && _ok "Source: $_kind ($_ver)"
    fi

    # Config
    if [[ -f "$INSTALL_DIR/config.yaml" ]]; then
        _ok "Config: $INSTALL_DIR/config.yaml"
    fi

    # Systemd unit
    if command -v systemctl &>/dev/null && [[ -f "$HOME/.config/systemd/user/$SYSTEMD_UNIT" ]]; then
        local state
        state=$(systemctl --user is-enabled "$SYSTEMD_UNIT" 2>/dev/null || echo "not found")
        _ok "systemd unit: $state ($SYSTEMD_UNIT)"
    elif ! $PUBLISH_GLOBAL_BINSTUBS; then
        _step "No scoped systemd unit registered"
    fi

    # Exit non-zero when not installed (used by module update orchestrator)
    if ! _rt_python >/dev/null 2>&1; then
        exit 1
    fi
}

_runtime_healthy() {
    # True if the venv python can import the agent-bridge runtime + key deps.
    # Used to decide whether to snapshot the current venv and to verify a fresh
    # install before declaring the update good (#52). uvicorn + credential_relay
    # are the modules that went missing in the observed broken-venv outage.
    [[ -x "$VENV_DIR/bin/python" ]] || return 1
    "$VENV_DIR/bin/python" -c 'import agent_bridge, uvicorn, credential_relay, zdd, single_instance_lease' 2>/dev/null
}

# Version of the agent-bridge package currently installed in the runtime venv.
# Prints the version to stdout; returns 1 if it cannot be determined (e.g. no
# venv, or a broken install) so the caller can skip the downgrade guard.
_installed_version() {
    # The version currently ACTIVE (via the current-version marker), for the
    # downgrade guard. Marker-only -- the `venv` link is retired (#765).
    local ver="" py=""
    [[ -f "$INSTALL_DIR/current-version" ]] && ver="$(tr -d ' \t\r\n' < "$INSTALL_DIR/current-version" 2>/dev/null)"
    [[ -n "$ver" ]] && py="$INSTALL_DIR/versions/$ver/bin/python"
    [[ -x "$py" ]] || return 1
    local v
    v="$("$py" -c \
        'from importlib.metadata import version; print(version("agent-bridge"))' \
        2>/dev/null)" || return 1
    [[ -n "$v" ]] || return 1
    printf '%s\n' "$v"
}

# Version of the agent-bridge source about to be installed (this checkout).
# Read from plugin.json (single source of truth for the plugin build). Prints
# the version to stdout; returns 1 if it cannot be determined.
_source_version() {
    local manifest="$PLUGIN_DIR/plugin.json"
    [[ -f "$manifest" ]] || return 1
    local v
    v="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
        "$manifest" | head -n1)"
    [[ -n "$v" ]] || return 1
    printf '%s\n' "$v"
}

# True (0) if version $1 is strictly older than version $2. Normalizes the PEP
# 440 dev separator and compares package components numerically, independently
# of the host sort implementation. Source fingerprints do not order packages.
_version_lt() {
    local a="${1//-/.}" b="${2//-/.}"
    a="${a%%[+.]source.*}"; b="${b%%[+.]source.*}"
    [[ "$a" == "$b" ]] && return 1
    local -a pa pb
    IFS='.' read -r -a pa <<< "$a"
    IFS='.' read -r -a pb <<< "$b"
    local len=${#pa[@]}
    (( ${#pb[@]} > len )) && len=${#pb[@]}
    local i ca cb na nb
    for (( i = 0; i < len; i++ )); do
        ca="${pa[i]:-}"; cb="${pb[i]:-}"
        [[ -z "$ca" && -z "$cb" ]] && continue
        [[ -z "$ca" ]] && return 1
        [[ -z "$cb" ]] && return 0
        na="${ca//[!0-9]/}"; nb="${cb//[!0-9]/}"
        na="${na:-0}"; nb="${nb:-0}"
        na=$((10#$na)); nb=$((10#$nb))
        (( na < nb )) && return 0
        (( na > nb )) && return 1
    done
    return 1
}

# Downgrade guard (#1790). A stress test caught an agent running the raw
# installer from a STALE checkout (dev71) over a live dev87 daemon, silently
# downgrading it -- reverting the Session-Host survival code and the
# KillMode=process fix, and stranding the agent's own session. Refuse to
# install an OLDER version over a newer running one unless --force
# (AGENT_BRIDGE_ALLOW_DOWNGRADE=1) is given, and steer to the marketplace path.
# Non-fatal when either version is unknown -- the guard only fires on a
# confirmed downgrade.
_downgrade_guard() {
    local installed source
    installed="$(_installed_version)" || return 0
    source="$(_source_version)" || {
        _warn "Could not read source version from plugin.json -- skipping downgrade guard"
        return 0
    }
    if _version_lt "$source" "$installed"; then
        if [[ "$FORCE" == true ]]; then
            _warn "Downgrade $installed -> $source forced (--force / AGENT_BRIDGE_ALLOW_DOWNGRADE)"
            return 0
        fi
        echo ""
        _fail "Refusing to downgrade agent-bridge: installed $installed > source $source"
        _fail "This checkout is OLDER than the running daemon. Installing it would"
        _fail "revert live features (e.g. Session-Host survival, KillMode=process)"
        _fail "and can strand active Copilot sessions (#1790)."
        _fail ""
        _fail "Use the sanctioned marketplace update instead:"
        _fail "    test-chamber services agent-bridge update"
        _fail "Or, to override intentionally (e.g. a deliberate rollback):"
        _fail "    $0 $ACTION --force"
        echo ""
        exit 1
    fi
}

_backup_venv() {
    # Snapshot $VENV_DIR so a failed update can roll back. Clears any stale copy.
    rm -rf "$VENV_DIR.bak"
    cp -a "$VENV_DIR" "$VENV_DIR.bak" 2>/dev/null
}

_restore_venv() {
    # Replace a broken $VENV_DIR with the snapshot at $VENV_DIR.bak.
    [[ -d "$VENV_DIR.bak" ]] || return 1
    rm -rf "$VENV_DIR" && mv "$VENV_DIR.bak" "$VENV_DIR"
}

_remove_venv_backup() {
    rm -rf "$VENV_DIR.bak"
}

# Core update steps (venv repair + package installs + verify). Returns non-zero
# on any failure WITHOUT exiting, so the caller can roll back. The service must
# already be stopped before this runs.
_update_core() {
    # A completed slot that already holds exactly this payload (just not the
    # active one) is activated as-is: never recreate its venv or reinstall
    # into it (#5472). Verify it still imports, then hand back to activation.
    if [[ "${SLOT_ADMISSION:-}" == reuse ]]; then
        _skip "Runtime slot versions/$SRC_VERSION is already complete for this payload -- activating it without rebuilding"
        if ! _runtime_healthy; then
            _fail "Completed runtime slot versions/$SRC_VERSION failed its health check -- not activating"
            return 1
        fi
        if ! PYTHONUTF8=1 "$VENV_DIR/bin/python" -m agent_bridge config migrate 2>/dev/null; then
            _step "Config migration skipped"
        fi
        return 0
    fi
    # Build/repair the venv. Versioned layout: $VENV_DIR is a FRESH per-version
    # slot (never the running daemon's), so an absent slot is normal -- always
    # build it. Legacy layout: repair the single venv in place if python is gone.
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        if [[ -x "$VENV_DIR/bin/python" && ! -f "$VENV_DIR/pyvenv.cfg" ]]; then
            _warn "Runtime slot python present but pyvenv.cfg is missing at $VENV_DIR/pyvenv.cfg (shared interpreter race, #6852) -- rebuilding"
            rm -rf "$VENV_DIR"
        fi
        if ! _venv_healthy "$VENV_DIR"; then
            _step "Building runtime slot versions/$SRC_VERSION..."
            _create_application_venv || { _fail "Venv build failed (versions/$SRC_VERSION)"; return 1; }
            _ok "Built runtime slot versions/$SRC_VERSION"
        fi
    elif ! _venv_healthy "$VENV_DIR"; then
        if [[ -d "$VENV_DIR" ]]; then
            _step "Repairing venv (python binary or pyvenv.cfg missing)..."
        else
            _fail "agent-bridge not installed. Run: install.sh install"
            return 1
        fi
        _create_application_venv || { _fail "Venv repair failed"; return 1; }
        _ok "Venv repaired"
    fi

    _step "Updating agent-bridge package..."
    local ssh_manager_dir
    if ssh_manager_dir="$(_resolve_ssh_manager)"; then
        if ! _uv_pip_install_resilient "$ssh_manager_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-ssh-manager --refresh-package agent-ssh-manager \
                "$ssh_manager_dir" --quiet; then
            _fail "ssh-manager update failed"
            return 1
        fi
    elif _ssh_manager_installed; then
        _step "ssh-manager already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate ssh-manager library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        return 1
    fi
    # credential-relay: force-reinstall so a local code change propagates even
    # without a version bump (uv otherwise skips a same-version path dep).
    local cred_relay_dir
    if cred_relay_dir="$(_resolve_credential_relay)"; then
        if ! _uv_pip_install_resilient "$cred_relay_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-credential-relay --refresh-package agent-credential-relay \
                "$cred_relay_dir" --quiet; then
            _fail "credential-relay update failed"
            return 1
        fi
    elif _credential_relay_installed; then
        _step "credential-relay already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate credential-relay library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        return 1
    fi
    # zdd: force-reinstall so a local code change propagates even without a
    # version bump (uv otherwise skips a same-version path dep).
    local zdd_dir
    if zdd_dir="$(_resolve_zdd)"; then
        if ! _uv_pip_install_resilient "$zdd_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-zdd --refresh-package agent-zdd \
                "$zdd_dir" --quiet; then
            _fail "zdd update failed"
            return 1
        fi
    elif _zdd_installed; then
        _step "zdd already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate zdd library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        return 1
    fi
    # single-instance-lease: force-reinstall so a local code change propagates.
    local sil_dir
    if sil_dir="$(_resolve_single_instance_lease)"; then
        if ! _uv_pip_install_resilient "$sil_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-single-instance-lease --refresh-package agent-single-instance-lease \
                "$sil_dir" --quiet; then
            _fail "single-instance-lease update failed"
            return 1
        fi
    elif _single_instance_lease_installed; then
        _step "single-instance-lease already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate single-instance-lease library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        return 1
    fi
    # config-migrate: force-reinstall so a local code change propagates.
    local cfg_migrate_dir
    if cfg_migrate_dir="$(_resolve_config_migrate)"; then
        if ! _uv_pip_install_resilient "$cfg_migrate_dir" --python "$VENV_DIR/bin/python" --reinstall-package agent-config-migrate --refresh-package agent-config-migrate \
                "$cfg_migrate_dir" --quiet; then
            _fail "config-migrate update failed"
            return 1
        fi
    elif _config_migrate_installed; then
        _step "config-migrate already installed in venv (marketplace layout)"
    else
        _fail "Cannot locate config-migrate library. Reinstall the agent-bridge plugin from the marketplace (copilot plugin install agent-bridge@copilot-extensions), then rerun this installer."
        return 1
    fi
    # --refresh-package agent-procutil / agent-plugin-resolve /
    # agent-dropin-registry / agent-plugin-activation / agent-remote-login-shell:
    # see the matching
    # comment in the initial-install path above -- none has a dedicated
    # install call, all are only ever resolved transitively here, and
    # agent-procutil was directly implicated in a live LAUNCH_ACP "session
    # host exited early" incident (#2863's sibling defect class) caused by
    # exactly this gap.
    if ! _uv_pip_install_resilient "" --python "$VENV_DIR/bin/python" --reinstall-package agent-bridge --refresh-package agent-bridge \
            --reinstall-package agent-procutil --refresh-package agent-procutil \
            --reinstall-package agent-copilot-driver-core --refresh-package agent-copilot-driver-core \
            --reinstall-package agent-configuration-layers --refresh-package agent-configuration-layers \
            --reinstall-package agent-repository-policy --refresh-package agent-repository-policy \
            --reinstall-package agent-venue-copilot --refresh-package agent-venue-copilot \
            --reinstall-package agent-cli-core --refresh-package agent-cli-core \
            --reinstall-package agent-killswitch --refresh-package agent-killswitch \
            --reinstall-package agent-plugin-resolve --refresh-package agent-plugin-resolve \
            --reinstall-package agent-dropin-registry --refresh-package agent-dropin-registry \
            --reinstall-package agent-plugin-activation --refresh-package agent-plugin-activation \
            --reinstall-package agent-remote-login-shell --refresh-package agent-remote-login-shell \
            --reinstall-package agent-machine-transport --refresh-package agent-machine-transport \
            --reinstall-package agent-worktree-identity --refresh-package agent-worktree-identity \
            --reinstall-package agent-process-telemetry --refresh-package agent-process-telemetry \
            --reinstall-package agent-update-driver --refresh-package agent-update-driver \
            "$PLUGIN_DIR" --quiet; then
        _fail "Package update failed"
        return 1
    fi

    # Prune any stale vendored provider copy + guard (#1643) before the final
    # verification, publication and activation: the slot is create-once
    # (#5472), and a failure here still rolls back to the previous runtime.
    _install_sibling_plugins reinstall || return 1

    # Verify the freshly-installed runtime imports before declaring success --
    # catches a half-installed venv (e.g. a wheel/dependency gap) while we can
    # still roll back, rather than starting a broken service.
    if ! _runtime_healthy; then
        _fail "Post-install verification failed (agent_bridge / uvicorn / credential_relay not importable)"
        return 1
    fi
    # Machine-local config schema migration (idempotent + atomic). Non-fatal.
    if PYTHONUTF8=1 "$VENV_DIR/bin/python" -m agent_bridge config migrate 2>/dev/null; then
        :
    else
        _step "Config migration skipped"
    fi
    _ok "Package updated"
    return 0
}

_reconcile_serving_runtime() {
    if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 ]]; then
        trap '_lifecycle_finish "$?"; _clear_update_marker; _exit_install_lock' EXIT
        _write_update_marker
        local strict_rc=0
        _required_graceful_cutover || strict_rc=$?
        _clear_update_marker
        return "$strict_rc"
    fi
    local rc=0
    "$VENV_DIR/bin/python" -m agent_bridge deploy --reconcile-serving --probe-serving --health-timeout 180 || rc=$?
    [[ "$rc" != 0 ]] || return 0
    if [[ "$rc" != 10 ]]; then
        _fail "Serving runtime reconcile failed (probe exit $rc); completed slot left unchanged."
        return 1
    fi
    trap '_lifecycle_finish "$?"; _clear_update_marker; _exit_install_lock' EXIT
    _write_update_marker
    rc=0
    "$VENV_DIR/bin/python" -m agent_bridge deploy --reconcile-serving --health-timeout 180 || rc=$?
    _clear_update_marker
    if [[ "$rc" != 0 ]]; then
        _fail "Serving runtime reconcile failed; completed slot left unchanged. Resolve the reported ownership/health/cutover failure before retrying."
        return 1
    fi
}

_confirm_serving_activation() {
    local wait_seconds="${1:-0}"
    if (( wait_seconds > 0 )) && [[ -n "${AGENT_BRIDGE_READINESS_WAIT_TIMEOUT:-}" ]]; then
        wait_seconds="$AGENT_BRIDGE_READINESS_WAIT_TIMEOUT"
    fi
    local poll="${AGENT_BRIDGE_READINESS_POLL_SECONDS:-1}"
    local deadline=$(( SECONDS + wait_seconds ))
    local output="" rc=0 decision=1
    while true; do
        rc=0
        output="$(_bridge_cli deploy --reconcile-serving --probe-serving --json \
            --health-timeout 180 --drain-timeout "${AGENT_BRIDGE_DRAIN_TIMEOUT:-300}")" || rc=$?
        decision=0
        printf '%s' "$output" | "$VENV_DIR/bin/python" -c '
import json, sys
rc = int(sys.argv[1])
try:
    result = json.load(sys.stdin)
except Exception:
    sys.exit(1)
if not isinstance(result, dict) or type(result.get("ok")) is not bool:
    sys.exit(1)
if rc == 0 and result["ok"] is True and result.get("skipped") is not True:
    sys.exit(0)
if rc == 1 and result["ok"] is False:
    err = str(result.get("error") or "")
    if not err.startswith(("serving protocol version", "serving daemon is newer", "existing Bridge credential")):
        sys.exit(2)
sys.exit(1)
' "$rc" || decision=$?
        if (( decision == 0 )); then
            _ok "Serving activation confirmed"
            return 0
        fi
        if (( decision != 2 || wait_seconds <= 0 || SECONDS >= deadline )); then
            break
        fi
        sleep "$poll"
    done
    _fail "Update activation was not confirmed: $output"
    _fail "Runtime selection may already have changed; no fallback restart or garbage collection attempted."
    return 1
}

_required_graceful_cutover() {
    local output
    local mode=(deploy --require-live-predecessor)
    [[ "${1:-}" != ordinary ]] || mode=(deploy)
    if output="$(_bridge_cli "${mode[@]}" --json \
            --health-timeout 180 --drain-timeout "${AGENT_BRIDGE_DRAIN_TIMEOUT:-300}")" &&
        printf '%s' "$output" | "$VENV_DIR/bin/python" -c 'import json, sys; result = json.load(sys.stdin); sys.exit(0 if isinstance(result, dict) and result.get("ok") is True and result.get("skipped") is not True else 1)'; then
        if [[ "${1:-}" == ordinary ]]; then
            _confirm_serving_activation
            return $?
        fi
        _ok "Required graceful cutover confirmed"
        return 0
    fi
    if [[ "${1:-}" == ordinary ]]; then
        _fail "Update activation was not confirmed: $output"
    else
        _fail "Required graceful cutover was not confirmed: $output"
    fi
    _fail "Runtime selection may already have changed; no fallback restart or garbage collection attempted."
    return 1
}

_lifecycle_emit() {
    local py recorder="$PLUGIN_DIR/libs/zdd/src/zdd/lifecycle.py"
    if [[ ! -f "$recorder" ]]; then
        recorder="$PLUGIN_DIR/../../libs/zdd/src/zdd/lifecycle.py"
    fi
    if ! py="$(_bootstrap_python)" || [[ ! -f "$recorder" ]]; then
        _warn "Lifecycle record unavailable: bootstrap Python or payload recorder is missing"
        return 0
    fi
    if ! "$py" -I "$recorder" record --config-dir "$INSTALL_DIR" \
        --service agent-bridge --action "$_LIFECYCLE_ACTION" --outcome "$1" \
        --pid "$$" --version "${SRC_VERSION:-}"; then
        _warn "Lifecycle recorder failed; installer outcome is unchanged"
    fi
    return 0
}

_lifecycle_finish() {
    local rc="$1"
    if [[ -n "${_LIFECYCLE_ACTION:-}" ]]; then
        if [[ "$rc" == 0 ]]; then _lifecycle_emit ok; else _lifecycle_emit fail; fi
        _LIFECYCLE_ACTION=""
    fi
    return 0
}

do_update() {
    _step "agent-bridge update"

    # Prerequisite: uv (self-acquired if absent).
    _ensure_uv || exit 1

    # Refuse a downgrade from a stale checkout before touching the live daemon
    # (#1790). Runs first so a rejected update never drains/stops the service.
    _downgrade_guard

    # Serialize concurrent installers (see do_install): don't rebuild the venv
    # over an in-flight install/update. Defer on timeout.
    _require_install_lock
    _payload_unchanged_since_admission source-only || exit 1
    if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 && "$VERSIONED_RUNTIME" != 1 ]]; then
        _fail "Required graceful cutover needs a versioned runtime; no process stop attempted."
        return 1
    fi

    # Immutable-slot admission (#5472) -- BEFORE the update marker, the drain,
    # or any stop, so a no-op or a refused update never disturbs the live
    # daemon. See do_install.
    if _guard_published_slot; then
        _reconcile_serving_runtime || return 1
        _write_deploy_manifest
        return 0
    fi
    [[ "${SLOT_ADMISSION:-}" == reuse ]] || _ensure_uv_index || return

    local active_forward=false
    if _active_is_forward; then
        active_forward=true
        _step "Forwarded host bridge route detected -- updating runtime files without draining/stopping/starting a local daemon"
    fi

    # Mark the live-service update lifecycle as in-progress (ce#5066) so a
    # local liveness watchdog never force-restarts a daemon that is
    # legitimately, briefly down for drain/stop/stage/start or a zero-downtime
    # cutover -- ONLY when a local daemon transition can actually happen.
    # The forwarded-route branch above never drains/stops/starts anything
    # local, so marking it would advertise a live transition where none
    # occurs. The EXIT trap covers every path below uniformly -- success,
    # a cutover-then-fallback, a failed update's rollback, or an unhandled
    # error under `set -euo pipefail`.
    if [[ "$active_forward" != true ]]; then
        _write_update_marker
        trap '_lifecycle_finish "$?"; _clear_update_marker; _exit_install_lock' EXIT
    fi

    local predecessor_signature=""
    if [[ "$active_forward" != true ]]; then
        predecessor_signature="$(_active_signature 2>/dev/null || true)"
    fi

    # Is the service currently running?
    local was_running=false
    if [[ "$active_forward" != true ]] && { pid=$(_get_pid) || (command -v systemctl &>/dev/null && systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null); }; then
        was_running=true
    fi

    # Versioned layout: remember the currently-active version (rollback + gc keep).
    local prev_version=""
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        prev_version="$(_versioned_current)"
    fi

    # Snapshot the current healthy venv so a failed install can roll back to the
    # previous-good runtime instead of leaving the service DOWN with a broken/
    # empty venv (#52). Only snapshot a venv that actually works. Skipped in the
    # versioned layout: rollback there is "leave the `venv` link on the previous
    # slot" (the link is only swapped after a healthy build).
    local have_backup=false
    if [[ "$VERSIONED_RUNTIME" != 1 ]] && _runtime_healthy; then
        if _backup_venv; then have_backup=true; fi
    fi

    # Decide the swap strategy:
    #   - Graceful zero-downtime cutover (Thread B DEFAULT whenever a live daemon
    #     is running -- the AGENT_BRIDGE_ZERO_DOWNTIME opt-in is RETIRED, matching
    #     install.ps1): leave the old daemon RUNNING, build the new venv, then
    #     `agent-bridge deploy` (the installer-internal cutover seam) stands the new
    #     daemon up beside it on a fresh port, flips the routing table, drains the
    #     old daemon, and retires it. No API-unavailable window and no hard-killed
    #     turns. Under systemd the old (unit-tracked) daemon exits cleanly (0), so
    #     Restart=on-failure never resurrects it; the detached survivor serves and
    #     the refreshed unit starts the new slot at next boot (the POSIX twin of
    #     Windows conhost detaching the daemon from its Scheduled Task).
    #   - Classic (drain-then-swap): retained only when no cutover was selected.
    #     A failed cutover never falls back to stopping the predecessor.
    #     (AGENT_BRIDGE_ZERO_DOWNTIME is still ACCEPTED as a
    #     deprecated no-op so existing callers don't break.)
    #
    # Versioned layout: the new version builds into its OWN slot, so cutover no
    # longer needs the (new) venv to pre-exist -- gate only on "running".
    local cutover=false
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        if [[ "$was_running" == true && "$active_forward" != true ]]; then
            cutover=true
            # Cutover onto the same slot is impossible; downgrade to stop-and-rebuild.
            if [[ "$SRC_VERSION" == "$prev_version" ]]; then
                _step "Cutover skipped: version $SRC_VERSION is already active; using classic stop-and-rebuild"
                cutover=false
            fi
        fi
    elif [[ "$was_running" == true && "$active_forward" != true && -x "$VENV_DIR/bin/agent-bridge" ]]; then
        cutover=true
    fi

    if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 && "$cutover" != true ]]; then
        _fail "Required graceful cutover needs a live local predecessor in a different versioned slot; no process stop attempted."
        return 1
    fi

    _versioned_slot_clean || exit 1

    # Stop the running instance before the in-place reinstall, UNLESS we are
    # doing a cutover (which keeps the old daemon up and retires it afterward).
    # Either way, drain first so in-flight turns get a chance to settle.
    if [[ "$_RUNTIME_CONSTRUCTION_REUSE" != 1 && "$was_running" == true && "$cutover" == false ]]; then
        if ! _update_lifecycle_drain_stop "$predecessor_signature" "${AGENT_BRIDGE_DRAIN_TIMEOUT:-120}"; then
            was_running=false
        fi
    fi

    # Run the protected update; on any failure, roll back to the snapshot. A
    # build whose sources changed after PAYLOAD_HASH was fixed is a failure
    # too: the never-published slot is discarded before marker, manifest or
    # activation.
    # Keep the final identity check and completion inside this failure handler
    # so even a late failure restarts a predecessor stopped above.
    _update_complete_candidate() {
        [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
        _payload_unchanged_since_admission source-only || return $?
        _versioned_mark_complete || return $?
    }
    if ! _update_core || ! _payload_unchanged_since_admission || ! _update_complete_candidate; then
        _fail "Update failed"
        if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
            # The `venv` link was never swapped (activate runs only after a healthy
            # build), so the previous slot is still active. Discard the half-built
            # new slot (unless it IS the active one) and restart the previous
            # version if the classic path stopped it.
            # The attached construction owner reclaims the failed candidate
            # after rollback, under the canonical cleanup and selector guards.
            if [[ "$was_running" == true && "$cutover" == false && "$active_forward" != true ]]; then
                _update_lifecycle_start "$predecessor_signature" "Restarting the previous version..." || was_running=false
            fi
            _warn "Update failed; kept the previous runtime (venv -> versions/${prev_version:-<previous>})."
        elif [[ "$have_backup" == true ]]; then
            _step "Rolling back to the previous venv..."
            if _restore_venv; then
                _ok "Previous venv restored"
                # Only restart in the default path -- in cutover mode the old
                # daemon was never stopped, so it is still serving.
                if [[ "$was_running" == true && "$cutover" == false && "$active_forward" != true ]]; then
                    _update_lifecycle_start "$predecessor_signature" "Restarting the previous service..." || was_running=false
                fi
            else
                _fail "Rollback failed -- run install.sh install to rebuild the runtime"
            fi
        else
            _warn "No healthy venv snapshot to roll back to -- run install.sh install to rebuild"
        fi
        exit 1
    fi

    # Versioned layout: the new slot is built + verified; atomically swap the
    # stable `venv` symlink onto it. In cutover mode the old daemon keeps serving
    # from its own immutable slot until drained. No-op in legacy mode.
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        _versioned_activate || { _fail "Versioned activate failed"; exit 1; }
    fi

    # Success: discard the rollback snapshot.
    _remove_venv_backup

    # Update binstub
    deploy_binstub

    # Update systemd unit
    _install_systemd_unit

    # Update deploy manifest
    _write_deploy_manifest

    # Bring the new version into service, via the resolved slot interpreter.
    if [[ "$active_forward" == true ]]; then
        _step "Forwarded host bridge route still active -- not starting a local daemon"
    elif [[ "$cutover" == true ]]; then
        _step "Zero-downtime cutover (agent-bridge deploy)..."
        if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 ]]; then
            _required_graceful_cutover || return 1
        else
            _required_graceful_cutover ordinary || return 1
        fi
    else
        if _update_lifecycle_start "$predecessor_signature" "Starting service..."; then
            _confirm_serving_activation 180 || return 1
        elif [[ "${_UPDATE_START_SKIPPED:-0}" -ne 1 ]]; then
            return 1
        fi
    fi

    # Versioned layout: prune old version slots now that the new one is healthy
    # and active, keeping current + the previous-good + any live-pid-pinned slot.
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        _versioned_gc "$prev_version"
    fi

    _ok "Update complete"
}

# -- Dispatch ----------------------------------------------------------------

case "$ACTION" in
    install|update|provision)
        _ensure_uv || exit $?
        _initialize_bridge_bootstrap Prepare || exit $?
        ;;
    stamp|status|start|stop)
        if [[ -n "${COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN+x}" ||
            -e "$PLUGIN_DIR/runtime-source.json" || -L "$PLUGIN_DIR/runtime-source.json" ]]; then
            _initialize_bridge_bootstrap Inspect || exit $?
        fi
        ;;
esac
_LIFECYCLE_ACTION=""
case "$ACTION" in
    install|provision) _LIFECYCLE_ACTION=install ;;
    update|start|stop) _LIFECYCLE_ACTION="$ACTION" ;;
esac
if [[ -n "$_LIFECYCLE_ACTION" ]]; then
    trap '_lifecycle_finish "$?"' EXIT
    _lifecycle_emit begin
fi
_initialize_source_runtime || exit 1

case "$ACTION" in
    install|update|provision)
        . "$SCRIPT_DIR/installer-instance-reconcile.sh"
        reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        ;;
esac
case "$ACTION" in
    install)   do_install ;;
    stamp)     do_stamp ;;
    provision) do_install ;;
    uninstall) do_uninstall ;;
    start)     do_start ;;
    stop)      do_stop ;;
    status)    do_status ;;
    update)    do_update ;;
    *)
        echo "Usage: $0 {install|stamp|provision|uninstall|start|stop|status|update} [options]" >&2
        exit 1
        ;;
esac
