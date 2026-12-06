import importlib, sys
sys.argv[0] = 'agent-remote-driver'
command = importlib.import_module('agent_remote_driver_app')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
