#!/usr/bin/env bash
_root=__ROOT__
_source=__PUBLISHER__
_qualified_source=''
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
                export AGENT_BRIDGE_INSTALL_DIR="$_root"
                export AGENT_BRIDGE_CONFIG_DIR="$_root"
                export AGENT_BRIDGE_CONNECT_LOG="$_root/logs/connect.log"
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
