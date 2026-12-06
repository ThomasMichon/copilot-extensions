import importlib, sys
sys.argv[0] = 'collate-session'
command = importlib.import_module('agent_logger.segmenter.collate')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
