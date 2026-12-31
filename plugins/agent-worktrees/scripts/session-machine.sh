#!/usr/bin/env bash
# session-machine -- sessionStart hook (hooks.json). See session-machine.ps1 for
# the full rationale.
#
# Emits the machine-identity block as {"additionalContext": "..."}, computed live
# from machines.yaml by `agent_worktrees machine-context` (cwd-gated: emits {}
# outside an agent-worktrees-managed project). Declarative, launch-path-independent
# replacement for the per-project machine.instructions.md + nested AGENTS.md that
# were loaded via COPILOT_CUSTOM_INSTRUCTIONS_DIRS (dotfiles#1056).

set -uo pipefail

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
PY="${AW_PY:-}"
[[ -x "$PY" ]] || { printf '{}'; exit 0; }
out="$(PYTHONPATH="" "$PY" -m agent_worktrees machine-context 2>/dev/null || true)"
if [[ -n "$out" ]]; then printf '%s' "$out"; else printf '{}'; fi
exit 0
