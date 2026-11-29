# MCP installer-helper qualification

Back to [MCP](../README.md) · [Repository testing](../../../TESTING.md).

The `payload-invocation` packet `tests/test_mcp_installer_bootstrap.py` executes
raw and materialized early helpers with poisoned ambient Python and real prepared
UV/CPython 3.11.18. It covers prepared-only refusal, inert cold-UV acquisition,
source-action caching and repeated isolated helper work. Source-action controls
execute initialization and two actual receipt assertions with one UV selection.

Windows also executes real stamp copying and runs the snapshot's provision
entry after the fixture checkout is unavailable. The native workflow requires
all sixteen applicable helper cases/reports on Bash, or eighteen including the
two snapshot controls on each Windows PowerShell host, without skips.
Its path filter includes the installer entrypoints, helper/source bindings,
declared request and qualification tests.

`tests/test_installer_python_selection.py` retains the admitted Windows driver,
closed-wheel and prepared-helper selections, including Unicode paths and
selection reuse without ambient discovery. The native jobs require those three
cases and three retained application-venv controls per Windows host.

These are source/fixture controls, not installed-host qualification. Missing
local interpreters or platform support are reported as skipped, never passed.

`tests/test_mcp_installer_construction.py` in `payload-invocation` runs the
standalone installer's actual construction section against prepared managed
Python, poisoned ambient selectors and raw/materialized layouts. It covers
construction, unavailable preparation and completed-slot reuse; Windows also
verifies that UV discovery preserves the already-admitted driver's Python
without another helper lookup. A portable PowerShell control checks environment
restoration after successful and failing construction.

`tests/test_logger_installer_feed.py -k agent-mcp` reuses the shared offline feed
matrix against MCP's real dependency section and canonical reader. It checks
caller-relative configuration, site prefixes, UV working directories, explicit
feed precedence, safe invalid-config refusal, missing support and reuse.
Native jobs require all applicable construction/feed controls and reports without
skips, separately from the retained helper, snapshot and command gates.
Legacy removal policy remains a separate slice.
