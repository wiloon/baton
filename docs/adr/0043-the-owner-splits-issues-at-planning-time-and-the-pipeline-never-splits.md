---
status: superseded by ADR-0060
---

# The owner splits issues at planning time, and the pipeline never splits

ADR 0020 let spec review answer `SPEC: split` and had the runner create the sub-issues, and the dev
stage still cut large work into `partial` PRs. Both repeat a step the owner already takes: every
issue reaches `ready-for-agent` only through the owner, including baton's own follow-ups and issues
from other people, and the owner splits large work then, in an interactive session where questions
settle at once. The pipeline's split works with less context and costs extra vendor rounds (#483's
spec took eight), and it never fired on SER8 after it shipped. A partial slice is the same cut made
by the implementer while coding, with nothing reviewing it (#675).

Decision: the pipeline never splits. Spec review no longer answers `SPEC: split`, the runner creates
no sub-issues (no split review, no split plan, no follow-up sub-issue from the closing check), and
the dev stage delivers an issue in one PR, with no `partial` slices. Work found too large for one
reviewable PR at any stage (spec review, dev, closing check) goes to the owner with
`ready-for-human` and the reason; the owner splits it and labels it again.

What stays: native parent and sub-issue authorization. The owner labels the parent, sub-issues the
owner created inherit its `ready-for-agent` (ADR 0035), and a parent waits while any sub-issue is
open, then gets its closing check (ADR 0021), which now either closes the parent or hands it to the
owner.

This supersedes ADR 0020's splitting rules and amends ADR 0021: no sub-issue created by the runner
exists any more, so only owner-created sub-issues inherit. ADR 0035's proof of owner origin stays in
force, including its rule that a sub-issue carrying a `baton-split-child` marker is not
owner-created.
