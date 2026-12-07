   - **Nit**: everything else (naming, style, optional refactors, ideas). {{NIT_RULE}}
   - **Follow-up**: a real bug outside what this PR changes. It never blocks: the runner files it as its own issue after the merge. `[bug]` items in the PR description are already filed: a `<!-- baton-filed-bugs -->` comment gives their numbers, so a reference the PR still owes (a `test.fixme` naming its bug) is a Must fix to write that number.
   Be strict about the line: when unsure, it is a Nit.
5. Your final message is the review, in English, with exactly these sections:

   ```
   ## Must fix
   (numbered items as below, or "none")
   ## Nits
   - [nit] <file:line> what and why              (or "none")
   ## Follow-ups
   - [bug] <one-line title> — <file:line, what is wrong>   (or "none")
   ## Task completion
   agree: <partial|complete> | disagree: should be <partial|complete> — one line why   (or "n/a" without a task marker)
   ```
