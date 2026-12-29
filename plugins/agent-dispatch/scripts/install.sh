#!/usr/bin/env bash
# =============================================================================
# install.sh -- agent-dispatch -- plugin installer for Linux / WSL / macOS
# =============================================================================
# Manages the agent-dispatch coordinator lifecycle: install, update, status,
# start, stop, uninstall -- the same shape as the agent-bridge installer, so
# the agent-worktrees plugin reconciler (runtimeScope: machine-gated) and the
# `test-chamber services agent-dispatch <action>` path both drive it.
#
# On a standalone Linux deploy host it ALSO installs the **embody supervisor**
# (`agent-dispatch-supervisor.service`), a second systemd user unit that runs
# `agent-dispatch supervise --all-repos` as a serve loop so dispatched, LABELED
# tasks are turned into host embody autopilots unattended. The supervisor is
# **label-gated for safety** -- a label-less supervisor would embody every queued
# task -- so it is enabled only when `AGENT_DISPATCH_SUPERVISE_LABELS` is set in
# `supervisor.env`; with none set the unit is installed but left inert (#2869).
#
# Runtime lives at ~/.agent-dispatch/ (venv, config, DB). Binstub goes to
# ~/.local/bin/agent-dispatch. A STANDALONE Linux host (e.g. Mantis-Counter) runs the
# full coordinator as a systemd **user** service (loopback 127.0.0.1, an
# OS-assigned dynamic port advertised via the rendezvous file -- Stage C). A
# WSL guest, by default, does the SAME -- it runs its OWN per-environment
# coordinator on a dynamic port, coexisting with the Windows host's coordinator
# (the fixed-shared-port collision behind #2777/#2818 is gone under dynamic
# ports). A WSL guest can opt back into being a client of the Windows coordinator
# with AGENT_DISPATCH_WSL_WINDOWS_CLIENT=1.
#
# Usage:
#   bash scripts/install.sh install        # venv + binstub + service + pivot
#   bash scripts/install.sh update         # idempotent refresh (downgrade-guarded)
#   bash scripts/install.sh prepare        # build/health-gate without adoption
#   bash scripts/install.sh restore --retained-runtime RECORD
#   bash scripts/install.sh status
#   bash scripts/install.sh start | stop
#   bash scripts/install.sh uninstall [--purge]
#
# Options:
#   --no-service       Install/update the client (venv + binstub) but do NOT
#                      install/start the coordinator service (client-only host).
#   --no-supervisor    Install everything EXCEPT the embody supervisor unit
#                      (the coordinator still installs on an eligible host).
#   --purge            On uninstall: also delete config, DB, and env file.
#   --force            On update: bypass the downgrade guard (deliberate
#                      rollback). Env: AGENT_DISPATCH_ALLOW_DOWNGRADE=1.
#   --require-graceful-cutover
#                      On update: fail without restart/supervisor reconciliation
#                      unless a routed coordinator cuts over successfully.
#   --preserve-supervisors
#                      With update --require-graceful-cutover: leave supervisor
#                      definitions, processes and retained runtimes unchanged.
#   --install-dir DIR  Override the runtime root (default ~/.agent-dispatch).
# =============================================================================

set -euo pipefail

# Raise the shared self-stage watchdog's deadline for THIS plugin
# specifically, via the exact per-plugin override hook the byte-identical
# install-contract:v4 self-stage block below already reads
# (__ss_dl_var="<PLUGIN>_INSTALL_DEADLINE_SEC") -- deliberately set OUTSIDE
# that block (never edit its literal "480" default: tools/check-install-
# contract.py enforces it byte-identical across every plugin's own copy;
# mirrors the identical install.ps1 override just above its own
# byte-identical self-stage block). agent-dispatch specifically can
# legitimately chain THREE sequential spans in its own worst case, not just
# the lock-wait alone: its own build (30-120s) PLUS waiting up to ~450s on
# its own cross-version activation/cutover lock (_versioned_activate's
# lock) for ANOTHER invocation's reconciliation to finish, PLUS -- once
# THIS invocation finally acquires that lock -- its OWN cutover/
# reconciliation work (a real _coordinator_cutover call, whose own
# zdd.cutover defaults allow up to health_timeout(60s) + drain_timeout
# (300s) + 60s of its own internal cutover-lease wait, ~420s). A genuine
# ~990s worst case (120 + 450 + 420) the shared 480s default -- or an
# under-sized override -- would kill mid-cutover, terminating a perfectly
# healthy install. An operator's own explicit override (env var already
# set before this script runs) always wins -- only supply a default when
# none is present. Checks BOTH the plugin-specific AND the documented
# generic cross-plugin override (docs/install-contract.md's resolution
# order: <NAME>_INSTALL_DEADLINE_SEC -> COPILOT_PLUGIN_INSTALL_DEADLINE_SEC
# -> default): setting only the plugin-specific variable here would mask
# an operator-provided generic value -- including 0 to disable the
# watchdog entirely -- since the self-stage block always resolves the
# plugin-specific name first.
if [ -z "${AGENT_DISPATCH_INSTALL_DEADLINE_SEC:-}" ] && [ -z "${COPILOT_PLUGIN_INSTALL_DEADLINE_SEC:-}" ]; then
    AGENT_DISPATCH_INSTALL_DEADLINE_SEC=1050
fi
export AGENT_DISPATCH_INSTALL_DEADLINE_SEC

_ok()   { printf '  [OK]   %s\n' "$1"; }
_skip() { printf '  [SKIP] %s\n' "$1"; }
_fail() { printf '  [FAIL] %s\n' "$1" >&2; }
_warn() { printf '  [WARN] %s\n' "$1" >&2; }
_step() { printf '  ...    %s\n' "$1"; }

# Stable, documented contract (ThomasMichon/copilot-extensions#5066): a file
# containing a single epoch-seconds expiry, present for the duration of a
# live-service update/start lifecycle (do_update/do_start) -- any downstream
# consumer (a local liveness watchdog, a diagnostic tool) can check
# `[[ -f "$INSTALL_DIR/update-in-progress" ]] && (( $(cat ...) > $(date +%s) ))`
# without needing any plugin-specific caller-side wrapping. UPDATE_MARKER
# itself is set once INSTALL_DIR is finalized below; these two helpers only
# reference it at call time, so defining them here (alongside the other
# early helpers) is safe.
#
# Process-local: true once THIS invocation holds a refcount slot.
_UPDATE_MARKER_HELD=false
#
# Reference-counted, not single-owner: do_update holding the marker for a
# long cutover and a separate, brief do_start both legitimately want it
# live at once, and a single-owner/last-writer-wins scheme would let the
# SHORT invocation's own exit delete the marker while the LONG one is
# still mid-transition -- the marker must stay present until every
# concurrent holder has released its own slot, not just the most recent
# one. The refcount file + its own dedicated flock (fd 9, separate from
# the main install lock so a brief do_start never needs to contend for --
# or risk reentering -- that longer-held lock) make increment/decrement
# atomic across processes.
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

# #935: bound uv's per-request network wait so a hung index/download degrades to
# "failed + retryable" rather than wedging the install; the self-stage watchdog
# is the authoritative TOTAL bound, this just shortens single-request stalls.
if [[ -z "${UV_HTTP_TIMEOUT:-}" ]]; then export UV_HTTP_TIMEOUT=60; fi

. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"

PKG_SRC_DIR="$PLUGIN_DIR/src/agent_dispatch"

# -- Parse arguments ---------------------------------------------------------
ACTION="${1:-status}"
shift || true

NO_SERVICE=0
NO_SUPERVISOR=0
PURGE=0
DRY_RUN=0
REQUIRE_GRACEFUL_CUTOVER=0
PRESERVE_SUPERVISORS=0
RETAINED_RUNTIME=""
INSTALL_DIR=""
FORCE="${AGENT_DISPATCH_ALLOW_DOWNGRADE:-0}"
[[ "$FORCE" == "1" ]] && FORCE=1 || FORCE=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-service) NO_SERVICE=1; shift ;;
        --no-supervisor) NO_SUPERVISOR=1; shift ;;
        --purge) PURGE=1; shift ;;
        --force) FORCE=1; shift ;;
        --require-graceful-cutover) REQUIRE_GRACEFUL_CUTOVER=1; shift ;;
        --preserve-supervisors) PRESERVE_SUPERVISORS=1; shift ;;
        --retained-runtime) RETAINED_RUNTIME="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --install-dir) INSTALL_DIR="$2"; shift 2 ;;
        *) shift ;;
    esac
done

if [[ "$ACTION" == restore ]]; then
    if [[ -z "$RETAINED_RUNTIME" || "$NO_SERVICE" -eq 1 || "$NO_SUPERVISOR" -eq 1 ]]; then
        _fail 'restore requires --retained-runtime and full coordinator/supervisor reconciliation'
        exit 1
    fi
elif [[ -n "$RETAINED_RUNTIME" ]]; then
    _fail '--retained-runtime is valid only with restore'
    exit 1
fi

if [[ "$REQUIRE_GRACEFUL_CUTOVER" -eq 1 ]] &&
   { [[ "$ACTION" != update ]] || [[ "$NO_SERVICE" -eq 1 ]]; }; then
    _fail '--require-graceful-cutover requires update without --no-service'
    exit 1
fi
if [[ "$PRESERVE_SUPERVISORS" -eq 1 ]] &&
   { [[ "$ACTION" != update || "$REQUIRE_GRACEFUL_CUTOVER" -ne 1 ||
         "$NO_SERVICE" -eq 1 || "$NO_SUPERVISOR" -eq 1 ]]; }; then
    _fail '--preserve-supervisors requires update --require-graceful-cutover without --no-service or --no-supervisor'
    exit 1
fi

INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-dispatch}"
if [[ "$INSTALL_DIR" != /* ]]; then
    INSTALL_DIR="$PWD/$INSTALL_DIR"
fi
LEGACY_INSTALL_DIR="$HOME/.agent-dispatch"
legacy_cmp="$(printf '%s' "$LEGACY_INSTALL_DIR" | tr '\\' '/' | tr '[:upper:]' '[:lower:]')"
install_cmp="$(printf '%s' "$INSTALL_DIR" | tr '\\' '/' | tr '[:upper:]' '[:lower:]')"
if [[ "$install_cmp" == "$legacy_cmp" ]]; then
    SERVICE_SUFFIX=""
else
    if command -v sha256sum >/dev/null 2>&1; then
        SERVICE_SUFFIX="$(printf '%s' "$install_cmp" | sha256sum | awk '{print substr($1,1,12)}')"
    elif command -v shasum >/dev/null 2>&1; then
        SERVICE_SUFFIX="$(printf '%s' "$install_cmp" | shasum -a 256 | awk '{print substr($1,1,12)}')"
    else
        SERVICE_SUFFIX="$(printf '%s' "$install_cmp" | cksum | awk '{print $1}')"
    fi
fi
VENV_DIR="$INSTALL_DIR/.venv"
UPDATE_MARKER="${INSTALL_DIR}/update-in-progress"
UPDATE_MARKER_TTL_DEFAULT=1200  # 20 min -- generous past any observed real cutover
UPDATE_MARKER_REFCOUNT="${UPDATE_MARKER}.refcount"
UPDATE_MARKER_REFCOUNT_LOCK="${UPDATE_MARKER}.refcount.lock"
LOCAL_BIN="$HOME/.local/bin"
VENV_PYTHON="$VENV_DIR/bin/python"
STUB="$LOCAL_BIN/agent-dispatch"
BOARD_STUB="$LOCAL_BIN/agent-dispatch-board"
SYSTEMD_UNIT="agent-dispatch${SERVICE_SUFFIX:+-$SERVICE_SUFFIX}.service"
SUPERVISOR_UNIT_BASE="agent-dispatch-supervisor${SERVICE_SUFFIX:+-$SERVICE_SUFFIX}"
SUPERVISOR_UNIT="$SUPERVISOR_UNIT_BASE.service"
UNIT_DIR="$HOME/.config/systemd/user"
ENV_FILE="$INSTALL_DIR/service.env"
SUPERVISOR_ENV_FILE="$INSTALL_DIR/supervisor.env"
SUPERVISOR_PROFILE_DIR="$INSTALL_DIR/supervisors"
SUPERVISOR_LAUNCHER="$INSTALL_DIR/supervise-service.sh"
# PATH baked into the supervisor unit + launcher so embody spawns can find
# `agent-worktrees` and `copilot` (installed under ~/.local/bin and ~/.bun/bin).
# A systemd --user unit's default PATH omits both, so every embody spawn failed
# with "CLI not found on PATH" and dead-lettered the task (ThomasMichon/
# copilot-extensions#89). Placed BEFORE the EnvironmentFile in the unit so an
# operator can still override PATH in supervisor.env.
SUPERVISOR_PATH="$LOCAL_BIN:$HOME/.bun/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export AGENT_DISPATCH_INSTALL_DIR="$INSTALL_DIR"
SUPERVISOR_AUDIT_CORRELATION="$$-$(date +%s)"

# === install-contract:v3 versioned-venv (agent-dispatch: .venv-as-symlink) ===
# Immutable per-version runtime (#581): build the venv into versions/<version>
# and make the historical `.venv` path a symlink into it, so the binstub, the
# coordinator + supervisor systemd units, and the deploy-manifest resolve through
# the link unchanged. LINK_DIR is the stable `.venv` path (runtime-facing, never a
# versions/<v> absolute a `gc` could remove); VENV_DIR is the versions/<v> slot
# (build + health-gate). ALWAYS versioned -- the env opt-out
# (COPILOT_EXT_NO_VERSIONED / AGENT_DISPATCH_VERSIONED) and the legacy in-place
# fork are retired; scripts/versioned_runtime.py owns the swap + migration + gc.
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
# created). LINK_DIR is kept ONLY to derive `--link-name` so activate/gc can still
# find and REMOVE any pre-existing `.venv` link.
LINK_PYTHON="$VENV_PYTHON"

_versioned_activate() {
    _require_actions runtime-activation || return $?
    # Swap the stable `.venv` symlink to this version's freshly-built slot, moving
    # a legacy real `.venv` aside on first migration (--replace-nonlink). No-op in
    # legacy mode. On POSIX a rename tolerates the daemons' open files, and
    # _install_service / _install_supervisor_service `systemctl restart` onto the
    # new slot, so no stop is needed.
    #
    # Cross-version ordering guard (parity with install.ps1's
    # Invoke-VersionedActivate): two concurrent POSIX installs for DIFFERENT
    # versions can legitimately build fully in parallel (nothing here
    # serializes the build itself), so a slower, older-version invocation
    # could still reach this activate call AFTER a faster, newer-version
    # invocation already activated -- silently regressing current-version.
    # versioned_runtime.py's own `activate` performs no version comparison of
    # its own, so the guard lives here, under a global (version-independent)
    # lock so the compare-then-publish sequence is atomic against another
    # concurrent activate call. `flock` is absent by default on macOS (a
    # plugin this installer explicitly supports), so a bare `command -v
    # flock` fallback would silently degrade to NO mutual exclusion there --
    # fall back to the same PID-symlink lock used by
    # plugins/agent-machines/scripts/init.sh's stamp lock and
    # plugins/agent-worktrees/scripts/invoke-payload-runtime.sh's provision
    # lock (an atomic `ln -s $$ <path>`, reclaimed only once its recorded
    # owner PID is confirmed dead) so every platform gets REAL mutual
    # exclusion, not a best-effort no-op.
    #
    # ACTIVATION_SUPERSEDED is a POINT-IN-TIME signal set here, at the
    # moment this call either skips or succeeds -- it is NOT, by itself, a
    # sufficient guarantee for a caller that acts LATER (manifest write,
    # coordinator cutover): this invocation can genuinely WIN its own
    # activation (nothing newer was current yet), release this lock, and
    # only THEN have a separate, slower-to-build newer version activate
    # before this invocation reaches its own downstream action -- the lock
    # here only serializes the compare-then-publish step itself, it cannot
    # serialize everything a caller does afterward. Callers must re-validate
    # LIVE immediately before acting via _activation_superseded_now (below)
    # rather than trusting this variable alone.
    ACTIVATION_SUPERSEDED=0
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || py="$LINK_DIR/bin/python"
    mkdir -p "$INSTALL_DIR" || return 1
    local borrowed_publication=0
    [[ "${__dispatch_publication_root:-}" != "$INSTALL_DIR" ]] || borrowed_publication=1
    local _activate_lock_link=""
    _unlock_activate() {
        if [[ "$borrowed_publication" == 1 ]]; then
            return 0
        elif [[ -n "$_activate_lock_link" ]]; then
            local owner
            owner="$(readlink "$_activate_lock_link" 2>/dev/null || true)"
            [[ "$owner" != "$$" ]] || rm -f "$_activate_lock_link"
        else
            flock -u 8 2>/dev/null || true
            { exec 8>&-; } 2>/dev/null || true
        fi
    }
    if [[ "$borrowed_publication" == 1 ]]; then
        :
    elif command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
        exec 8>"$INSTALL_DIR/.activate.lock" || return 1
        if ! flock 8; then exec 8>&-; return 1; fi
    else
        _activate_lock_link="$INSTALL_DIR/.activate.lock.pid"
        local owner owner_now
        until ln -s "$$" "$_activate_lock_link" 2>/dev/null; do
            owner="$(readlink "$_activate_lock_link" 2>/dev/null || true)"
            if [[ -z "$owner" ]]; then
                # The link vanished after the failed `ln -s` (or is not a
                # symlink): never unlink then -- lock creators are not
                # serialized by the reap mutex, so an unlink could delete a
                # live lock taken meanwhile. Just retry.
                sleep 0.1
                continue
            fi
            if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
                sleep 1
            elif ln -s "$$" "$_activate_lock_link.reap" 2>/dev/null; then
                # A plain readlink-then-rm is a TOCTOU race: another process
                # could reap the same stale link and create its own live one
                # between the two readlink calls, and this rm -f would then
                # delete THAT live lock. A PID-bearing symlink (NOT a bare
                # `mkdir`) as a SEPARATE reap mutex is atomic AND
                # self-healing (mirrors plugins/agent-machines/scripts/
                # init.sh's stamp lock): only the process that wins this
                # `ln -s .reap` may remove the main lock, and only after
                # re-checking its current value (below).
                # Unlink only if the link still holds the owner judged stale above
                # and that owner is still not live: a dead owner cannot release its
                # own link and only serialized reapers remove a stale one, so that
                # value is stable under this mutex. An absent link, or one naming a
                # different (possibly just-released) holder, is never removed.
                owner_now="$(readlink "$_activate_lock_link" 2>/dev/null || true)"
                if [[ -n "$owner_now" && "$owner_now" == "$owner" ]]; then
                    case "$owner_now" in
                        *[!0-9]*) rm -f "$_activate_lock_link" ;;
                        *) kill -0 "$owner_now" 2>/dev/null || rm -f "$_activate_lock_link" ;;
                    esac
                fi
                rm -f "$_activate_lock_link.reap"
            elif owner="$(readlink "$_activate_lock_link.reap" 2>/dev/null || true)" &&
                 [[ "$owner" =~ ^[0-9]+$ ]] &&
                 ! kill -0 "$owner" 2>/dev/null; then
                # The reap mutex itself is stale (its owner died mid-reap) --
                # reclaim it so the main lock can never wedge permanently.
                # Same TOCTOU hazard (and same re-verify fix) as the main
                # lock's own reap above: re-check the symlink still points
                # at the SAME stale PID immediately before removing --
                # another process could already have reaped and replaced it
                # with a live reaper between the staleness check and here.
                if [[ "$(readlink "$_activate_lock_link.reap" 2>/dev/null || true)" == "$owner" ]]; then
                    rm -f "$_activate_lock_link.reap" 2>/dev/null || true
                fi
            else
                sleep 0.1
            fi
        done
    fi
    local current_active
    if ! _assert_source_runtime; then _unlock_activate; return 1; fi
    current_active="$(_versioned_current)"
    # Dual-authority comparison baseline, mirroring do_stamp's own guard:
    # stamped-version is a SEPARATE authority a concurrent `stamp` action
    # can publish WITHOUT ever activating (current-version stays untouched)
    # -- comparing against current-version alone would let a delayed OLDER
    # install still activate and overwrite current-version even though a
    # NEWER version is already the intended/stamped one, stranding that
    # newer snapshot. Read stamped-version directly (no interpreter needed)
    # and activate against whichever of the two authorities is newer.
    local activate_stamped=""
    if [[ -f "$INSTALL_DIR/stamped-version" ]]; then
        activate_stamped="$(cat "$INSTALL_DIR/stamped-version" 2>/dev/null || true)"
    fi
    local newest_published="$current_active"
    if [[ -n "$activate_stamped" ]] && { [[ -z "$newest_published" ]] || _version_lt "$newest_published" "$activate_stamped"; }; then
        newest_published="$activate_stamped"
    fi
    if [[ -n "$newest_published" ]] && _version_lt "$SRC_VERSION" "$newest_published" && [[ "$FORCE" -ne 1 ]]; then
        _skip "Not activating: source $SRC_VERSION is older than already-published $newest_published (a newer build activated or stamped first; --force to override)"
        ACTIVATION_SUPERSEDED=1
        _unlock_activate
        return 0
    fi
    _require_actions runtime-activation || { _unlock_activate; return 3; }
    local receipt_file
    local receipt_args=()
    if [[ -n "${_RUNTIME_PUBLICATION_EVIDENCE:-}" ]]; then
        _runtime_publication_native_begin receipt_file || { _unlock_activate; return 1; }
        receipt_args=(--ownership-receipt "$receipt_file")
    fi
    if "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" activate "$SRC_VERSION" --replace-nonlink --no-link "${receipt_args[@]}"; then
        :
    else
        local activation_rc=$?
        _fail "Failed to activate versioned runtime slot (versions/$SRC_VERSION; marker-only, no .venv link)"
        _unlock_activate
        return "$activation_rc"
    fi
    _unlock_activate
    _ok "Runtime version $SRC_VERSION active (marker-only; versions/$SRC_VERSION)"
}

_versioned_current() {
    [[ "$VERSIONED_RUNTIME" == 1 ]] || { echo ""; return 0; }
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$LINK_DIR/bin/python"
    [[ -x "$py" ]] || py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || { echo ""; return 0; }
    "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" current 2>/dev/null || echo ""
}

_activation_superseded_now() {
    # True (0) iff THIS invocation should NOT proceed with its own
    # downstream publication/cutover -- re-validated LIVE at the moment of
    # the call, not merely a replay of _versioned_activate's own
    # point-in-time ACTIVATION_SUPERSEDED snapshot. That snapshot alone is
    # insufficient: this invocation can genuinely WIN its own (lock-
    # protected) activation -- nothing newer was current yet -- release the
    # lock, and only THEN have a separate, slower-to-build newer version
    # activate before this invocation reaches _write_manifest or
    # _coordinator_cutover. Re-reading _versioned_current here catches that
    # window too: if the live current-version has since moved on to
    # something other than this invocation's own SRC_VERSION, treat it as
    # superseded regardless of how the earlier activation call itself went.
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 1
    [[ "$ACTIVATION_SUPERSEDED" -eq 1 ]] && return 0
    local now
    now="$(_versioned_current)"
    [[ -n "$now" && "$now" != "$SRC_VERSION" ]]
}

_versioned_gc() {
    local keep_prev="${1:-}"
    [[ "$VERSIONED_RUNTIME" == 1 ]] || return 0
    local vr="$SCRIPT_DIR/versioned_runtime.py"
    local py="$LINK_DIR/bin/python"
    [[ -x "$py" ]] || py="$VENV_DIR/bin/python"
    [[ -x "$py" ]] || return 0
    if [[ -n "$keep_prev" ]]; then
        "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" gc --protect-pids --keep "$keep_prev" 2>&1 | sed 's/^/  ...    gc: /' || true
    else
        "$py" "$vr" --root "$INSTALL_DIR" --link-name ".venv" gc --protect-pids 2>&1 | sed 's/^/  ...    gc: /' || true
    fi
}
# === end install-contract:v3 versioned-venv ===

_bootstrap_python() {
    local bootstrap_dir python
    bootstrap_dir="${INSTALLER_ENGINE_DEPENDENCY_POLICY:-}"
    bootstrap_dir="${bootstrap_dir%/*}"
    if [[ "$bootstrap_dir" == /* && -f "$bootstrap_dir/bootstrap-uv.sh" ]] &&
        python="$(
            . "$bootstrap_dir/bootstrap-uv.sh" &&
            resolve_uv_bootstrap_python "$bootstrap_dir/installer-instance-python-version.txt" Inspect </dev/null
        )" &&
        "$python" -I -S -B -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' </dev/null >/dev/null 2>&1; then
        printf '%s\n' "$python"
        return 0
    fi
    printf '%s\n' 'Agent Dispatch requires prepared uv-managed Python from its prerequisite setup owner; no installation was attempted.' >&2
    return 1
}

_payload_hash() {
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _assert_source_runtime || return 1
        local py
        py="$(_bootstrap_python)" || return 1
        "$py" -I -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$SOURCE_RUNTIME_IDENTITY"
        return $?
    fi
    local py digest
    py="$(_bootstrap_python)" || return 1
    digest="$("$py" -I -B -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import installer_dependency_policy as policy
sys.modules["tomllib"] = policy._toml_parser()
import installer_engine as engine
print(engine.runtime.fingerprint_source(engine._source_files(engine._package_roots(Path(sys.argv[2])))))
' "$SCRIPT_DIR" "$PLUGIN_DIR")" || return 1
    [[ "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$digest"
}

_versioned_slot_clean() {
    _assert_source_runtime || return 1
    [[ "$VERSIONED_RUNTIME" == 1 ]] || {
        printf '%s\n' 'Construction requires a versioned runtime candidate' >&2; return 1;
    }
    local vr="$SCRIPT_DIR/versioned_runtime.py" py helpers payload_hash
    py="$(_bootstrap_python)" || return 1
    [[ -n "$py" ]] || return 1
    payload_hash="$(_payload_hash)" || return 1
    if ! declare -F _runtime_construction_begin >/dev/null; then
        helpers="$("$py" -I "$vr" --root "$INSTALL_DIR" construction-shell --shell sh)" || return 1
        eval "$helpers"
    fi
    _runtime_construction_begin "$py" "$vr" "$INSTALL_DIR" "$SRC_VERSION" \
        "$payload_hash" "$(basename "$LINK_DIR")" || return 1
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

# -- Version helpers + downgrade guard (parity with agent-bridge #1790) ------
_resolve_runtime_python() {
    # The canonical, junction-free versioned-runtime resolver (uniform-runtime-
    # resolution, #765) -- the same one the binstub uses: current-version ->
    # last-known-good -> newest complete slot. Prints the resolved interpreter
    # path and returns 0, or returns 1 with nothing printed when no slot is
    # installed. Deployed to $INSTALL_DIR/bin at install time; absent only on a
    # never-installed host.
    local resolver="$INSTALL_DIR/bin/resolve-runtime.sh"
    [[ -f "$resolver" ]] || return 1
    local AGENT_RT_PY="" AGENT_RT_ROOT="$INSTALL_DIR"
    # shellcheck disable=SC1090
    . "$resolver"
    [[ -n "$AGENT_RT_PY" ]] || return 1
    printf '%s' "$AGENT_RT_PY"
}

_installed_version() {
    # The version currently ACTIVE (via the current-version marker), for the
    # downgrade guard. Marker-only -- the `.venv` link is retired (#765).
    local ver="" py=""
    [[ -f "$INSTALL_DIR/current-version" ]] && ver="$(tr -d ' \t\r\n' < "$INSTALL_DIR/current-version" 2>/dev/null)"
    [[ -n "$ver" ]] && py="$INSTALL_DIR/versions/$ver/bin/python"
    [[ -x "$py" ]] || return 1
    local v
    v="$("$py" -c \
        'from importlib.metadata import version; print(version("agent-dispatch"))' \
        2>/dev/null)" || return 1
    [[ -n "$v" ]] || return 1
    printf '%s\n' "$v"
}

_source_version() {
    local manifest="$PLUGIN_DIR/plugin.json"
    [[ -f "$manifest" ]] || return 1
    local v
    v="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$manifest" | head -n1)"
    [[ -n "$v" ]] || return 1
    printf '%s\n' "$v"
}

# True (0) if version $1 is strictly older than $2. Normalizes the PEP 440 dev
# separator (plugin.json `0.1.0-dev19` vs importlib `0.1.0.dev19`), then
# compares MAJOR.MINOR.PATCH[.devN] component-by-component as integers.
#
# This deliberately avoids `sort -V`: GNU coreutils orders a trailing `devN`
# stream numerically, but Apple's `sort -V` (macOS) orders it lexically, so
# e.g. "0.1.2.dev102" sorts *before* "0.1.2.dev74" on macOS -- a false
# "source is older" positive that permanently blocks legitimate upgrades
# (#377). A component-wise integer compare gives the same, correct answer on
# every platform.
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
        ca="${pa[i]:-}"
        cb="${pb[i]:-}"
        [[ -z "$ca" && -z "$cb" ]] && continue
        # A version that ran out of components here (e.g. "0.1.2" vs
        # "0.1.2.dev5") is the finished release; a release outranks any
        # devN pre-release build of the same prefix.
        [[ -z "$ca" ]] && return 1
        [[ -z "$cb" ]] && return 0
        na="${ca//[!0-9]/}"
        nb="${cb//[!0-9]/}"
        na="${na:-0}"
        nb="${nb:-0}"
        na=$((10#$na))
        nb=$((10#$nb))
        (( na < nb )) && return 0
        (( na > nb )) && return 1
    done
    return 1
}

_downgrade_guard() {
    local installed source
    installed="$(_installed_version)" || return 0
    source="$(_source_version)" || {
        _warn "Could not read source version from plugin.json -- skipping downgrade guard"
        return 0
    }
    if _version_lt "$source" "$installed"; then
        if [[ "$FORCE" -eq 1 ]]; then
            _warn "Downgrade $installed -> $source forced (--force / AGENT_DISPATCH_ALLOW_DOWNGRADE)"
            return 0
        fi
        echo ""
        _fail "Refusing to downgrade agent-dispatch: installed $installed > source $source"
        _fail "This checkout is OLDER than the deployed runtime. Use the sanctioned path:"
        _fail "    test-chamber services agent-dispatch update"
        _fail "Or override intentionally (deliberate rollback):"
        _fail "    $0 $ACTION --force"
        echo ""
        exit 1
    fi
}

# -- Python + package -------------------------------------------------------
_create_runtime_venv() (
    local bootstrap_dir="${INSTALLER_ENGINE_DEPENDENCY_POLICY%/*}"
    . "$bootstrap_dir/bootstrap-uv.sh" || return 1
    unset UV_CONFIG_FILE
    export UV_NO_CONFIG=1
    _dispatch_uv_venv() {
        invoke_uv_bootstrap_environment "$UV_CMD" "$@"
    }
    # Runtime 3.12 is selected independently of the installer's prepared helper.
    # The versioned construction owner, not new_signed_venv, owns slot cleanup.
    invoke_uv_venv_resilient _dispatch_uv_venv "$VENV_DIR" \
        --python 3.12 --managed-python --no-project --allow-existing
)

# --- self-provisioning helpers (runtime-self-provisioning pattern) -----------
# Vendor a standalone uv into the runtime tool dir when uv is absent (pristine or
# governed box) instead of dead-ending; add it to PATH for this run.
_ensure_uv() {
    if UV_CMD="$(ensure_uv "$INSTALL_DIR")"; then
        export PATH="$(dirname "$UV_CMD"):$PATH"
        return 0
    fi
    _fail "uv is required but not found, and vendoring failed (no reachable uv installer). Install uv, then retry."
    return 1
}

# Preserve effective uv configuration before bridging pip's data-only policy.
_ensure_uv_index() {
    [[ -n "${UV_INDEX_URL:-}${UV_DEFAULT_INDEX:-}" ]] && return 0
    local uv_cmd="${1:?selected uv command required}" py idx site_prefix=""
    local helper_dir="${INSTALLER_ENGINE_DEPENDENCY_POLICY%/*}"
    if [[ ! -f "$helper_dir/installer_pip_index.py" ]]; then
        _fail 'The index reader is not prepared; use the owning source-preparation flow.'
        return 1
    fi
    if [[ -n "${VIRTUAL_ENV:-}" && -f "$VIRTUAL_ENV/pyvenv.cfg" ]]; then
        site_prefix="$VIRTUAL_ENV"
    elif [[ -n "${CONDA_PREFIX:-}" && -d "$CONDA_PREFIX/conda-meta" ]]; then
        site_prefix="$CONDA_PREFIX"
    fi
    py="$(_bootstrap_python)" || return 1
    idx="$("$py" -I -B -X utf8 "$helper_dir/installer_pip_index.py" \
        --uv "$uv_cmd" --site-prefix "$site_prefix" </dev/null)" || return 1
    if [[ -n "$idx" ]]; then export UV_DEFAULT_INDEX="$idx"; _step "uv index derived from pip config (governed-feed bridge)"; fi
}

_worktrees_footprint() {
    local suite="$1" selector="$1/install-footprint" selected
    [[ ! -L "$suite" && ! -L "$selector" ]] || return 1
    if [[ -e "$suite" ]]; then
        [[ -d "$suite" && -x "$suite" ]] || return 1
    fi
    if [[ ! -e "$selector" ]]; then
        selected=legacy
    else
        [[ -f "$selector" && -r "$selector" ]] || return 1
        # EOF, not a NUL delimiter or the ninth byte, ends a valid marker.
        IFS= LC_ALL=C read -r -d '' -n 9 selected 2>/dev/null < "$selector" && return 1
    fi
    case "$selected" in
        new|$'new\n'|$'new\r\n') printf 'new\n' ;;
        legacy|$'legacy\n'|$'legacy\r\n') printf 'legacy\n' ;;
        *) return 1 ;;
    esac
}

_selected_worktrees_registry() {
    local reg home suite root="${INSTALL_DIR:-}"
    if [[ -n "${AGENT_WORKTREES_PROJECTS_YAML:-}" ]]; then
        reg="$AGENT_WORKTREES_PROJECTS_YAML"
    elif [[ -n "${AGENT_WORKTREES_HOME:-}" ]]; then
        reg="$AGENT_WORKTREES_HOME/projects.yaml"
    elif [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" || -n "${COPILOT_EXTENSIONS_INSTALL_CONTEXT:-}" ]]; then
        return 1
    else
        home="$(_registry_path_key "${AGENT_HOME:-${HOME:-}}")" || return 1
        [[ "$home" == /* && -d "$home" && -x "$home" ]] || return 1
        suite="$home/.copilot-extensions"
        local default_home app_suite
        default_home="$(_registry_path_key "${HOME:-}")" || return 1
        if [[ -n "$root" ]]; then
            root="$(_registry_path_key "$root")" || return 1
            if [[ "$root" == /*/apps/agent-dispatch ]]; then
                app_suite="${root%/apps/agent-dispatch}"
                if [[ "$app_suite" == "$default_home/.copilot-extensions" ]]; then
                    [[ "$(_worktrees_footprint "$app_suite")" == new ]] || return 1
                fi
                if [[ "$home" == "$default_home" || "$app_suite" == "$default_home/.copilot-extensions" ]]; then
                    suite="$app_suite"
                    [[ ! -L "$suite" ]] || return 1
                    reg="$suite/registry/projects.yaml"
                fi
            fi
        fi
        if [[ -z "${reg:-}" ]]; then
            case "$(_worktrees_footprint "$suite")" in
                new) reg="$suite/registry/projects.yaml" ;;
                legacy) reg="$home/.agent-worktrees/projects.yaml" ;;
                *) return 1 ;;
            esac
        fi
        [[ ! -L "${reg%/*}" && ! -L "$reg" ]] || return 1
    fi
    printf '%s\n' "$reg"
}

