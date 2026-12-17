#!/usr/bin/env bash
export PYTHONUTF8=1
_name="agent-vault"
_root=__ROOT__
_snapshot_installer_rel=scripts/install.sh
_resolver="$_root/bin/resolve-runtime.sh"
if [ ! -f "$_resolver" ] ||
   ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
    printf '[%s] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry.\n' "$_name" >&2
    exit 126
fi
_resolve() {
    AGENT_RT_PY=""
    if [ -f "$_resolver" ]; then
        AGENT_RT_ROOT="$_root"
        local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"
        . "$_resolver"
    fi
}
if [ "$_name" = agent-vault ]; then export AGENT_VAULT_HOME="$_root"; fi
_resolve
[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m "agent_vault" "$@"
_scope_requested=0
for _argument in "$@"; do
    [[ "$_argument" != -- ]] || break
    case "$_argument" in --configuration-root|--configuration-root=*) _scope_requested=1 ;; esac
done
if [[ "$_scope_requested" == 1 || "${1:-}" == invocation-contract ]]; then
    _snapshot="$(cat "$_root/payload-dir" 2>/dev/null || true)"
    _gate="$_snapshot/scripts/runtime-gate.sh"
    if [[ -f "$_gate" ]] &&
       grep -Fq '# Configuration root contract: vault-context-v1' "$_gate"; then
        export AGENT_VAULT_HOME="$_root"
        export AGENT_VAULT_PAYLOAD_ROOT="$_snapshot"
        exec bash "$_gate" "$@"
    fi
    printf '[agent-vault] native repository context/contract support is unavailable; update the owning snapshot before retrying.\n' >&2
    exit 2
fi
if [ -n "${AGENT_VAULT_NO_SELFPROVISION:-}" ]; then
    printf '[%s] runtime not provisioned (%s set).\n' "$_name" "AGENT_VAULT_NO_SELFPROVISION" >&2
    exit 1
fi
_snapshot="$(cat "$_root/payload-dir" 2>/dev/null || true)"
_install="$_snapshot/$_snapshot_installer_rel"
if [ ! -f "$_install" ]; then
    printf '[%s] cannot self-provision: owning snapshot installer unavailable: %s\n' "$_name" "$_install" >&2
    exit 127
fi
_probe="$_snapshot/scripts/installation-context/plugin-publication-probe.sh"
if [ ! -f "$_probe" ]; then
    printf '[%s] Runtime publication refused: snapshot admission helper is unavailable. Re-enable/update the plugin, then retry.\n' "$_name" >&2
    exit 126
fi
bash "$_probe" "$_snapshot" "$_name" "$_root" || exit $?
_gate="$_snapshot/scripts/runtime-gate.sh"
if [[ ! -f "$_gate" ]] ||
   ! grep -Fq '# Installation driver contract: vault-first-use-v1' "$_gate"; then
    printf '[agent-vault] owning snapshot dispatcher is unavailable; repair the owning payload.\n' >&2
    exit 126
fi
export AGENT_VAULT_HOME="$_root"
export AGENT_VAULT_PAYLOAD_ROOT="$_snapshot"
exec bash "$_gate" "$@"
_resolve normal
[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m "agent_vault" "$@"
mkdir -p "$_root"
_lock="$_root/.provision.lock"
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
    exec 9>"$_lock"
    flock 9
else
    _lock_link="$_root/.provision.lock.pid"
    until ln -s "$$" "$_lock_link" 2>/dev/null; do
        _owner="$(readlink "$_lock_link" 2>/dev/null || true)"
        case "$_owner" in
            *[!0-9]*|"") _live=0 ;;
            *) if kill -0 "$_owner" 2>/dev/null; then _live=1; else _live=0; fi ;;
        esac
        if [[ -z "$_owner" ]]; then
            # An empty owner means the link vanished after the failed ln -s
            # (or is not a symlink): never unlink then -- a live lock could be
            # created between the read and the unlink. Just retry.
            sleep 0.1
        elif [[ "$_live" == 0 && "$(readlink "$_lock_link" 2>/dev/null || true)" == "$_owner" ]]; then
            rm -f "$_lock_link"
        else
            sleep 1
        fi
    done
fi
trap '_unlock_provision' EXIT INT TERM
_resolve
[ -n "$AGENT_RT_PY" ] && { _unlock_provision; trap - EXIT INT TERM; exec "$AGENT_RT_PY" -m "agent_vault" "$@"; }
_snapshot="$(cat "$_root/payload-dir" 2>/dev/null || true)"
_install="$_snapshot/$_snapshot_installer_rel"
if [ ! -f "$_install" ]; then
    printf '[%s] cannot self-provision: owning snapshot installer unavailable: %s\n' "$_name" "$_install" >&2
    exit 127
fi
printf '[%s] runtime not provisioned -- provisioning on first use (may take ~30-120s: acquires uv + builds a venv). Do not kill; extend your timeout.\n' "$_name" >&2
printf '::agent-provisioning:: plugin=%s eta_seconds=120 reason=first-use\n' "$_name" >&2
bash "$_install" provision --install-dir "$_root" >&2
_rc=$?
_resolve
_unlock_provision
trap - EXIT INT TERM
if [ "$_rc" -eq 0 ] && [ -n "$AGENT_RT_PY" ]; then
    exec "$AGENT_RT_PY" -m "agent_vault" "$@"
fi
printf '[%s] provisioning completed without a resolvable runtime.\n' "$_name" >&2
if [ "${_rc:-1}" -eq 0 ]; then
    exit 1
fi
exit "${_rc:-1}"
