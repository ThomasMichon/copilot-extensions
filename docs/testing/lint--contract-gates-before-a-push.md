# Lint + contract gates (before a push)

The install-contract guard exercises actual Worktrees receipt-judgment source
with a fake child boundary. Its focused source-mutation controls verify that
missing/stale receipts and busy/deadline outcomes cannot become success.
It also exercises the legacy monitor result adapter with a fake transition,
including failed, refused and busy outcomes and the previous-live flag.
The native installer wrappers and actual service cutover remain separate tests.
The admitted daemon-cwd units exercise the Codespaces owner launch with a fake
child, checking a durable working directory and runtime-root log outside
replaceable snapshot/version trees. They do not cover other launchers or a live daemon.

```bash
ruff check --select F,E9 <touched .py files>   # fast lint (pyflakes + syntax)
tools/run-python tools/check-install-contract.py         # runtime-plugin install contract — zero violations
tools/run-python --with pytest -m pytest -q tools/promotion_unit_tests/test_daemon_cwd_contract.py  # Codespaces owner launch boundary
tools/run-python tools/check-version-consistency.py      # plugin.json / pyproject / marketplace versions agree
tools/run-python tools/check-marketplace-isolation.py    # report-only legacy installation inventory
tools/run-python libs/payload-invocation/generate.py --all --source-check  # canonical producers and owned output inventory
tools/run-python tools/sync-installation-context.py --check  # inert exemplar copies match the canonical primitive
tools/run-python tools/sync-peer-launch.py --check  # shared native peer boundary matches packaged consumers
tools/run-python --with pytest -m pytest -q libs/peer-launch/tests  # canonical/vendor packaging contracts
tools/run-python --with pytest -m pytest -q libs/installer-readiness/tests  # schema/discovery/graph fixtures
```

For a materialized candidate, Invocation's `--all --check` and Installer
Engine's default `verify()` retain actual-copy equality. A successful Dev
source/layout check is not that evidence; the promotion copier verifies its
real writes before freezing the candidate.
