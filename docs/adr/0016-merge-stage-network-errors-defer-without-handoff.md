---
status: proposed
---

# Merge-stage network errors defer without a handoff

A GitHub call in the merge stage sometimes fails in transit: a timeout, a TLS or DNS failure, a
reset connection, an HTTP 5xx or a secondary rate limit. Until now such a failure handed the task
to the owner once the bounded replay of ADR 0008 ran out, or at once on most merge paths. In #435 a
TLS handshake timeout on one read sent an ADR PR to the owner, who only updated and merged it.
A failed call is a structured fact that needs no judgement (owner, 2026-12-01, #453).

This ADR amends ADR 0008. When a merge-stage GitHub or `git fetch` call fails with a network error,
on an implementation PR or an accepted spec's ADR PR, the runner retries it within the tick, then
defers the merge step to a later tick with a growing backoff. A network error never hands off and
has no attempt limit. After a long outage the runner sends one notification that GitHub is
unreachable from the host. Every other merge failure (a conflict, CI not green, a changed head,
exhausted branch updates, a permission error, any non-network error) keeps its handoff.

Deferring keeps every merge gate. The merge stays pinned to the approved or accepted head, or to
the runner's own branch update once verified as a clean merge of the base branch; that now holds
for implementation PRs too, because a head that moved during an outage proves nothing. The update
stays conditional on the validated head. Its settlement deadline counts only time in which GitHub
answered, so an outage doesn't spend it. An update whose request failed in transit is sent again,
with the same condition, only after a full settlement window in which GitHub answered and the head
stayed unchanged. ADR 0008 forbade any resend, because an unchanged head can't prove a queued update
did not land; the condition makes a resend safe anyway, since GitHub refuses it once either update
has moved the head.

Related: #453, #435, #151.
