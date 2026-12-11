---
status: accepted
---

# A parent's authorization reaches owner-created sub-issues at every depth

ADR 0021 let a sub-issue inherit its parent's `ready-for-agent`, and ADR 0035 said what proves the
owner created it. The runner applied both to direct sub-issues only: a sub-issue that was itself a
parent just waited, and nothing below it was looked at. On 2026-12-10 the owner had labelled
wiloon/enx#1633, whose sub-issues #1635 and #1636 each had four sub-issues of their own. None of
the eight ever became a candidate, and the log said only that #1635 had open sub-issues. The owner
plans work as a tree and expects one label on the root to cover it (#841).

Decision: the owner's `ready-for-agent` on an issue authorizes every open descendant, at any depth
GitHub allows, when every link from that issue down to the descendant is owner-created. This ADR
restates the whole inheritance rule and supersedes ADR 0035.

- **Owner-created link.** A sub-issue is owner-created for its parent when the owner's login is its
  author, the owner's login is the actor of its latest attachment to that parent (the
  `parent_issue_added` timeline event), and it carries no `baton-split-child` marker. This trusts
  the owner's login whether the owner or the runner used it, the same trust the label event
  carries. The pipeline creates no sub-issues (ADR 0043), so nothing else inherits.
- **One bad link stops the subtree.** A link that fails the test, or whose facts cannot be read,
  authorizes nothing below it. Those issues wait, or run on an owner label of their own.
- **A middle parent can pause its subtree.** A hold label (`ready-for-human`, `needs-info`,
  `needs-verify`, `decision`) or an open blocker on a middle parent stops every descendant that has
  not started, so the owner can pause one branch without unlabelling the root.
- **A middle parent's closing check is inherited too.** Once its sub-issues are all closed, a
  middle parent that inherits authorization gets the closing check of ADR 0021 without a label of
  its own. Otherwise one label on the root would still leave a manual step at every level.
- **Removing the root's label** stops every descendant that has not started. A descendant's own
  owner label still authorizes it and what is below it.

Only the owner applies `ready-for-agent`; the runner never does. The deciding code stays an
owner-review path (`baton/inherit.py`).

Rejected: keeping one level and having the owner label each middle parent. It works today, but the
label on the root then says less than the owner means by it, and a forgotten middle label stalls a
branch with no message that names the cause.

This replaces the inheritance paragraph of ADR 0021; the rest of ADR 0021 (a parent waits for its
sub-issues, then gets a closing check) stands.
