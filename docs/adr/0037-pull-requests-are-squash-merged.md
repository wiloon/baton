---
status: accepted
---

# Pull requests are squash-merged

The merge step merges with a merge commit (`gh pr merge --merge`), so every commit of a PR branch
lands on `main`: each agent round, review fix and verification repair, the conflict fix's merge
of the base (ADR 0008), and the "Merge branch 'main' into …" commits of branch updates. On baton's
`main` that is hundreds of merge commits, and the history no longer reads as one change per PR.

Every PR is squash-merged: `main` gets one commit per PR, on a linear history, and what happens on
the PR branch stays on the PR. This holds for the merge step in every repository baton serves and,
through each repository's merge settings, for PRs the owner merges by hand, ADR PRs included. The
PR branch is never rewritten, so reviewed and validated heads keep their SHAs and ADR 0008's
"merge, never rebase" stays as it is.

Rebasing the branch before merging gives `main` the same shape, but it rewrites the reviewed
history and needs a force push; GitHub's rebase merge keeps every agent commit on `main`. Squash
merging is also the method a GitHub merge queue would use once baton can have one (#626).

A merged PR's head is no longer an ancestor of `main`, so whether a PR merged is read from the PR's
state, never from Git ancestry.

Related: #622, #626, #627.
