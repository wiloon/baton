---
status: accepted
---

# A verify failing only on tests already failing on main proceeds

ADR 0036 turns a failed pre-review verify into a repair on the integration tree. When the failing
test already fails the same way on the pinned `origin/main`, the task cannot fix it: every repair
round is spent on a failure the task did not cause, and the task is handed to the owner, who then
has to find out it was `main` (enx #1489 did this twice, on 2026-12-04 and 2026-12-06).

This amends ADR 0036's rule that a failed pre-review verify is repaired. Before a repair round, the
runner compares each eligible failing test with the pinned base, using two base observations and no
repair budget. A red verify then proceeds without repair only when every ordinary-check failure is
the unchanged test failing with the same error on the base twice, host evidence shows that every
ordinary check ran, and the issue's E2E gate passes on the task tree. The integration merge is reset
as on a clean pass, and GitHub CI remains required to merge. The confirmed base failures become
`[bug]` entries under the PR's `## Follow-ups`, which the runner files or reuses. If, once the
confirmed matches are set aside, only flaky base results remain (one failure and one pass), or the
completion of the checks cannot be shown, the runner stops with the handoff reason `main_broken` and
reports the evidence. Any other failure is repaired as ADR 0036 describes.

Stopping on every confirmed base failure would be simpler, but each task that runs into a test broken
on `main` would then wait for the owner until `main` is fixed; proceeding keeps the task moving and
leaves the broken test tracked as a bug.

Related: #662, #666, #1489 (wiloon/enx).
