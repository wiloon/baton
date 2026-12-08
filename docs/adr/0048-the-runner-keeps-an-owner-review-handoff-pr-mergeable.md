---
status: accepted
---

# The runner keeps an owner-review handoff PR mergeable

A PR that touches `owner_review_paths` never auto-merges: once review and CI pass, the runner hands
it to the owner with `ready-for-human` and does not touch it again. The owner often merges hours
later, and by then `main` has moved and the PR conflicts. On 2026-12-08 this hit #721, #743 and #762
in a row, each time on mechanical conflicts (an import line, a test helper) that the owner had to
resolve by hand. The conflict fix (ADR 0008) runs only when the merge step finds the conflict, and
not at all once the passing review round is past the round limit, so it never reaches these PRs.

Decision:

1. While a PR waits in an `owner_review_paths` handoff, the runner keeps it mergeable. When GitHub
   reports it conflicting with its base and its head is still the one handed off, the runner runs
   the conflict fix and then reviews the merge commit.
2. It stays the owner's PR: the runner never merges it and never removes `ready-for-human`. It
   tells the owner what it did in a comment.
3. The one-attempt-per-(PR head, base head) bound of ADR 0008 holds; its round limit does not apply
   to this trigger, because the PR already passed review and the work is only the conflict.
4. Only a handoff marker the pipeline itself wrote triggers it. A conflict or resolution touching
   `owner_review_paths` still goes to the owner unresolved.
5. Other handoff reasons are left alone: they wait for an owner decision, and a conflict fix would
   only add noise.

Cost accepted: the head of a PR under owner review can change under the owner, and with a
code-owner ruleset that dismisses stale approvals (#727) a pushed merge commit voids an approval
the owner already gave. A PR the owner has pushed to since the handoff is not touched.
