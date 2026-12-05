import importlib, sys
sys.argv[0] = 'agent-chat-service'
command = importlib.import_module('agent_chat_service.hosting')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
