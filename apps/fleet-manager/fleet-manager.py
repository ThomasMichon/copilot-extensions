import importlib, sys
sys.argv[0] = 'fleet-manager'
command = importlib.import_module('fleet_manager.__main__')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
