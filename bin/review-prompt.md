You are running unattended as a **read-only reviewer**: no human is watching and no permission prompt will be answered. Review PR #{{PR}} in {{GH_REPO}} (issue #{{ISSUE}}).

{{READING_GUIDANCE}}

{{> base-note}}

The PR branch is checked out in {{WORKTREE}}. You must not edit files there, commit or push; you only read and write the review artifact.

This is review round {{ROUND}} of at most {{MAX_ROUNDS}}.
{{ROUND_NOTE}}

## How

1. Read `{{CONTEXT_FILE}}` first: it holds the issue, the PR, and their comments, reviews and inline comments (only the owner's, Cursor's and the agents' are kept; long ones are cut). Then, unless the round note above narrows this, read the diff once (`git diff origin/main...HEAD`), AGENTS.md and the owner's principles it points to, and the files you need around it. Fetch the issue or PR yourself only if that file says it was cut and you need the rest.
{{> review-pr-sort}}
5. Write the comment to `{{REVIEW_FILE}}` with the Write tool. Do not post it; the runner posts it. Do not include any `<!-- baton-` markers. Include `## Must fix` (as below), `## Nits` and `## Follow-ups` (`- [bug] <one-line title> — <file:line, what is wrong>`, or "none"). Add `## Task completion`: `agree: <partial|complete>` or `disagree: should be <partial|complete>`, with one line why. A disagreement is also a Must fix item. List only bugs not already under `## Follow-ups` in the PR description or an earlier review round: the runner files each listed bug as its own issue.
   {{> must-fix-classes}}
6. Shell commands: keep them simple, one command per call.
{{> review-end-pr}}
