---
status: accepted
---

# The advisor may split authorized work into native sub-issues

## Context

ADR 0043 sends oversized work to the owner. In #1187 the goal and acceptance criteria were
already settled, and separating capture from validation (#1209) was enough to resume. A split
into native sub-issues gives each deliverable its own acceptance criteria, dependencies, holds
and closing PR. The owner approved this change in #1218.

## Decision

- **Split the issue.** A repository owner can opt into an advisor recommendation at the
  spec-review or development size stop. The runner may apply a validated split automatically.
  Keep the original issue as a parent. Each implementation child delivers its full scope in one
  independently reviewable and releasable PR, with native dependencies for prerequisite work.
  The parent waits for its children and then gets the existing closing check. Other stops follow
  their existing rules.
- **Bound the plan to authorized scope.** The split must preserve the owner's goal and account
  for each original acceptance criterion. Use estimated size as a signal for reviewability
  alongside cohesion, test coverage and releasability. A small overage alone does not require a
  split. The advisor proposes the plan and the runner validates and applies it.
- **Localize owner decisions.** Unresolved product scope, user-visible behavior or an existing
  owner-review rule is handed to the owner on the affected child when it can be isolated.
  Hold that child and its dependants. Independent children with settled scope and acceptance
  may proceed. Keep questions that affect the whole split on the parent. Parent and ancestor
  holds keep their existing effect. Splitting cannot bypass an owner-review rule.
- **Derive authorization from the owner.** Keep ADR 0051's owner-created path. In an opted-in
  repository, also allow inheritance across a runner-created link when durable split evidence
  proves the exact child and attachment came from the validated plan for that authorized parent.
  Verify live authorization, holds and dependencies before dispatch. An issue marker alone
  grants no authority. Revoking authorization or the repository opt-in pauses work that relies
  on that grant. Persist the intent before GitHub writes, reconcile under ADR 0022, and withhold
  dispatch until the complete plan and its dependencies are published and verified.

## Consequences

Routine implementation splits can proceed without a separate owner approval for each child.
The runner takes responsibility for validating and reconciling the plan and recording what it
applied. Repository opt-in limits where the runner can use this path. Owner-led planning splits,
one complete PR per implementation issue and the parent closing check continue to apply.

This supersedes [ADR 0043](0043-the-owner-splits-issues-at-planning-time-and-the-pipeline-never-splits.md).
It changes the size-stop routing in ADR 0044 and adds the bounded runner-created path to ADR 0051.
