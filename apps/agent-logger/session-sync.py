import importlib, sys
sys.argv[0] = 'session-sync'
command = importlib.import_module('agent_logger.sync.engine')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
