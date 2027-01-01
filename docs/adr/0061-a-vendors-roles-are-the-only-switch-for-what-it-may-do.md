---
status: accepted
---

# A vendor's roles are the only switch for what it may do

## Context

An owner may trust a vendor for only some steps, or have too little of its quota to spend on
all of them. Three config tables name a vendor for a role: its `roles` say what it may do, a
route says which model and effort it uses, and a preference order breaks ties between vendors.
ADR 0007 made `roles` a hard allowlist. Together with ADR 0004 it also made loading fail while
a route or a preference still named the vendor for a role it lacked. Taking dev and fix work
from Claude on SER8 therefore took one edit of `roles`, six removed routes and two edited
preference orders, and giving the work back takes all of them again. The owner approved this
change in #1223.

## Decision

This ADR supersedes ADR 0007 and restates its rules that still hold. It amends ADR 0004, which
rejected routes for roles the vendor cannot run.

**The allowlist**

- Declare enabled vendors and their allowed roles under `[vendors.<id>]`. The ID is the
  registered adapter ID and remains the identity in state and telemetry.
- The adapter's capabilities limit which roles the owner can grant. Adding an adapter requires
  a catalog entry, and the same registry of adapters serves validation and dispatch. The runner
  selects behaviour through the registered adapter, not by vendor name.
- Selection and dispatch require the grant everywhere, including retries, pinned selections and
  same-vendor fallback.

**Routes and preferences only refine a grant**

- A route in any tier or phase, or a place in a preference order, for a role that a declared
  vendor lacks is valid and has no effect. It is left out of the loaded config, so no model
  choice or fallback can draw on it.
- Its fields, aliases and efforts are still checked, so granting the role later does not reveal
  an old mistake. `--validate` lists every ignored entry.
- Preferences only order eligible vendors. An order inherited from another role is filtered to
  the vendors eligible for the destination role. An order with no vendor left counts as absent.

**What still fails the load**

- A vendor that is unknown or not declared, or an unknown role or route. Disabling a vendor
  altogether therefore still means removing its routes, models and preferences.
- A granted role without its base route.
- A required workflow step without an eligible vendor, and likewise screenshot review or
  retrospectives when they are enabled.

**Kept from ADR 0007**

- The author and fixer exclusions and the model evidence rules of ADRs 0002, 0004 and 0005
  apply on top of the grant. A temporary block defers a review. When authorship or fixer
  identity excludes every eligible reviewer and no fallback qualifies, the review goes to the
  owner. Code review always has a fallback (ADR 0002), so this concerns the screenshot review.
- A pending reply-protocol fix request belongs to the adapter that produced it. Another eligible
  fixer starts a fresh request from the current PR description and keeps the original fix base
  for verifying local commits.
- A retrospective analyst's model is the vendor's `retrospectives.model_<id>` setting where the
  config has that field, else the adapter's `ANALYST_ALIAS` resolved through the merged alias
  catalog. A `model_<id>` key for an adapter without the field, or an unknown alias, fails the
  load. Every adapter defines the analyst constants.
- Past work stays attributed to a vendor after it is disabled.

## Considered options

- **Reject leftover entries (ADR 0007):** catches a forgotten grant at load, but every change of
  a grant has to be repeated in the other tables.
- **One table per vendor holding roles, routes and order:** a single place to edit, but it makes
  the models of different vendors hard to compare and forces every host to migrate its config.

## Consequences

- Granting or removing a role is a one-line edit, and the routes stay ready for when the role is
  granted again.
- A forgotten grant no longer fails the load when another vendor covers the role. It shows only
  in the `--validate` list.
- A hard allowlist can leave a step waiting when all its eligible vendors are blocked.
- Every config that loaded under ADR 0007 loads unchanged.
