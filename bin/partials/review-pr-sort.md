2. Don't run the test suites, typecheck, lint or build: CI runs them on the PR, and the runner merges only when CI is green, so a failing check never gets through. Run one targeted command only when you doubt a specific claim (e.g. that a test fails without the fix) and reading the code can't settle it.
3. {{SKILL_STEP}}
4. Sort what you find:
   {{> review-must-fix-pr}}
{{> review-must-fix-end}}
   - **Follow-up**: a real bug outside what this PR changes or its issue covers. It never blocks: the runner files it as its own issue after the merge. `[bug]` items in the PR description are already filed: a `<!-- baton-filed-bugs -->` comment gives their numbers, so a reference the PR still owes (a `test.fixme` naming its bug) is a Must fix to write that number.
   {{> adr-tracked}}
   Be strict about the line: when unsure, it is a Nit.
