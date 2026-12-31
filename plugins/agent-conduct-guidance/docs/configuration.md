# Conduct configuration

Conduct is payload guidance, not a service or runtime. It has no operator
preference schema and no four-tier composed configuration.

## Payload configuration

The plugin's authored rules (`rules/*.mdc`), skill markdown and `plugin.json`
are versioned payload configuration, not operator preference layers. A loaded
plugin rule is a launch-time snapshot, not a hot reload.

## Operational state

The per-machine maintenance notice `~/.copilot-extensions/maintenance.json` is
owned operational state. Its version, status, owner, start and summary fields
never become preferences or new authority. See
[`examples/maintenance.json`](../examples/maintenance.json) for an inert
example.

## Retired model routing

The optional model-routing resolver, its schema and its example are retired.
The plugin no longer reads `.github/copilot/model-routing.json` or
`~/.copilot/model-routing.json`. An existing file is ignored; it causes no
error. You can delete it. The host selects models; this plugin does not.
