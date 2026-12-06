import importlib, sys
sys.argv[0] = 'read-session-digest'
command = importlib.import_module('agent_logger.segmenter.read_digest')
for part in 'main'.split('.'):
    command = getattr(command, part)
raise SystemExit(command())
