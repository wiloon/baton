---
status: accepted
---

# A conflict fix of an ADR PR voids the spec accept

ADR 0008 gives conflicting implementation PRs a conflict fix and leaves a conflicting ADR PR (the
docs PR of an accepted spec) to the `spec_adr_merge_failed` hand-off, deferring the ADR case to
#402. Each such hand-off makes the owner do a docs merge by hand.

We decide that an ADR PR that is `DIRTY` at merge time gets the same conflict fix, with these
differences:

- **The accept survives only a clean merge.** If git merges the base branch without conflicts, the
  result is the runner's own clean update of the accepted head, so ADR 0008's merge rule keeps the
  accept: it merges once that head passes the same verification and CI. A fixer's resolution changes
  text the reviewer never saw, so the runner voids the pending accept and the spec is reviewed again
  at the next round.
- **Only the accepted text is fixed.** The fix starts from the accepted head, or from the runner's
  verified clean update of it, and its push is conditional on that head. The resolution may change
  only files the ADR PR already changes; anything else, a protected path, or a second conflict on
  the same PR goes to the owner.
- **The re-review is an ordinary spec round.** The fixer counts as the author of the void reply, so
  the next reviewer follows the usual spec-review independence, including its same-vendor,
  different-model fallback (owner rule, 2026-11-24: never stall on independence). Like any
  moved-head re-review (ADR 0014), it is a new loop with its own round allowance: spent grants stay
  recorded but don't set its ceiling, in this process or a later one. Only an owner-account void
  reply counts, the same comments that set the spec state.
- **Safe-retry rules hold.** The fix is a saved operation that takes precedence over the saved
  accept post and ADR merge, so a restart never repeats a landed push or comment. A clean merge
  has its own saved continuation, which verifies the pushed merge against the head it was built on,
  resumes CI and the merge, and never voids the accept. If the base moves again and that merge
  conflicts, the continuation hands over to a new fix attempt built on the pushed head in one save;
  only a fixer's resolution in that attempt voids the accept.

## Considered options

- **Keep the hand-off.** Simple and rare, but it leaves a mechanical docs merge to the owner.
- **Keep the accept after a fixer's resolution.** Merges sooner, but publishes text no reviewer
  accepted, which ADR 0008 rules out.
- **Require a vendor other than the fixer.** Stronger independence, but it stalls whenever the
  other vendors are blocked; the ordinary spec rule already demands a different model.

## Revision record

- Issue #402 (spec round 1): decide the conflict fix for ADR PRs that ADR 0008 deferred.
- Issue #402 (spec round 2): give the clean merge its own saved continuation, because a crash
  after its push could otherwise void a kept accept; keep spent grants out of the re-review's
  ceiling in later processes; honor only owner-account voids, matching how the spec state is read.
- Issue #402 (spec round 3): verify a resumed clean merge against its first parent, which may be a
  runner update rather than the accepted head; a conflict during a clean merge's own merge starts a
  new fix attempt without dropping the saved continuation.
