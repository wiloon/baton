---
status: accepted
---

# The spec loop does not grow an issue past its planned size

Spec review asks every round for gaps, edge inputs and concurrency, and nothing stopped a later
round from opening new topics or a revision from outgrowing the size the owner planned. #669 grew
from a small fix to a 20 KB spec and #678 to 17 KB in four rounds of new edge cases (index flags,
`.git` tampering, crash windows between two writes, legacy state no deployment had), until both
reached the round limit and went to the owner, who cut them back (#693).

Decision:

1. From round 2, a spec review checks its earlier points and the text the reviser changed. A new
   blocking point is allowed only when the revision introduced it, or when the plan as written would
   build something wrong.
2. A blocking point names a failure normal operation can hit. Rare races, crash windows and hostile
   states are follow-ups: the review lists them without blocking, the issue carries them (under
   `## Follow-ups` in its body after a revision, or in the accepting review's verdict comment, with
   no body edit on accept), and the runner files them when the PR opens.
3. A revision never takes an issue past the planning threshold of ADR 0043 (one behaviour, at most
   three modules, about 400 changed lines). When resolving the points would, the reviewer answers
   `SPEC: too-large` and the owner cuts the issue.

Why not keep every edge case in the spec: a rare case found before implementation is cheaper only
while the issue stays reviewable; past the threshold each round adds more than it settles, and the
owner ends up cutting the same cases out by hand.
