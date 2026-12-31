#!/usr/bin/env bash
_root=__ROOT__
_source=__PUBLISHER__
_bound_context=''
_bound_mode=legacy
set -euo pipefail
export PYTHONUTF8=1
if [[ -n "$_bound_context" ]]; then
    if [[ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" &&
          "$COPILOT_EXTENSIONS_CONTEXT" != "$_bound_context" ]]; then
        printf '[agent-containers] requested context does not match the bound global command.\n' >&2
        exit 126
    fi
    export COPILOT_EXTENSIONS_CONTEXT="$_bound_context"
fi
_snap="$(cat "$_root/payload-dir" 2>/dev/null || true)"
_payload="$_snap"
# Old ordinary snapshots have no canonical source receipt. Bind their exact
# publisher while it exists; never discover another marketplace through a glob.
if [[ -z "$_snap" || ! -f "$_snap/snapshot-provenance.json" ]]; then
    _payload=""
    if [[ -n "$_snap" && -f "$_source/scripts/runtime-gate.sh" ]]; then _payload="$_source"; fi
fi
if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]]; then
    if [[ "$_bound_mode" == legacy && -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ]]; then
        _resolver="$_root/bin/resolve-runtime.sh"
        if [[ -f "$_resolver" ]] &&
           grep -Fq '# Trace contract: normal/read-only/ready-v1' "$_resolver"; then
            AGENT_RT_ROOT="$_root"
            AGENT_RT_RESOLVE_TRACE_MODE=ready
            AGENT_RT_PY=""
            if ! . "$_resolver"; then
                printf '[agent-containers] runtime resolver failed; update the owning installation.\n' >&2
                exit 126
            fi
            if [[ -n "$AGENT_RT_PY" ]]; then
                export AGENT_CONTAINERS_HOME="$_root"
                export AGENT_CONTAINERS_STATE_DIR="$_root"
                exec "$AGENT_RT_PY" -m agent_containers "$@"
            fi
        fi
    fi
    printf '[agent-containers] retained runtime gate is unavailable. Re-enable/update the owning plugin, then retry.\n' >&2
    exit 126
fi
export AGENT_CONTAINERS_HOME="$_root"
export AGENT_CONTAINERS_STATE_DIR="$_root"
export AGENT_CONTAINERS_PAYLOAD_ROOT="$_payload"
exec bash "$_payload/scripts/runtime-gate.sh" "$@"
