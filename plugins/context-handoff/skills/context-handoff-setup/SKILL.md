---
name: context-handoff-setup
description: >
  Diagnose missing context-handoff rules, extension tools or reminders.
  Trigger phrases include:
  - 'context-handoff not loading'
  - 'context-handoff extension missing'
  - 'handoff extension not working'
  - 'handoff guidance missing'
  - 'no handoff reminders'
  - 'generate_handoff_prompt missing'
  - 'trigger_handoff missing'
  - 'enable context-handoff'
  - 'set up context-handoff'
---

# Context Handoff Setup

The plugin has two independently loaded ambient components with no runtime
install step:

- Native plugin rules advertise continuity and preserve the transfer
  sequence even if extension registration fails.
- The **context-handoff extension** provides the live context-window monitor:
  token tracking + percentage-based 55%/70% defaults with optional repository
  config + `generate_handoff_prompt` / `save_handoff_prompt` /
  `consume_handoff` / `trigger_handoff`, plus `/handoff-continue` and
  `/resume-handoff`.

The extension is intentionally **process-manager agnostic**. It does not need
or install mux, tmux, psmux, or any other cutover runtime. External control
planes may act on the pending-handoff signals it emits, but they are not part
of this plugin's installation contract.

## How it loads

Check the selected plugin payload and trust policy. The CLI discovers
`rules/awareness.mdc` independently of
`extensions/context-handoff/extension.mjs`. No installed runtime, venv, binstub, copy to
`~/.copilot/extensions/`, `scripts/install.*`, or manifest is involved.

If extension registration fails, the enabled plugin payload still contains
`extensions/context-handoff/handoff-cli.mjs`. Resolve it relative to the
verified `COPILOT_PLUGIN_ROOT` (or an installed `context-handoff/plugin.json`
whose `name` is exactly `context-handoff`) and invoke it with `node`; do not
look for a PATH binstub or run an installer.

## Verify

In a fresh trusted session inspect `/instructions` for `context-handoff:awareness` and
`/skills list` for `context-handoff` (which carries the full rollover and fallback procedures). Check source and explicit opt-outs.
Missing generated guidance is expected. A leftover file from an older
payload is not current policy; do not use it or remove session history.

A loaded extension exposes `generate_handoff_prompt`, `save_handoff_prompt`,
`consume_handoff`, and `trigger_handoff`, and registers `/handoff-continue`
and `/resume-handoff`. `/extensions` lists `context-handoff` with source
**plugin**. It intentionally does **not** log a user-visible "Session started"
breadcrumb.
