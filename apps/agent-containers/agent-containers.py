import importlib, sys
sys.argv[0] = 'agent-containers'
command = importlib.import_module('agent_containers.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
