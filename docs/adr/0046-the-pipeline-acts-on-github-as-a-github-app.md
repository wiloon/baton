---
status: superseded by ADR-0047
---

# The pipeline acts on GitHub as a GitHub App; only the owner's login authorizes

The SER8 runner has been acting on GitHub as the owner: its PRs, comments, labels and follow-up
issues carry the owner's login, the same login the authorization checks trust (`ready-for-agent` by
the owner, sub-issues created by the owner, ADR 0035). GitHub can't tell the owner from the
pipeline, so the audit trail mixes them, and platform protections that need a second identity, such
as code-owner review of a PR the pipeline opened, can't work (#726).

The unattended pipeline acts as a GitHub App owned by the owner's account, installed only on the
repositories baton works on, with only the permissions it uses. The runner mints its short-lived
installation tokens and is the only process on SER8 that holds one. Agent CLIs keep no GitHub
token: they read untrusted issue and PR text, and a write token in their hands is the
prompt-injection path the sandbox exists to close. A machine user was rejected because it is a
full account with long-lived credentials.

Interactive owner sessions keep the owner's own login: what they do is the owner's act, confirmed
by the owner. Only the owner's login authorizes. A label the app's bot applies, or an issue it
creates or attaches, never counts as the owner's, whatever its marker says. With the identities
apart, owner review of security-boundary paths moves onto GitHub as CODEOWNERS and a ruleset
(#727), in addition to the runner's `owner_review_paths`.
