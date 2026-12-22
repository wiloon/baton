---
status: accepted (amended by ADR-0059)
---

# Merge-stage network errors retry within the tick, then stop as any other failure

ADR 0016 made a merge-stage network error defer the item with no handoff and no attempt limit, and
restart the merge step from the top on a later tick. Its spec (#453) went through seven review
rounds without converging: restarting a merge step safely needs a head check on every recovery
path, an outage record and a notification, and each round found another path. The failures it
targets are short. In #435 one TLS handshake timeout sent an ADR PR to the owner, and the owner
only updated and merged it. The owner prefers the smaller rule (2026-12-05, #453).

This ADR supersedes ADR 0016 and amends ADR 0008's merge recovery in its place. When a
merge-stage GitHub or `git fetch` call fails with a network error (a timeout, a TLS or DNS
failure, a reset or refused connection, an HTTP 5xx or a secondary rate limit), the runner retries
that call within the tick, with a backoff that covers one to two minutes. If it still fails, the merge attempt ends as it does today: at the same stop as any other
merge failure, where the advisor decides first (ADR 0032), and on an ADR PR with ADR 0008's bounded
replay. There is no cross-tick deferral, no outage record and no outage notification. Every other
merge failure keeps its handoff.

A merge request whose response is lost counts as landed only when the PR is merged at the head the
request was pinned to.

Related: #453, #435.
