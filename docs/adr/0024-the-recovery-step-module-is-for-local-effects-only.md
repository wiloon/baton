---
status: accepted
---

# The recovery-step module is for local effects only

ADR 0022 put the recovery rules in one shared module "that every worker uses, instead of
per-worker checkpoints". Building it (#487, #490) showed that the module earns its place where a
stopped step leaves local state that cannot tell what happened: a vendor run that may or may not
have edited the worktree, a reset that may or may not have run. There it records intent and
outcome, and ADR 0023 makes it fail-stop.

This ADR amends ADR 0022's scope. Two flows keep their own records and are not moved onto the
module:

- **PR opening** (`pr-opening-{issue}.json`): the intent is saved before the PR is created, and a
  restart reconciles with GitHub, which says exactly whether a matching PR exists, is open,
  merged or closed. Its follow-up steps can be repeated. Moving it to fail-stop would hand every
  stop after PR creation to the owner for nothing.
- **Conflict fix** (`conflict-fix-*` marker, `conflict-merge-*`, `conflict-publish-*`): one fix per
  PR head and base head, marked before the push; a restart aborts only the merge it recorded and
  reconciles a publish with the remote branch head, handing off when they disagree.

Both already follow ADR 0022's three rules against a state the runner can read exactly. Moving
them would change merge and push code for uniformity alone. A new flow uses the module when its
effect is local and cannot be read back exactly; one whose effect can be checked against GitHub
or a remote ref may keep its own record, as long as it follows those rules.
