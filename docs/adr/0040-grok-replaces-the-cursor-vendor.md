---
status: accepted
---

# Grok replaces the Cursor vendor

Cursor became Grok Build on 2026-11-30 ([announcement](https://grok.com/news/cursor-is-now-grok-build)).
Its terminal agent is now the `grok` CLI, which runs Cursor's agent harness under Grok's own
interface: other flags, its own home (`~/.grok`) and login, and no `auto` model. `cursor-agent`
still works and offers `update --channel grok` as the way over, but nothing says how long it stays.
The account baton uses is on unified xAI billing, so Cursor and Grok draw on one weekly allowance.

baton replaces its Cursor vendor with a Grok vendor that runs `grok`. The vendor id becomes `grok`
in configuration, state, telemetry and the Grafana dashboard; old Cursor history keeps its name and
markers that say `cursor` read as `grok`. The Cursor adapter is removed rather than kept beside
Grok; rolling back is a revert. Grok's quota and login come from `grok agent stdio` (ACP) and its
`_x.ai/billing` extension method, which reports the weekly credit use and period end without a
prompt, or "Authentication required" when logged out. The method is not in the public docs, so a
CLI that drops it must surface as a failed probe; a documented way replaces it once one exists.

The runner host installs the official `grok` release with its package manager and logs it in with
`grok login`, instead of `cursor-agent update --channel grok`: the channel switch repoints
`cursor-agent` itself to Grok at once, which would break the Cursor runs before the adapter changes,
and on SER8 it had already failed because mise, not the Cursor installer, owns the binary.

Related: #657, #659, #660.
