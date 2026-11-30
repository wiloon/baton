---
status: proposed
---

# An interrupted run resumes once, then redoes with another vendor

A dev, fix or spec-revision run sometimes stops halfway: the vendor CLI exits, after its own
retries, without writing its result line, and leaves uncommitted edits. Until now the dirty
worktree blocked every retry, so one network blip (PR #429) handed the task to the owner.

This ADR amends ADR 0008, where the conflict fix was the one rule recovery that runs an agent.
Recovering an interrupted run is a second such rule, for this one reason only:

1. Resume the same vendor, model and CLI session once, after a short wait. Only that session
   knows what it already changed. The session is the one the interrupted run's own log names,
   never the CLI's "latest" session, which a concurrent run may own (ADR 0013).
2. If the resume is impossible or is interrupted too, keep every commit, save the uncommitted
   part as a patch for the record, and reset the worktree to the last commit. The runner never
   commits an agent's half-done edit, because it is unverified.
3. Redo the step once with another vendor, chosen by that step's normal rules with the
   interrupted vendor excluded.
4. If that run is interrupted too, hand off to the owner without an advisor call. Two vendors
   failing the same way points to the system (network, host), and further rotation only burns
   quota.

It is bounded the way ADR 0008 requires of a rule: at most two more agent attempts, then the
existing handoff. A run that does write its own result line, success or failure, keeps today's
path, including its decision point and the one advisor action per reason and episode (ADR 0014).
