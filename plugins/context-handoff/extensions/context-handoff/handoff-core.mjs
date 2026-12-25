// handoff-core.mjs -- SDK-free compatibility barrel for context-handoff.
//
// Re-exports the modular handoff core for extension.mjs, handoff-cli.mjs,
// clean-room probes, and tests. Implementation lives in focused single-
// responsibility modules:
//   - cli-runner.mjs        cross-platform CLI invocation & git env hygiene
//   - worktree-sync.mjs     lock- and rebase-safe worktree sync
//   - worktree-queries.mjs  worktree/session/head-alignment/hosting queries
//   - baton-store.mjs       payload codecs, file & dispatch baton stores
//   - handoff-consume.mjs   consume, resume formatting, head promotion
//   - handoff-trigger.mjs   worktree note, pickup signals, fallback, trigger
//   - handoff-abort.mjs     explicit task/file handoff cancellation

export {
  HANDOFF_CLI_PATH,
  resolveSystemCli,
  resolveRuntimePython,
  isolatedPythonArgs,
  runtimeEnvironment,
  runCli,
  runCliAsync,
  redactGitDiagnostics,
  sanitizedGitEnv,
  isProcessAlive,
  processStartTimeMs,
  copilotHome,
} from "./cli-runner.mjs";

export {
  waitForWorktreeSyncToSettle,
  attemptWorktreeSync,
  plainGitSync,
} from "./worktree-sync.mjs";

export {
  agentDispatchAvailable,
  agentWorktreesGet,
  agentWorktreesGetResult,
  safePathSegment,
  normalizeHandoffTitle,
  sessionBindingForSession,
  worktreeInfo,
  collectAdvisoryGitFacts,
  collectCliHandoffFacts,
  handoffDirFor,
  readStatusMonitorRegistry,
  checkHeadAlignment,
  retryStoredHandoffCutover,
  checkRepositoryHosting,
  listWorktreeSessions,
  getPreviousSession,
} from "./worktree-queries.mjs";

export {
  HANDOFF_META_PREFIX,
  HANDOFF_META_SUFFIX,
  makeHandoffMetadata,
  encodeHandoffPayload,
  decodeHandoffPayload,
  writeJsonAtomic,
  saveFileHandoff,
  readFileHandoff,
  markFileHandoffConsumed,
  consumeFileHandoffOnce,
  agentDispatchJson,
  abandonSupersededHandoffs,
  findHandoffTask,
  readTaskPayloadRaw,
  runAgentDispatchConsume,
  addHandoffClaim,
  releaseHandoffClaimIfTerminal,
  handoffDedupKey,
  dispatchHandoff,
  sessionStateHandoffPath,
  readSessionStateHandoff,
  writeSessionStateHandoff,
  markSessionStateHandoffConsumed,
  findTaskDeliveryCheckpoint,
  markDeliveryPromptInjected,
  findHandoffFile,
  recoverStoredHandoff,
  storeHandoff,
  buildSeedForStored,
} from "./baton-store.mjs";

export {
  consumeDispatchHandoffTask,
  consumeFileHandoff,
  formatConsumeResult,
  buildResumePrompt,
  promoteSuccessorHead,
} from "./handoff-consume.mjs";

export {
  noteHandoffInRecord,
  logHandoffPromptReceived,
  dispatchTaskConsumed,
  pickupSignals,
  manualFallbackInstructions,
  triggerHandoff,
} from "./handoff-trigger.mjs";

export {
  abortHandoffTask,
  cancelHandoffInRecord,
  abortFileHandoff,
} from "./handoff-abort.mjs";