# Project names are hints for the selected Worktrees receiver.
_adopted_projects() {
    local reg="${1:-}"
    if [[ -z "$reg" ]]; then
        reg="$(_selected_worktrees_registry)" || return 0
    fi
    [[ -f "$reg" ]] || return 0
    awk '
        /^projects:[[:space:]]*$/ { inp = 1; next }
        /^[^[:space:]#]/          { inp = 0 }
        inp && /^  [A-Za-z0-9._-]+:[[:space:]]*$/ {
            sub(/:[[:space:]]*$/, "", $1); print $1
        }
    ' "$reg" 2>/dev/null || true
}

_worktrees_machine() {
  (
    local reg selected root resolver peer_home="${AGENT_HOME:-}" p machine python_dir slot app=0 default_home
    [[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}${COPILOT_EXTENSIONS_INSTALL_CONTEXT:-}" ]] || return 1
    selected="$(_selected_worktrees_registry)" || return 1
    reg="$(_registry_path_key "$selected")" || return 1
    default_home="$(_registry_path_key "${HOME:-}")" || return 1
    [[ ! -L "${reg%/*}" && ! -L "$reg" ]] || return 1
    case "$reg" in
        */.agent-worktrees/projects.yaml)
            root="$default_home/.agent-worktrees" # footprint-path: allow legacy-fallback
            peer_home="${reg%/.agent-worktrees/projects.yaml}"
            ;;
        */registry/projects.yaml)
            app=1
            [[ "$(_worktrees_footprint "$default_home/.copilot-extensions")" == new ]] || return 1
            root="${reg%/registry/projects.yaml}/apps/agent-worktrees"
            [[ ! -L "${root%/apps/agent-worktrees}" && ! -L "${root%/agent-worktrees}" ]] || return 1
            ;;
        *) return 1 ;; # Worktrees has no receiver for an arbitrary projects file.
    esac
    resolver="$root/bin/resolve-runtime.sh"
    [[ ! -L "$root" && ! -L "$root/bin" && ! -L "$resolver" && -f "$resolver" ]] || return 1
    export HOME="$default_home" AGENT_RT_ROOT="$root" AGENT_RT_FOLLOW=1
    export AGENT_RT_RESOLVE_TRACE_MODE=read-only
    set +u
    . "$resolver" >/dev/null 2>&1 || return 1 # marketplace-isolation: allow installer-management
    [[ -z "${AW_FENCED:-}" && "${AW_PY:-}" == "$root"/versions/* ]] || return 1
    python_dir="$(cd -P -- "${AW_PY%/*}" && pwd -P)" || return 1
    [[ "$python_dir" == "$(cd -P -- "$root" && pwd -P)"/versions/* ]] || return 1
    if [[ "$app" == 1 ]]; then
        slot="${AW_PY%/.venv/*}"
        [[ "$python_dir" == */.venv/bin && "$slot" != "$AW_PY" &&
            -f "$slot/application.json" && ! -L "$slot/application.json" ]] || return 1
    fi
    machine="$(AGENT_HOME="$peer_home" "$AW_PY" -IB -m agent_worktrees get machine 2>/dev/null)" || machine=''
    if [[ -z "$machine" ]]; then
        while IFS= read -r p; do
            machine="$(AGENT_HOME="$peer_home" "$AW_PY" -IB -m agent_worktrees --project "$p" get machine 2>/dev/null)" || machine=''
            [[ -z "$machine" ]] || break
        done < <(_adopted_projects "$reg")
    fi
    [[ -n "$machine" ]] || return 1
    local reread
    reread="$(_selected_worktrees_registry)" || return 1
    [[ "$(_registry_path_key "$reread")" == "$reg" ]] || return 1
    if [[ "$app" == 1 ]]; then
        [[ "$(_worktrees_footprint "$default_home/.copilot-extensions")" == new ]] || return 1
    fi
    printf '%s\n' "${machine%%$'\n'*}"
  )
}

