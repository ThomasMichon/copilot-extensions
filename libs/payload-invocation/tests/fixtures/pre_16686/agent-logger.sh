#!/usr/bin/env bash
# agent-logger binstub -- self-provisioning (install-on-first-use).
# Resolves the interpreter SOLELY via the junction-free versioned-runtime marker
# (the deployed resolve-runtime.sh; uniform-runtime-resolution, #765): current-
# version -> last-known-good -> newest complete slot. NEVER a `.venv` link, NEVER
# a PATH python -- when no slot is installed AGENT_RT_PY is empty and we self-
# provision on first use rather than silently binding the system interpreter.
export PYTHONUTF8=1
_name="agent-logger"
_root="$HOME/.$_name"
_resolver="$_root/bin/resolve-runtime.sh"
if [ ! -f "$_resolver" ] ||
   ! grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
    printf '%s\n' "[$_name] read-only runtime resolver is unavailable. Re-enable/update the plugin, then retry." >&2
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
_resolve
[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m agent_logger "$@"
if [ -n "${AGENT_LOGGER_NO_SELFPROVISION:-}" ]; then
    printf '%s\n' "[$_name] runtime not provisioned (AGENT_LOGGER_NO_SELFPROVISION set)." >&2
    exit 1
fi
_payload="$(cat "$_root/payload-dir" 2>/dev/null)"
_shim="$_payload/bin/agent-logger"
_gate="$_payload/scripts/runtime-gate.sh"
if [ -z "$_payload" ] || [ ! -x "$_shim" ]; then
    printf '%s\n' "[$_name] cannot self-provision: selected snapshot command not found. Re-enable/update the plugin, then retry." >&2
    exit 127
fi
if [ ! -f "$_gate" ] ||
   ! grep -Fq '# Installation driver contract: logger-first-use-v1' "$_gate"; then
    printf '%s\n' "[$_name] selected snapshot lacks the queued command contract. Re-enable/update the plugin, then retry." >&2
    exit 126
fi
COPILOT_PLUGIN_ROOT="$_payload"
export COPILOT_PLUGIN_ROOT
exec "$_shim" "$@"
