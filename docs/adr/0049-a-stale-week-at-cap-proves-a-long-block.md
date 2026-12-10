---
status: accepted
---

# A stale week at the cap proves a long block once a probe could not refresh it

ADR 0015 made any reading that is not fresh a short block for the ADR 0002 same-vendor wait, so a
pick waits for the quota worker's refresh. An exhausted account cannot be refreshed that way: its
probe fails with the vendor's quota error and reports no windows. On 2026-12-09 Codex's week sat at
100% until Dec 13, every probe failed, and the reading stayed stale. Claude, the only vendor with
quota, waited on that "short" block for hours and the pipeline stopped (#788). A window's usage only
falls at its reset, so the stale snapshot already proved the block.

Decision: a stale reading stays a short block until a probe attempt made after its newest
observation has left it stale. From then on, it is a long block when its saved week is at the cap
and resets after `same_vendor_wait_max_minutes`, and a short block otherwise. A cooldown's horizon
likewise runs to the later of its end and such a week's reset. A probe that fails with the vendor's
quota error rests the vendor as a failed run does.

This amends ADR 0015's rule that a stale reading is always a short block; the rest of ADR 0015
stands.
