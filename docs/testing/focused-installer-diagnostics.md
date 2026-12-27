# Focused installer diagnostics

The separate manual `installer-diagnostics-acceptance.yml` workflow
runs the Worktrees capture, standalone producer,
caller-reference and retained guardian controls, followed by both real-UV construction variants
(capture disabled/enabled). Linux uses the canonical hardened, network-isolated
test-container wrapper; hosted Windows uses the existing native contained runner.
Both check out the dispatch's immutable source SHA without persisted credentials.
Windows pins the seasoned UV 0.13.1 release; Linux retains the canonical
container profile's independently pinned UV.
The existing locked, seasoned Dev Containers CLI preparation is shared with the
periodic Linux portfolio through `tools/setup_test_devcontainer_cli.py`.

This is optional candidate evidence, not required PR CI, promotion, rollout,
whole-portfolio Windows enrollment or installed/serving qualification. It does
not run the larger installer/monitor case, increase item/group/aggregate test
budgets, or opt into desktop observation. Platform/prerequisite skips are not
passes. The default derived-copy matrix and disabled Windows rotation remain
unchanged; no diagnostics jobs are added to their dispatch.

The native controls include open-but-unread parent pipes, a reading channel
alongside a blocked peer, bounded replay from the existing private capture,
recorded-range ordering, storage fallback, original-budget enforcement and
mode restoration. No-redundant-read controls distinguish the current in-memory
capture buffer from a real disk backlog. Bash controls retain Python reservation
whitespace and composed lease/diagnostic exit handling. These are assertions
to execute, not a claim that every native host has qualified them.
Caller controls also exercise missing/import-failed helper handling and native
exit preservation when caller stderr is full but the child's explicit output
destination remains healthy. Each of the six files retains its own sub-suite;
adding caller coverage does not extend any item, group or aggregate deadline.

## Agent MCP legacy footprint

In a disposable Linux container with its own reaping init and loopback-only
networking (for example, Docker `--init --network none`), use prepared `uv` and
private writable `python` and `uv-cache` stores under the scratch directory.
Qualify an unmodified packaged Agent MCP payload from Main with:

```bash
python tools/check-mcp-legacy-footprint.py <packaged-agent-mcp> --scratch <private-test-directory>
```

Container, init and network checks are sanity checks. The caller must select a
disposable guest without shared PID or networking namespaces.

The probe runs the actual legacy installer and uninstall in a fresh private
home with serving disabled. It compares the observed runtime root, resolver
directory and user command directory with `uninstall-profile.json`, lists
declared paths not emitted by this install choice, and verifies that generated
commands disappear while the observed coordination entries retain their
identities and fixture user data retains its bytes. The inventory fails rather
than truncating evidence at its entry, depth, aggregate byte or time limit.
Unconfirmed descendant
cleanup retains the fixture directory until the container owner settles it. A live
unattributed process is still a refusal; do not stop it to make this test
pass. This optional check does not qualify Windows or the Manager-owned
footprint, and is not a contributor PR prerequisite.
