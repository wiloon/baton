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
the owner. A choice that can be undone proceeds and is reviewed later in the verification queue;
a choice that cannot be undone stops that one task.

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
     continues, and the runner adds a record to the task's `needs-verify` issue: the question, the
     options, the choice and why. That issue gets the `advisor-decision` label.
   - A one-way door waits. The runner hands off only that task with `ready-for-human`, the
     question and the options in the hand-off comment; other tasks keep running. The
     `needs-verify` queue holds only items that do not block a task.
4. **Rules decide what a one-way door is, and the advisor can only add to them.** The runner
   checks these before it applies an advisor answer; any one makes the stop a one-way door:
   - the change touches a path in the repository's `one_way_door_paths` (configuration: for
     example database migrations, billing and payment code, sign-in and permission code,
     deployment and release files, ADR files) or in `owner_review_paths`;
   - the issue or PR carries a label listed in `one_way_door_labels`;
   - an open review point has the class `security`, `payments`, `data` or `decision` (ADR 0031).

   Beyond the rules, the advisor treats a stop as a one-way door when acting would delete or
   migrate user data, touch production or a release, change an accepted ADR's decision, or start
   new spending (a paid service or plan). The advisor may add a stop the rules missed. It may not
   treat a stop the rules caught as reversible.
5. **An overturn is a label.** The owner accepts an advisor decision by closing its `needs-verify`
   issue. The owner overturns one by adding `advisor-overturned` and commenting which choice was
   wrong and why. The change back is an ordinary new issue that reverts first and redoes after.
   The digest reports, for the last 30 days, how many advisor decisions were made and how many
   were overturned.
6. **No observation period, but the digest comes first.** The owner chose to run these decision
   points live without an observation period, amending ADR 0008's observation-first rule for
   them. They turn on only after the daily digest (ADR 0031 Decision 4) is running, and each new
   action has its own setting so they are turned on one at a time. Every advisor decision is
   listed in the digest with its reason and a link, so a wrong call is seen within a day.
7. **The queue is bounded, and drained before a release.**
   - While a repository has `needs_verify_limit` (default 10) or more open `needs-verify` issues,
     the runner takes no new issue in that repository. Tasks in flight finish.
   - One command lists a repository's open `needs-verify` issues with their age. The owner runs
     it before a release and clears the list first; the digest shows the same count and the
     oldest age. The runner does not enforce this, because it never creates a release.
8. **Bounds that stay.** `max_extra_rounds` (ADR 0014) still caps extra rounds per episode; at the
   cap the advisor can still choose `merge_and_queue` or `handoff`, not another round. The advisor
   never merges a change to an ADR (owner merge, as today) and never creates a release (ADR 0031
   Decision 5).

## Consequences

- The owner's interruptions shrink to one-way doors and to stops where the advisor itself chooses
  `handoff`. The verification queue grows instead, with advisor decisions the owner reviews later.
- More advisor calls, so more model use per task; the cap and the per-episode records bound it.
- A wrong reversible choice reaches `main` and HomeLab before the owner sees it, and later tasks
  may build on it, so undoing it costs more the longer it waits. The digest, the queue limit and
  the overturn rate are where this is caught; production stays behind the owner's release tag.
- The overturn rate is the measure for widening or narrowing what the advisor may decide.
- ADR 0008 (decision points start in observation), ADR 0014 (actions at round limits), ADR 0018
  (only reviewer-marked decidable points) and ADR 0031 Decision 1 (no advisor at `review_limit`)
  are amended as stated above.
