# Plugin Rules (`rules/*.mdc`)

Authoring and review contract for plugin-contributed rules. Read this with
[authoring-skills](../SKILL.md) and
[reviewing-customizations](../../reviewing-customizations/SKILL.md).

A plugin rule is static, plugin-owned instruction text that Copilot CLI loads
with the plugin at session start. It needs no hook, writer, launcher-injected
instructions directory or checked-in consumer copy. Behavior below was verified
on Copilot CLI 1.0.122; re-verify before relying on a newer runtime change.

## Discovery

These paths describe the suite's **legacy Copilot** packages. In Agent
Plugins, Copilot CLI rules instead live under `com.github.copilot/rules/`;
see [plugin formats](../../../references/plugin-formats.md).

- `plugin.json` may declare `rules` as a string, array or object of paths.
  When the field is absent or empty, the runtime scans `<plugin-root>/rules/`.
  Declared paths must stay inside the plugin root.
- Only files ending in `.mdc` are rules. Other files in the directory are
  ignored. A symlinked rule must resolve inside the rules directory.
- Each rule's id is `<plugin-name>:<file stem>`; `rules/session-guidance.mdc`
  in plugin `budget-guidance` is `budget-guidance:session-guidance`. Renaming
  the file changes the id and any user enable/disable state keyed on it.

## Frontmatter

```markdown
---
description: One-line summary of the standing rule.
alwaysApply: true
---

Rule body.
```

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `description` | string | yes | Shown in `/instructions`; a rule without it is invalid |
| `alwaysApply` | boolean | no (default `false`) | `true` loads the rule into every session |
| `globs` | string (comma-separated) or string array | no | File scope, mapped to the rule's `applyTo` |

An invalid rule (missing/non-string `description`, wrong field types,
unparseable frontmatter) is **skipped with a warning**; the session still
starts. A rule that silently fails to load is a defect, so validate in CI
rather than trusting startup.

### `alwaysApply: false` is off by default

A rule without `alwaysApply: true` -- including one that only sets `globs` --
is registered **disabled**. It loads only after a user enables it in
`/instructions`. Do not ship standing plugin policy as `alwaysApply: false`
and expect it to reach the model; use it only for opt-in guidance whose
absence is acceptable.

## House conventions

Each marketplace plugin needs a short, always-on discovery line that works
when enabled alone. Reuse an existing rule ID where possible. Say what the
plugin adds, when to **prefer** it and how to start. Name the expected PATH
command in backticks with a useful verb, or route the task to a shipped
skill or extension tool. For example: Prefer `agent-index` on PATH for indexed
search; check coverage with `status`, then `search` and verify hits at source. Keep
that cue in the owning plugin, not a consumer catalog or a sibling plugin.
Distinguish optional installations from available commands. Discovery
implies neither an installed runtime nor permission.
Use `--help` and task-time skills for procedures; retain applicable session
bindings and immediate safety boundaries. The suite's rule-source budget
is 30 KiB including frontmatter, counted as UTF-8 with LF line endings.

These keep rules parseable by the repository's lightweight frontmatter
validator and consistent with other always-on text:

- Write frontmatter in canonical single-line form: `description:` on one line,
  `alwaysApply: true`/`false` as a bare boolean, and `globs` as a quoted
  comma-separated string. Quote any `description` that contains `: ` or ` #`,
  starts with a YAML indicator, or would read as a boolean, null or number;
  prefer single quotes, and never use backslash escapes. No
  block scalars, anchors or multi-line values; the closing `---` stands alone.
- Plugin standing policy uses `alwaysApply: true`. Always write `alwaysApply`
  explicitly; `alwaysApply: false` is allowed only as a deliberate opt-in whose
  `description` says `Opt-in`.
- Keep bodies lean. Every enabled rule shares the model's context budget on
  every turn; put mechanics in a skill or doc and point at it.
- Never use Markdown links in a rule body. Like other custom-instruction text,
  linked files may be auto-loaded; reference paths with backtick code spans.
- State ownership once in the body as `[owner: <plugin>]` when the text could
  be mistaken for repository-owned policy.
- One topic per file, named for that topic (`rules/<topic>.mdc`).

## Choosing a delivery channel

| Content | Home |
|---------|------|
| Static plugin-owned standing policy every session needs | `rules/<topic>.mdc` with `alwaysApply: true` |
| Current readiness, configuration or topology | Static command hint and a bounded, read-only query when needed |
| Required launch-only evidence or existing machine binding | Bounded output-free `sessionStart` writer until equivalent recovery is proven |
| Task-time procedure | The owning skill; optional detail in `references/` |
| Explanation or inventory | Domain documentation, not another trigger |
| Occurrence-specific intervention | A circumstantial hook (see [circumstantial-hooks](circumstantial-hooks.md)) |

Do not duplicate the same policy text in a rule and a writer. There is no
static instruction projection channel: plugins do not copy guidance into
consumer checkouts. When migrating, remove the superseded template and hook in
the same change.

## Validation

`tools/check-plugin-rules.py` (an unconditional CI step; its contract tests are
`plugins/customizing-copilot/tests/test_shipped_plugin_rules.py`) checks every
shipped rule: canonical frontmatter with only the known keys, a string
`description` from the safe quoting subset, explicit boolean `alwaysApply`
(`false` only for a described opt-in), single-line string `globs`, a non-empty
body without Markdown links, and rule directories that stay inside their plugin
and hold only `.mdc` files.

The `reviewing-customizations` troubleshooting-index guard counts an
`alwaysApply: true` rule as ambient coverage, so a category's pointer belongs
in a rule.
