---
status: accepted
---

# Agent text keeps quoted runner markers as defanged text

Runner markers are HTML comments with the `baton-` prefix. The runner trusts only the ones it
writes itself (ADR 0008). Agent and owner text that quotes one is scrubbed before it is posted or
parsed, and each path chose its own scrub: `common.strip_markers` drops every line that contains the
prefix, and `common.defang_markers` drops only a line that starts with it and breaks the prefix in
every other line. Stripping kept losing real content, one path at a time: spec revision lines
(#651), spec text about markers (#671), owner checks in PR creation (#653), and a code review
Must fix that the fixer never saw, which ended PR #674 at `review_limit` (#681).

Decision:

1. Every path that posts or parses agent or owner text defangs it and never strips it. A line that
   starts with a marker is still dropped; a marker quoted inside a line keeps its text with the
   prefix broken, so no parser trusts it.
2. `strip_markers` stays only where the runner reads back text it wrote itself, and each such
   caller says why.
3. A test fails when an agent-output path calls `strip_markers`, so a new path cannot bring the
   bug back.

Why not keep fixing path by path: each fix is small, but every new path picks a scrub again and the
same loss returns. Defanging does not widen what a parser trusts, because trust comes from who
wrote the marker, not from whether its text survives.