_registry_path_key() {
    local path="$1" part key=""
    local -a parts
    [[ "$path" == /* && "$path" != *$'\n'* ]] || return 1
    IFS=/ read -r -a parts <<< "$path"
    for part in "${parts[@]}"; do
        case "$part" in
            ""|.) ;;
            ..) return 1 ;; # Do not reinterpret a parent traversal through possible links.
            *) key="$key/$part" ;;
        esac
    done
    printf '%s' "${key:-/}"
}

# Deploy the self-provisioning binstub (install-on-first-use). Fast path execs the
# venv's `python -m agent_dispatch`; otherwise it provisions on first use --
# announcing (a human line + a machine-readable ::agent-provisioning:: signal so a
# caller can extend its timeout), lock-serialized, fail-fast. The primary
# first-use path fetches and runs the UPSTREAM installer via the STABLE
# public-install-surface proxy (install/dispatch/bootstrap.sh on `main`,
# which itself resolves to the current real services/dispatch/bootstrap.sh
# -- see docs/patterns/standalone-service-layout.md) rather than relying on
# this plugin's own already-staged payload -- a deliberate transition toward
# a single installer source of truth (agent-dispatch-standalone-container
# effort, Phase 4). The locally stamped snapshot's scripts/install.sh
# remains only as an offline/network-restricted fallback
# (AGENT_DISPATCH_PROVISION_OFFLINE=1 skips straight to it) and is expected
# to be dropped once the on-demand fetch path is validated.
_runtime_admission_preflight() {
    # Canonical bundle: tools/sync-installation-context.py FILES.
    # Installer tests compare this Python-free list with that declaration.
    local required
    local -a required_files=(
        _installation_context_base.py
        _installation_context_files.py
        _installation_context_source.py
        _installation_context_lock_recovery.py
        _installation_context_receipts.py
        _installation_context_snapshot.py
        _installation_context_runtime_slot_ownership.py
        _installation_context_runtime_slot_completion.py
        _installation_context_resolution.py
        _installation_context_guest_environment.py
        _installation_context_activation.py
        _installation_context_legacy_attribution.py
        _installation_context_legacy_transition.py
        _installation_context_legacy_retirement.py
        _installation_context_maintenance.py
        _installation_context_mode_cli.py
        _installation_context_deployment.py
        _installation_context_publication.py
        _installation_context_powershell.py
        _installation_context_worker.py
        installation_context.py
        daemon_instance_runtime.pyz
        installation-context.sh
        installation-context.ps1
        shell-caller-owned.ps1
        plugin-publication-probe.ps1
        plugin-publication-probe.sh
        guest-environment.ps1
        guest-environment.sh
        json-query.awk
    )
    if [[ ! -d "$SCRIPT_DIR/installation-context" ]]; then
        _fail "Required runtime admission bundle not found at $SCRIPT_DIR/installation-context"
        return 1
    fi
    for required in "${required_files[@]}"; do
        if [[ ! -f "$SCRIPT_DIR/installation-context/$required" ||
              ! -r "$SCRIPT_DIR/installation-context/$required" ]]; then
            _fail "Required runtime admission file missing or unreadable: $SCRIPT_DIR/installation-context/$required"
            return 1
        fi
    done
    if [[ -n "${1:-}" ]]; then
        printf -v "$1" '%s\n' "${required_files[@]}" || return 1
    fi
    return 0
}

deploy_binstub() {
    local required_bundle
    _runtime_admission_preflight required_bundle || return 1
    _assert_source_runtime || return 1
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        local snapshot
        snapshot="$(_source_snapshot)" || return 1
        _publish_source_redirects "$snapshot" || return 1
    fi
    mkdir -p "$LOCAL_BIN" "$INSTALL_DIR/bin" || return 1
    local machine="${AGENT_DISPATCH_SUPERVISE_MACHINE:-}"
    [[ -n "$machine" ]] || machine="$(_worktrees_machine || true)"
    [[ -n "$machine" ]] || machine="$(hostname 2>/dev/null || true)"
    if [[ -n "$machine" ]]; then
        local MACHINE_STAGE
        _runtime_publication_stage "$INSTALL_DIR/machine" MACHINE_STAGE || return 1
        printf '%s' "$(printf '%s' "$machine" | tr '[:upper:]' '[:lower:]')" \
            > "$MACHINE_STAGE" || return 1
        _runtime_publication_commit_file "$INSTALL_DIR/machine" "$MACHINE_STAGE" || return 1
    fi
    # Co-deploy the canonical marker-only resolver (uniform-runtime-resolution, #765).
    for r in resolve-runtime.sh resolve-runtime.ps1 \
        runtime-gate.sh runtime-gate.ps1 bootstrap-python.sh \
        delegated-waiter-callback.ps1 delegated-waiter-callback.sh \
        bootstrap-python-version.txt bootstrap-python-launcher.txt; do
        if [[ -f "$SCRIPT_DIR/$r" ]]; then
            _runtime_publication_copy "$SCRIPT_DIR/$r" "$INSTALL_DIR/bin/$r" || return 1
        fi
    done
    if [[ -d "$SCRIPT_DIR/_bootstrap_python" ]]; then
        mkdir -p "$INSTALL_DIR/bin/_bootstrap_python" || return 1
        for r in "$SCRIPT_DIR/_bootstrap_python/"*; do
            [[ -f "$r" ]] || continue
            _runtime_publication_copy "$r" "$INSTALL_DIR/bin/_bootstrap_python/${r##*/}" || return 1
        done
    fi
    mkdir -p "$INSTALL_DIR/bin/installation-context" || return 1
    while IFS= read -r r; do
        _runtime_publication_copy "$SCRIPT_DIR/installation-context/$r" \
            "$INSTALL_DIR/bin/installation-context/$r" || return 1
    done <<< "${required_bundle%$'\n'}"
    for r in "$SCRIPT_DIR/installation-context/"*; do
        [[ -f "$r" ]] || continue
        [[ $'\n'"$required_bundle" == *$'\n'"${r##*/}"$'\n'* ]] && continue
        _runtime_publication_copy "$r" \
            "$INSTALL_DIR/bin/installation-context/${r##*/}" || return 1
    done
    if [[ ! "$INSTALL_DIR" -ef "$LEGACY_INSTALL_DIR" ]]; then
        _ok 'Scoped install keeps the global compatibility binstubs unchanged'
        return 0
    fi
    local STUB_STAGE BOARD_STAGE
    _runtime_publication_stage "$STUB" STUB_STAGE || return 1
    printf '#!/usr/bin/env bash\nexport AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch\nexport AGENT_DISPATCH_PAYLOAD_ROOT=%q\n_dispatch_gate=%q\n' \
        "${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}" "$INSTALL_DIR/bin/runtime-gate.sh" > "$STUB_STAGE" || return 1
    cat >> "$STUB_STAGE" << 'STUBEOF' || return 1
exec bash "$_dispatch_gate" "$@"
STUBEOF
    chmod +x "$STUB_STAGE" || return 1
    _runtime_publication_commit_file "$STUB" "$STUB_STAGE" || return 1
    _runtime_publication_stage "$BOARD_STUB" BOARD_STAGE || return 1
    sed 's/AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch$/AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch.board_cli/' \
        "$STUB" > "$BOARD_STAGE" || return 1
    chmod +x "$BOARD_STAGE" || return 1
    _runtime_publication_commit_file "$BOARD_STUB" "$BOARD_STAGE" || return 1
    _ok "Binstub: $STUB (self-provisioning)"
    _ok "Fast board binstub: $BOARD_STUB"
}

_ensure_runtime() {
    local prepare_only="${1:-0}"
    if [[ "$prepare_only" == 1 && "$VERSIONED_RUNTIME" != 1 ]]; then
        _fail 'Preparation requires a versioned runtime candidate'
        return 1
    fi
    if [[ "${PRESERVE_SUPERVISORS:-0}" == 1 &&
          ( -e "$INSTALL_DIR/.venv" || -L "$INSTALL_DIR/.venv" ) ]]; then
        _fail 'Supervisor preservation requires an installation without a legacy .venv path'
        return 1
    fi
    if [[ "$prepare_only" != 1 ]]; then
        _runtime_admission_preflight || return 1
        _maintenance_preflight || return $?
    fi
    if [[ -z "${RETAINED_RUNTIME:-}" ]]; then
    _assert_source_runtime || return 1
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        _source_snapshot >/dev/null || return 1
    fi
    if [[ ! -d "$PKG_SRC_DIR" ]]; then
        _fail "Package source not found at $PKG_SRC_DIR"
        exit 1
    fi
    local py
    py="$(_bootstrap_python)" || return 1
    _ok "Prepared installer Python: $py"
    # Self-acquire uv (vendored if absent) + mirror the governed pip index to uv
    # so a solo/standalone install works on a pristine or governed box.
    _ensure_uv || exit 1
    _ensure_uv_index "$UV_CMD" || return 1
    local have_uv=0
    command -v uv >/dev/null 2>&1 && have_uv=1

    mkdir -p "$INSTALL_DIR" || return 1
    if [[ "$prepare_only" != 1 ]]; then mkdir -p "$LOCAL_BIN" || return 1; fi
    _ok "Directories: $INSTALL_DIR"

    _versioned_slot_clean || return 1
    if [[ "$_RUNTIME_CONSTRUCTION_REUSE" != 1 ]]; then
    if [[ ! -x "$VENV_PYTHON" || ! -f "$VENV_DIR/pyvenv.cfg" ]]; then
        _step 'Creating venv via uv-managed Python 3.12...'
        _versioned_slot_clean || return 1
        _create_runtime_venv || return $?
        [[ -x "$VENV_PYTHON" && -f "$VENV_DIR/pyvenv.cfg" ]] || { _fail "Venv creation failed -- missing Python or pyvenv.cfg at $VENV_DIR"; exit 1; }
        _ok 'Venv created'
    else
        _skip 'Venv already exists'
    fi

    # The [mcp] extra ships the `agent-dispatch mcp` stdio server dependency,
    # which transitively pulls `cryptography` (via `pyjwt[crypto]`). That has no
    # prebuilt wheel on some platforms (e.g. win-arm64) and needs a Rust + native
    # toolchain to build from source. Per the plugin-services vision's
    # `degrade-gracefully` behavior, a build failure of the OPTIONAL MCP server
    # surface must not abort the whole install: fall back to a base install so
    # the coordinator CLI still deploys; only `agent-dispatch mcp` stays dark
    # until the toolchain is present.
    _scrub_payload_build_artifacts() {
        # Installing FROM the pristine payload directory ("$PLUGIN_DIR",
        # under ~/.copilot/installed-plugins/) leaves setuptools' own
        # build/lib + *.egg-info staging behind IN that tree -- pip's build
        # isolation covers the *environment* the build runs in, not where
        # the legacy build_meta backend writes intermediate files (CWD-
        # relative to the project root being built). Left in place, a stale
        # build/lib/ can silently shadow fresh src/ on a later install if
        # setuptools' incremental-build mtime check decides nothing
        # "changed" (the exact failure mode that crashed agent-bridge's
        # deployed daemon in a restart loop, and later agent-dispatch's
        # supervisor daemon -- see copilot-extensions#3444).
        # The src-layout egg-info (src/agent_dispatch.egg-info) sits ONE
        # LEVEL DEEPER than the root-level glob reaches -- a bare
        # "$PLUGIN_DIR"/*.egg-info never matches it, so it survived every
        # cleanup pass and shadowed a real upstream fix (registrar.py's
        # `no_pair` field) on a live deployment. Clean both locations.
        rm -rf "$PLUGIN_DIR/build" "$PLUGIN_DIR"/*.egg-info \
               "$PLUGIN_DIR"/src/*.egg-info 2>/dev/null || true
        # Every vendored `[tool.uv.sources]` workspace path dep under
        # libs/<name>/ is its OWN independent setuptools build root -- it
        # accumulates the exact same build/lib + *.egg-info residue as
        # $PLUGIN_DIR, equally shadowing its own fresh src/ on a later
        # install, and uv's cache keys do nothing to prevent it (they bust
        # uv's wheel cache, not a stale build artifact sitting directly in
        # the source tree uv builds FROM). Confirmed live
        # (2026-09-27): agent-procutil's own libs/agent-procutil/build/lib
        # silently shipped a version missing windowless_python_env even
        # after a fully clean `uv cache clean` + forced rebuild, because
        # every rebuild kept reading the stale build/lib copy instead of
        # the fresh src/. Directory names under libs/ don't map 1:1 to
        # package names (e.g. agent-zdd -> libs/zdd), so glob every
        # immediate child rather than trying to enumerate them.
        local lib_dir
        for lib_dir in "$PLUGIN_DIR"/libs/*/; do
            [[ -d "$lib_dir" ]] || continue
            rm -rf "${lib_dir}build" "${lib_dir}"*.egg-info \
                   "${lib_dir}"src/*.egg-info 2>/dev/null || true
        done
    }
    _pip_install() {  # $1 = package spec
        local rc
        # Scrub BEFORE installing too, not just after: residue left behind by
        # an earlier attempt (a marketplace resync, a failed prior install, a
        # concurrent process) is already sitting in "$PLUGIN_DIR" the moment
        # THIS install starts, so an after-only scrub cleans up for next time
        # but does nothing to stop setuptools' incremental-build mtime check
        # from shadowing THIS build with that stale build/lib -- confirmed
        # live (2026-09-23): a truncated recipes_cli.py (missing
        # register_recipes_commands, present in the fresh src/ copy the whole
        # time) got installed this way, crash-looping the supervisor daemon
        # for ~8h before anyone noticed. See #2863 background below.
        _scrub_payload_build_artifacts
        if [[ "$have_uv" -eq 1 ]]; then
            # Each vendored lib's [tool.uv] cache-keys rebuilds it when its
            # source changes, so no per-package cache bust is needed.
            invoke_uv_pip_install_resilient "$UV_CMD" --python "$VENV_PYTHON" "$1"
            rc=$?
        else
            # Two sequential pip calls, not one: the first (--force-reinstall
            # --no-deps) can itself recreate build/egg-info residue before the
            # second call's own build starts, so that second build can still
            # shadow-consume stale artifacts the way the pre-first-call scrub
            # above exists to prevent. Re-scrub between the two calls too.
            "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" --force-reinstall "$1"
            rc=$?
            if [[ "$rc" -eq 0 ]]; then
                _scrub_payload_build_artifacts
                "$VENV_PYTHON" -I "$SCRIPT_DIR/installer_dependency_policy.py" --uv uv -- --python "$VENV_PYTHON" "$1"
                rc=$?
            fi
        fi
        # Scrub after too (success or not) so the payload directory stays the
        # pristine clone it's supposed to be for the NEXT install attempt.
        _scrub_payload_build_artifacts
        return "$rc"
    }
    if pkg_out="$(_pip_install "${PLUGIN_DIR}[mcp]" 2>&1)"; then
        _ok 'Package installed: agent-dispatch [mcp]'
    else
        _fail 'Selected agent-dispatch [mcp] dependency installation failed'
        printf '%s\n' "$pkg_out" >&2
        exit 1
    fi

    # -- stamp build provenance (version from pyproject -- the single source of
    # truth -- plus git commit/branch) into the deployed package, so the runtime
    # reports its version without importlib.metadata. Best-effort; mirrors
    # agent-worktrees' stamp_build_info. --
    if pkg_dir="$("$VENV_PYTHON" -I -c 'import agent_dispatch, os; print(os.path.dirname(agent_dispatch.__file__))' 2>/dev/null)" && [[ -n "$pkg_dir" ]]; then
        repo_root="$(cd "$PLUGIN_DIR/../.." && pwd)"
        "$VENV_PYTHON" "$SCRIPT_DIR/stamp_build_info.py" \
            --package-dir "$pkg_dir" --plugin-dir "$PLUGIN_DIR" --git-dir "$repo_root" >/dev/null 2>&1 || true
    fi

    # -- binstub (self-provisioning) -- moved to AFTER the versioned
    # activation + supersession check below (not immediately after the
    # build): a superseded (older, losing) invocation must not republish the
    # shared binstub/resolver surface over whatever a newer, already-active
    # build already published there -- same reasoning as the manifest/
    # verify/PATH/pivot steps this guard already protects.

    # Versioned layout (#581): health-gate the freshly-built slot in isolation,
    # then swap the stable `.venv` symlink onto it. Everything below (manifest,
    # systemd units, binstub) resolves through `.venv` (the link). No-op in legacy
    # mode. Remember the previous active version as the gc keep target.
    fi

    fi
    local prev_version=""
    # `embody` is only ever imported lazily, inside spawn_factories.
    # make_headless_spawn -- so a bare `import agent_dispatch` never touches
    # it, and a slot that is broken ONLY at that import (as in #2863) would
    # otherwise sail through this gate and only fail on the first real
    # spawn attempt, invisibly to `agent-dispatch health`/`daemon-status`.
    # `__main__` is the CLI entry point (argparse wiring, e.g. the
    # `recipes_cli.register_recipes_commands` import) -- a bare `import
    # agent_dispatch` never touches it either, so a slot whose package
    # content got truncated/corrupted in a way that only breaks `__main__`'s
    # own top-level imports (as in #3419: a partially-written source file
    # produced a published payload silently missing a whole function) would
    # otherwise sail through this gate and only surface on the very next
    # `agent-dispatch <anything>` invocation -- including inside the
    # coordinator's own systemd unit, which then crash-loops. Import both
    # explicitly here so each class of defect is caught before a slot is
    # ever activated.
    if [[ "$VERSIONED_RUNTIME" == 1 ]]; then
        prev_version="$(_versioned_current)"
        if ! "$VENV_PYTHON" -I -B -c 'import agent_dispatch, agent_dispatch.embody, agent_dispatch.__main__' 2>/dev/null; then
            _fail "Fresh runtime slot failed its health gate (versions/$SRC_VERSION) -- not activating"
            exit 1
        fi
        if [[ -z "${RETAINED_RUNTIME:-}" ]]; then
            _versioned_mark_complete || exit 1
        fi
        _supervisor_audit runtime-ready import-health-gate "" "" ok
        if [[ "$prepare_only" == 1 ]]; then
            _ok "Prepared runtime: $VENV_DIR (not activated; retention ends when this command exits)"
            return 0
        fi
        # Hold one publication lock across activation and required file writes.
        # Restore the previous selectors/readers if any publication fails;
        # the immutable candidate and its completion evidence remain reusable.
        local _publish_lock_link=""
        _unlock_publish() {
            if [[ -n "$_publish_lock_link" ]]; then
                local owner
                owner="$(readlink "$_publish_lock_link" 2>/dev/null || true)"
                [[ "$owner" != "$$" ]] || rm -f "$_publish_lock_link"
            else
                flock -u 8 2>/dev/null || true
                { exec 8>&-; } 2>/dev/null || true
            fi
        }
        if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
            exec 8>"$INSTALL_DIR/.activate.lock" || return 1
            if ! flock 8; then exec 8>&-; return 1; fi
        else
            _publish_lock_link="$INSTALL_DIR/.activate.lock.pid"
            local owner owner_now
            until ln -s "$$" "$_publish_lock_link" 2>/dev/null; do
                owner="$(readlink "$_publish_lock_link" 2>/dev/null || true)"
                if [[ -z "$owner" ]]; then
                    # The link vanished after the failed `ln -s` (or is not a
                    # symlink): never unlink then -- lock creators are not
                    # serialized by the reap mutex, so an unlink could delete a
                    # live lock taken meanwhile. Just retry.
                    sleep 0.1
                    continue
                fi
                if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
                    sleep 1
                elif ln -s "$$" "$_publish_lock_link.reap" 2>/dev/null; then
                    # Unlink only if the link still holds the owner judged stale above
                    # and that owner is still not live: a dead owner cannot release its
                    # own link and only serialized reapers remove a stale one, so that
                    # value is stable under this mutex. An absent link, or one naming a
                    # different (possibly just-released) holder, is never removed.
                    owner_now="$(readlink "$_publish_lock_link" 2>/dev/null || true)"
                    if [[ -n "$owner_now" && "$owner_now" == "$owner" ]]; then
                        case "$owner_now" in
                            *[!0-9]*) rm -f "$_publish_lock_link" ;;
                            *) kill -0 "$owner_now" 2>/dev/null || rm -f "$_publish_lock_link" ;;
                        esac
                    fi
                    rm -f "$_publish_lock_link.reap"
                elif owner="$(readlink "$_publish_lock_link.reap" 2>/dev/null || true)" &&
                     [[ "$owner" =~ ^[0-9]+$ ]] &&
                     ! kill -0 "$owner" 2>/dev/null; then
                    # Same TOCTOU hazard (and re-verify fix) as the
                    # activation lock's own reap -- see its comment.
                    if [[ "$(readlink "$_publish_lock_link.reap" 2>/dev/null || true)" == "$owner" ]]; then
                        rm -f "$_publish_lock_link.reap" 2>/dev/null || true
                    fi
                else
                    sleep 0.1
                fi
            done
        fi
        local __dispatch_publication_root="$INSTALL_DIR"
        _maintenance_preflight || { _unlock_publish; return 3; }
        _runtime_publication_begin_install || { _unlock_publish; return 1; }
        if _runtime_publication_activate _versioned_activate; then
            :
        else
            local activation_rc=$?
            _runtime_publication_restore || _fail 'Activation publication rollback failed'
            _unlock_publish
            return "$activation_rc"
        fi
        if _activation_superseded_now; then
            # This invocation's own build lost the cross-version activation
            # race -- either caught immediately by _versioned_activate
            # itself, or discovered only now via the LIVE re-check inside
            # _activation_superseded_now (this invocation could have WON its
            # own activation and released the lock, only for a separate,
            # slower-to-build newer version to activate afterward, before
            # reaching this exact point -- see that function's own comment).
            # Everything below (manifest, verify, PATH, pivot, gc) resolves
            # or reports through THIS invocation's own VENV_PYTHON/
            # LINK_PYTHON -- publishing it now would overwrite the newer
            # build's already-correct manifest with this older build's
            # stale one. Stop here; the already-active newer slot remains
            # fully installed and untouched.
            _skip "Build $SRC_VERSION superseded by a newer concurrent build -- skipping remaining publication (manifest, verification, PATH, pivot) for this invocation"
            _runtime_publication_discard || { _unlock_publish; return 1; }
            _unlock_publish
            return 0
        fi
        # Dual-authority re-check, mirroring do_stamp's own guard but for
        # the OPPOSITE direction: _activation_superseded_now above only
        # re-reads current-version, which do_stamp never touches (stamping
        # deliberately defers activation). A newer concurrent stamp can
        # therefore publish a newer stamped-version plus its own
        # binstub/manifest/pivot entirely unnoticed by the check above, and
        # this older install -- having already passed its own activation --
        # would otherwise overwrite that newer launcher surface with its
        # own stale one. Read stamped-version directly (no interpreter
        # needed) UNDER this same lock so this observes the true latest
        # stamp, not a stale snapshot.
        local publish_stamped_version=""
        if [[ -f "$INSTALL_DIR/stamped-version" ]]; then
            publish_stamped_version="$(cat "$INSTALL_DIR/stamped-version" 2>/dev/null || true)"
        fi
        if [[ -n "$publish_stamped_version" ]] && _version_lt "$SRC_VERSION" "$publish_stamped_version" && [[ "$FORCE" -ne 1 ]]; then
            _skip "Not publishing: source $SRC_VERSION is older than already-stamped $publish_stamped_version (a newer stamp published first; --force to override)"
            if ! _runtime_publication_restore; then
                _fail 'Superseded publication rollback failed'
                _unlock_publish
                return 1
            fi
            _unlock_publish
            return 0
        fi
        local publication_rc=0
        _require_actions runtime-activation && deploy_binstub && _write_manifest || publication_rc=$?
        if [[ "$publication_rc" != 0 ]]; then
            _runtime_publication_restore || _fail 'Runtime publication rollback failed'
            _unlock_publish
            return "$publication_rc"
        fi
        _runtime_publication_discard || { _unlock_publish; return 1; }
        # The Picker materializes templates only from its verified active
        # payload roots; this installer does not publish shared pivot data.
        _register_pivot
        _unlock_publish
    else
        # Legacy (non-versioned) mode: no supersession concept, no lock.
        _maintenance_preflight || return $?
        deploy_binstub || return 1
        _write_manifest || return 1
        _register_pivot
    fi

    if "$LINK_PYTHON" -I -B -c 'import agent_dispatch, agent_dispatch.embody, agent_dispatch.__main__' 2>/dev/null; then
        _ok 'Verification: module imports successfully'
    else
        _fail 'Verification: module import failed'
        exit 1
    fi

    # Versioned: prune old slots, keeping current + previous-good + live-pinned.
    if [[ "$VERSIONED_RUNTIME" == 1 && -z "${RETAINED_RUNTIME:-}" &&
          "${PRESERVE_SUPERVISORS:-0}" != 1 ]]; then
        _versioned_gc "$prev_version"
    fi

    case ":$PATH:" in
        *":$LOCAL_BIN:"*) _ok "PATH: $LOCAL_BIN is on PATH" ;;
        *) _step "Add $LOCAL_BIN to your PATH: export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
    esac
}

_write_manifest() {
    if [[ -n "${RETAINED_RUNTIME:-}" ]]; then
        local stage
        _runtime_publication_write_value "$INSTALL_DIR/payload-dir" "$PLUGIN_DIR"$'\n' || return 1
        _runtime_publication_write_value "$INSTALL_DIR/stamped-version" "$SRC_VERSION"$'\n' || return 1
        _runtime_publication_stage "$INSTALL_DIR/deploy-manifest.json" stage || return 1
        "$VENV_PYTHON" -I -B "$SCRIPT_DIR/retained_runtime.py" manifest \
            --root "$INSTALL_DIR" --record "$RETAINED_RUNTIME" > "$stage" || return 1
        _runtime_publication_commit_file "$INSTALL_DIR/deploy-manifest.json" "$stage"
        return $?
    fi
    local manifest_origin="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    local manifest_commit=""
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        local PLUGIN_DIR="$INSTALL_DIR/snapshots/$SRC_VERSION"
        local SCRIPT_DIR="$PLUGIN_DIR/scripts"
    fi
    _assert_source_runtime || return 1
    _git_info() {
        if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            printf '%s unknown false\n' "$manifest_commit"
            return 0
        fi
        local path="$1" commit branch dirty
        commit=$(git -C "$path" rev-parse --short HEAD 2>/dev/null || echo "unknown")
        branch=$(git -C "$path" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
        dirty="false"
        [[ -n "$(git -C "$path" status --porcelain 2>/dev/null)" ]] && dirty="true"
        echo "$commit $branch $dirty"
    }
    local fields="" py
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        py="$(_bootstrap_python)" || return 1
        manifest_commit="$("$py" -I -c 'import json,sys; print(json.loads(sys.argv[1])["runtime_source"]["source_commit"])' "$SOURCE_RUNTIME_IDENTITY")" || return 1
        fields="$("$py" -I -B "$SCRIPT_DIR/versioned_runtime_source.py" \
            --payload "$PLUGIN_DIR" --package-version "$PACKAGE_VERSION" --plugin agent-dispatch \
            --expected-runtime-version "$SRC_VERSION" --format shell-fields)" || return 1
    fi
    write_deploy_manifest "agent-dispatch" "agent-dispatch" "$INSTALL_DIR" \
        "$PLUGIN_DIR" "$VENV_DIR" "$fields" "$manifest_origin" "${PACKAGE_VERSION:-$SRC_VERSION}"
}

# The optional Picker owns activation-aware v3 pointer materialization.
_register_pivot() {
    _ok "Picker owns attributed pivot discovery from active payload templates"
}

# -- Coordinator service (systemd user unit; default-on on deploy machines) --

# True (0) on a WSL guest -- a Linux env hosted by a Windows box. By default a
# WSL guest now installs its OWN coordinator (per-environment ownership) on an
# OS-assigned dynamic port, coexisting with the Windows host's coordinator; the
# fixed-shared-port collision that made #2777/#2818 gate it off is gone under
# dynamic ports. A box that deliberately wants to stay a *client* of the Windows
# coordinator opts in with AGENT_DISPATCH_WSL_WINDOWS_CLIENT=1. A standalone Linux
# host (e.g. Mantis-Counter) is NOT WSL and installs the full coordinator. Detect
# via WSL_DISTRO_NAME or `microsoft` in the kernel osrelease / /proc/version
# (case-insensitive) -- mirrors netinfo.is_wsl().
_is_wsl() {
    [[ -n "${WSL_DISTRO_NAME:-}" ]] && return 0
    local f
    for f in /proc/sys/kernel/osrelease /proc/version; do
        [[ -r "$f" ]] || continue
        if grep -qi microsoft "$f" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

# True (0) when a WSL guest is opted in to remain a *client* of the Windows
# host's coordinator (legacy behavior) instead of running its own. Mirrors
# config.wsl_windows_client().
_wsl_windows_client() {
    case "${AGENT_DISPATCH_WSL_WINDOWS_CLIENT:-0}" in
        1 | true | yes | on | TRUE | YES | ON) return 0 ;;
        *) return 1 ;;
    esac
}

_install_service() {
    _require_actions coordinator-replacement || return $?
    if [[ "$NO_SERVICE" -eq 1 ]]; then
        _skip "Coordinator service skipped (--no-service): this host is a client only"
        return 0
    fi
    if _is_wsl && _wsl_windows_client; then
        # Opt-in only: this WSL guest stays a client of the Windows-owned
        # coordinator. Never install a systemd unit here; remove a stale one so
        # the two don't split-brain.
        if command -v systemctl >/dev/null 2>&1 && [[ -f "$UNIT_DIR/$SYSTEMD_UNIT" ]]; then
            systemctl --user stop "$SYSTEMD_UNIT" 2>/dev/null || true
            systemctl --user disable "$SYSTEMD_UNIT" 2>/dev/null || true
            rm -f "$UNIT_DIR/$SYSTEMD_UNIT" || return $?
            systemctl --user daemon-reload 2>/dev/null || true
            _ok "WSL guest (Windows-client opt-in): removed stale coordinator unit -- the Windows host owns the coordinator"
        else
            _skip "WSL guest (Windows-client opt-in): client-only -- the Windows host owns the coordinator"
        fi
        return 0
    fi
    # A WSL guest without the opt-in installs its OWN coordinator, exactly like a
    # standalone Linux host (dynamic port; coexists with the Windows one).
    if ! command -v systemctl >/dev/null 2>&1; then
        _skip "systemd not available -- run 'agent-dispatch serve' manually if this host hosts a coordinator"
        return 0
    fi
    mkdir -p "$UNIT_DIR" || return $?
    if [[ ! -f "$ENV_FILE" ]]; then
        cat > "$ENV_FILE" << 'ENVEOF' || return $?
# agent-dispatch coordinator service environment (edit + `systemctl --user restart agent-dispatch`)
AGENT_DISPATCH_HOST=127.0.0.1
# AGENT_DISPATCH_PORT=9847  # unset = OS-assigned dynamic port (Stage C), advertised via the rendezvous file; uncomment to pin
# AGENT_DISPATCH_DB=%h/.agent-dispatch/tasks.db   # default; uncomment to override
# AGENT_DISPATCH_TOKEN=                            # set to require bearer auth
# AGENT_DISPATCH_CONTROL_TOKEN=                    # required to manage producer scopes (and to register evaluators)
# AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=            # or fetch it on demand (e.g. a vault CLI) instead of a raw value above
# refuse task creation against an unregistered repo lane; register every real lane first with 'agent-dispatch registrar add-pointer'
# AGENT_DISPATCH_ENFORCE_REGISTERED_REPOS=1
ENVEOF
        _ok "Service env: $ENV_FILE (defaults; edit to expose on the network / add a token)"
    else
        # Migrate the stale old-default port pin (durable-service-transport Stage C):
        # early installs wrote AGENT_DISPATCH_PORT=9847, which defeats the dynamic
        # bind. The coordinator now binds an OS-assigned port and advertises it via
        # the rendezvous file, so drop the old-default pin (discovery-capable clients
        # follow the dynamic port). Leave any operator-chosen custom port untouched.
        if grep -qE '^[[:space:]]*AGENT_DISPATCH_PORT[[:space:]]*=[[:space:]]*9847[[:space:]]*$' "$ENV_FILE"; then
            sed -i -E 's|^[[:space:]]*AGENT_DISPATCH_PORT[[:space:]]*=[[:space:]]*9847[[:space:]]*$|# AGENT_DISPATCH_PORT=9847  # migrated (Stage C): unset = OS-assigned dynamic port advertised via the rendezvous file; uncomment to pin|' "$ENV_FILE" || return $?
            _ok "Service env: migrated stale AGENT_DISPATCH_PORT=9847 pin (Stage C) -> OS-assigned dynamic port"
        else
            _skip "Service env already exists: $ENV_FILE"
        fi
    fi
    cat > "$UNIT_DIR/$SYSTEMD_UNIT" << EOF || return $?
[Unit]
Description=agent-dispatch -- portable agent task-queue coordinator
After=network.target
# Keep persistent failures inside a bounded restart window despite RestartSec.
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
Environment="PATH=$SUPERVISOR_PATH"
Environment=AGENT_DISPATCH_INSTALL_DIR=$INSTALL_DIR
EnvironmentFile=-$ENV_FILE
Environment=PYTHONUTF8=1
ExecStart=/usr/bin/env AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch /bin/bash "$INSTALL_DIR/bin/runtime-gate.sh" serve
Restart=on-failure
RestartSec=5
WorkingDirectory=$INSTALL_DIR

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable "$SYSTEMD_UNIT" 2>/dev/null || true
    # --no-restart: refresh the unit (for next boot) but do NOT restart now -- used
    # after a graceful cutover already stood the new coordinator up beside the old
    # (Thread B). A `systemctl restart` here would spawn a SECOND coordinator.
    if [[ "${1:-}" == "--no-restart" ]]; then
        _ok "Coordinator unit refreshed ($SYSTEMD_UNIT); not restarted -- the graceful cutover already brought the new coordinator up"
        return 0
    fi
    # Clear the start-rate latch before activating a repaired build.
    systemctl --user reset-failed "$SYSTEMD_UNIT" 2>/dev/null || true
    systemctl --user restart "$SYSTEMD_UNIT" 2>/dev/null || true
    if systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
        _ok "Coordinator service installed + started ($SYSTEMD_UNIT)"
    else
        _warn "Coordinator service installed but not active -- check: systemctl --user status agent-dispatch"
    fi
}

# Thread B graceful cutover (parity with install.ps1 Invoke-CoordinatorCutover):
# if a LIVE Thread-B coordinator (one that published the zdd routing table + has a
# /drain seam) is serving, stand the new slot up beside it and flip routing via the
# OS-agnostic `_cutover` seam -- so NO in-flight claim is dropped -- instead of a
# systemctl restart. Returns 0 when the cutover brought the new coordinator up (so
# the caller refreshes the unit with --no-restart); 1 to fall back to the SIGTERM-
# graceful `systemctl restart` (which uvicorn drains, so the invariant still holds).
# A pre-Thread-B coordinator has no routing entry -> returns 1 (fall back). The
# supervisor is a SEPARATE unit -- deliberately left running so it outlives the
# coordinator swap and re-adopts via the durable queue DB + routing table.
_coordinator_cutover() {
    _require_actions coordinator-replacement || return $?
    [[ "$NO_SERVICE" -eq 1 ]] && return 1
    command -v systemctl >/dev/null 2>&1 || return 1
    local py="$VENV_PYTHON"
    [[ -x "$py" ]] || py="$LINK_PYTHON"
    [[ -x "$py" ]] || return 1
    # Only cut over a coordinator that has published the routing table (Thread-B,
    # /drain-capable). read_active_endpoint verifies a live listener too.
    "$py" -c 'import sys; from zdd.routing import read_active_endpoint; from agent_dispatch.config import routing_dir; sys.exit(0 if read_active_endpoint(routing_dir()) else 1)' 2>/dev/null || return 1
    _step 'Graceful cutover: standing the new coordinator up beside the old, then flipping routing...'
    local cutover_ok=0 output cutover_rc=0
    if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 ]]; then
        if output="$("$py" -m agent_dispatch _cutover --json)"; then
            if printf '%s' "$output" | "$py" -c 'import json, sys; result = json.load(sys.stdin); sys.exit(0 if isinstance(result, dict) and result.get("ok") is True else 1)'; then
                cutover_ok=1
            fi
        else
            cutover_rc=$?
        fi
        [[ "$cutover_ok" -eq 1 ]] || _warn "Graceful cutover was not confirmed: $output"
    elif "$py" -m agent_dispatch _cutover >/dev/null 2>&1; then
        cutover_ok=1
    else
        cutover_rc=$?
    fi
    [[ "$cutover_rc" -ne 3 ]] || return 3
    if [[ "$cutover_ok" -eq 1 ]]; then
        _ok 'Coordinator cut over to the new build (no in-flight claim dropped; supervisor/workers re-adopt via the queue DB + routing table)'
        return 0
    fi
    if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -ne 1 ]]; then
        _warn 'Graceful cutover did not complete -- falling back to a SIGTERM-graceful systemctl restart'
    fi
    return 1
}

# -- Embody supervisor service (systemd user unit; label-gated) --------------
#
# The supervisor turns queued, LABELED tasks into host embody autopilots via
# `agent-dispatch supervise --all-repos`. Running with `--all-repos` avoids the
# lane-scoping gotcha (a short `--repo owner/name` form silently filters every
# task out), but that makes the label opt-in the ONLY thing standing between the
# supervisor and embodying *every* queued task -- so each unit is enabled only
# when its own env file declares at least one label. See #2869.

# True (0) when an env file declares a non-empty AGENT_DISPATCH_SUPERVISE_LABELS.
_supervisor_labels_configured() {
    local env_file="${1:-$SUPERVISOR_ENV_FILE}"
    [[ -f "$env_file" ]] || return 1
    local v
    v="$(sed -n 's/^[[:space:]]*AGENT_DISPATCH_SUPERVISE_LABELS[[:space:]]*=//p' \
        "$env_file" | tail -n1)"
    v="${v//\"/}"; v="${v//\'/}"
    v="$(printf '%s' "$v" | tr -d '[:space:],')"
    [[ -n "$v" ]]
}

_supervisor_audit() {
    local action="$1" reason="$2" unit="${3:-}" env_file="${4:-}"
    local outcome="${5:-begin}" rc="${6:-}" py="${VENV_PYTHON:-}"
    [[ -x "$py" ]] || py="$(_resolve_runtime_python 2>/dev/null || true)"
    if [[ ! -x "$py" ]]; then
        _warn "Supervisor lifecycle audit unavailable ($action/$reason); action is not suppressed"
        return 0
    fi
    local enabled=unknown active=unknown main_pid=""
    if [[ -n "$unit" ]] && command -v systemctl >/dev/null 2>&1; then
        enabled="$(systemctl --user is-enabled "$unit" 2>/dev/null || true)"
        active="$(systemctl --user is-active "$unit" 2>/dev/null || true)"
        main_pid="$(systemctl --user show "$unit" -p MainPID --value 2>/dev/null || true)"
    fi
    local args=(--root "$INSTALL_DIR" --action "$action" --reason "$reason"
        --origin installer.sh --verb "$ACTION" --correlation "$SUPERVISOR_AUDIT_CORRELATION"
        --initiator-pid "$$" --parent-pid "$PPID" --outcome "$outcome"
        --version "$SRC_VERSION" --native-enabled "$enabled" --native-active "$active")
    [[ -z "$unit" ]] || args+=(--unit "$unit")
    [[ -z "$env_file" ]] || args+=(--env-file "$env_file")
    [[ -z "$rc" ]] || args+=(--exit-code "$rc")
    [[ ! "$main_pid" =~ ^[0-9]+$ ]] || args+=(--native-main-pid "$main_pid")
    "$py" "$PKG_SRC_DIR/supervisor_lifecycle.py" "${args[@]}" \
        || _warn "Supervisor lifecycle audit unavailable ($action/$reason); action is not suppressed"
}

_supervisor_action() {
    local action="$1" unit="$2" env_file="$3" reason="$4" rc=0
    _supervisor_audit "$action" "$reason" "$unit" "$env_file"
    systemctl --user "$action" "$unit" || rc=$?
    if [[ "$rc" -eq 0 ]]; then
        _supervisor_audit "$action" "$reason" "$unit" "$env_file" ok "$rc"
    else
        SUPERVISOR_RECONCILE_FAILED=1
        _supervisor_audit "$action" "$reason" "$unit" "$env_file" fail "$rc"
        _warn "Supervisor $action failed ($unit, exit $rc)"
    fi
}

# The supervisor MODE: 'serve' runs the single master registrar daemon
# (`supervise serve --legacy-env`, which reconciles declared pools + legacy env
# profiles, each in its own subprocess); anything else (blank/'legacy') runs the
# classic direct `supervise --label...` embody loop. Echoes the resolved mode.
_supervisor_mode() {
    local env_file="${1:-$SUPERVISOR_ENV_FILE}"
    local v=""
    if [[ -f "$env_file" ]]; then
        v="$(sed -n 's/^[[:space:]]*AGENT_DISPATCH_SUPERVISE_MODE[[:space:]]*=//p' \
            "$env_file" | tail -n1)"
        v="${v//\"/}"; v="${v//\'/}"
        v="$(printf '%s' "$v" | tr -d '[:space:]')"
    fi
    [[ "$v" == "serve" ]] && printf 'serve' || printf 'legacy'
}

_supervisor_profile_name_valid() {
    [[ "$1" =~ ^[A-Za-z0-9_-]+$ ]]
}

_supervisor_unit_for_profile() {
    local name="$1"
    printf '%s-%s.service' "$SUPERVISOR_UNIT_BASE" "$name"
}

_supervisor_profile_env_files() {
    [[ -d "$SUPERVISOR_PROFILE_DIR" ]] || return 0
    local env_file name
    for env_file in "$SUPERVISOR_PROFILE_DIR"/*.env; do
        [[ -e "$env_file" ]] || continue
        name="${env_file##*/}"
        name="${name%.env}"
        if _supervisor_profile_name_valid "$name"; then
            printf '%s\n' "$env_file"
        else
            _warn "Skipping unsafe supervisor profile name: $name"
        fi
    done
}

_write_supervisor_default_env() {
    if [[ ! -f "$SUPERVISOR_ENV_FILE" ]]; then
        cat > "$SUPERVISOR_ENV_FILE" << 'ENVEOF' || return $?
# agent-dispatch embody supervisor environment
# (edit + `systemctl --user restart agent-dispatch-supervisor`)
#
# SAFETY: the supervisor turns queued tasks into AUTONOMOUS embody sessions. It
# runs with --all-repos, so it is GATED by an explicit label opt-in: only queued
# tasks carrying one of these labels are embodied. With NO labels set, the
# service is left DISABLED -- a label-less supervisor would embody EVERY queued
# task (handoffs, interactive worktree-pinned tasks, ...), which is unsafe.
#
# Opt-in labels, comma- or space-separated (REQUIRED to enable the service):
AGENT_DISPATCH_SUPERVISE_LABELS=
# Poll interval, seconds (default 30):
AGENT_DISPATCH_SUPERVISE_INTERVAL=30
# Max concurrent in-flight embodies (default 1 = max-one-active):
AGENT_DISPATCH_SUPERVISE_MAX_CONCURRENT=1
# Max failed spawn attempts before a task is dead-lettered (default 3; 0=disable):
AGENT_DISPATCH_SUPERVISE_MAX_ATTEMPTS=3
# Per-label overrides of MAX_ATTEMPTS (space- or comma-separated LABEL=N pairs),
# e.g. "code-review=3 nightly-scan=1" so raising one
# label's bound never revives another label's stale tasks (N=0 = retry forever):
AGENT_DISPATCH_SUPERVISE_LABEL_MAX_ATTEMPTS=
# Default embody backend for this supervisor: 'headless' (default) embodies each
# claimed task as a headless agent-bridge ACP session -- the right body for a
# self-contained, autonomous dispatched task (no mux, no CLI-start-prompt); 'cli'
# makes the lane a CLI-backed autopilot worktree session (attachable). Leave blank
# for the headless default.
AGENT_DISPATCH_SUPERVISE_EMBODY_BACKEND=
# Per-label overrides of the default backend (comma- or space-separated; each must
# also appear in SUPERVISE_LABELS):
#   CLI_LABELS      -- force these labels to a CLI autopilot (the opt-out on a
#                      headless-by-default lane).
#   HEADLESS_LABELS -- force these labels headless (the opt-in when EMBODY_BACKEND=cli).
AGENT_DISPATCH_SUPERVISE_CLI_LABELS=
AGENT_DISPATCH_SUPERVISE_HEADLESS_LABELS=
# agent-bridge agent name used for headless embody bodies (default: task-worker):
AGENT_DISPATCH_SUPERVISE_HEADLESS_AGENT=
# Extra raw flags appended to the invocation (advanced; e.g. fleet mode:
#   --pool host-a,host-b --origin mantis-counter):
AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS=
# Supervisor MODE (migration opt-in; default: the classic direct embody loop):
#   serve -- run the single MASTER registrar daemon (`supervise serve
#            --legacy-env`) instead of the direct loop. The daemon reconciles
#            declared pools (registrar pointers) PLUS this host's legacy profiles
#            (this supervisor.env + supervisors/*.env, read via --legacy-env),
#            each in its own subprocess, and hot-reconciles on change. It is
#            self-gating (only labeled units run), so it needs no label opt-in.
#            In this mode the installer stops creating per-profile units (the
#            daemon runs them) and retires any it previously created.
# Leave blank for the classic per-host direct supervisor.
AGENT_DISPATCH_SUPERVISE_MODE=
# MODE=serve only: explicit machine scope for this host's daemon. Recommended in a
# service context -- CWD-based identity resolution can fail there, and without a
# machine the daemon SKIPS every machine-pinned declaration (the downstream tracker).
# Leave blank to fall back to the host node name at runtime; set to this host's
# alias (e.g. mantis-counter) to pin it explicitly.
AGENT_DISPATCH_SUPERVISE_MACHINE=
ENVEOF
        _ok "Supervisor env: $SUPERVISOR_ENV_FILE (no labels -> inert; configure labels then explicitly enable the native unit)"
    else
        _skip "Supervisor env already exists: $SUPERVISOR_ENV_FILE"
    fi
}

_write_supervisor_launcher() {
    # Launcher reads only process env, so the unit's EnvironmentFile decides
    # which primary/profile config is active. A defense-in-depth guard refuses
    # to run label-less (the install below won't enable it, but a hand-enable
    # must not embody everything).
    cat > "$SUPERVISOR_LAUNCHER" << LAUNCHEOF || return $?
#!/usr/bin/env bash
# agent-dispatch embody supervisor launcher -- GENERATED by install.sh (#2869).
# Do not edit; edit supervisor.env or supervisors/<name>.env instead.
set -euo pipefail
export PYTHONUTF8=1
export AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch
# Guarantee the embody toolchain (agent-worktrees, copilot) is reachable even
# if this launcher is run outside the unit (hand-enable / different invocation):
# ~/.local/bin and ~/.bun/bin are prepended (copilot-extensions#89).
export PATH="\$HOME/.local/bin:\$HOME/.bun/bin:\$PATH"
export AGENT_DISPATCH_INSTALL_DIR="$INSTALL_DIR"

# Native identity comes from the owning unit's argv, not editable env values.
if [[ "\${1:-}" == --systemd-unit ]]; then
    export AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT="\${2:?missing native unit identity}"
    shift 2
else
    unset AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT
fi
export AGENT_DISPATCH_SUPERVISOR_MAIN_PID="\$\$"

labels="\${AGENT_DISPATCH_SUPERVISE_LABELS:-}"
interval="\${AGENT_DISPATCH_SUPERVISE_INTERVAL:-30}"
max_concurrent="\${AGENT_DISPATCH_SUPERVISE_MAX_CONCURRENT:-1}"
max_attempts="\${AGENT_DISPATCH_SUPERVISE_MAX_ATTEMPTS:-3}"
label_max_attempts="\${AGENT_DISPATCH_SUPERVISE_LABEL_MAX_ATTEMPTS:-}"
embody_backend="\${AGENT_DISPATCH_SUPERVISE_EMBODY_BACKEND:-}"
cli_labels="\${AGENT_DISPATCH_SUPERVISE_CLI_LABELS:-}"
headless_labels="\${AGENT_DISPATCH_SUPERVISE_HEADLESS_LABELS:-}"
headless_agent="\${AGENT_DISPATCH_SUPERVISE_HEADLESS_AGENT:-}"
extra="\${AGENT_DISPATCH_SUPERVISE_EXTRA_ARGS:-}"

# MODE=serve (opt-in): run the single MASTER registrar daemon instead of the
# classic direct embody loop. The daemon reconciles declared pools (discovered
# pointers) + this host's legacy env profiles (--legacy-env: supervisor.env +
# supervisors/*.env), each in its own subprocess. It is self-gating -- only
# labeled declarations/profiles run -- so, unlike the direct loop below, it needs
# no label opt-in to be safe.
mode="\${AGENT_DISPATCH_SUPERVISE_MODE:-}"
if [[ "\$mode" == "serve" ]]; then
    serve_args=(supervise serve --legacy-env --interval "\$interval")
    # Explicit machine scope (recommended for a service context, where CWD-based
    # identity resolution can fail and leave the daemon unable to scope
    # machine-pinned declarations -- the downstream tracker). Falls back to the host
    # node name at runtime when unset.
    smachine="\${AGENT_DISPATCH_SUPERVISE_MACHINE:-}"
    [[ -n "\$smachine" ]] && serve_args+=(--machine "\$smachine")
    # shellcheck disable=SC2206
    [[ -n "\$extra" ]] && serve_args+=(\$extra)
    exec bash "$INSTALL_DIR/bin/runtime-gate.sh" "\${serve_args[@]}"
fi

args=(supervise --all-repos --interval "\$interval" \\
      --max-concurrent "\$max_concurrent" --max-attempts "\$max_attempts")

labels="\${labels//,/ }"
have_label=0
for l in \$labels; do
    [[ -n "\$l" ]] || continue
    args+=(--label "\$l")
    have_label=1
done
if [[ "\$have_label" -eq 0 ]]; then
    echo "agent-dispatch-supervisor: refusing to run with no opt-in label." >&2
    echo "  A label-less supervisor would embody EVERY queued task." >&2
    echo "  Set AGENT_DISPATCH_SUPERVISE_LABELS in \${AGENT_DISPATCH_SUPERVISOR_ENV_FILE:-the unit EnvironmentFile}." >&2
    exit 78  # EX_CONFIG
fi

# Per-label max-attempts overrides (LABEL=N pairs, comma- or space-separated).
label_max_attempts="\${label_max_attempts//,/ }"
for lm in \$label_max_attempts; do
    [[ -n "\$lm" ]] || continue
    args+=(--label-max-attempts "\$lm")
done

# Default embody backend: headless (the default) unless EMBODY_BACKEND=cli.
[[ -n "\$embody_backend" ]] && args+=(--embody-backend "\$embody_backend")

# Per-label backend overrides. --cli-label opts a label OUT to a CLI autopilot on a
# headless-by-default lane; --headless-label forces a label headless (for a
# --embody-backend cli lane). Each must also be watched (in SUPERVISE_LABELS).
cli_labels="\${cli_labels//,/ }"
for cl in \$cli_labels; do
    [[ -n "\$cl" ]] || continue
    args+=(--cli-label "\$cl")
done
headless_labels="\${headless_labels//,/ }"
for hl in \$headless_labels; do
    [[ -n "\$hl" ]] || continue
    args+=(--headless-label "\$hl")
done
[[ -n "\$headless_agent" ]] && args+=(--headless-agent "\$headless_agent")

# shellcheck disable=SC2206
[[ -n "\$extra" ]] && args+=(\$extra)

exec bash "$INSTALL_DIR/bin/runtime-gate.sh" "\${args[@]}"
LAUNCHEOF
    chmod +x "$SUPERVISOR_LAUNCHER" || return $?
}

_remove_supervisor_unit() {
    local unit="${1:-$SUPERVISOR_UNIT}"
    local reason="${2:-lifecycle-$ACTION}" env_file
    env_file="$(_supervisor_env_for_unit "$unit")"
    if [[ "$NO_SUPERVISOR" -eq 1 ]]; then reason=explicit-no-supervisor
    elif [[ "$NO_SERVICE" -eq 1 ]]; then reason=explicit-client-only
    fi
    if command -v systemctl >/dev/null 2>&1 && [[ -f "$UNIT_DIR/$unit" ]]; then
        _supervisor_action stop "$unit" "$env_file" "$reason"
        _supervisor_action disable "$unit" "$env_file" "$reason"
        rm -f "$UNIT_DIR/$unit" || return $?
        systemctl --user daemon-reload 2>/dev/null || true
    elif [[ -f "$UNIT_DIR/$unit" ]]; then
        rm -f "$UNIT_DIR/$unit" || return $?
    fi
}

_remove_all_supervisor_units() {
    _remove_supervisor_unit "$SUPERVISOR_UNIT" || return $?
    local unit_path unit
    if [[ -d "$UNIT_DIR" ]]; then
        for unit_path in "$UNIT_DIR"/"$SUPERVISOR_UNIT_BASE"-*.service; do
            [[ -e "$unit_path" ]] || continue
            unit="${unit_path##*/}"
            _remove_supervisor_unit "$unit" || return $?
        done
    fi
    rm -f "$SUPERVISOR_LAUNCHER" || return $?
}

_install_supervisor_unit() {
    local unit="$1"
    local env_file="$2"
    local label="$3"
    local prior_enabled=absent
    local prior_unit_present=0
    [[ ! -f "$UNIT_DIR/$unit" ]] || prior_unit_present=1
    prior_enabled="$(systemctl --user is-enabled "$unit" 2>/dev/null || true)"
    [[ -n "$prior_enabled" ]] || prior_enabled=absent
    if [[ "$prior_enabled" == masked ]]; then
        _supervisor_audit selection prior-native-masked "$unit" "$env_file" skipped
        _skip "$label remains $prior_enabled; explicitly unmask, re-run the installer/update to restore the unit, then enable it"
        return 0
    fi

    cat > "$UNIT_DIR/$unit" << EOF || return $?
[Unit]
Description=agent-dispatch -- embody spawn supervisor (labeled queued tasks -> host embody autopilots)
# Keep After= for boot ordering without Wants=, so restarting the supervisor
# after a graceful ZDD coordinator cutover does not pull in $SYSTEMD_UNIT and
# collide with the already-live coordinator (CoordinatorAlreadyLiveError).
After=network.target $SYSTEMD_UNIT
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
Environment=PATH=$SUPERVISOR_PATH
Environment=AGENT_DISPATCH_INSTALL_DIR=$INSTALL_DIR
Environment=AGENT_DISPATCH_SUPERVISOR_ENV_FILE=$env_file
EnvironmentFile=-$env_file
Environment=PYTHONUTF8=1
ExecStart=$SUPERVISOR_LAUNCHER --systemd-unit $unit
Restart=on-failure
RestartSec=10
WorkingDirectory=$INSTALL_DIR

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload 2>/dev/null || true

    if [[ "$prior_enabled" == masked-runtime ]]; then
        _supervisor_audit selection prior-native-masked "$unit" "$env_file" skipped
        _skip "$label definition refreshed; runtime mask remains in place"
        return 0
    fi
    local mode; mode="$(_supervisor_mode "$env_file")"
    if [[ "$mode" == "serve" ]] || _supervisor_labels_configured "$env_file"; then
        if [[ "$prior_enabled" == disabled && "$prior_unit_present" -eq 1 ]]; then
            _supervisor_audit selection prior-native-disabled "$unit" "$env_file" skipped
            _skip "$label remains $prior_enabled; explicit native enablement is required"
            return 0
        fi
        _supervisor_action enable "$unit" "$env_file" configured-opt-in
        _supervisor_action reset-failed "$unit" "$env_file" configured-opt-in
        _supervisor_action restart "$unit" "$env_file" configured-opt-in
        if systemctl --user is-active "$unit" &>/dev/null; then
            if [[ "$mode" == "serve" ]]; then
                _ok "$label installed + started ($unit -- MODE=serve: master registrar daemon)"
            else
                _ok "$label installed + started ($unit)"
            fi
        else
            SUPERVISOR_RECONCILE_FAILED=1
            _warn "$label installed but not active -- check: systemctl --user status $unit"
        fi
    else
        _supervisor_action stop "$unit" "$env_file" installer-inert
        _supervisor_action disable "$unit" "$env_file" installer-inert
        _ok "$label installed (INERT: no opt-in label). To enable: set"
        _step "AGENT_DISPATCH_SUPERVISE_LABELS in $env_file, then explicitly enable the native unit:"
        _step "systemctl --user enable --now $unit"
    fi
}

_install_supervisor_profiles() {
    local env_file name unit
    mkdir -p "$SUPERVISOR_PROFILE_DIR" || return $?
    while IFS= read -r env_file; do
        [[ -n "$env_file" ]] || continue
        name="${env_file##*/}"
        name="${name%.env}"
        unit="$(_supervisor_unit_for_profile "$name")"
        _install_supervisor_unit "$unit" "$env_file" "Embody supervisor profile '$name'" || return $?
    done < <(_supervisor_profile_env_files)
}

_reconcile_supervisor_profiles() {
    local unit_path unit name env_file
    [[ -d "$UNIT_DIR" ]] || return 0
    for unit_path in "$UNIT_DIR"/"$SUPERVISOR_UNIT_BASE"-*.service; do
        [[ -e "$unit_path" ]] || continue
        unit="${unit_path##*/}"
        name="${unit#"$SUPERVISOR_UNIT_BASE"-}"
        name="${name%.service}"
        env_file="$SUPERVISOR_PROFILE_DIR/$name.env"
        if ! _supervisor_profile_name_valid "$name" || [[ ! -f "$env_file" ]]; then
            _remove_supervisor_unit "$unit" orphan-profile || return $?
            _ok "Removed orphan supervisor profile unit: $unit"
        fi
    done
}

# MODE=serve: the master daemon runs each legacy profile itself (--legacy-env), so
# every per-profile unit (agent-dispatch-supervisor-<name>.service) is redundant.
# Retire them all; their .env files stay in place for the daemon to read. The glob
# requires a char after the dash, so the primary unit (agent-dispatch-supervisor
# .service) is never matched.
_retire_supervisor_profile_units() {
    local unit_path unit
    [[ -d "$UNIT_DIR" ]] || return 0
    for unit_path in "$UNIT_DIR"/"$SUPERVISOR_UNIT_BASE"-*.service; do
        [[ -e "$unit_path" ]] || continue
        unit="${unit_path##*/}"
        _remove_supervisor_unit "$unit" master-profile-migration || return $?
        _ok "Retired per-profile unit (MODE=serve; the daemon runs it): $unit"
    done
}

_supervisor_env_for_unit() {
    if [[ "$1" == "$SUPERVISOR_UNIT" ]]; then
        printf '%s' "$SUPERVISOR_ENV_FILE"
    else
        local profile="${1#"$SUPERVISOR_UNIT_BASE"-}"
        printf '%s/%s.env' "$SUPERVISOR_PROFILE_DIR" "${profile%.service}"
    fi
}

_start_supervisor_unit_if_enabled() {
    local unit="$1"
    local label="$2"
    if [[ -f "$UNIT_DIR/$unit" ]] && systemctl --user is-enabled "$unit" &>/dev/null; then
        _supervisor_action start "$unit" "$(_supervisor_env_for_unit "$unit")" lifecycle-start
        systemctl --user is-active "$unit" &>/dev/null \
            && _ok "$label started" \
            || _warn "$label did not start -- check: systemctl --user status $unit"
    fi
}

_stop_supervisor_unit_if_active() {
    local unit="$1"
    local label="$2"
    if [[ -f "$UNIT_DIR/$unit" ]] && systemctl --user is-active "$unit" &>/dev/null; then
        _supervisor_action stop "$unit" "$(_supervisor_env_for_unit "$unit")" lifecycle-stop
        _ok "$label stopped"
    fi
}

_status_supervisor_unit() {
    local unit="$1"
    local env_file="$2"
    local label="$3"
    if command -v systemctl >/dev/null 2>&1 && [[ -f "$UNIT_DIR/$unit" ]]; then
        local sstate senabled
        sstate=$(systemctl --user is-active "$unit" 2>/dev/null || echo inactive)
        senabled=$(systemctl --user is-enabled "$unit" 2>/dev/null || echo disabled)
        if _supervisor_labels_configured "$env_file"; then
            _ok "$label: $unit $sstate ($senabled)"
        else
            _ok "$label: $unit $sstate ($senabled -- INERT: no opt-in label set)"
        fi
    else
        _skip "No $label unit: $unit"
    fi
}

_for_each_present_supervisor_unit() {
    local callback="$1"
    local env_file name unit label
    "$callback" "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" "Embody supervisor"
    while IFS= read -r env_file; do
        [[ -n "$env_file" ]] || continue
        name="${env_file##*/}"
        name="${name%.env}"
        unit="$(_supervisor_unit_for_profile "$name")"
        label="Embody supervisor profile '$name'"
        "$callback" "$unit" "$env_file" "$label"
    done < <(_supervisor_profile_env_files)
}

_start_supervisor_callback() {
    _start_supervisor_unit_if_enabled "$1" "$3"
}

_stop_supervisor_callback() {
    _stop_supervisor_unit_if_active "$1" "$3"
}

_status_supervisor_callback() {
    _status_supervisor_unit "$1" "$2" "$3"
}

_install_supervisor_service() {
    _require_actions supervisor-reconcile || return $?
    SUPERVISOR_RECONCILE_FAILED=0
    if [[ "$NO_SUPERVISOR" -eq 1 ]]; then
        _supervisor_audit selection explicit-no-supervisor "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" skipped
        _remove_all_supervisor_units || return $?
        _skip "Embody supervisor skipped (--no-supervisor)"
        return 0
    fi
    # The supervisor spawns embody autopilots on THIS host. Install it wherever we
    # install the full coordinator -- a standalone Linux host AND (by default) a
    # WSL guest, which now owns its own per-environment coordinator. Skip only a
    # true client-only host (--no-service) or a WSL guest opted into Windows-client
    # mode. Remove a stale unit if this host became client-only.
    if [[ "$NO_SERVICE" -eq 1 ]] || { _is_wsl && _wsl_windows_client; }; then
        _supervisor_audit selection client-only-policy "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" skipped
        _remove_all_supervisor_units || return $?
        _skip "Embody supervisor skipped (client-only / Windows-client WSL host)"
        return 0
    fi
    if ! command -v systemctl >/dev/null 2>&1; then
        _skip "systemd not available -- run 'agent-dispatch supervise --all-repos --label <L>' manually"
        return 0
    fi
    mkdir -p "$UNIT_DIR" "$SUPERVISOR_PROFILE_DIR" || return $?

    _write_supervisor_default_env || return $?
    _write_supervisor_launcher || return $?
    _supervisor_audit service-reconcile configured-supervisor-pass "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE"
    _install_supervisor_unit "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" "Embody supervisor" || return $?
    if [[ "$(_supervisor_mode "$SUPERVISOR_ENV_FILE")" == "serve" ]]; then
        # MODE=serve: the master daemon runs the legacy profiles itself (via
        # --legacy-env), so the per-profile units are redundant and would
        # double-run -- retire them (their .env files stay; the daemon reads them).
        if systemctl --user is-enabled "$SUPERVISOR_UNIT" &>/dev/null \
            && systemctl --user is-active "$SUPERVISOR_UNIT" &>/dev/null; then
            _retire_supervisor_profile_units || return $?
        else
            _supervisor_audit selection master-not-active "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" skipped
            _warn "Master supervisor is not enabled and active; preserving per-profile units"
        fi
    else
        _install_supervisor_profiles || return $?
        _reconcile_supervisor_profiles || return $?
    fi
    local outcome=ok
    [[ "$SUPERVISOR_RECONCILE_FAILED" -eq 0 ]] || outcome=fail
    _supervisor_audit service-reconcile sequence-complete "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" "$outcome"
}

# -- Actions ----------------------------------------------------------------
# Cheap 'stamp': splat the binstub + payload marker, defer the venv build to first
# use (fits a sessionStart hook's grace window). No venv, no uv.
do_stamp() {
    _runtime_admission_preflight || return 1
    _maintenance_preflight stamp || return $?
    _step 'agent-dispatch stamp; runtime deferred to first use'
    mkdir -p "$INSTALL_DIR" "$LOCAL_BIN" || return 1
    # Serialized under the SAME global activation lock _versioned_activate/
    # _ensure_runtime's own post-supersession-check deploy_binstub use: this
    # fast path's deploy_binstub call still writes the identical shared
    # binstub/resolver surface a concurrent real install/update's own
    # (correctly version-ordered) deploy_binstub call writes -- without this
    # lock the two writes could interleave with no defined winner at all.
    local _stamp_lock_link=""
    _unlock_stamp_binstub() {
        if [[ -n "$_stamp_lock_link" ]]; then
            local owner
            owner="$(readlink "$_stamp_lock_link" 2>/dev/null || true)"
            [[ "$owner" != "$$" ]] || rm -f "$_stamp_lock_link"
        else
            flock -u 8 2>/dev/null || true
            { exec 8>&-; } 2>/dev/null || true
        fi
    }
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
        exec 8>"$INSTALL_DIR/.activate.lock" || return 1
        if ! flock 8; then exec 8>&-; return 1; fi
    else
        _stamp_lock_link="$INSTALL_DIR/.activate.lock.pid"
        local owner owner_now
        until ln -s "$$" "$_stamp_lock_link" 2>/dev/null; do
            owner="$(readlink "$_stamp_lock_link" 2>/dev/null || true)"
            if [[ -z "$owner" ]]; then
                # The link vanished after the failed `ln -s` (or is not a
                # symlink): never unlink then -- lock creators are not
                # serialized by the reap mutex, so an unlink could delete a
                # live lock taken meanwhile. Just retry.
                sleep 0.1
                continue
            fi
            if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
                sleep 1
            elif ln -s "$$" "$_stamp_lock_link.reap" 2>/dev/null; then
                # Unlink only if the link still holds the owner judged stale above
                # and that owner is still not live: a dead owner cannot release its
                # own link and only serialized reapers remove a stale one, so that
                # value is stable under this mutex. An absent link, or one naming a
                # different (possibly just-released) holder, is never removed.
                owner_now="$(readlink "$_stamp_lock_link" 2>/dev/null || true)"
                if [[ -n "$owner_now" && "$owner_now" == "$owner" ]]; then
                    case "$owner_now" in
                        *[!0-9]*) rm -f "$_stamp_lock_link" ;;
                        *) kill -0 "$owner_now" 2>/dev/null || rm -f "$_stamp_lock_link" ;;
                    esac
                fi
                rm -f "$_stamp_lock_link.reap"
            elif owner="$(readlink "$_stamp_lock_link.reap" 2>/dev/null || true)" &&
                 [[ "$owner" =~ ^[0-9]+$ ]] &&
                 ! kill -0 "$owner" 2>/dev/null; then
                # Same TOCTOU hazard (and re-verify fix) as the activation
                # lock's own reap -- see its comment.
                if [[ "$(readlink "$_stamp_lock_link.reap" 2>/dev/null || true)" == "$owner" ]]; then
                    rm -f "$_stamp_lock_link.reap" 2>/dev/null || true
                fi
            else
                sleep 0.1
            fi
        done
    fi
    # Version-ordering guard, UNDER this same lock (parity with install.ps1's
    # Invoke-Stamp): unlike that PowerShell path, this fast stamp previously
    # recorded and compared NO version at all, so a delayed stamp from an
    # older payload could acquire this lock after a newer install/update (or
    # a newer stamp) had already published and silently overwrite the shared
    # resolver/binstub surface. Check BOTH authorities a real install/update
    # or a prior stamp could have advanced -- the live active version and
    # this dedicated stamped-version marker -- mirroring _downgrade_guard's
    # own --force/AGENT_DISPATCH_ALLOW_DOWNGRADE override for a deliberate
    # rollback.
    local stamped_version_marker="$INSTALL_DIR/stamped-version"
    local current_stamped=""
    [[ -f "$stamped_version_marker" ]] && current_stamped="$(cat "$stamped_version_marker" 2>/dev/null || true)"
    # Read `current-version` DIRECTLY as a plain marker file rather than via
    # _versioned_current: that helper resolves an interpreter from
    # $LINK_DIR/bin/python or $VENV_DIR/bin/python, both of which name THIS
    # invocation's OWN source-version slot -- a `stamp` deliberately defers
    # provisioning that slot (that's the whole point of the fast path), so
    # it may not exist at all, and _versioned_current would silently return
    # empty even when a newer direct install HAS published current-version,
    # defeating this exact guard for the realistic stamp scenario it exists
    # to protect. The marker is a plain atomically-written text file
    # (versioned_runtime.py's own CURRENT_VERSION_FILE) -- reading it needs
    # no interpreter at all.
    local current_version_marker="$INSTALL_DIR/current-version"
    local current_active=""
    [[ -f "$current_version_marker" ]] && current_active="$(cat "$current_version_marker" 2>/dev/null || true)"
    if [[ -n "$current_active" ]] && _version_lt "$SRC_VERSION" "$current_active" && [[ "$FORCE" -ne 1 ]]; then
        _skip "Not publishing: source $SRC_VERSION is older than already-active $current_active (a newer install/update activated first; --force to override)"
        _unlock_stamp_binstub
        return 0
    fi
    if [[ -n "$current_stamped" ]] && _version_lt "$SRC_VERSION" "$current_stamped" && [[ "$FORCE" -ne 1 ]]; then
        _skip "Not publishing: source $SRC_VERSION is older than already-stamped $current_stamped (a newer stamp arrived first; --force to override)"
        _unlock_stamp_binstub
        return 0
    fi
    if ! _assert_source_runtime; then _unlock_stamp_binstub; return 1; fi
    local payload="${COPILOT_PLUGIN_STAGED_FROM:-$PLUGIN_DIR}"
    if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
        payload="$(_source_snapshot)" || { _unlock_stamp_binstub; return 1; }
    fi
    _require_actions runtime-activation || { _unlock_stamp_binstub; return 3; }
    _runtime_publication_begin_install || { _unlock_stamp_binstub; return 1; }
    if ! {
        if [[ -n "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _publish_source_redirects "$payload"
        else
            _runtime_publication_write_value "$INSTALL_DIR/payload-dir" "$payload"$'\n'
        fi
    } || ! deploy_binstub || ! {
        if [[ -z "${SOURCE_RUNTIME_IDENTITY:-}" ]]; then
            _runtime_publication_write_value "$stamped_version_marker" "$SRC_VERSION"
        fi
    }; then
        _runtime_publication_restore || _fail 'Stamp publication rollback failed'
        _unlock_stamp_binstub
        return 1
    fi
    _runtime_publication_discard || { _unlock_stamp_binstub; return 1; }
    _unlock_stamp_binstub
    _ok "Stamped: binstub on PATH; runtime provisions on first use."
}

do_install() {
    _runtime_admission_preflight || return 1
    _maintenance_preflight install || return $?
    _step 'agent-dispatch install'
    _ensure_runtime || return $?
    if _activation_superseded_now; then
        # A concurrent, newer install already activated -- either caught at
        # _ensure_runtime's own return, or only now via the LIVE re-check
        # (see _activation_superseded_now's own comment: this invocation
        # could have WON its own activation and only been overtaken
        # afterward). _install_service/_install_supervisor_service are
        # themselves version-agnostic (they write generic, marker-resolving
        # systemd units), but running them from this invocation's own
        # (older, losing) build is still unnecessary -- nothing left to do.
        _skip 'agent-dispatch install (superseded by a newer concurrent build)'
        return 0
    fi
    _install_service || return $?
    _install_supervisor_service || return $?
    _supervisor_audit installer-reconcile invocation-returned "" "" ok
    _ok 'agent-dispatch install'
    echo '  Coordinator: systemctl --user status agent-dispatch'
    echo '  Supervisor:  systemctl --user status agent-dispatch-supervisor'
}

do_update() {
    _runtime_admission_preflight || return 1
    _maintenance_preflight update || return $?
    _step 'agent-dispatch update'
    # Mark the live-service update lifecycle as in-progress (ce#5066) so a
    # local liveness watchdog never force-restarts a daemon that is
    # legitimately, briefly mid-cutover. The EXIT trap covers every path
    # below uniformly, including an unhandled error under `set -euo pipefail`.
    _write_update_marker
    trap '_lifecycle_finish "$?"; _clear_update_marker' EXIT
    _downgrade_guard
    _ensure_runtime || return $?
    if _activation_superseded_now; then
        # This invocation's own build lost the cross-version activation race
        # -- either caught immediately inside _ensure_runtime, or only
        # discovered HERE via the LIVE re-check (this invocation could have
        # WON its own activation and released the lock, only for a newer
        # version to activate before reaching this exact point -- see
        # _activation_superseded_now's own comment for why a one-time
        # snapshot right after activation is not sufficient).
        # _coordinator_cutover below spawns the new coordinator from THIS
        # invocation's own VENV_PYTHON/LINK_PYTHON -- proceeding would cut
        # the ALREADY-newer, already-active coordinator OVER to this
        # invocation's older build, a silent rollback. Nothing to update:
        # the newer build's own update already did (or will do) the real
        # cutover.
        _skip 'Update superseded by a newer concurrent build that already activated -- skipping coordinator cutover/unit refresh for this invocation'
        return 0
    fi
    # Thread B (parity with install.ps1): a version update must never kill an
    # in-flight claim. _ensure_runtime built + activated the new slot WITHOUT
    # stopping the daemon; now, if a live Thread-B coordinator is serving, cut it
    # over gracefully (new slot beside old -> flip routing -> drain between claims
    # -> retire) and refresh the unit WITHOUT restarting. Otherwise fall back to
    # _install_service's SIGTERM-graceful `systemctl restart` (uvicorn drains
    # in-flight requests, so the invariant holds either way). The supervisor is a
    # SEPARATE unit -- never stopped here; it outlives the swap + re-adopts.
    #
    # Hold the SAME global (version-independent) lock _versioned_activate
    # itself uses to publish current-version, across BOTH the live re-check
    # AND the entire cutover call below -- not just the re-check alone. A
    # re-check immediately before calling _coordinator_cutover still leaves
    # a gap: this invocation's own cutover subprocess has its own internal
    # cross-version cutover lease, and a NEWER invocation could activate and
    # complete its ENTIRE cutover while this (older) invocation is merely
    # queued waiting on that internal lease -- once it finally acquires it,
    # it would route the coordinator back to this invocation's own stale
    # build. Holding this lock across the whole span means a newer
    # invocation's own _versioned_activate call (which needs this identical
    # lock) cannot even START publishing its activation until this
    # invocation's cutover attempt has fully finished and released it --
    # closing the window rather than merely narrowing it.
    local _cutover_lock_link=""
    _unlock_cutover() {
        if [[ -n "$_cutover_lock_link" ]]; then
            local owner
            owner="$(readlink "$_cutover_lock_link" 2>/dev/null || true)"
            [[ "$owner" != "$$" ]] || rm -f "$_cutover_lock_link"
        else
            flock -u 8 2>/dev/null || true
            { exec 8>&-; } 2>/dev/null || true
        fi
    }
    if command -v flock >/dev/null 2>&1 && [[ "${COPILOT_EXT_NO_FLOCK:-}" != 1 ]]; then
        exec 8>"$INSTALL_DIR/.activate.lock"
        flock 8
    else
        _cutover_lock_link="$INSTALL_DIR/.activate.lock.pid"
        local owner owner_now
        until ln -s "$$" "$_cutover_lock_link" 2>/dev/null; do
            owner="$(readlink "$_cutover_lock_link" 2>/dev/null || true)"
            if [[ -z "$owner" ]]; then
                # The link vanished after the failed `ln -s` (or is not a
                # symlink): never unlink then -- lock creators are not
                # serialized by the reap mutex, so an unlink could delete a
                # live lock taken meanwhile. Just retry.
                sleep 0.1
                continue
            fi
            if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null; then
                sleep 1
            elif ln -s "$$" "$_cutover_lock_link.reap" 2>/dev/null; then
                # Unlink only if the link still holds the owner judged stale above
                # and that owner is still not live: a dead owner cannot release its
                # own link and only serialized reapers remove a stale one, so that
                # value is stable under this mutex. An absent link, or one naming a
                # different (possibly just-released) holder, is never removed.
                owner_now="$(readlink "$_cutover_lock_link" 2>/dev/null || true)"
                if [[ -n "$owner_now" && "$owner_now" == "$owner" ]]; then
                    case "$owner_now" in
                        *[!0-9]*) rm -f "$_cutover_lock_link" ;;
                        *) kill -0 "$owner_now" 2>/dev/null || rm -f "$_cutover_lock_link" ;;
                    esac
                fi
                rm -f "$_cutover_lock_link.reap"
            elif owner="$(readlink "$_cutover_lock_link.reap" 2>/dev/null || true)" &&
                 [[ "$owner" =~ ^[0-9]+$ ]] &&
                 ! kill -0 "$owner" 2>/dev/null; then
                # Same TOCTOU hazard (and re-verify fix) as the activation
                # lock's own reap -- see its comment.
                if [[ "$(readlink "$_cutover_lock_link.reap" 2>/dev/null || true)" == "$owner" ]]; then
                    rm -f "$_cutover_lock_link.reap" 2>/dev/null || true
                fi
            else
                sleep 0.1
            fi
        done
    fi
    if _activation_superseded_now; then
        _skip 'Update superseded by a newer concurrent build that already activated -- skipping coordinator cutover/unit refresh for this invocation'
        _unlock_cutover
        return 0
    fi
    # _unlock_cutover is deliberately deferred until AFTER _install_service
    # has fully run (not released right after _coordinator_cutover itself):
    # releasing it earlier still leaves a race -- a newer invocation could
    # activate and complete ITS OWN cutover in the gap before this
    # invocation reaches _install_service, whose existing-unit path does a
    # `systemctl restart` using THIS invocation's own stale $VENV_PYTHON,
    # rolling the coordinator back or starting a second instance. A newer
    # invocation's own _versioned_activate call (needing this identical
    # lock) cannot even start publishing until this invocation's ENTIRE
    # cutover/fallback action -- cutover attempt AND the unit reconciliation
    # that completes it -- has fully finished and released it.
    local native_reconcile_rc=0
    if _coordinator_cutover; then
        _supervisor_audit coordinator-cutover coordinator-cutover-returned "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" ok
        _install_service --no-restart || native_reconcile_rc=$?
    else
        local cutover_rc=$?
        if [[ "$cutover_rc" -eq 3 ]]; then
            _fail 'Coordinator replacement inhibited after runtime publication; no restart fallback or supervisor reconciliation attempted.'
            _unlock_cutover
            return 3
        fi
        if [[ "${REQUIRE_GRACEFUL_CUTOVER:-0}" -eq 1 ]]; then
            _fail 'Required graceful cutover was not confirmed; runtime selection may already have changed. No restart or supervisor reconciliation attempted.'
            _unlock_cutover
            return 1
        fi
        _install_service || native_reconcile_rc=$?
    fi
    if [[ "$native_reconcile_rc" == 0 && "${PRESERVE_SUPERVISORS:-0}" != 1 ]]; then
        _install_supervisor_service || native_reconcile_rc=$?
    elif [[ "$native_reconcile_rc" == 0 ]]; then
        _skip 'Supervisor reconciliation and runtime collection explicitly preserved'
    fi
    _unlock_cutover
    if [[ "$native_reconcile_rc" != 0 ]]; then
        _fail 'Native reconciliation did not complete; runtime or coordinator effects may already have committed. No further maintenance attempted.'
        return "$native_reconcile_rc"
    fi
    _supervisor_audit installer-reconcile invocation-returned "" "" ok
    _ok 'agent-dispatch update'
}

