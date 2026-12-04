---
status: accepted
---

# Items of one repository run concurrently under item locks

The supervisor runs one child per repository, and the child holds the repository's work lock
while it runs one item (ADR 0003, ADR 0011). A repository with several ready issues works them
one at a time while slots stay free. This is the next step of the concurrency roadmap (#302).

Decision:

1. **A per-repository `max_items`** caps that repository's concurrent items within the host's
   `max_parallel`. The default is 1, today's behaviour, and each repository sets its own (for
   example 2 for wiloon/baton, 1 for ENX, whose checks bind fixed ports). `0` takes no new issue.
   Items already in the pipeline (open PRs, their reviews, fixes and merges) still run to the end
   (owner, 2026-12-03).
2. **Two lock levels.** Each item holds its own lock for the whole run. The repository lock
   becomes short: it covers clone-wide steps (fetch, worktree add and remove, cleanup, merges to
   `main`, the scan) and the pick of the next item. A child picks under the repository lock,
   takes the item lock, then releases the repository lock.
3. **A held item lock means its run is alive.** Every check that treats a record as left behind
   by a crash (an open launch, a PR-opening record, an interrupted fix record), and every cleanup of
   another item's files, first tries that item's lock. While the lock is held, the item is left
   alone. Otherwise, today's crash handling applies.
4. **Every pick goes through one admission step** that decides whether the next item may run next
   to the ones in flight. The first version admits every item, and a conflict between two items'
   PRs is left to the existing branch update and conflict fix (ADR 0008, ADR 0019). A
   conflict-aware admission, for example one that keeps apart issues whose specs name the same
   files, is planned as its own issue and plugs in at this step (owner, 2026-12-03).

The lock stays a file lock because the kernel releases it when its process dies, which no database
row does by itself. The claims and the data admission reads live in the database of ADR 0028. This
amends ADR 0003's one work lock per repository and ADR 0011's one child per repository.
