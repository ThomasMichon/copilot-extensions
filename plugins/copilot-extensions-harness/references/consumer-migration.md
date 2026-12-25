# Retire previously projected guidance

Static instruction projection is retired. Plugins now ship static policy only
as plugin rules that load with the plugin, and computed facts only as
exact-session guidance. Updating a plugin does not delete copies that an older
projection tool committed into an adopting workspace. Package enablement and
stale guidance never expand the current assignment.

Before claiming that a workspace has migrated, obtain authority for this
workspace configuration change and use its normal writable-workspace and
review flow. This is not permission to change installed package code, update
services or begin source maintenance.

1. Find checked-in copies that the retired projection tool wrote: selector
   files under `.github/instructions/<plugin>/`, their full bodies and lock
   file under `.github/copilot/`, and any related ignore entries. Confirm each
   copy carries the old tool's managed marker for a plugin from this suite.
2. Preserve foreign, unmarked or locally changed policy. Resolve an ownership
   or content conflict with the workspace owner rather than deleting it.
3. Remove only the verified managed copies, their lock file and their ignore
   entries through the workspace's review flow. Keep hand-authored repository
   instructions.
4. Do not hand-edit `.github/instructions/agent-worktrees-generated/`.
   `agent-worktrees` removes its own untracked copies there at worktree
   creation, resume and session start.
5. Restart the affected session so old loaded guidance is not mistaken for the
   new configuration.

Do not enable `copilot-extensions-maintainer` as a migration workaround.
Ongoing maintenance remains an explicit opt-in and assignment. This procedure
is a source-level migration guide, not an automatic updater or rollout claim.