---
status: accepted
---

# The pipeline acts on GitHub as a GitHub App; its key shares the runner account until agents are isolated

The SER8 runner has been acting on GitHub as the owner: its PRs, comments, labels and follow-up
issues carry the owner's login, the same login the authorization checks trust (`ready-for-agent` by
the owner, sub-issues created by the owner, ADR 0035). GitHub can't tell the owner from the
pipeline, so the audit trail mixes them, and platform protections that need a second identity, such
as code-owner review of a PR the pipeline opened, can't work (#726).

ADR 0046 decided this and also said the runner is the only process on SER8 that holds an App token.
That can't hold today: agent CLIs, repository tests and hooks run under the runner's Unix account
(`SECURITY.md`, Execution boundary), so they can read a key file and a process environment that
account can read (#732, decision #755).

Decision:

1. The unattended pipeline acts as a GitHub App owned by the owner's account, installed only on the
   repositories baton works on, with only the permissions it uses. The runner mints short-lived
   installation tokens. A machine user is rejected: it is a full account with long-lived
   credentials.
2. Agent CLIs are given no GitHub token, and the App's private key lives outside every worktree,
   readable only by the runner's account, and `bin/guard.sh` denies agents its path. Until agent
   runs move to a separate account (#756), code running under the runner's account can still reach
   the key and tokens. This residual risk is accepted: it is narrower than today, where the same
   account holds the owner's broader personal token.
3. Interactive owner sessions keep the owner's own login: what they do is the owner's act. Only the
   owner's login authorizes. A label the App's bot applies, or an issue it creates or attaches,
   never counts as the owner's, whatever its marker says.
4. Owner review of security-boundary paths moves onto GitHub as CODEOWNERS and a ruleset (#727), in
   addition to the runner's `owner_review_paths`.

This supersedes ADR 0046. A new ADR supersedes this one when agent runs can no longer read the key
or the tokens.
