#!/usr/bin/env bash
_root=__ROOT__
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
    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"
    source "$_resolver"
    [[ -z "$AGENT_RT_PY" ]] || printf '%s\n' "$AGENT_RT_PY"
}
_python="$(_resolve_python)"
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
_python="$(_resolve_python normal)"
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
_python="$(_resolve_python)"
[ -n "$_python" ] && exec "$_python" -m agent_codespaces "$@"
printf 'provisioning %s\n' "$(date -u +%FT%TZ 2>/dev/null)" > "$_status" 2>/dev/null || true
bash "$_install" provision --install-dir "$_root" >&2
_rc=$?
_python="$(_resolve_python)"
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
