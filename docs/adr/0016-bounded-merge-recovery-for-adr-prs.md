---
status: proposed
---

# Conflicting ADR PRs get one rule-based merge attempt

Accepted specs have stalled when their ADR PRs added Markdown lines at the same place as a PR
that merged first. The owner resolved those conflicts by keeping both sets of lines (#433).

Allow one automatic base merge per ADR PR that becomes `DIRTY`. Use git's clean merge or resolve
coincident line additions in existing Markdown by keeping the base lines first, without a fixer.
Other conflicts still go to `spec_adr_merge_failed`. Every push by this recovery step requires a
new spec review, including a clean merge, so the reviewer sees the pushed head and the runner
needs no saved clean-merge continuation.

On acceptance, this supersedes ADR 0008's decision to hand off every conflicting ADR PR. Its other
decisions continue to apply.

## Revision record

- Issue #433 (spec round 1): propose bounded merge recovery for the mechanical Markdown conflicts
  the owner has been resolving by hand.
