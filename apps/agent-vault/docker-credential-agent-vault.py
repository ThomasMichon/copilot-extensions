import importlib, sys
sys.argv[0] = 'docker-credential-agent-vault'
command = importlib.import_module('agent_vault.registry_credential')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
