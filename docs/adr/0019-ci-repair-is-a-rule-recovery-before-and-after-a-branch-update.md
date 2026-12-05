---
status: accepted
---

# CI repair is a rule recovery, before and after a branch update

When CI fails on an implementation PR that passed review, the runner already runs one CI repair
before the merge step updates the branch (#243), but no ADR records it. After the merge step
updates the branch with its base, a red CI hands off at once (ADR 0016 keeps that handoff). On #470
the update brought in a fixture added by another PR, a test failed without a textual conflict, and
the owner fixed it with one line. A merge update is exactly where such semantic conflicts appear
(owner, 2026-12-03, #471).

This ADR amends ADR 0008 and ADR 0016. A CI repair is a rule recovery that runs an agent, next to
the conflict fix and the interrupted-run recovery, and it runs both before and after a branch
update: one repair of a failure that `ci.classify` accepts as code-only, once per head and once per
merge step. Infrastructure or ambiguous failures, a head already repaired, and ADR PRs keep their
handoff (`ci_before_merge_not_green`, `ci_after_update_not_green`). ADR 0033 has since superseded
ADR 0016.

The repair head gets no further code review, unlike a conflict fix's result. The fixer changes code
only to make a named, already-failing check pass, and the head must still pass green CI, the
`owner_review_paths` gate and the merge preflight checks before it merges at that head. A review
round on every such merge would buy little that CI does not already verify.
