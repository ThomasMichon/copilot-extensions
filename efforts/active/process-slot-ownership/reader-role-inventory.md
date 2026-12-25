# Worktree reader roles and accounting boundaries

[Process Slot Ownership](README.md) | [Existing collector accounting](reader-role-accounting.md)

This Continuation C inventory describes the scoped Bridge, Picker, and mux
readers at source `219fec8a89`. A role identifies what work is performed; its
current owner and key identify where admission is enforced. Neither a
measurement key nor a generation fence is evidence that a native holder exited.

| Reader role | Existing owner and slot scope | Wall and fan-out evidence |
|---|---|---|
| `discovery-crawl` | [Bridge refresh owner](../../../plugins/agent-bridge/src/agent_bridge/routes/worktree_refresh.py): configured source within the refresh owner. Fleet and local-only lanes share the source holder in the same cache, independent of publication epochs. | [Crawl](../../../plugins/agent-bridge/src/agent_bridge/routes/worktrees.py): four reads per batch by default, not a daemon-wide cap; 30-second list and 60-second classified execution deadlines. The ten-second explicit waiter is an observation bound, not a command timeout. |
| `archive-record` | [Bridge archive inventory](../../../plugins/agent-bridge/src/agent_bridge/target_inventory.py): one request owns its roster and record reads. On local Windows the [native owner](../../../plugins/agent-bridge/src/agent_bridge/routes/worktree_inventory.py) shares a project slot with passive discovery; the request queues same-project reads before taking a fleet permit. | Four concurrent reads per archive request and a shared 30-second read budget. A Windows cleanup may outlive the caller's observation; it is not permission to start another read. Other platforms do not acquire this Windows slot. |
| `namespace-list` | [CLI namespace provider](../../../plugins/agent-bridge/src/agent_bridge/agent_registry_namespace.py): one retained enumeration per provider instance, with the namespace in its existing measurement key. | First admitted caller selects the execution timeout; later callers join independently. Cached enumeration or circuit suppression need not start a child. Resolve and ensure-ready are different operations. |
| `picker-loader` | [Picker `LiveLoader`](../../../worktree-manager/src/worktree_manager/production_picker/picker_tui/data_ssh.py): canonical source ID in a loader instance. [The current feed](../../../worktree-manager/src/worktree_manager/production_picker/picker_tui/loader_current_feed.py) is a cache-only following subscription, not another full refresh. | Finite source reads default to 20 seconds, with a separate classified path using at least 60 seconds. Feed initial and idle observations have separate bounds. The loader starts workers for selected sources; this is not a shared cap across Picker instances. |
| `status-reader` | [Mux status updater](../../../plugins/agent-worktrees/docs/cli-reference.md#off-the-paint-path-status-updater-psmux--tmux): the mux session owns its elected updater; the bar consumes cached options. | Default refresh interval is 15 seconds, not a native execution timeout. Election and next-tick retirement do not prove zero overlap when updater generations change. The paint path does not start a reader per render. |

These are observed owner scopes, not a new registry or a claim that different
callers using the same project already share a cross-daemon lease. Exact
worktree action probes and ad hoc CLI clients are out of this inventory.

## What can be accounted for today

[Namespace observation](../../../plugins/agent-bridge/src/agent_bridge/reader_observation.py)
already emits a content-free optional `reader_cpu_observation` event. Its
provider-local epoch, sampler identity and sequence distinguish attempts and
replacement. Keep command wall time, observed reader-tree CPU, and measured
collector wall/thread CPU separate. Collector sums carry known/unknown
contribution counts and lower-bound coverage. A cache hit or cancelled join
does not create another completed native attempt.

No corresponding comparable CPU total was established here for the other four
roles. Their deadlines, limits and custody evidence are not expected CPU costs
or samples. A wider consumer should preserve each producer's provenance and
mark missing, stale, or partial evidence explicitly rather than reporting zero,
renewing an old observation, or treating absence as process exit.

## Follow-through

The [finite namespace accounting report](../../../tools/performance/namespace_accounting_report.py)
reads an explicitly supplied newline-delimited telemetry export from stdin:

```shell
python tools/performance/namespace_accounting_report.py --since-ms 1000 --until-ms 2000 < export.jsonl
```

Supply a bounded export from the existing telemetry owner and an inclusive
start/exclusive end in epoch milliseconds. The report consumes at most
8 MiB, 20,000 complete records and 256 namespace/epoch scopes; a line above
64 KiB or an incomplete final line ends the scan and sets `limited`.
`invalid_records` counts invalid input; empty `epochs` means no usable
observations in the supplied export, not zero cost or an idle owner.

Each row retains the highest completed-attempt snapshot in that epoch.
`first_seen_at_ms` is the earliest in-window publication timestamp in the
scanned export for those counters, not the original collection time. A
cache copy can appear in the window even if the original event predates
it, so this field must not be used as evidence of freshness. The report
does not add snapshots, join provider epochs, or infer the current provider.
A same-counter cost conflict suppresses that snapshot.
Counts and lower bounds remain separate from process-tree CPU and command
wall time, and unknown contributions stay distinct from known zero.
No live collection, dump discovery, numeric CPU policy, fleet-wide admission,
or reclamation follows. Broader role coverage and exact-holder settlement
remain open in the parent plan.
