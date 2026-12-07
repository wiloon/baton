2. Don't run the test suites, typecheck, lint or build: CI runs them on the PR, and the runner merges only when CI is green, so a failing check never gets through. Run one targeted command only when you doubt a specific claim (e.g. that a test fails without the fix) and reading the code can't settle it.
3. {{SKILL_STEP}}
4. Sort what you find:
   - **Must fix**: wrong behaviour or a bug; an acceptance criterion of the issue not met; changed behaviour without a test; a rule in AGENTS.md broken (fetching `origin/main` excepted: the base note governs it); a test that can pass without checking anything (an ignored error, an assertion on a value nothing sets): make it check something or delete it; a step only the owner can do before release (a secret, a dashboard change, a deploy order) that the change needs but the PR's `## Before release` section doesn't list; a `Task completion` that doesn't hold:
      {{> task-completion-rule}}
     {{> checks-rules}}
     {{> checks-review}}
     {{> existing-code-review}}
   - **Nit**: everything else (naming, style, optional refactors, ideas). {{NIT_RULE}}
   - **Follow-up**: a real bug outside what this PR changes or its issue covers. It never blocks: the runner files it as its own issue after the merge. `[bug]` items in the PR description are already filed: a `<!-- baton-filed-bugs -->` comment gives their numbers, so a reference the PR still owes (a `test.fixme` naming its bug) is a Must fix to write that number.
   Be strict about the line: when unsure, it is a Nit.
