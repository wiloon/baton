---
status: accepted
---

# A nightly run never locks other repositories

ADR 0003 has the nightly run take every repository lock, all or none, because "such checks may bind
fixed ports". So one repository's nightly stops every repository's ticks while it runs, and a busy
tick anywhere makes the night skip. Two facts no longer support that (owner, 2026-12-03):

- SER8's CPU and memory have room for a nightly next to the tick children, so resources are not a
  reason to run a nightly alone.
- Fixed ports are already kept apart between repositories, because ticks of different repositories
  run side by side today (#296: ENX binds :3000 and :8091, tomeshelf a free port, baton none). A
  nightly's fixed port can only collide with its own repository's checks.

Decision:

1. **A nightly takes no other repository's lock.** It never stops or waits for another repository's
   ticks.
2. **A repository's nightly is exclusive by default.** It excludes only its own repository's ticks,
   as today for that repository: its repository lock now, and all of that repository's items under
   ADR 0027. A repository whose nightly binds no fixed port and writes no shared fixed path declares
   it non-exclusive (`nightly_exclusive = false`). That nightly takes no repository lock and runs
   alongside its own ticks too. Clone-level Git collisions with those ticks are retried (#508).
3. **Every nightly is visible to the drain.** While it runs, it holds its own `nightly.lock` for its
   repository. Maintenance `status` lists it. A drain (`on --wait`, a release that must drain under
   ADR 0026), `baton.migrate` and preflight wait for it or take it, as they do for the other work
   locks.
4. **The schedule does not change.**

This amends ADR 0003's rule that the nightly run takes every repository lock. `baton.migrate` still
takes all of them.
