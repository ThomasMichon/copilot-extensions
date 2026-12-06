import importlib, sys
sys.argv[0] = 'agent-ssh'
command = importlib.import_module('agent_ssh.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
