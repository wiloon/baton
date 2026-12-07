---
status: accepted
---

# The migration check recognises the old layout by its own names

Before every tick the runner refuses to start while single-repository state from before #327 is
still in the state root. Until now it decided what counts as that old state by elimination: every
root entry whose name is not on an allowlist of current runner-wide names (`GLOBAL_STATE`) was
treated as old state. Each new runner-wide file therefore had to be added to the allowlist, and
nothing checked it. Twice a missed name stopped every tick of every repository until a hotfix
shipped: `telemetry-enabled` in v0.2.1 (#541) and `digest-slot` in v0.3.0 (#632, v0.3.1). The first
of these is created by hand, so no test of the runner's own writes could have caught it.

Decision: the check names the old layout instead. The pre-#327 per-repository layout is historical
and fixed, so it is written down once as a pattern of its own names. Only an entry matching it blocks
the runner and is moved by the migration. Any other entry in the state root is left in place, and
the runner prints a warning naming it; it never stops a tick. The allowlist of current names goes
away, so adding a runner-wide file no longer touches the migration code.

Rejected: keep the allowlist and add a test that every name the runner writes is on it. It still
stops every repository on a name created by hand or missed by the test, which is the failure this
decision exists to remove.

Consequence: a stray or mistyped file in the state root is reported, not fatal. An old-layout name
that the pattern misses would stay unmigrated with only a warning; the implementation derives the
pattern from the code as it stood before #327 to keep that set complete.

Related: #633, #541, #632.
