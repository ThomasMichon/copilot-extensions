// Lock- and rebase-safe worktree synchronization shared by force-tier and CLI.
import {
  closeSync, existsSync, ftruncateSync, linkSync, openSync, readFileSync,
  renameSync, statSync, unlinkSync, writeFileSync, writeSync,
} from "node:fs";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { gitStatusHasOutput } from "./git-status.mjs";
import {
  describeSyncError,
  execFileAsync,
  isolatedPythonArgs,
  isProcessAlive,
  processStartTimeMs,
  resolveRuntimePythonAsyncNoProvision,
  resolveSystemCliDescriptor,
  runtimeEnvironment,
  sanitizedGitEnv,
  withUnattendedSyncGitConfig,
} from "./cli-runner.mjs";

// (see attemptWorktreeSync's TOCTOU note on its two call sites).
async function rebaseInProgress(cwd) {
  const env = sanitizedGitEnv();
  try {
    const [mergeDir, applyDir] = await Promise.all([
      execFileAsync("git", ["rev-parse", "--git-path", "rebase-merge"], {
        cwd, encoding: "utf-8", timeout: 5000, env,
      }),
      execFileAsync("git", ["rev-parse", "--git-path", "rebase-apply"], {
        cwd, encoding: "utf-8", timeout: 5000, env,
      }),
    ]);
    return {
      inProgress: existsSync(resolve(cwd, mergeDir.stdout.trim()))
        || existsSync(resolve(cwd, applyDir.stdout.trim())),
      error: false,
    };
  } catch {
    // If we can't even ask git where its rebase state would live, treat that
    // the same as "not a git checkout" would have -- fail closed by
    // reporting in-progress rather than guessing.
    return { inProgress: true, error: true };
  }
}

// Best-effort, same-process-family serialization for attemptWorktreeSync's
// own check-then-sync window: a filesystem exclusive-create lock scoped to
// this worktree's git dir. This closes the realistic TOCTOU risk (this
// plugin's own force-tier and skill-guided sync paths racing each other
// across concurrent tool calls/sessions on the SAME worktree) but is
// deliberately honest about its limit -- it cannot and does not claim to
// serialize against an operator (or unrelated tool) running `git rebase` by
// hand at the exact wrong instant; no lock this plugin creates can compel an
// external actor to honor it. That residual, unavoidable-without-owning-
// agent-worktrees-itself gap is why rebaseInProgress() is still rechecked
// immediately before the sync exec even while this lock is held.
//
// STALE_LOCK_MS: an ultimate, last-resort fallback threshold ONLY for when
// the recorded holder's identity genuinely cannot be determined (its PID
// can't be parsed from the lock, its start time can't be queried, or
// querying process liveness itself errors) -- see `isProcessAlive` and
// `processStartTimeMs` below. The PRIMARY reclaim criterion is PROCESS
// IDENTITY (pid + start time), not age: an aged-but-still-running holder (a
// slow network, a suspended process -- not crashed) must never be reclaimed
// out from under itself, because that is exactly what forced the whole
// chain of release-side races rounds 16-20 kept surfacing (a resumed live
// holder finding its lock already replaced). Bare pid liveness alone is not
// enough either (round 23 finding): `process.kill(pid, 0)` only proves SOME
// process holds that pid right now, not that it is the SAME process that
// created the lock -- the OS can and does reuse pids. Comparing the
// holder's recorded START TIME against the CURRENT process occupying that
// pid distinguishes "still the same process, just slow" (never reclaim, no
// matter how old) from "a different process now recycling that pid" (safe
// to reclaim immediately, regardless of age).
const STALE_LOCK_MS = 60 * 60 * 1000;

// True if `pid` is still running. `process.kill(pid, 0)` sends no signal
// (POSIX) / merely checks accessibility (Windows via Node's libuv layer) --
// it only tests existence. Fails OPEN (reports alive) on any inability to
// tell (e.g. EPERM for a pid owned by another user), matching this whole
// lock's fail-closed philosophy: never reclaim on ambiguous evidence.
// Exported for waitForWorktreeSyncToSettle below, which needs the same
// liveness check to decide whether a still-present sync lock is worth