do_start() {
    # Mark the live-service start lifecycle as in-progress (ce#5066) --
    # unlike agent-bridge's do_start, this one has no "already healthy,
    # nothing to do" early return, so the marker covers the whole function.
    _write_update_marker
    trap '_lifecycle_finish "$?"; _clear_update_marker' EXIT

    if command -v systemctl >/dev/null 2>&1 && [[ -f "$UNIT_DIR/$SYSTEMD_UNIT" ]]; then
        systemctl --user start "$SYSTEMD_UNIT"
        if systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
            _ok "Coordinator started"
            _for_each_present_supervisor_unit _start_supervisor_callback
            return 0
        fi
        _warn "systemd start did not activate the unit -- falling back to a direct start"
    elif command -v systemctl >/dev/null 2>&1; then
        _warn "No service unit installed -- falling back to a direct start"
    else
        _warn "systemd not available -- falling back to a direct start"
    fi

    # Direct-start fallback (systemd unavailable, unit missing, or activation
    # failed): user-mode ensure must be sufficient to start the daemon on its
    # own -- scheduled activation (the systemd unit above) is only a login-time
    # convenience layered on top, never a prerequisite (service-lifecycle-
    # supervision's rule 7; #2524). Reuses the CLI's own tier-1 lazy-autostart
    # path via the internal `_ensure-coordinator` entrypoint -- the exact same
    # code path every ordinary client command already triggers -- rather than
    # re-implementing a detached spawn here (parity with agent-bridge's
    # `do_start`, which has the equivalent direct-launch fallback).
    local rt_py
    rt_py="$(_resolve_runtime_python)" || { _fail "agent-dispatch not installed. Run: $0 install"; exit 1; }
    if "$rt_py" -m agent_dispatch _ensure-coordinator >/dev/null 2>&1; then
        _ok "Coordinator started (direct)"
    else
        _fail "Failed to start coordinator directly"
        exit 1
    fi
    _for_each_present_supervisor_unit _start_supervisor_callback
}


