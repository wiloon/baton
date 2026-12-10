---
status: accepted
---

# baton trusts no external agent identity on GitHub

baton trusts Cursor's GitHub identity next to the owner. A login matching
`[scheduling] cursor_login_re` (default `^(app/cursor|cursor(\[bot\])?)$`) can accept a spec and
post plan verdicts, has its comments kept in review and profile context, can start an issue that has
no `ready-for-agent`, and moves triage labels on scan issues. A PR it authors, or one on a branch
matching `cursor_branch_re` (`^cursor/`), is routed to review and attributed to the `cursor` vendor.
This dates from when Cursor's cloud agent worked on the repositories through GitHub.

That agent is no longer used. No `app/cursor` PR or comment has ever appeared in wiloon/baton, the
last one in wiloon/enx was on 2026-07-30, and SER8 has no `cursor/` branch. Cursor runs on SER8 as
the local `cursor-agent` CLI, which acts through the runner, and ADR 0040 replaces it with Grok. An
identity that nobody uses but that can still accept specs and start work is attack surface with no
benefit (#800).

Decision:

1. baton trusts no external agent identity. Only the owner's login authorizes, accepts, or has its
   comments kept as instructions; the pipeline's own identity is governed by ADR 0047.
2. `cursor_login_re` and `cursor_branch_re` are removed. A config that still sets either fails
   `--validate`, rather than staying as an empty default: one config line would otherwise restore
   owner-level trust for an identity nobody runs.
3. The triage-verdict path for scan issues goes with it, since scan is off and deprecated.
4. The review route for baton's own agent-branch PRs, which `pr_contract.route` calls `"cursor"`,
   stays for the owner's PRs only, under a vendor-neutral name.

A future external agent that acts on GitHub under its own identity needs a new decision.
