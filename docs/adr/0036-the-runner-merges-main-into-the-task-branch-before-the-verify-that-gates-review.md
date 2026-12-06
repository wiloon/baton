---
status: accepted
---

# The runner merges main into the task branch before the verify that gates review

Local verify runs on the task branch alone, but GitHub CI checks the branch merged with `main`. A
branch that no longer fits a newer `main` without a textual conflict, such as a new caller of a
function whose signature the branch changed, therefore passes local verify and review and fails
only at the merge step, which hands it off (baton #470, enx #1534).

Before the verify that gates review, in the dev round and in the review loop's fix round of a PR
whose target is `main`, the runner merges the pinned `origin/main` into the task branch and keeps
that merge commit on the published branch. Failures the merge exposes are repaired within the
round's existing verification-repair budget, and the repair goes through review like any other
change. A textual conflict is not resolved here: the merge is undone and the conflict stays for the
merge step's conflict fix (ADR 0008). Fix rounds started by the merge step itself (the CI repair of
ADR 0019, the conflict fix) never merge `main`; there only the merge step brings in a newer base.

The merge is kept rather than verified on a throwaway integration tree because a failure found
there has to be repaired on a branch that contains `main` anyway, and the merge step's branch update
already puts such merge commits on the published branch.

Related: #622, #471.
