// agent-worktrees may need to initialize its runtime and scan session bindings
// before answering a query, especially during successor startup on Windows or
// under real machine load (observed 24-27s completions under load average
// 9-10 on a busy host -- the downstream tracker). 45s keeps real margin above
// that while still failing fast on a genuinely hung/missing binary. Override
// with AGENT_WORKTREES_QUERY_TIMEOUT_MS for unusual hosts.
const envOverride = Number(process.env.AGENT_WORKTREES_QUERY_TIMEOUT_MS);
export const AGENT_WORKTREES_QUERY_TIMEOUT_MS =
  Number.isFinite(envOverride) && envOverride > 0 ? envOverride : 45_000;

// Bounded budget for the fire-and-forget turn-1 seed-arrival hint.
// Never inherits interactive identity/provisioning allowances.
export const SEED_ARRIVAL_TIMEOUT_MS = 2000;
