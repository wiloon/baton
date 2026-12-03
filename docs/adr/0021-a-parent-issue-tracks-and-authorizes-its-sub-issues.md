---
status: accepted
---

# A parent issue tracks and authorizes its sub-issues, whoever split it

ADR 0020 let only sub-issues the runner itself created inherit their parent's owner authorization,
and made only runner-split parents tracking issues. The owner also splits issues by hand into
native sub-issues (#272 was split that way), and two rule sets for the same shape of issue are
harder to follow than one (owner, 2026-12-03). This ADR supersedes ADR 0020 on both points; the
rest of ADR 0020 stands.

Any issue with at least one native sub-issue is a parent, whoever created it: it is never
dispatched, whether its sub-issues are open or closed, and the runner closes it once every
sub-issue is closed and at least one completed (#309's rules, folded into #483).

The owner's `ready-for-agent` on a parent authorizes each of its sub-issues created by the owner or
by the runner (proved by the runner's own creation record). A sub-issue created by anyone else
inherits nothing and needs the owner's own label. Removing the parent's label stops sub-issues that
have not started; a sub-issue's own owner label still authorizes it as before. Only the owner ever
applies `ready-for-agent`; the runner never does. The deciding code stays an owner-review path
(`baton/inherit.py`).
