import importlib, sys
sys.argv[0] = 'agent-mcp'
command = importlib.import_module('agent_mcp.__main__')
for part in 'console_entry'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
