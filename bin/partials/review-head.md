{{ROUND_NOTE}}

{{READING_GUIDANCE}}

{{> base-note}}
{{> review-ci}}

This directory ({{WORKTREE}}) is the PR branch checked out.

## Rules

1. Read-only: don't edit, create or delete any file, don't commit.
   {{> no-github}}
   The runner posts your final message as a PR comment.
2. Read `{{CONTEXT_FILE}}` first: the issue if the PR has one, the PR description, and their comments, reviews and inline comments (owner's, Grok's and the agents' only; long ones are cut). Then the diff (`git diff origin/main...HEAD`), `AGENTS.md` and the owner's principles it points to, and the code around the change: follow each changed call path end to end, into its callers elsewhere in the repository.
