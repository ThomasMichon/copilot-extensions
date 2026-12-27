#!/usr/bin/env sh
# Canonical footprint-aware root resolution helper for POSIX shell scripts.
# Honors ~/.copilot-extensions/install-footprint ('new' -> ~/.copilot-extensions/apps/<tool>,
# registry -> ~/.copilot-extensions/registry; 'legacy' -> ~/.<tool>).

copilot_extensions_footprint() {
    _ce_home="${1:-$HOME}"
    _ce_selector="$_ce_home/.copilot-extensions/install-footprint"
    if [ -f "$_ce_selector" ] && [ ! -L "$_ce_selector" ]; then
        if printf 'new' | cmp -s - "$_ce_selector" 2>/dev/null \
            || printf 'new\n' | cmp -s - "$_ce_selector" 2>/dev/null \
            || printf 'new\r\n' | cmp -s - "$_ce_selector" 2>/dev/null
        then
            printf '%s\n' "new"
            return 0
        fi
    fi
    printf '%s\n' "legacy"
}

resolve_copilot_extension_root() {
    _ce_name="$1"
    _ce_home="${2:-$HOME}"
    case "$_ce_name" in
        worktree-manager)    [ -n "${WORKTREE_MANAGER_ROOT:-}" ] && { printf '%s\n' "$WORKTREE_MANAGER_ROOT"; return 0; } ;;
        agent-worktrees)     [ -n "${AGENT_WORKTREES_ROOT:-}" ] && { printf '%s\n' "$AGENT_WORKTREES_ROOT"; return 0; } ;;
        agent-bridge)        [ -n "${AGENT_BRIDGE_INSTALL_DIR:-}" ] && { printf '%s\n' "$AGENT_BRIDGE_INSTALL_DIR"; return 0; }
                             [ -n "${AGENT_BRIDGE_HOME:-}" ] && { printf '%s\n' "$AGENT_BRIDGE_HOME"; return 0; } ;;
        agent-dispatch)      [ -n "${AGENT_DISPATCH_INSTALL_DIR:-}" ] && { printf '%s\n' "$AGENT_DISPATCH_INSTALL_DIR"; return 0; }
                             [ -n "${AGENT_DISPATCH_HOME:-}" ] && { printf '%s\n' "$AGENT_DISPATCH_HOME"; return 0; } ;;
        agent-codespaces)    [ -n "${AGENT_CODESPACES_HOME:-}" ] && { printf '%s\n' "$AGENT_CODESPACES_HOME"; return 0; } ;;
        agent-containers)    [ -n "${AGENT_CONTAINERS_HOME:-}" ] && { printf '%s\n' "$AGENT_CONTAINERS_HOME"; return 0; } ;;
        agent-index)         [ -n "${AGENT_INDEX_HOME:-}" ] && { printf '%s\n' "$AGENT_INDEX_HOME"; return 0; } ;;
        agent-logger)        [ -n "${AGENT_LOGGER_HOME:-}" ] && { printf '%s\n' "$AGENT_LOGGER_HOME"; return 0; } ;;
        agent-machines)      [ -n "${AGENT_MACHINES_HOME:-}" ] && { printf '%s\n' "$AGENT_MACHINES_HOME"; return 0; } ;;
        agent-mcp)           [ -n "${AGENT_MCP_INSTALL_DIR:-}" ] && { printf '%s\n' "$AGENT_MCP_INSTALL_DIR"; return 0; }
                             [ -n "${AGENT_MCP_HOME:-}" ] && { printf '%s\n' "$AGENT_MCP_HOME"; return 0; } ;;
        agent-pull-requests) [ -n "${AGENT_PULL_REQUESTS_HOME:-}" ] && { printf '%s\n' "$AGENT_PULL_REQUESTS_HOME"; return 0; } ;;
        agent-ssh)           [ -n "${AGENT_SSH_HOME:-}" ] && { printf '%s\n' "$AGENT_SSH_HOME"; return 0; } ;;
        agent-vault)         [ -n "${AGENT_VAULT_HOME:-}" ] && { printf '%s\n' "$AGENT_VAULT_HOME"; return 0; } ;;
    esac
    case "$_ce_name" in
        agent-ssh|agent-ssh-service) printf '%s\n' "$_ce_home/.$_ce_name"; return 0 ;;
    esac
    if [ "$(copilot_extensions_footprint "$_ce_home")" = "new" ]; then
        printf '%s\n' "$_ce_home/.copilot-extensions/apps/$_ce_name"
    else
        printf '%s\n' "$_ce_home/.$_ce_name"
    fi
}

resolve_copilot_extensions_registry() {
    _ce_home="${1:-$HOME}"
    if [ -n "${AGENT_WORKTREES_HOME:-}" ]; then
        printf '%s\n' "$AGENT_WORKTREES_HOME"
        return 0
    fi
    if [ "$(copilot_extensions_footprint "$_ce_home")" = "new" ]; then
        printf '%s\n' "$_ce_home/.copilot-extensions/registry"
    else
        printf '%s\n' "$_ce_home/.agent-worktrees"
    fi
}
