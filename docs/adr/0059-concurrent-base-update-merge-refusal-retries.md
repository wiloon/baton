---
status: accepted
---

# A concurrent base-update merge refusal is a safe retry

GitHub can refuse an implementation PR squash merge with `Base branch was modified. Review and try the merge again.` even when the approved PR is still mergeable. In #1175, the refusal handed a fully verified PR to the owner, who merged it without a code change. The refusal identifies a race in GitHub's merge operation, so the runner can repeat its already authorized action within a bounded budget.

## Decision

The exact concurrent base-update refusal permits at most three additional merge attempts per implementation PR merge operation, including across branch updates. Before each retry, the runner confirms the PR is OPEN at the nonempty approved head, refreshes merge state, verifies CI and the existing merge gate, and pins the squash merge to that head. Confirmed MERGED at the approved head is reconciled as a successful merge. A missing, changed or unconfirmed lifecycle or head, failed CI, or blocked gate prevents another merge request.

BEHIND and DIRTY continue through the existing branch-update and conflict-fix rules. Their limits and review requirements remain in force, and a confirmed authorized branch update establishes the head for subsequent retries. An exhausted race budget reaches the existing `merge_failed` handoff. Other permanent failures keep their existing decision point, merge-stage network failures follow [ADR 0033](0033-merge-stage-network-errors-retry-within-the-tick-then-stop.md), and accepted spec ADR merges retain the pinned recovery rules of [ADR 0008](0008-model-judgement-is-advisory.md). This exception is deterministic and precedes any advisor stop decision.

## Consequences

The runner can recover an identified merge race without repeating a review or interrupting the owner. The approved head, live eligibility and retry limit continue to bound every merge action. This decision takes over the concurrent base-update refusal portion of ADR 0008 and ADR 0033's merge recovery rules. Implementation is tracked in #1175; owner approval is recorded in #1176.
