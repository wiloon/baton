<!-- BEGIN generated from wiloon/baton docs/rules/reuse.md; edit the source -->
## Code reuse and shared responsibilities

Follow these rules alongside the repository’s reuse rules in `AGENTS.md` or the agent docs it points to.

- **Search first.** Before planning or changing code, search for existing implementations of the same responsibility and their callers, including outside the diff. Cover domain rules, APIs, UI, persistence, configuration, automation and tests.
- **One owner.** Reuse or extend the established implementation while preserving its contracts. Keep shared behavior in one implementation across callers, branches, states and entry points. Identify affected consumers and variants in the plan and verify equivalent behavior for each.
- **Second real caller.** Extract only when a second actual caller needs the same behavior. Count callers across existing code and the diff, including two copies introduced in one change. Share test setup through fixtures and builders, and parametrize near-identical tests. Keep abstractions proportionate to existing callers.
- **Review.** Compare the diff with existing code and with itself for literal and semantic duplication of responsibilities. Check the affected consumers and variants for consistent behavior.
- **Justified separate implementations.** Document the real constraint (such as independent deployment or distinct domain semantics) and how any shared behavior stays consistent. Preserve release compatibility and keep reuse within the scope of the change and repository.
<!-- END generated from wiloon/baton docs/rules/reuse.md -->
