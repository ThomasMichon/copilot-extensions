import importlib, sys
sys.argv[0] = 'agent-index'
command = importlib.import_module('agent_index.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
