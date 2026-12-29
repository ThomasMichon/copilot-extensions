import importlib, sys
sys.argv[0] = 'agent-codespaces'
command = importlib.import_module('agent_codespaces.fast_entry')
for part in 'console_entry'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
