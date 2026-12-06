import importlib, sys
sys.argv[0] = 'ramp-up-session'
command = importlib.import_module('agent_logger.segmenter.ramp_up')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
