# Optional native PSMux launch-directory control

On Windows with PowerShell and PSMux already installed:

```text
tools/run-tests worktree-manager --allow-explicit-tiers --test-file tests/native/test_psmux_home_directory.py
```

The control uses fresh private profiles/registries and unique namespaces. It
compares legacy and home-scoped launches, verifies the actual pane directory
and caller restoration, and removes the retired checkout while its standby
still runs. On affected PSMux 3.3.5, the legacy case must reproduce the lock.
Both cycles observe owned windows/foreground activity and preserve pre-existing
mux process identities. Cleanup targets only the test's own namespace and
birth-checked processes; no default-namespace shutdown or installed update is
performed. This is an explicit native lane, not additional required PR CI.
