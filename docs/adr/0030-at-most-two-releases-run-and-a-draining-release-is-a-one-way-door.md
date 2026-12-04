---
status: accepted
---

# At most two releases run, and a draining release is a one-way door

ADR 0026 lets two releases share the state: each reads what the other writes, and a release that
cannot meet that drains. Spec review of #518 found two cases that this rule does not cover:

- **Rollback across a draining release.** Release B declares a drain because A cannot read what B
  writes. Rolling back from B to A reads A's declaration, which says no drain. Even with a drain, A
  then meets state it cannot read.
- **A third live release.** A's children can outlive the deploy of B. If C is deployed while they
  still run, A, B and C share the state, but compatibility is only promised between neighbours. A
  deploy that skips a release, from A straight to C, has the same gap. If B was the release that
  learned to read a new format, A never did.

Decision (owner, 2026-12-03):

1. **At most two releases run at once.** Before it switches to a new release, a deploy waits until
   no process of a release older than the current one is left. New work keeps starting on the
   current release while it waits, so this is not a drain.
2. **Releases are deployed in order.** A deploy whose target is not the release after the current
   one, forward or back, is handled as a draining deploy. A rollback by exactly one release is the
   only rollback that does not drain.
3. **A draining release is a one-way door.** Before it switches, a draining deploy backs up the
   state directory and records its release as the host's rollback floor. A deploy to any release
   older than the floor is refused, with the reason. A problem after a draining release is fixed by
   a newer release. The owner can still go back by hand: drain, restore the backup taken at the
   floor, then switch. The state written since that backup is lost.

The cost: a child of an old release that runs for a long time delays the next deploy (rule 1), and
a release that drained cannot simply be undone (rule 3). Both are rare on SER8, which deploys every
tag in order. This amends ADR 0026 rules 3 and 4.
