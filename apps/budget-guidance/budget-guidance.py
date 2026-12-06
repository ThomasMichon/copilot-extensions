import importlib, sys
sys.argv[0] = 'budget-guidance'
command = importlib.import_module('budget_guidance.cli')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
