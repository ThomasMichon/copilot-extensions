import importlib, sys
sys.argv[0] = 'agent-dispatch'
command = importlib.import_module('agent_dispatch.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
