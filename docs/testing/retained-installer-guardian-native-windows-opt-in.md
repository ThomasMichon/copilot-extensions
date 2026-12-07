# Retained installer guardian: native Windows opt-in

The retained-child desktop regression requires a quiescent interactive Windows
desktop and an installed real `pythonw.exe`. It is outside the fast required lane:

```powershell
$env:COPILOT_EXTENSIONS_NATIVE_WINDOWS = '1'
try {
    python tools\run-plugin-tests.py agent-worktrees --allow-explicit-tiers --test-file tests\test_installer_guardian_windowless.py
} finally {
    Remove-Item Env:COPILOT_EXTENSIONS_NATIVE_WINDOWS
}
```

It observes the actual windowless parent image, two console-child/descendant
cycles, visible and Default Terminal windows, and foreground transitions. Its
timeout and owner-cancellation cases require pinned process handles to signal
exit and canonical cleanup custody to become available. Breakaway remains
refused; no resident service is installed or escaped from test containment.

The focused generated-parent startup case in `test_installer_guardian.py`
launches an isolated interpreter, without inherited future-annotation flags,
and loads a sibling through the actual generated prelude. Desktop observation
remains the separate opt-in check above.

The existing `test_python_installer_engine.py` teardown-fault regression injects
its first accounting failure inside the guardian, not through parent-only
monkeypatches. It checks frozen inputs, construction/retention exclusion,
descendant settlement and refusal to publish after the recovered teardown.
`test_installer_guardian.py` also launches from a real owning interpreter beyond
Windows' executable-token `MAX_PATH` limit.

Normal Fleet preparation retains its canonical runtime and both process-build
companions. `tools/test_run_standalone_tests.py` exercises that actual preparation
entry point while changing the original resources, then verifies the retained
wheel's exact bytes. The full development extra remains broader than the
dependency-free client; selected source distributions can still require a
platform's native build prerequisites.
