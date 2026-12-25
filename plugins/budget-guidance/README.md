# Session quota

Enable `budget-guidance` and ask Copilot for your monthly quota. Its one
tool, `budget_guidance_session_quota`, calls the requesting session's
`rpc.quota.get()` on demand. No startup read, refresh, account fallback,
Python runtime or configuration is needed.

Call with `{}` for `premium_interactions` or set `category`. `monthly`
reports `status: "available"`, `providerId`, `quotaId`, `scope`, `entitlement`, `consumed`, `unit`,
`observedAt`, `cycleStart` and `resetOn` for a single matching authoritative
user snapshot. The observation and query must be within five minutes, the
period must be current, and the counters and measured reset must agree.
Otherwise `monthly.status` is `unavailable`, not zero. To disambiguate,
specify `providerId` and optionally `quotaId`.

`status: "captured"` means a filtered capture succeeded, not that monthly
figures are available. `capture.projection` retains the legacy snapshot and,
with an explicit provider, its selected evidence. Acquisition time does not
establish freshness. A missing RPC or failed identity check returns no
capture. Use `expectedLogin` and `expectedHost` (HTTPS origin) together to
check session identity before and after the read, not as an atomic account
binding. `timeoutSeconds` defaults to 10 and must be positive and at most 30.

## Upgrading

The plugin ID is unchanged. The budget CLI, adapters, setup, session writer,
pacing and routing advice have retired. Replace CLI calls with the session
tool; it does not consume saved readings. Upgrading the plugin does not
uninstall old commands, delete configuration, stop sessions or cancel
pending operations. Manage previous installations through their original
lifecycle owner. Context audits belong to `customizing-copilot`.
