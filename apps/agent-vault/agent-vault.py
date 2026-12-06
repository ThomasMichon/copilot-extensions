import importlib, sys
sys.argv[0] = 'agent-vault'
command = importlib.import_module('agent_vault.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
