import importlib, sys
sys.argv[0] = 'agent-logger'
command = importlib.import_module('agent_logger.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