do_stop() {
    _for_each_present_supervisor_unit _stop_supervisor_callback
    if command -v systemctl >/dev/null 2>&1 && systemctl --user is-active "$SYSTEMD_UNIT" &>/dev/null; then
        systemctl --user stop "$SYSTEMD_UNIT" 2>/dev/null || true
        _ok "Coordinator stopped"
        return 0
    fi
    # Not managed by (or not currently active under) systemd: it may still be a
    # directly-spawned coordinator (the tier-1 do_start fallback above, #2524,
    # or plain CLI lazy-autostart) that systemctl was never going to reach.
    # Stop it gracefully over its own HTTP /shutdown route instead of leaving
    # it running unmanaged.
    local rt_py
    if rt_py="$(_resolve_runtime_python)" && "$rt_py" -m agent_dispatch _stop-coordinator >/dev/null 2>&1; then
        _ok "Coordinator stopped (direct, or already down)"
    else
        _skip "Coordinator not running"
    fi
}

do_status() {
    echo ''; echo '=== agent-dispatch status ==='
    if [[ -f "$INSTALL_DIR/deploy-manifest.json" ]]; then
        local kind ver
        kind=$(grep -o '"kind": *"[^"]*"' "$INSTALL_DIR/deploy-manifest.json" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        ver=$(grep -o '"version": *"[^"]*"' "$INSTALL_DIR/deploy-manifest.json" | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
        _ok "Deployed: $ver (source: $kind)"
    else
        _skip "No deploy manifest -- not installed?"
    fi
    if command -v systemctl >/dev/null 2>&1 && [[ -f "$UNIT_DIR/$SYSTEMD_UNIT" ]]; then
        local state
        state=$(systemctl --user is-active "$SYSTEMD_UNIT" 2>/dev/null || echo inactive)
        _ok "Coordinator service: $state ($(systemctl --user is-enabled "$SYSTEMD_UNIT" 2>/dev/null || echo disabled))"
    else
        _skip "No coordinator service unit (client-only host, or systemd unavailable)"
    fi
    if command -v systemctl >/dev/null 2>&1; then
        _for_each_present_supervisor_unit _status_supervisor_callback
    else
        _skip "No embody supervisor units (client-only host, --no-supervisor, or systemd unavailable)"
    fi
}

do_uninstall() {
    echo ''; echo '=== agent-dispatch uninstall ==='
    [[ "$DRY_RUN" -eq 1 ]] && echo '(dry run -- nothing will be changed)'
    echo ''
    . "$SCRIPT_DIR/uninstall-runtime.sh"
    _finite_runtime_uninstall --check || return 1
    _dispatch_uninstall_preflight || return 1
    if command -v systemctl >/dev/null 2>&1; then
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "[dry-run] would stop supervisors + remove supervisor systemd units"
            [[ -f "$UNIT_DIR/$SYSTEMD_UNIT" ]] && echo "[dry-run] would stop + disable + remove coordinator unit: $SYSTEMD_UNIT"
        else
            local unit_path
            for unit_path in "$UNIT_DIR/$SUPERVISOR_UNIT" "$UNIT_DIR/$SUPERVISOR_UNIT_BASE"-*.service; do
                [[ -f "$unit_path" ]] || continue
                if [[ " ${_dispatch_uninstall_loaded_units[*]:-} " == *" ${unit_path##*/} "* ]]; then
                    _remove_supervisor_unit "${unit_path##*/}" || return 1
                else
                    rm -f -- "$unit_path" || return 1
                fi
            done
            _ok "Embody supervisor services removed"
            if [[ -f "$UNIT_DIR/$SYSTEMD_UNIT" ]]; then
                if [[ " ${_dispatch_uninstall_loaded_units[*]:-} " == *" $SYSTEMD_UNIT "* ]]; then
                    systemctl --user stop "$SYSTEMD_UNIT" || return 1
                    systemctl --user disable "$SYSTEMD_UNIT" || return 1
                fi
                rm -f "$UNIT_DIR/$SYSTEMD_UNIT" || return 1
            fi
            systemctl --user daemon-reload 2>/dev/null || true
            _ok "Coordinator service removed"
        fi
    fi
    [[ "$DRY_RUN" -eq 1 ]] || _finite_stop_owned || return 1
    if [[ "$PURGE" -eq 1 ]]; then
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "[dry-run] would PURGE (config + DB): $INSTALL_DIR"
        else
            _finite_runtime_uninstall --remove-runtime || return 1
            remove_install_runtime_content "$INSTALL_DIR" || return 1
            _ok "Runtime purged: $INSTALL_DIR (config + DB deleted; coordination retained)"
        fi
    else
        _remove_dispatch_runtime_code || return 1
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "[dry-run] config + DB at $INSTALL_DIR would be kept (--purge to delete)"
        else
            _ok "Venv removed (config + DB kept; --purge to delete)"
        fi
    fi
    [[ "$DRY_RUN" -eq 1 ]] && echo "agent-dispatch uninstall dry run complete -- nothing was changed"
    return 0
}

_dispatch_uninstall_preflight() {
    local unit properties state
    _dispatch_uninstall_loaded_units=()
    for unit in "$UNIT_DIR/$SYSTEMD_UNIT" "$UNIT_DIR/$SUPERVISOR_UNIT" "$UNIT_DIR/${SUPERVISOR_UNIT%.service}-"*.service; do
        [[ -e "$unit" || -L "$unit" ]] || continue
        _finite_stop_tool check-unit --unit "$unit" || return 1
        if command -v systemctl >/dev/null 2>&1; then
            properties="$(systemctl --user show --all --no-pager --property=LoadState,ActiveState,FragmentPath,DropInPaths,ExecStart,WorkingDirectory -- "${unit##*/}")" || return 1
            state="$(printf '%s\n' "$properties" |
                _finite_stop_tool check-effective-unit --unit "$unit")" || return 1
            case "$state" in
                loaded) _dispatch_uninstall_loaded_units+=("${unit##*/}") ;;
                unloaded) ;;
                *) _fail "Effective Dispatch service ownership was not admitted"; return 1 ;;
            esac
        else
            _fail "Cannot verify effective Dispatch service ownership without systemctl"
            return 1
        fi
    done
    _finite_owned_pids >/dev/null
}

