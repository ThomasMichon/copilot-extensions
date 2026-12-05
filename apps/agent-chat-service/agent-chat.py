import importlib, sys
sys.argv[0] = 'agent-chat'
command = importlib.import_module('agent_chat_service.cli')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
