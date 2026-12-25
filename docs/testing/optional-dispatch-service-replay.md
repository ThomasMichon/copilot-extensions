# Optional Dispatch service replay

`tools/run-plugin-tests.py agent-dispatch --test-file tests/test_delegated_replay_consumer.py
--test-file tests/test_delegated_replay_binding.py
--test-file tests/test_delegated_replay_transport.py` exercises the finite replay
consumer and actual TLS/PoP Gateway/connector with isolated SQLite and replay
stores. Dispatch's dev preparation selects the same checkout's PR and Fleet
packages; default Dispatch installs remain independent. The existing manual
`installation-context-acceptance.yml` `dispatch_delegation=true` selector runs
these alongside the local callback contracts on Linux and Windows. No new job,
production credential or fleet placement is added. This does not qualify the
unimplemented installed consumer lifecycle or production fleet budgets.
Scoped controls retain coexisting v1/v2 rows without conversion, reject changed
bindings and preserve older v1 client construction. Both versions exercise
the actual watcher-to-Dispatch nonevent/restart/lost-ACK path and lost committed
register/ACK/cancel responses through real TLS/PoP and both disk owners.
The programmatic `server.build_app` control exercises the selected scoped
factory through the real front door's queue, active-route checkpoint and
lifespan/drain. Default-import protection covers that front door with neither
optional PR nor Fleet package admitted.

The same manual packet includes `test_delegated_replay_credentials.py`, a T2
integration over the actual watcher, scoped Dispatch consumer, native GitHub/ADO readers
and typed TLS credential exchange. Per-request renewal must override poisoned
ambient credentials; provider refusal across a drained watcher restart must
retain original waits without a wake even when the synthetic PR has merged.
Restored authorization settles one wake per wait without persisted credentials.
The fixture substitutes GitHub forge CLI responses or ADO HTTP responses after
the actual native request/header construction, not credential acquisition or
native snapshot construction. The ADO control uses bearer authentication and
the configured observation reader, not the legacy `az` snapshot path; it does
not certify basic-auth or broader ADO conformance. It is not a live provider,
forge TLS-transport or deployment test.
Its two service lifetimes and nested native commands have a 180-second Windows
and 120-second non-Windows item watchdog; production deadlines and the existing
ten-minute manual jobs remain unchanged. This does not add native work to the
required unit-only portfolio.

The real watcher nonevent/restart/lost-ACK case has a 120-second item watchdog
on Windows. Its two service lifetimes, native subprocess observations and
durable recovery measured 20.90/23.46 seconds locally for v1/v2, while hosted
Windows exhausted the ordinary 30-second item budget. This functional
integration allowance leaves its readiness, request and drain deadlines,
assertions, non-Windows item limit and runner/workflow budgets unchanged.

The shared-maintenance cardinality case in `test_waiter_maintenance.py` retains
real cold SQLite schema creation, 40 durable waiter preparations and a bounded
32-row replay cycle. It has a 120-second item watchdog on Windows: hosted
acceptance exhausted the default 30 seconds during the initial schema commit,
before waiter preparation began. Other items, non-Windows item limits and the
runner/workflow budgets are unchanged; this is not a production database change.
