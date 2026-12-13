import importlib, sys
sys.argv[0] = 'agent-pull-requests'
command = importlib.import_module('agent_pull_requests._process_entry')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
