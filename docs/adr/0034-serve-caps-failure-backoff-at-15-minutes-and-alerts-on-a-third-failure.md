---
status: accepted
---

# serve caps failure backoff at 15 minutes and alerts on the third failure in a row

ADR 0011 lets a repository whose tick children keep failing back off to at most one hour, and
says nothing to the owner. A persistent failure (an expired token, a broken deploy key, a full
disk) therefore stops one repository for hours unnoticed, and once the cause is fixed it can still
sit idle for up to an hour. On SER8 from 2026-10-17 to 2026-12-02, 28 children exited 1, all on
`git fetch failed`, and no repository failed more than twice in a row: short blips are harmless.

This amends ADR 0011's failure rule. The wait still doubles from `serve.poll_seconds` for each
consecutive failure, but at most 15 minutes. On the third consecutive failure the supervisor sends
one alert (runner.log and Telegram, best effort) for that streak, and when an alerted streak ends
(the next exit is 0, 80 or 81) one notice that the repository is no longer failing. The notice
follows the alert attempt, not confirmed delivery, and says only that the failures stopped: a
child can exit 0 without doing work. The streak lives in supervisor memory and a restart resets
it, like the supervisor's other timers. Notifications never block scheduling.

Related: #468.