// its own token.
async function writeLockToken(fd) {
  writeFileSync(fd, `${process.pid}-unknown-pending`);
  const ownStartTime = await processStartTimeMs(process.pid);
  const token = `${process.pid}-${ownStartTime ?? "unknown"}-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  ftruncateSync(fd, 0);
  writeSync(fd, token, 0);
  return token;
}

// Exclusively creates lockPath and writes this process's full identity
// token into it (via writeLockToken), cleaning up (closing the fd,
// removing the lock) if anything after the exclusive create fails --
// round-32 finding, and its own "previously missed" follow-up: BOTH the
// fresh-create path AND the reclaim-success path in acquireLock below
// perform this exact sequence (each an independent act of becoming the
// new holder), and each needs the SAME cleanup-on-failure guarantee, not
// just the first one. Propagates the ORIGINAL openSync error (e.g.
// EEXIST) uncaught -- only a failure AFTER a successful create triggers
// cleanup here.
async function createLockWithToken(lockPath) {
  const fd = openSync(lockPath, "wx");
  try {
    const token = await writeLockToken(fd);
    return { fd, token };
  } catch (writeError) {
    // The exclusive create itself succeeded (this process now genuinely
    // OWNS lockPath), but finishing its token initialization failed --
    // without cleanup here, the caller never gets a `{fd, token}` to
    // release, leaking the fd and leaving a permanently-stuck lock behind
    // for every future sync attempt on this worktree.
    try { closeSync(fd); } catch { /* already closed */ }
    try { unlinkSync(lockPath); } catch { /* best-effort */ }
    throw writeError;
  }
}

async function acquireLock(lockPath) {
  // Ownership token written into the lock file's content, not just its
  // presence at a path -- see the release-time check in
  // withWorktreeSyncLock's finally block for why path-only ownership isn't
  // enough. See writeLockToken's and createLockWithToken's own doc
  // comments for the placeholder-first write sequence and the round-31/32
  // findings they close.
  try {
    return await createLockWithToken(lockPath);
  } catch (error) {
    if (error?.code !== "EEXIST") throw error;
    let holderPid = null;
    let holderStartTime = null;
    let observedContent = null;
    let readFailed = false;
    try {
      observedContent = readFileSync(lockPath, "utf-8");
      const match = observedContent.match(/^(\d+)-(\d+|unknown)-/);
      if (match) {
        holderPid = Number(match[1]);
        holderStartTime = match[2] === "unknown" ? null : Number(match[2]);
      }
    } catch {
      // Couldn't read the existing lock's content at all (permissions, a
      // transient I/O error, an unsupported filesystem) -- this is
      // DIFFERENT from a successful read that simply didn't parse a pid
      // (a corrupt/legacy lock format, handled by the age-only fallback
      // below). An unreadable lock provides no evidence the holder is
      // gone or old, so it must fail closed as contention, never fall
      // through to reclaim-by-age.
      readFailed = true;
    }
    let reclaimable = false;
    if (holderPid !== null) {
      if (!isProcessAlive(holderPid)) {
        // Confirmed dead -- always reclaimable, no age check needed.
        reclaimable = true;
      } else if (holderStartTime !== null) {
        // A live pid: compare start times to tell "still the same process"
        // from "a different process now recycling that pid". Query through
        // the SAME function used to record it, for measurement parity.
        const currentStartTime = await processStartTimeMs(holderPid);
        if (currentStartTime !== null && currentStartTime !== holderStartTime) {
          // Confirmed different process -- safe to reclaim regardless of
          // age; no ambiguity to wait out.
          reclaimable = true;
        }
        // Either the start times match (genuinely still the same process --
        // NEVER reclaim, no matter its age) or the current start time
        // couldn't be queried (ambiguous -- fail closed, do not reclaim).
      }
      // A live pid with no recorded start time (an older/foreign lock
      // format) has no basis for identity comparison -- fail closed
      // (never reclaim) rather than guessing from age alone (the exact
      // round-23 finding: age-based reclaim of a live-but-slow holder
      // reintroduces the very race this whole scheme exists to prevent).
    } else if (readFailed) {
      // Unreadable, not merely unparseable -- fail closed (see the comment
      // at the catch site above). Do NOT fall through to the age-only
      // heuristic: an unreadable lock is exactly as likely to belong to a
      // genuinely live holder as a stale one, and age alone cannot tell
      // them apart.
      reclaimable = false;
    } else {
      // Read succeeded but no parseable pid (a corrupt/legacy lock format)
      // -- fall back to the age-only heuristic as a last resort so a
      // genuinely unreadable-as-in-unparseable abandoned lock can still
      // self-heal eventually.
      let ageMs;
      try {
        ageMs = Date.now() - statSync(lockPath).mtimeMs;
      } catch {
        // Could not stat the lock we just failed to create exclusively --
        // NOT necessarily gone (a permission error, a transient FS issue,
        // or it vanishing between the failed open and this stat all look
        // the same here). Treating that ambiguity as reclaimable would
        // risk unlinking a lock another process re-created a moment ago.
        // Fail closed as contention instead -- a lock that is genuinely
        // gone will simply succeed to acquire on the NEXT attempt.
        ageMs = -Infinity;
      }
      reclaimable = ageMs > STALE_LOCK_MS;
    }
    if (!reclaimable) throw error;
    // Confirmed dead, confirmed a different process, or unparseable-and-old
    // -- reclaim it, but atomically: renaming lockPath AWAY (not unlinking
    // it) is the only step here the OS actually guarantees single-winner
    // semantics for. If two processes race to reclaim the SAME stale lock,
    // only one `renameSync` can succeed (the source path stops existing
    // the instant the first one wins); the loser's rename throws ENOENT and
    // it must NOT proceed to acquire -- an unconditional unlink+open here
    // (an earlier approach) let a second reclaimer delete the FIRST
    // reclaimer's fresh lock and acquire its own, letting both run
    // concurrently and defeating the whole point of the lock.
    //
    // The rename alone is not sufficient, though: it only guarantees ONE
    // winner among contenders racing on the SAME (still-stale) source --
    // it says nothing about WHAT was actually at that path when this
    // contender's rename ran. Two contenders can both read the same stale
    // lock and both decide "reclaimable" before either acts; if contender A
    // wins its rename+recreate first, contender B's rename (reached later)
    // would then claim A's brand-new ACTIVE lock instead of the original
    // stale one, and B would proceed to acquire concurrently with A. Verify
    // the claimed content still matches what this decision was based on
    // before proceeding -- a mismatch means someone else already won and
    // replaced it, so this contender must restore it (no-clobber) and
    // report contention rather than destroying an active lock.
    const graveyardPath = `${lockPath}.stale-${process.pid}-${Date.now()}`;
    try {
      renameSync(lockPath, graveyardPath);
    } catch {
      // Lost the race to reclaim (someone else's rename won first, or the
      // lock is already gone/held again) -- this is genuine contention,
      // not something to retry past.
      throw error;
    }
    let claimedContent;
    try {
      claimedContent = readFileSync(graveyardPath, "utf-8");
    } catch {
      claimedContent = null;
    }
    // Only verify when the initial read actually succeeded -- if it didn't
    // (a rare transient failure, distinct from "couldn't parse"), there is
    // no real baseline to compare against, and the age-based fallback
    // decision above already accounted for that case on its own terms.
    if (observedContent !== null && claimedContent !== observedContent) {
      // Claimed something OTHER than the stale lock this decision was
      // based on -- restore it (see restoreClaimedLock's own doc comment)
      // rather than destroying whatever is actually there now, then
      // report contention.
      restoreClaimedLock(graveyardPath, lockPath);
      throw error;
    }
    try { unlinkSync(graveyardPath); } catch { /* best-effort cleanup */ }
    // Only the single winning reclaimer reaches here, so this create is
    // guaranteed fresh -- no residual race with another reclaimer. Uses
    // the SAME cleanup-on-failure create+token sequence as the
    // fresh-create path above (createLockWithToken) -- this is an
    // independent act of becoming the new holder, with its own freshly-
    // computed token, and needs the same guarantee against leaking a
    // descriptor/placeholder if token initialization fails here too
    // ("previously missed" round-33 follow-up to round 32's fix, which
    // only covered the fresh-create path).
    return await createLockWithToken(lockPath);
  }
}

// Resolves the shared per-worktree sync-lock path (the same lock
// attemptWorktreeSync's own withWorktreeSyncLock uses), so any OTHER
// caller that needs to observe (not acquire) that lock -- e.g.
// waitForWorktreeSyncToSettle below -- resolves it identically rather than
// duplicating the git invocation.
async function resolveWorktreeSyncLockPath(cwd) {
  const gitPath = await execFileAsync(
    "git", ["rev-parse", "--git-path", "context-handoff-sync.lock"],
    { cwd, encoding: "utf-8", timeout: 5000, env: sanitizedGitEnv() },
  );
  return resolve(cwd, gitPath.stdout.trim());
}

async function withWorktreeSyncLock(cwd, fn) {
  let lockPath;
  try {
    lockPath = await resolveWorktreeSyncLockPath(cwd);
  } catch {
    // Can't even resolve the lock location -- fail closed the same way the
    // rebase check does, rather than proceeding unserialized.
    return {
      attempted: false,
      synced: false,
      reason: "could not resolve a lock path for this worktree; automatic sync was skipped to be safe",
    };
  }
  let lock;
  try {
    lock = await acquireLock(lockPath);
  } catch (error) {
    // acquireLock only ever re-throws non-EEXIST errors verbatim (see its
    // own doc comment) -- an EEXIST-rooted throw means genuine contention
    // (another sync attempt currently holds this lock, or holds a lock this
    // invocation could not confidently reclaim). Anything else (a
    // permissions error, an unsupported filesystem, disk I/O) is a
    // DIFFERENT failure mode entirely and must not be misreported as
    // routine contention -- that would hide the real cause from anyone
    // reading `reason` and make a persistent, non-contention failure look
    // like harmless lock-busy noise. Both cases still skip the sync (never
    // proceed unserialized), but the reason now says which happened.
    const isContention = error?.code === "EEXIST";
    return {
      attempted: false,
      synced: false,
      reason: isContention
        ? "another sync attempt for this worktree is already in progress; automatic sync was skipped"
        : `could not acquire the worktree sync lock (${error instanceof Error ? error.message : String(error)}); automatic sync was skipped to be safe`,
    };
  }
  try {
    return await fn();
  } finally {
    try { closeSync(lock.fd); } catch { /* best-effort */ }
    releaseLock(lockPath, lock.token);
  }
}

// Polls the SAME shared worktree-sync lock attemptWorktreeSync itself
// acquires, WITHOUT ever trying to acquire it -- a read-only observer for a
// caller on either side of a handoff cutover that needs to know "is a sync
// still genuinely in flight for this worktree right now?" before it reads
// or trusts the working tree's contents:
//   - the predecessor's force-tier trigger (extension.mjs's
//     autoForceHandoff) uses this to decide when it is safe to arm live
//     pickup, instead of a blind fixed-duration wait;
//   - a successor's consume_handoff call uses this defensively at startup,
//     in case pickup was armed (or a manual /consume-handoff was run)
//     while the predecessor's sync was still settling.
// Bounded by `timeoutMs` regardless of outcome -- a slow/unreachable
// remote must never turn this into an unbounded wait on EITHER side. Never
// reclaims or otherwise mutates the lock; that remains attemptWorktreeSync's
// own job alone.
//
// Start-barrier note (`startGraceMs`): attemptWorktreeSync's own path to
// actually creating the lock file has several async steps of its own
// (resolving the lock path, querying the holder's own start time) -- a
// caller that KNOWS it just dispatched a sync attempt a moment ago (the
// force-tier's own beforeArmPickup, the only caller that can make that
// claim) could otherwise observe "no lock file yet" and wrongly conclude
// "already settled" before the sync even had a chance to register itself.
// Passing a nonzero `startGraceMs` makes that caller's early
// absent/unparseable readings NOT trusted as settled until either genuine
// evidence of a live holder is observed (no further grace needed from
// then on) or the grace window itself elapses. Defaults to 0 (trust the
// very first reading immediately) for a caller with NO such certainty --
// e.g. consume_handoff's defensive startup check, which has no reason to
// believe a sync is in flight at all and must stay fast in the overwhelmingly
// common case where none is.
//
// Fail-closed on read errors: readFileSync failing with anything OTHER
// than ENOENT (permissions, a sharing violation, transient I/O) proves
// NOTHING about whether a sync is in flight -- it is silently skipped as
// an inconclusive reading (never counted as "absent") rather than treated
// as evidence of settlement, so a genuinely-still-active lock this
// process merely failed to read once cannot be mistaken for "done".
// Present-but-unparseable content is treated the SAME way -- ALWAYS
// inconclusive, never settled, regardless of any grace window -- since
// the lock briefly holds non-final content between its own exclusive
// create and its full identity token being written (see acquireLock's
// placeholder-write comment); only a genuinely ABSENT lock (ENOENT) can
// ever be trusted quickly.
// A confirmed-dead holder only proves no process currently holds the
// lock -- it does NOT prove the worktree itself is consistent (a process
// can crash mid-rebase and leave .git/rebase-merge or a half-applied
// conflict behind), so that case additionally checks for an in-progress
// rebase and reports it via `needsInspection` rather than implying the
// tree is trustworthy.
export async function waitForWorktreeSyncToSettle(cwd, { timeoutMs = 15000, pollMs = 500, startGraceMs = 0 } = {}) {
  let lockPath;
  try {
    lockPath = await resolveWorktreeSyncLockPath(cwd);
  } catch {
    // Not a git worktree, or git itself unavailable -- nothing to wait on.
    return { waited: false, settled: true, reason: "could not resolve a lock path for this worktree" };
  }
  const deadline = Date.now() + Math.max(0, timeoutMs);
  const startGraceDeadline = Date.now() + Math.min(Math.max(0, startGraceMs), Math.max(0, timeoutMs));
  const gracePollMs = Math.min(pollMs, 100);
  let everObservedLive = false;
  for (;;) {
    let content = null;
    let inconclusive = false;
    try {
      content = readFileSync(lockPath, "utf-8");
    } catch (error) {
      if (error?.code !== "ENOENT") {
        // Any read failure OTHER than "genuinely does not exist"
        // (permissions, a sharing violation, transient I/O) proves
        // NOTHING about whether a sync is in flight -- treating it the
        // same as "absent" could conclude settled while an active lock
        // is actually still there, just unreadable to THIS read attempt.
        inconclusive = true;
      }
      // ENOENT: content stays null, meaning genuinely absent (below).
    }
    if (!inconclusive && content !== null) {
      const match = content.match(/^(\d+)-(\d+|unknown)-/);
      const holderPid = match ? Number(match[1]) : null;
      if (holderPid !== null && isProcessAlive(holderPid)) {
        everObservedLive = true;
        // Fall through to poll again -- waiting for it to clear.
      } else if (holderPid !== null) {
        // Present, parseable, confirmed dead -- see this function's own
        // doc comment for why that alone is not proof of a consistent
        // worktree. Treat an inability to even ask git the same way as
        // rebaseState.inProgress itself does elsewhere in this file --
        // fail closed (needsInspection: true) rather than assume clean.
        const rebaseState = await rebaseInProgress(cwd);
        // Round-32 finding: that await gave another contender time to
        // reclaim this EXACT dead lock and start a genuinely NEW, live
        // sync -- re-read before trusting the "settled" conclusion this
        // decision was based on. A mismatch means someone else has since
        // acted on it; fall through to the poll loop instead of returning
        // stale information, so the NEXT iteration re-evaluates the
        // CURRENT state (which may immediately show live, correctly
        // setting everObservedLive and waiting for it to clear).
        let recheckContent = null;
        try {
          recheckContent = readFileSync(lockPath, "utf-8");
        } catch { /* absent now -- also handled by falling through */ }
        if (recheckContent === content) {
          return {
            waited: true,
            settled: true,
            reason: "holder-dead",
            needsInspection: rebaseState.inProgress || rebaseState.error,
          };
        }
        inconclusive = true;
      } else {
        // Present but UNPARSEABLE -- ALWAYS inconclusive (see doc
        // comment), never settled from this reading alone, regardless of
        // any grace window already elapsed.
        inconclusive = true;
      }
    }
    if (!inconclusive && content === null) {
      if (everObservedLive) {
        // Was genuinely observed live at least once, and is now
        // genuinely absent -- this really is settled (released cleanly
        // since we last saw it in flight), not a startup artifact.
        return { waited: true, settled: true, reason: "lock-absent-after-live" };
      } else if (Date.now() >= startGraceDeadline) {
        // Never once observed live, and the startup grace window (zero
        // by default) has fully elapsed -- genuinely nothing in flight
        // (never started, or genuinely absent from before this wait
        // began).
        return { waited: true, settled: true, reason: "lock-absent" };
      }
    }
    // Still within an opted-in startup grace window with no live evidence
    // yet, an inconclusive/unparseable/read-error reading this iteration,
    // or observed live and still waiting for it to clear -- keep polling.
    if (Date.now() >= deadline) {
      return { waited: true, settled: false, reason: "timeout" };
    }
    const nextPollMs = everObservedLive ? pollMs : gracePollMs;
    await sleep(Math.min(nextPollMs, Math.max(0, deadline - Date.now())));
  }
}

// Releases a worktree sync lock atomically against a concurrent reclaimer,
// rather than a separate read-then-unlink (itself a TOCTOU: another
// invocation could reclaim and replace the path after the read returns this
// invocation's own token but before the unlink runs, letting this invocation
// delete the new holder's active lock). `renameSync` atomically CLAIMS
// whatever is at `lockPath` right now -- the same single-winner guarantee
// `acquireLock`'s reclaim step relies on -- so the content check below only
// ever inspects content this invocation has already exclusively taken
// possession of; nothing else can be racing over the SAME bytes by the time
// it runs.
//
// The "claimed content isn't ours" branch below is now structurally rare:
// acquireLock only ever reclaims a CONFIRMED-DEAD holder (by pid liveness),
// or an unreadable/corrupt lock as a last resort -- a genuinely live holder
// (however long it has been running) is never reclaimed out from under
// itself, so this invocation reaching its own release after being displaced
// should no longer happen in normal operation. It remains as defense in
// depth for the corrupt-lock fallback path.
// Restores a claimed (renamed-away) lock's content back to its original
// path via a no-clobber `linkSync` (never `renameSync`, which silently
// overwrites an existing destination on POSIX and could clobber a fresh
// lock a THIRD actor created at `lockPath` in the interim). Shared by
// `acquireLock`'s reclaim-verification and `releaseLock`'s foreign-content
// restore, which both hit this exact situation. Returns true if the
// restore succeeded, false otherwise -- the caller decides in EITHER case
// whether it is safe to remove `claimedPath` (only when the restore
// succeeded, or the failure was the expected "already re-occupied" EEXIST
// case; any OTHER `linkSync` failure falls back to a read + no-clobber
// EXCLUSIVE-create write, since `linkSync` can fail for reasons OTHER than
// "already occupied" too -- e.g. `ENOTSUP`/`EPERM` on a filesystem without
// hard-link support -- so its failure alone is never proof `lockPath` is
// actually empty; only an exclusive-create's own `EEXIST` is. A plain
// `renameSync` fallback here would silently replace a genuinely active
// lock in exactly that case, which is the bug this now avoids).
function restoreClaimedLock(claimedPath, lockPath) {
  try {
    linkSync(claimedPath, lockPath);
  } catch (error) {
    if (error?.code === "EEXIST") {
      // Expected/benign: someone else already re-acquired that path since
      // the claim -- the claimed copy is now a redundant duplicate, safe
      // to drop by the caller.
      try { unlinkSync(claimedPath); } catch { /* already gone */ }
      return true;
    }
    // Any OTHER linkSync failure (permissions, an unsupported filesystem,
    // cross-device link, I/O) does NOT prove lockPath is empty -- fall
    // back to a read + exclusive-create write (`wx`, atomic on both POSIX
    // and Windows: fails with EEXIST if the destination already exists,
    // exactly like linkSync's own EEXIST signal, but without requiring
    // hard-link support).
    let content;
    try {
      content = readFileSync(claimedPath, "utf-8");
    } catch {
      // Can't even read our own claimed copy -- nothing left to restore
      // FROM. Fail closed.
      return false;
    }
    let fd;
    try {
      fd = openSync(lockPath, "wx");
    } catch (writeError) {
      if (writeError?.code === "EEXIST") {
        // Same benign case as linkSync's EEXIST above: someone else
        // already re-occupied lockPath since the claim.
        try { unlinkSync(claimedPath); } catch { /* already gone */ }
        return true;
      }
      // Truly could not restore either way -- fail closed, leaving the
      // orphaned copy at claimedPath as the only remaining trace rather
      // than losing it outright.
      return false;
    }
    try {
      writeFileSync(fd, content);
    } catch {
      // Exclusive create succeeded but the write itself failed --
      // lockPath now exists (possibly empty or partially written) while
      // claimedPath still holds the real content. Fail closed rather
      // than let this escape uncaught (violating this function's
      // documented true/false contract) and preserve claimedPath as the
      // only trustworthy remaining copy, matching every other failure
      // branch in this function.
      try { closeSync(fd); } catch { /* already closed */ }
      return false;
    }
    try { closeSync(fd); } catch { /* already closed */ }
    try { unlinkSync(claimedPath); } catch { /* already gone */ }
    return true;
  }
  // linkSync succeeded: lockPath now has a second name for the SAME
  // content via the hard link -- safe to drop the claimedPath name.
  try { unlinkSync(claimedPath); } catch { /* already gone */ }
  return true;
}

function releaseLock(lockPath, token) {
  const claimedPath = `${lockPath}.release-${process.pid}-${Date.now()}`;
  try {
    renameSync(lockPath, claimedPath);
  } catch {
    // Nothing at that path to claim -- already released, or reclaimed and
    // released again by someone else. Either way, not this invocation's to
    // touch.
    return;
  }
  let content;
  try {
    content = readFileSync(claimedPath, "utf-8");
  } catch {
    // Unexpected: we just renamed it into existence ourselves. We cannot
    // tell whether this was our own lock or a foreign one already
    // reclaimed since -- but either way, leaving lockPath (the canonical
    // path) empty here would let a third invocation acquire concurrently
    // with whatever this claim actually represented. Restore it rather
    // than guess.
    restoreClaimedLock(claimedPath, lockPath);
    return;
  }
  if (content === token) {
    // Genuinely our own lock, being released as intended -- lockPath is
    // MEANT to end up empty here (that is the whole point of a release),
    // so unlike every other catch in this pair of functions, this one is
    // NOT a "must restore" situation: a failed cleanup below only leaves
    // harmless orphaned garbage at claimedPath, never a live/ambiguous
    // lock, since lockPath is already correctly vacated by the rename
    // above regardless of what happens to the orphan copy's name.
    try { unlinkSync(claimedPath); } catch { /* already gone */ }
    return;
  }
  // Claimed content that is NOT this invocation's own token -- this
  // invocation ran long enough that another one reclaimed the path as
  // stale and is (or was) actively using it. Restore it (see
  // restoreClaimedLock's own doc comment for why linkSync, not renameSync).
  restoreClaimedLock(claimedPath, lockPath);
}

// Async-only twin of resolveRuntimePython's `resolve()` step, for a caller
// that must never block the event loop (see attemptWorktreeSync below).
// Always behaves as allowProvision:false -- an unprovisioned runtime is
// reported as not-found, never waited on with a blocking provision step.

// dirty, syncing is skipped entirely rather than risking an unsupervised
// commit of unrelated edits or untracked secrets (the same risk an agent-guided
// blanket commit could hit, but here there is no agent to scope it). Only a
// worktree that is already clean gets synced.
//
// --ignored --untracked-files=all matches this repo's own established
// dirty-check safety pattern
// (customizing-copilot/skills/reviewing-customizations/scripts/
// scan_plugin_sources.py's _payload_is_clean): plain `--porcelain` omits
// ignored files entirely and collapses an untracked directory to one
// summary line, and can also be suppressed entirely for untracked files
// by a local `status.showUntrackedFiles=no` config -- any of which would
// let real content (including an ignored/untracked secret-adjacent file
// that could collide with what the sync brings in) slip through as
// "clean". This deliberately over-rejects (e.g. an ordinary ignored
// build/dependency directory also blocks a sync attempt) in favor of the
// same fail-closed philosophy this whole function already follows for any
// other uncommitted state. Extracted so it can run INSIDE the worktree
// sync lock (see attemptWorktreeSync below) rather than before it -- a
// review finding: checking cleanliness before acquiring the lock left a
// window where a file could become dirty between the check and the
// locked sync actually running.
async function worktreeIsDirty(cwd) {
  return gitStatusHasOutput(cwd, sanitizedGitEnv());
}

// Fully async (execFile, not execFileSync/runCli) end to end: this is invoked
// synchronously at the top of a fire-and-forget async function
// (autoForceHandoff) before its first await, so any blocking child-process
// call here would freeze the SDK event loop for the length of that call
// regardless of the caller's own fire-and-forget intent.
export async function attemptWorktreeSync(cwd) {
  return withWorktreeSyncLock(cwd, () => attemptWorktreeSyncLocked(cwd));
}

// The locked portion of attemptWorktreeSync: rebase check through the actual
// Fallback for a payload-only context-handoff installation with no sibling
// agent-worktrees payload available (or an unresolvable one): a plain
// sanitized-env fetch + rebase onto the remote's default branch, aborting
// cleanly on conflict. Mirrors the same conflict-safety contract
// agent-worktrees' own `git sync` provides (never leaves a conflicted
// rebase-merge state behind), just without agent-worktrees' own richer
// diagnostics. Exported for direct testability: resolveSystemCliDescriptor
// resolves against the real on-disk sibling `agent-worktrees` plugin, which
// always exists in this monorepo checkout, so this path can't be reached
// end-to-end from attemptWorktreeSync in-repo without genuinely uninstalling
// that sibling -- test this function directly instead.
export async function plainGitSync(cwd) {
  const env = withUnattendedSyncGitConfig(sanitizedGitEnv());
  const timeout = 20000;
  // `agent-worktrees`' own managed sync explicitly skips a detached
  // worktree; this fallback must match that, not just mirror its conflict
  // safety. `git rebase origin/<branch>` is valid while detached (it moves
  // the detached HEAD, not any branch), which is not what a "sync onto the
  // default branch" caller expects and could leave commits unreachable
  // once HEAD moves again. `symbolic-ref -q` exits nonzero (throws here)
  // exactly when HEAD is detached, with no output parsing needed.
  let currentBranch;
  try {
    const { stdout } = await execFileAsync(
      "git", ["symbolic-ref", "-q", "--short", "HEAD"],
      { cwd, encoding: "utf-8", timeout: 5000, env },
    );
    currentBranch = stdout.trim();
  } catch {
    return {
      attempted: false,
      synced: false,
      reason: "worktree HEAD is detached; the plain-git sync fallback never rebases a detached checkout",
    };
  }
  // Resolve the CONFIGURED remote for the current branch (a review finding:
  // hardcoding "origin" silently fails to sync a checkout whose tracking
  // remote is named differently, e.g. "upstream") -- falls back to
  // "origin" only when no tracking remote is configured, matching the
  // managed path's own `RepoConfig.remote` default.
  let remote = "origin";
  try {
    const { stdout } = await execFileAsync(
      "git", ["config", `branch.${currentBranch}.remote`],
      { cwd, encoding: "utf-8", timeout: 5000, env },
    );
    const configured = stdout.trim();
    if (configured) remote = configured;
  } catch {
    // No configured tracking remote -- "origin" default stands.
  }
  let defaultBranch;
  try {
    // Authoritative: ask the REMOTE directly via `ls-remote --symref` (a
    // review finding: the local `origin/HEAD` symref below is a CACHE --
    // it can remain pointed at the remote's OLD default branch after the
    // remote changes it, silently fetching/rebasing onto the wrong branch
    // while reporting success). This is already a network round-trip, so
    // it costs nothing extra over the fetch this function performs anyway,
    // and matches the authoritative resolver's own ordering
    // (agent-worktrees' `status_bar_cli.py`'s `_resolve_remote_default_branch`).
    const { stdout } = await execFileAsync(
      "git", ["ls-remote", "--symref", remote, "HEAD"],
      { cwd, encoding: "utf-8", timeout, env },
    );
    const match = stdout.match(/^ref:\s*refs\/heads\/(\S+)\s+HEAD/m);
    defaultBranch = match ? match[1] : null;
  } catch {
    defaultBranch = null;
  }
  if (!defaultBranch) {
    try {
      // The `ls-remote --symref` query above failed outright (network
      // issue, or a remote that doesn't answer symref queries) -- try
      // `git remote show <remote>` next: it ALSO asks the remote directly
      // (still authoritative, not a local cache), so prefer it over the
      // possibly-stale `origin/HEAD` symref below.
      const { stdout } = await execFileAsync(
        "git", ["remote", "show", remote],
        { cwd, encoding: "utf-8", timeout, env },
      );
      const match = stdout.match(/HEAD branch:\s*(\S+)/);
      defaultBranch = match && match[1] !== "(unknown)" ? match[1] : null;
    } catch {
      defaultBranch = null;
    }
  }
  if (!defaultBranch) {
    // Both direct remote queries failed outright (e.g. genuinely
    // unreachable network) -- a review finding: falling back to the local
    // `origin/HEAD` cache here can silently sync onto the WRONG branch (it
    // may still name the remote's OLD default after a rename) while still
    // reporting success. Report unsynced instead of guessing from a value
    // that cannot be confirmed authoritative.
    return {
      attempted: true,
      synced: false,
      reason: "could not confirm the remote's default branch (both direct remote queries failed); the plain-git sync fallback does not guess from a possibly-stale local cache",
    };
  }
  try {
    await execFileAsync(
      "git", ["fetch", remote, defaultBranch],
      { cwd, encoding: "utf-8", timeout, env },
    );
    // Recheck immediately before the rebase exec -- this fallback is
    // reached only after attemptWorktreeSync's own earlier rebase check,
    // and the remote-discovery + fetch awaits above are exactly the kind of
    // gap another process could start a rebase in. Skipping here (rather
    // than proceeding into the catch's unconditional `git rebase --abort`)
    // avoids cancelling a rebase this call did not start.
    const recheck = await rebaseInProgress(cwd);
    if (recheck.inProgress || recheck.error) {
      return {
        attempted: false,
        synced: false,
        reason: "a rebase started in this worktree just before the plain-git sync; it was skipped rather than touching an in-progress rebase",
      };
    }
    // Same recheck-immediately-before-exec pattern, for dirtiness: the
    // fetch above is another gap where a file could become dirty, and a
    // local `rebase.autoStash` config would otherwise let `git rebase`
    // silently stash/pop unreviewed content instead of refusing to run.
    if (await worktreeIsDirty(cwd)) {
      return {
        attempted: false,
        synced: false,
        reason: "the worktree became dirty just before the plain-git sync; it was skipped rather than risking rebase.autoStash moving unreviewed content",
      };
    }
    await execFileAsync(
      // --no-autostash: the recheck immediately above narrows but cannot
      // fully close the dirty-tree TOCTOU (a file could still become dirty
      // in the instant between that check and this exec) -- a repository
      // or user `rebase.autoStash=true` config would otherwise let this
      // automatic path silently stash/pop that content instead of failing,
      // contrary to the whole clean-tree safety gate's intent. Explicitly
      // disabling it makes a race fail loudly instead of moving unreviewed
      // local content.
      "git", ["rebase", "--no-autostash", `${remote}/${defaultBranch}`],
      { cwd, encoding: "utf-8", timeout, env },
    );
    return { attempted: true, synced: true, reason: null };
  } catch (error) {
    // Never leave a conflicted rebase-merge state for the successor to
    // inherit -- same conflict-safety contract as agent-worktrees' own
    // sync helper. Only reachable once the recheck above has already
    // confirmed no pre-existing rebase, so any abort here can only ever be
    // cancelling the rebase this same call just started (a real conflict),
    // never one it did not start.
    try {
      await execFileAsync("git", ["rebase", "--abort"], { cwd, encoding: "utf-8", timeout: 5000, env });
    } catch { /* nothing to abort, or abort itself failed -- best-effort */ }
    return {
      attempted: true,
      synced: false,
      reason: `plain-git sync failed: ${describeSyncError(error)}`,
    };
  }
}

// sync exec. Split out so the lock (withWorktreeSyncLock) wraps this
// function's entire body -- including the dirty-tree check, which now runs
// AFTER the lock is held rather than before (a review finding: checking
// before acquiring the lock left a window for a file to become dirty
// between the check and the locked sync actually running).
async function attemptWorktreeSyncLocked(cwd) {
  let dirty;
  try {
    dirty = await worktreeIsDirty(cwd);
  } catch (error) {
    return {
      attempted: false,
      synced: false,
      reason: `could not inspect worktree status; automatic sync was skipped: ${describeSyncError(error)}`,
    };
  }
  if (dirty) {
    return {
      attempted: false,
      synced: false,
      reason: "worktree has uncommitted, untracked, or ignored content; automatic sync never commits, so it was skipped",
    };
  }
  // A rebase can be paused at a clean step (e.g. `edit`), which reports a
  // clean `git status --porcelain` even though a rebase is genuinely in
  // progress. Proceeding to sync in that state would let the sync helper's
  // own failure-path `git rebase --abort` cancel a rebase this session
  // never started -- never our call to make. `--git-path` resolves the
  // correct per-worktree location for either rebase strategy.
  //
  // The worktree sync lock serializes this plugin's OWN concurrent sync
  // attempts (e.g. the force-tier and skill-guided paths racing on the same
  // worktree), but it cannot compel an external actor (a human, or an
  // unrelated tool) to honor it -- that residual gap is why
  // `rebaseInProgress` is still rechecked immediately before the sync exec.
  const rebaseState = await rebaseInProgress(cwd);
  if (rebaseState.inProgress || rebaseState.error) {
    return {
      attempted: false,
      synced: false,
      reason: rebaseState.error
        ? "could not determine rebase state; automatic sync was skipped to be safe"
        : "a rebase is already in progress in this worktree; automatic sync never touches an in-progress rebase, so it was skipped",
    };
  }
  let resolved;
  try {
    resolved = resolveSystemCliDescriptor("agent-worktrees");
  } catch {
    // No sibling agent-worktrees payload resolves (e.g. a payload-only
    // context-handoff installation) -- fall back to a plain sanitized-env
    // git fetch/rebase rather than reporting the sync unavailable outright.
    return plainGitSync(cwd);
  }
  const timeout = 20000;
  try {
    if (resolved.pluginRoot) {
      const env = withUnattendedSyncGitConfig(sanitizedGitEnv(
        runtimeEnvironment({ ...process.env }, resolved.pluginRoot),
      ));
      // allowProvision: false, structurally -- this async resolver never
      // takes the (execFileSync-based, up-to-RUNTIME_PROVISION_TIMEOUT_MS)
      // provisioning path at all; an unprovisioned runtime throws
      // immediately instead.
      const python = await resolveRuntimePythonAsyncNoProvision(
        resolved, env, cwd, timeout,
      );
      if (resolved.payloadRootEnv) {
        env[resolved.payloadRootEnv] = resolved.pluginRoot;
      }
      // Recheck immediately before the actual sync subprocess launch --
      // narrows (never fully closes) the TOCTOU window noted above, since
      // this is the last point before the exec that could abort a rebase.
      // Also recheck dirtiness here: the delegated `agent-worktrees git
      // sync`'s own clean-tree check uses bare `git status --porcelain`
      // (not this file's stricter --ignored/--untracked-files=all check),
      // and its rebase does not disable rebase.autoStash on its own --
      // content created in the runtime-resolution gap above could
      // otherwise be silently stashed/rebased by the delegated call,
      // bypassing this path's own fail-closed safety. GIT_CONFIG_* above
      // covers the autostash half; this recheck covers the dirty half.
      const recheck = await rebaseInProgress(cwd);
      if (recheck.inProgress || recheck.error) {
        return {
          attempted: false,
          synced: false,
          reason: "a rebase started in this worktree just before sync; automatic sync never touches an in-progress rebase, so it was skipped",
        };
      }
      if (await worktreeIsDirty(cwd)) {
        return {
          attempted: false,
          synced: false,
          reason: "the worktree became dirty just before sync; it was skipped rather than letting the delegated sync touch it",
        };
      }
      await execFileAsync(
        python,
        isolatedPythonArgs(resolved.module, ["git", "sync"]),
        { cwd, timeout, env, encoding: "utf-8" },
      );
    } else {
      const recheck = await rebaseInProgress(cwd);
      if (recheck.inProgress || recheck.error) {
        return {
          attempted: false,
          synced: false,
          reason: "a rebase started in this worktree just before sync; automatic sync never touches an in-progress rebase, so it was skipped",
        };
      }
      if (await worktreeIsDirty(cwd)) {
        return {
          attempted: false,
          synced: false,
          reason: "the worktree became dirty just before sync; it was skipped rather than letting the delegated sync touch it",
        };
      }
      await execFileAsync(resolved.path, ["git", "sync"], {
        cwd, timeout, encoding: "utf-8", env: withUnattendedSyncGitConfig(sanitizedGitEnv()),
      });
    }
    return { attempted: true, synced: true, reason: null };
  } catch (error) {
    return {
      attempted: true,
      synced: false,
      reason: `sync failed or agent-worktrees unavailable: ${describeSyncError(error)}`,
    };
  }
}

// True if an agent-dispatch coordinator answers a health probe.
