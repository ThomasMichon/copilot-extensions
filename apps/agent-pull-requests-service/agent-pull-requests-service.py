import importlib, sys
sys.argv[0] = 'agent-pull-requests-service'
command = importlib.import_module('agent_pull_requests_service.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
