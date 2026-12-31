# Optional foreground completion custody

The manual `installation-context-acceptance.yml` selector
`interactive_completion=true` runs `libs/agent-procutil/tests/test_interactive.py`,
`test_interactive_session_native.py`, `test_async_foreground.py` and
`test_async_foreground_native.py` on Linux, macOS and Windows. It
exercises real finite commands, normal-exit
descendant cleanup, abrupt caller death, POSIX interruption and controlling-PTY
input/resize/foreground restoration. Windows also generates a real SIGINT in
the owned caller while its command remains blocked, then verifies descendant
exit; it does not broadcast signals to an external console. Job refusal and
cleanup-failure confirmation remain deterministic unit controls. This is
completion custody evidence, not a resident Picker startup benchmark or an
installed-runtime rollout, and does not expand required unit-only PR CI.
The separate-session native cases use a real interactive Bash with background
job groups, preserve redirected JSON stdout and check that an explicitly
managed detached workload remains live. Managed-detachment cases skip inside
the contained local runner rather than bypassing its suppression; they run in
the explicit disposable native workflow.

The Linux job also selects `test_headed_backend.py -k posix_foreground` through
the existing Driver plugin runner. It composes the actual source-auth receiver
and headed backend with the real async foreground provider and a private native
SDK fixture. Expiry and revocation freeze idle sends, retire the owned native
scope and preserve SDK EOF observed before independent settlement as a sticky
hold; a renewed source lease cannot clear it. A bounded confirmation gate makes
that ordering deterministic without delaying or relabeling the EOF. This is
negative consumer-composition evidence, not POSIX `AuthPaneChild` support,
productive Copilot recovery or permission to enable renewal. Same-session
seedless recovery and pending/unknown-work acceptance remain separate gates.

The same Linux job also runs Manager's
`tests/native/test_warm_picker_lifetime.py` through its isolated plugin runner.
That packet uses an unmodified warm worker on a private tmux TTY, hard-kills
its birth-pinned owner before and after project binding, and verifies UI,
engine-child, mux-session and slot retirement. Its audited engine contract
double records every child state root; the fixture allowlists the environment
and isolates home, app-data, provider, Manager, temp and mux paths. This is
not full engine/daemon or performance qualification. Run that selector locally
on Windows with psmux and PowerShell available; platforms without supported
warm-worker birth identity retain the cold path and skip this packet.
The Windows fixture also verifies the creation's private namespace against a
different ambient observer selector and carries a parent teammate-mode flag
through the caller-to-worker admission boundary.
