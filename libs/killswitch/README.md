# agent-killswitch

Dependency-free, `mtime_ns`-cached **Two-Tier KillSwitch** library for
`copilot-extensions` (`docs/INVARIANTS.md` § KillSwitch Revertibility):

1. **Subsystem KillSwitches** (`hooks.pre_tool`, `hooks.anchor_guard`,
   `hooks.session_start`, `dispatch.allocations`, `dispatch.roles.<name>`,
   `updates.auto`, `daemons.<name>`) for instant operational diagnostics and
   break-glass recovery.
2. **Incremental Behavior GUID Table** (`tripped_guids`) so every behavior-changing
   check-in can wrap new logic cleanly while leaving the prior code path intact
   for `<1s` emergency revert without rolling back the installation:

```python
from agent_killswitch import tripped

if not tripped("fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"):
    return new_behavior()
else:
    return old_behavior()
```

## State & Overrides

- **Default file:** `~/.copilot-extensions/killswitches.yaml` (JSON is valid
  YAML 1.2, and simple hand-edited YAML block maps/lists are parsed with zero
  third-party dependencies; falls back to
  `~/.copilot-extensions/killSwitches/killswitch-table.json` if present).
- **Explicit path override:** `CE_KILLSWITCH_TABLE_FILE=/abs/path/table.json`.
- **Environment fast-path (zero disk I/O):**
  - `CE_KILLSWITCH="guid1,hooks.pre_tool"` (or `*` / `all`)
  - `CE_BREAKGLASS=1` (activates break-glass mode and pauses `hooks.pre_tool` /
    `hooks.anchor_guard`)
- **Fail-open:** Missing or malformed files never crash callers and default to
  untripped (`False`), emitting at most one deduplicated diagnostic per file
  modification. Both structured CLI mutations and hand-edited JSON lists/booleans
  are accepted.
