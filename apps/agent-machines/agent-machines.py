import importlib, sys
sys.argv[0] = 'agent-machines'
command = importlib.import_module('agent_machines.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
