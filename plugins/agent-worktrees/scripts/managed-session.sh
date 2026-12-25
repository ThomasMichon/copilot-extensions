#!/bin/sh

managed_worktrees_python() (
    scripts="$1"
    if [ -n "${COPILOT_EXTENSIONS_CONTEXT:-}" ]; then
        pointer="$COPILOT_EXTENSIONS_CONTEXT"
        case "$pointer" in /*/plugins/agent-worktrees/install.json) ;; *) return 1 ;; esac
        [ -f "$pointer" ] || return 1
        ancestor="$pointer"
        while [ "$ancestor" != / ]; do
            [ ! -L "$ancestor" ] || return 1
            ancestor="$(dirname -- "$ancestor")"
        done
        runtime_root="$(cd -- "$(dirname -- "$pointer")" && pwd -P)" || return 1
        [ "${runtime_root##*/}" = agent-worktrees ] || return 1
        [ "$(basename -- "$(dirname -- "$runtime_root")")" = plugins ] || return 1
    else
        runtime_root="$HOME/.agent-worktrees" # footprint-path: allow legacy-default-root
        _ms_sel="$HOME/.copilot-extensions/install-footprint"
        if [ -f "$_ms_sel" ] && [ ! -L "$_ms_sel" ]; then
            if printf 'new' | cmp -s - "$_ms_sel" 2>/dev/null \
                || printf 'new\n' | cmp -s - "$_ms_sel" 2>/dev/null \
                || printf 'new\r\n' | cmp -s - "$_ms_sel" 2>/dev/null; then
                runtime_root="$HOME/.copilot-extensions/apps/agent-worktrees"
            fi
        fi
    fi
    if [ -f "$scripts/resolve-runtime.sh" ]; then
        AGENT_RT_ROOT="$runtime_root"
        AGENT_RT_RESOLVE_TRACE_MODE=read-only
        AW_FENCED=""
        . "$scripts/resolve-runtime.sh"
        # A migration fence outlasted the wait: never fall back to PATH python.
        [ -z "${AW_FENCED:-}" ] || return 1
        if [ -n "${AW_PY:-}" ] && [ -x "$AW_PY" ]; then
            printf '%s\n' "$AW_PY"
            return 0
        fi
    fi
    [ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ] || return 1
    command -v python3 || command -v python
)
