---
status: accepted
---

# A transient failure in any step waits on one shared backoff before its usual handling

On 2026-12-11 SER8 lost its outside network for about ten minutes (09:12 to 09:23 PST). A grok
review of wiloon/enx#1742 failed because `cursor-agent` could not fetch its model list: it printed
`Cannot use this model: grok-4.7-medium. Available models:` with an empty list. The advisor's
`retry_step` ran 40 seconds later, inside the same outage, and the PR then waited four hours for
the owner. Today each kind of transient failure has its own rule and its own classifier: a bounded
replay of GitHub reads and writes (ADR 0008; 60 s, then 300 s), an in-tick retry at the merge
stage (ADR 0033), and a resume of interrupted dev, fix and spec-revision runs (ADR 0015). Review,
spec-review and screenshot runs have no such rule, and nothing recognizes an agent CLI that could
not reach its service.

Decision: a transient failure in any step is recognized in one place and waits on one schedule
before the reason's usual handling.

- **One classifier.** One module decides whether a failure is transient: a network failure seen by
  `gh`, `git`, an HTTP call or an agent CLI (a timeout, a TLS or DNS failure, a reset or refused
  connection, an HTTP 5xx, a secondary rate limit, or a CLI that could not load its model list).
  Vendor modules supply the evidence their CLI prints; the shared module decides (ADR 0007). An
  agent run is transient only when it ended without a result line and its output carries such
  evidence. A run that wrote its own result line keeps its path.
- **One schedule.** The failed step is attempted again after 60 seconds, 5 minutes and
  15 minutes, with the same vendor and model, without holding the tick. An attempt is spent when
  it starts, so a restart cannot reset the budget; a vendor that is busy or out of quota when the
  attempt is due makes the item wait without spending it. GitHub reads and writes use this
  schedule in place of ADR 0008's two attempts. ADR 0008's conditions for repeating a write stay.
- **Every role.** Review, spec-review and screenshot runs repeat the step. For dev, fix and
  spec-revision runs each attempt is ADR 0015's same-session resume, and ADR 0015's later steps
  apply once the attempts are used up or a failure is no longer transient.
- **Not the vendor's fault.** A transient failure starts no vendor cooldown and is not counted
  against the vendor when choosing one.
- **Then the usual handling.** When the attempts are used up, the reason goes where it goes today:
  the advisor for a category-2 reason, a handoff for a category-1 reason.
- **The merge stage keeps ADR 0033.** Its in-tick retry stays and only uses the shared classifier.
  The few-second backoff inside a single `gh` call also stays.

Why three attempts over about 21 minutes: the outage above lasted about ten minutes, and the old
60 s and 300 s attempts could have both fallen inside it. A real, lasting failure reaches the owner
about 20 minutes later than today.

Rejected: folding the merge stage into the shared schedule. Restarting a merge across ticks needs
a head check on every recovery path, and ADR 0016's attempt at it did not converge (ADR 0033).

This ADR amends ADR 0008 (the safe retry budget, and a third rule recovery that runs an agent) and
step 1 of ADR 0015 (one resume becomes up to three, on this schedule). Both stay in force for the
rest.

Related: #859, #858, #151, #435.