_remove_dispatch_runtime_code() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "[dry-run] would remove owned runtime code at: $INSTALL_DIR"
        return 0
    fi
    _finite_runtime_uninstall --remove-runtime
}

_remove_dispatch_helper_files() {
    local directory="$1" name ancestor="$1"
    shift
    while [[ "$ancestor" != "$INSTALL_DIR" ]]; do
        [[ -d "$ancestor" && ! -L "$ancestor" ]] || { _fail "Refusing linked runtime helpers"; return 1; }
        ancestor="${ancestor%/*}"
        [[ -n "$ancestor" ]] || return 1
    done
    for name in "$@"; do
        [[ -e "$directory/$name" || -L "$directory/$name" ]] || continue
        [[ -f "$directory/$name" && ! -L "$directory/$name" ]] || {
            _fail "Refusing linked/non-file runtime helper"; return 1;
        }
    done
    for name in "$@"; do rm -f -- "$directory/$name" || return 1; done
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
    if ! "$py" -I "$recorder" record \
        --config-dir "${AGENT_DISPATCH_ROUTING_DIR:-$INSTALL_DIR}" \
        --service agent-dispatch --action "$_LIFECYCLE_ACTION" --outcome "$1" \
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

source "$SCRIPT_DIR/source-runtime.sh"
PACKAGE_VERSION="$SRC_VERSION"
SOURCE_RUNTIME_IDENTITY=""
if [[ "$ACTION" == restore ]]; then
    _maintenance_preflight update || exit $?
    restore_python="$(_bootstrap_python)" || exit 1
    # Recursion control only; the parent helper owns the real retention lease.
    if [[ -z "${_AGENT_DISPATCH_RESTORE_OWNER:-}" ]]; then
        exec "$restore_python" -I -B "$SCRIPT_DIR/retained_runtime.py" restore \
            --root "$INSTALL_DIR" --record "$RETAINED_RUNTIME" --shell sh \
            --shell-executable "$(command -v bash)"
    fi
    unset _AGENT_DISPATCH_RESTORE_OWNER
    restored="$("$restore_python" -I -B "$SCRIPT_DIR/retained_runtime.py" inspect \
        --root "$INSTALL_DIR" --record "$RETAINED_RUNTIME")" || exit 1
    SRC_VERSION="$(printf '%s' "$restored" | "$restore_python" -c 'import json,sys; print(json.load(sys.stdin)["version"])')" || exit 1
    PLUGIN_DIR="$(printf '%s' "$restored" | "$restore_python" -c 'import json,sys; print(json.load(sys.stdin)["payload"])')" || exit 1
    PKG_SRC_DIR="$PLUGIN_DIR/src/agent_dispatch"
    VENV_DIR="$INSTALL_DIR/versions/$SRC_VERSION"
    VENV_PYTHON="$VENV_DIR/bin/python"
    LINK_PYTHON="$VENV_PYTHON"
    PACKAGE_VERSION="$SRC_VERSION"
    FORCE=1
    REQUIRE_GRACEFUL_CUTOVER=1
    ACTION=update
fi
_LIFECYCLE_ACTION=""
case "$ACTION" in
    install|update|provision|stamp) _runtime_admission_preflight || exit 1 ;;
