---
status: accepted
---

# Serve children run in one slice, which is the emergency abort

ADR 0011 makes `systemctl --user kill baton-serve` the immediate abort: it signals every process in
the unit, so every tick child and agent CLI stops at once. #517 starts each serve child in its own
transient scope (`systemd-run --user --scope`), so that restarting the supervisor leaves running
items to finish (ADR 0026). The children then live outside `baton-serve.service`, and that command
would reach only the supervisor.

Decision: the supervisor starts every child scope in one slice, `baton-children.slice`
(`systemd-run --slice=baton-children.slice`). `systemctl --user kill baton-children.slice` is the
immediate abort for every running child and everything it spawned; `systemctl --user stop
baton-children.slice` ends them for good. To stop the supervisor as well, run the same command on
`baton-serve`. systemd creates the slice when the first scope names it, so nothing extra is
installed. This amends ADR 0011: its abort rule now names the slice, and its rule that systemd also
kills the children when the supervisor dies no longer holds, since the children outlive it by design.

Rejected: matching the scopes by name (`systemctl --user kill 'baton-child-*.scope'`). It needs no
slice, but the abort then depends on a glob typed under pressure, where one wrong character stops
nothing.

Related: #517, #672.
