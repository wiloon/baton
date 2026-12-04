---
status: proposed
---

# The advisor decides at every stop, and only one-way doors wait for the owner

ADR 0031 moves the owner's gate from the merge to the release. The owner is still the one who
gets a task moving again whenever the runner stops it. In practice the owner does this from a Mac
session with Claude: Claude reads the task from pickup to the stop (the issue, the spec rounds,
the PR, reviews, fix replies, CI and verify logs), proposes what to do, and most of the time the
owner answers "do what you recommend". The owner is needed only when Claude itself puts a choice
to them that it cannot settle.

The advisor already plays this part, in a narrow form: it acts only at named decision points, with
a small action set (ADR 0008: `extra_round`, `handoff`, a bounded retry; ADR 0014: one round per
grant up to `max_extra_rounds`; ADR 0018: adopting decidable spec points), and each new point starts
in observation mode. ADR 0031 Decision 1 even bypasses it: at `review_limit` with only
non-blocking review points left, the runner merges without asking.

The owner wants the advisor to be that Mac session (2026-12-04). Every stop gets a decision from
the advisor first. What still needs a person is a choice between options that the advisor puts to
the owner, and those go to the verification queue rather than stopping the pipeline wherever that
is safe.

We decide:

1. **The advisor sees every stop before the owner does.** Before the runner hands a task to the
   owner, for any reason, it calls the advisor with the task's whole episode: the issue and its
   comments, the spec rounds, the PR with its reviews and fix replies, CI and verify results, and
   earlier advisor records. The advisor chooses an action that keeps the task moving, or `handoff`.
2. **A wider action set.** Besides `extra_round`, `handoff` and a retry (ADR 0008):
   - `extra_round` at `review_limit` for any open point, including the non-blocking classes
     (`test`, `evidence`, `ui`) and open design findings. This amends ADR 0031 Decision 1: the
     runner asks the advisor first, and merges with follow-ups and `needs-verify` items (ADR 0031)
     when the advisor judges another round not worth it.
   - `retry_other_vendor`: rerun the failed role with another vendor allowed for it (ADR 0007).
   - `adopt_recommendation`: answer an open question (a spec point, a design finding, a fixer's
     question) with the option the advisor recommends, posted as an advisor-authored comment, as
     in ADR 0018 but not limited to points a reviewer marked `decidable`.
   - `merge_and_queue`: merge with green CI and file what is left as follow-ups and `needs-verify`
     items (ADR 0031).
3. **Choices: reversible ones proceed, one-way doors wait.** When the advisor faces a choice
   between options:
   - If it can be undone by a later change, the advisor takes the option it recommends, the task
     continues, and the runner adds an item to the task's `needs-verify` issue: the question, the
     options, the choice and why. The owner overturns it by commenting there; the change back is an
     ordinary new issue.
   - A one-way door waits: security, payments, deleting or migrating user data, anything touching
     production or a release, changing an accepted ADR's decision, and new spending (a paid service
     or plan). The advisor hands off only that task, with the question in the `needs-verify`
     queue; other tasks keep running.
4. **Live from the start.** The owner chose to run these decision points live without an
   observation period, amending ADR 0008's observation-first rule for them. Every advisor decision
   is listed in the daily digest (ADR 0031 Decision 4) with its reason and a link, so a wrong call
   is seen within a day.
5. **Bounds that stay.** `max_extra_rounds` (ADR 0014) still caps extra rounds per episode; at the
   cap the advisor can still choose `merge_and_queue` or `handoff`, not another round. The advisor
   never merges a change to an ADR (owner merge, as today) and never creates a release (ADR 0031
   Decision 5).

## Consequences

- The owner's interruptions shrink to one-way doors and to stops where the advisor itself chooses
  `handoff`. The verification queue grows instead, with advisor decisions the owner reviews later.
- More advisor calls, so more model use per task; the cap and the per-episode records bound it.
- A wrong reversible choice reaches `main` and HomeLab before the owner sees it. The digest and the
  queue are where it is caught; production stays behind the owner's release tag.
- ADR 0008 (decision points start in observation), ADR 0014 (actions at round limits), ADR 0018
  (only reviewer-marked decidable points) and ADR 0031 Decision 1 (no advisor at `review_limit`)
  are amended as stated above.