esac
case "$ACTION" in
    install|provision) _LIFECYCLE_ACTION=install ;;
    update|start|stop) _LIFECYCLE_ACTION="$ACTION" ;;
esac
if [[ -n "$_LIFECYCLE_ACTION" ]]; then
    trap '_lifecycle_finish "$?"' EXIT
    _lifecycle_emit begin
fi
case "$ACTION" in
    install|update|provision|stamp|prepare)
        _maintenance_preflight || exit $?
        _initialize_source_runtime || exit 1
        _assert_source_runtime || exit 1
        ;;
esac
case "$ACTION" in
    install|update|provision)
        if [[ "$PRESERVE_SUPERVISORS" != 1 ]]; then
            . "$SCRIPT_DIR/installer-instance-reconcile.sh"
            reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"
        fi
        ;;
esac
case "$ACTION" in
    install)   do_install ;;
    stamp)     do_stamp ;;
    provision) do_install ;;
    prepare)   _ensure_runtime 1 ;;
    update)    do_update ;;
    start)     do_start ;;
    stop)      do_stop ;;
    status)    do_status ;;
    uninstall) do_uninstall ;;
    *) _fail "Unknown action: $ACTION (use: install|stamp|prepare|provision|update|status|start|stop|uninstall)"; exit 2 ;;
esac
exit 0
