---
status: superseded by ADR-0051
---

# The owner's login proves an owner-created sub-issue

ADR 0021 lets a sub-issue created by the owner inherit the parent's authorization, but does not
say what proves the owner created it. The runner writes to GitHub under the owner's login, so the
author alone cannot tell the owner from the runner, and an issue the owner once wrote can be
attached to an authorized parent by another account (#482).

This amends ADR 0021's inheritance rule. A sub-issue is **runner-created** only when the runner's
own complete creation record names it for this parent and its `baton-split-child` marker matches
the record. It is **owner-created** when the owner's login is its author, the owner's login is the
actor of its latest attachment to this parent (the `parent_issue_added` timeline event), and it
carries no `baton-split-child` marker. Any other sub-issue inherits nothing. A marker without a
matching record, or an author or attachment actor that cannot be read, makes the sub-issue wait.

This trusts the owner's login whether the owner or the runner used it, the same trust the owner's
`ready-for-agent` label event already carries: only the owner and the runner hold that token.
Keeping agents from writing to GitHub under it stays the guard's job.

Related: #482.
