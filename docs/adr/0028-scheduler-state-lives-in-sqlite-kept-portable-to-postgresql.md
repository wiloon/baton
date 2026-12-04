---
status: accepted
---

# Scheduler state lives in SQLite, kept portable to PostgreSQL

Runner state is many small JSON files, each with its own locking, and ADR 0022 kept it that way.
With several items per repository (ADR 0027), the scheduler has to claim an item, record what is
in flight and decide admission against it in one step, across processes of two releases (ADR
0026). Separate lock files make that awkward and easy to get wrong. #268 asked whether to move to
SQLite.

Decision:

1. **New scheduler state goes into SQLite**, one database on local disk in WAL mode, through the
   Python standard library. That state is item claims (item, slot, release, start), the in-flight
   view and the data admission reads. It is new data, so nothing is migrated.
2. **Existing state stays in its files for now.** That includes the recovery records behind ADR
   0022's module, cooldowns, quota snapshots and the files telemetry reads. Moving any of them is a
   later decision per dataset.
3. **Liveness stays with file locks** (ADR 0027). The database records claims but never decides
   whether a process is alive.
4. **Schema changes follow ADR 0026's side-by-side rule.** They are additive only (new tables, new
   nullable columns), applied by versioned migrations that the newer release runs. The older
   release ignores what it does not know. A change that cannot be additive is a release that
   drains.

**The way to PostgreSQL is kept open (owner, 2026-12-03).** The database is expected to move to
PostgreSQL later, so:

- One module owns every SQL statement. Callers see functions such as claim, release and
  in-flight, never a connection or SQL text.
- The SQL is the subset both engines run the same way: strict tables, explicit types, explicit
  transactions, `INSERT … ON CONFLICT`, and no SQLite-only functions, pragmas outside the module, or
  dynamic typing. Times are UTC.
- Migrations are plain SQL files, numbered, recorded in a migrations table, and written to run on
  both engines.
- The module's tests run against SQLite, plus PostgreSQL once it is the target.

On PostgreSQL, rule 3's file locks would hold only on one host. A multi-host move needs its own
decision on liveness (for example advisory locks). This narrows ADR 0022's "SQLite deferred" to
the datasets above.
