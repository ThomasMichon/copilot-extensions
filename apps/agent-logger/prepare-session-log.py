import importlib, sys
sys.argv[0] = 'prepare-session-log'
command = importlib.import_module('agent_logger.segmenter.prepare_log')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
