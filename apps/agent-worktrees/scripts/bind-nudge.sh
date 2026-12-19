#!/usr/bin/env bash
# bind-nudge -- postToolUse hook (hooks.json). See bind-nudge.ps1 for the parity.
#
# Detects an unbound-but-active worktree (an agent is working here -- this hook is
# firing -- yet the worktree has no session bound on record) and emits an
# additionalContext nudge inviting the agent to run `agent-worktrees bind-session
# --worktree-dir=<dir>`. The bind itself is the agent's explicit act; this hook
# only detects and prompts. Fail-open: emits `{}` (a no-op) on any problem so a
# nudge never disturbs the tool result.
#
# Runs under the agent-worktrees venv python (needs the package for the
# liveness-aware head resolution). The postToolUse payload is piped on stdin; the
# command reads workingDirectory from it (--stdin), falling back to the hook cwd.

set -uo pipefail

emit_empty() { printf '{}'; exit 0; }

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
[[ -x "$PY" ]] || emit_empty

# Forward the CLI's stdin payload; the command parses workingDirectory from it.
PYTHONPATH="" "$PY" -m agent_worktrees bind-nudge --stdin 2>/dev/null || emit_empty
exit 0
