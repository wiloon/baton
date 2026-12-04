---
status: accepted
---

# An interrupted fix run resumes once and is not redone

ADR 0015 recovers an interrupted dev, fix or spec-revision run in four steps: resume the same
session once, discard the uncommitted part, redo the step once with another vendor, hand off.
The dev worker does this on the recovery-step module (#487, #490). For the fix worker, the
redo did not converge twice: PR #479 was closed after its review rounds kept finding crash
windows, and #503's spec loop hit its round limit on the same ground. A fix is entered from
several callers (the fix item, review, merge's CI fix, the CLI) and interleaves with saved
pushes and continuations; a pending redo has to win against each of them, and commits by two
vendors in one fix step have to be attributed. The resume has none of that: it is the same
vendor, the same session and the same step.

This ADR amends ADR 0015 steps 3 and 4 for fix runs only:

1. **Resume once**, as ADR 0015 step 1 says.
2. **If the resume is impossible or is interrupted too, discard and hand off.** The uncommitted
   part is backed up and the worktree reset as ADR 0023 says, then the PR goes to the owner with
   the backup ref and the run logs. No other vendor redoes the fix. A discard that cannot finish
   hands off as ADR 0023 says.

Most interruptions are a network blip, which the resume covers. The rarer case that needs
another vendor now costs an owner handoff instead of a redo whose crash windows we could not
close. Dev and spec-revision runs keep all four steps of ADR 0015.
