#!/usr/bin/env bash
# Project hooks runner -- runs on session start via hooks.json
# Discovers and executes per-project session-start hooks from the
# project config directory (~/.{project}/hooks/session-start.sh).

set -euo pipefail

# Resolve the project from CWD (git-like); this hook runs in the worktree.
_aw_root="${AGENT_RT_ROOT:-${AGENT_WORKTREES_ROOT:-}}"
if [[ -z "$_aw_root" ]]; then
    _aw_sel="$HOME/.copilot-extensions/install-footprint"
    _aw_root="$HOME/.agent-worktrees" # footprint-path: allow legacy-default-root
    if [[ -f "$_aw_sel" && ! -L "$_aw_sel" ]]; then
        if printf 'new' | cmp -s - "$_aw_sel" 2>/dev/null \
            || printf 'new\n' | cmp -s - "$_aw_sel" 2>/dev/null \
            || printf 'new\r\n' | cmp -s - "$_aw_sel" 2>/dev/null; then
            _aw_root="$HOME/.copilot-extensions/apps/agent-worktrees"
        fi
    fi
fi
_awresolve="$_aw_root/bin/resolve-runtime.sh"
if [ -f "$_awresolve" ]; then
    _aw_prev_rt="${AGENT_RT_ROOT-}"
    _aw_had_rt="${AGENT_RT_ROOT+1}"
    AGENT_RT_ROOT="$_aw_root"
    . "$_awresolve"
    if [ -n "$_aw_had_rt" ]; then AGENT_RT_ROOT="$_aw_prev_rt"; else unset AGENT_RT_ROOT; fi
fi
PYTHON="${AW_PY:-}"
if [[ ! -x "$PYTHON" ]]; then exit 0; fi
project="$(PYTHONPATH="" "$PYTHON" -m agent_worktrees get project 2>/dev/null || true)"
if [[ -z "$project" ]]; then exit 0; fi

hook="$HOME/.$project/hooks/session-start.sh"
if [[ ! -f "$hook" ]]; then exit 0; fi

bash "$hook" || true

exit 0
