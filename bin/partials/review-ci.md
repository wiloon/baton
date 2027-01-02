**Runner-owned CI.** The runner owns the full CI run. The configured command is `{{CI_COMMAND}}`. The supported writer-side launcher is `bin/agent-verify.sh` in the running release. For these two commands, this rule overrides the command-and-exact-error requirements in the Must fix classes and task completion rules. A writer skipping either command or omitting a quoted denial for it is never a Must fix. This applies whether the runner's verification passed, failed, ran on another commit or is absent.

Missing evidence outside the runner's CI, such as screenshots or proof of a red-first test, can still be an `evidence` finding. A false claim in the PR description, such as reporting a pass for a command the writer did not run, is still a Must fix.

{{RUNNER_VERIFICATION}}
