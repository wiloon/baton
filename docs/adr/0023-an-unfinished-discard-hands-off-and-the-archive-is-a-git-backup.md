---
status: accepted
---

# An unfinished discard hands off, and its archive is a Git backup

ADR 0015 discards an interrupted run's uncommitted edits before another vendor redoes the step:
save them as a patch, reset the worktree, check it is clean. ADR 0022 said a step stopped halfway
is reconciled with the real state and continued. Six spec rounds on #487 could not make that
continuation safe for the discard: every pair of steps (patch written, reset, clean, record
saved) left another state to replay, and the edits at stake are ones ADR 0015 throws away.

This ADR amends ADR 0022 rule 2 and ADR 0015 rule 2, for the discard only:

1. **Fail-stop.** The runner records that a discard has begun before its first side effect and
   that it finished in one write at the end. A discard found begun and not finished is never
   continued: the next tick changes nothing in the worktree, starts no vendor, and hands off to
   the owner with the logs and the backup. A runner stop inside those few seconds is rare, and a
   handoff costs less than proving a replay correct.
2. **The archive is a Git backup.** The uncommitted edits are saved the way `restart.py` already
   saves a worktree built on a closed PR: as commits under the local-only refs
   `refs/baton/backup/issue-N/`, staged changes and working-tree changes separately. The ref
   update is atomic, and the backup can be compared with the worktree exactly. These commits are
   on no branch and are never pushed, so ADR 0015's rule stands that the runner never commits an
   agent's half-done edit to the work. The patch file of ADR 0015 becomes an export of the backup
   for the owner to read; if the backup cannot be made, the runner hands off as ADR 0015 says,
   while a failed export alone does not stop the redo.
3. **Reset only what the backup holds.** Immediately before the reset the worktree must match
   the backup, or the runner hands off and deletes nothing. This narrows the window for a write
   that arrives after the backup; it cannot close it, because a reset in place is not atomic.
   The discard assumes the vendor CLI has exited. Baton waits for that process but does not kill
   processes it started, so a write from such a leftover between the comparison and the reset
   can still be lost. We accept that, as the closed-PR replacement already does.

Everywhere else ADR 0022 stands: other recovery steps still reconcile and continue.
