import importlib, sys
sys.argv[0] = 'agent-worktrees'
command = importlib.import_module('agent_worktrees.current_roster_entry')
for part in 'console_entry'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
