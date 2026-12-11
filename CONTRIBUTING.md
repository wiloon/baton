# Contributing

Bug reports, feature requests and pull requests from forks are welcome.

## Issues

For a bug, include the baton revision, OS, Python and Bash versions, the enabled agent CLIs and
their versions, reproduction steps, and expected and observed behavior. For a feature, describe
the use case and the outcome you want. Remove tokens, private repository names, hostnames,
paths and prompt content from configuration and log excerpts.

Maintainers triage reports. Only the configured repository `owner` can authorize the unattended
queue by applying `ready-for-agent`; baton checks the label event's actor. Another maintainer's
label does not authorize a run. The owner must remove and reapply such a label. If the event
history cannot be read, the issue waits. The handoff labels still apply.
One design keeps one ADR. The spec loop revises the issue body and never adds an ADR or changes a
decision: it hands such a point to the owner under `### Decisions for the owner`.
Opening an issue does not authorize a run. Agents use the issue body and trusted account feedback;
maintainers relay any needed clarifications from contributors. Vulnerabilities follow
[SECURITY.md](SECURITY.md).

When an owner session drafts or edits an issue body outside the spec loop, include a single
marker line naming the drafting vendor and model:

```markdown
<!-- baton-author: vendor=claude model=claude-opus-5-5 -->
```

Place it on its own line (at the top of the body, or after a leading `<!-- baton-scan ... -->`
line). Replace the marker when a different session edits the body outside the spec loop. The
marker only steers spec reviewer selection toward another vendor and grants no authorization.

### Who wrote what the pipeline posts

The pipeline names the vendor and model of the agent run behind the text it posts. Authorship is
audit metadata for readers; authorization stays with the owner's login
([ADR 0047](docs/adr/0047-the-app-key-shares-the-runner-account-until-agents-are-isolated.md)).

- **Owner session**: the `baton-author` line above.
- **Pipeline role markers** keep their name, their vendor field and the field order, and end with
  a `model` field before the closing `-->`, for example
  `<!-- baton-review round=1 by=claude model=claude-opus-5-5 -->`. The model is the one the run
  reported: dispatch reports the model a Claude log shows unambiguously, and Cursor reports its
  pinned model. A run that reports none, or a malformed value, is written as `unknown`; the
  configured route is never substituted. Markers written before this field existed have no model
  field and are read as before.
- **Agent output** carries it. Today that is the code review and screenshot review comments, and
  the issues the runner files from them (side bugs, nits and follow-ups). Such an issue starts with
  a `baton-author` line only when every source of its items (reviews, and the PR text when an
  aggregate includes it) has one known vendor; the line names that vendor and, when every
  contributing source, review markers and any PR text alike, agrees on one known model, that
  model. A mixed or unknown source
  vendor omits the line; a known vendor with no agreed model, a legacy marker or a header that does
  not match the marker grammar gives `model=unknown`. The other agent posts (spec reviews and
  replies, fix replies, advisor comments, closing summaries) follow as they are converted.
- **Runner notices** (E2E gate result, local verification failures, owner actions, filed-bug links,
  handoffs, the split completion comment) keep their operational markers with no authorship field.

The vendor field of a spec marker still decides spec reviewer selection (a reviewer other than
the drafting vendor is preferred); the model field does not.

## Issues in a baton-run repo

- **Parent and sub-issues.** The owner labels only the parent `ready-for-agent`. Sub-issues the
  owner created inherit it at every depth and get no label of their own: a sub-issue of a
  sub-issue inherits when every link up to the labelled issue is owner-created. A hold label
  (`ready-for-human`, `needs-info`, `needs-verify`, `decision`) or an open blocker on a middle
  parent pauses everything below it. The pipeline never creates sub-issues,
  so no runner-created sub-issue inherits; a sub-issue created by anyone else needs the owner's
  own label, which then covers what is below it ([ADR 0021](docs/adr/0021-a-parent-waits-for-its-sub-issues-then-gets-a-closing-check.md),
  [ADR 0051](docs/adr/0051-a-parents-authorization-reaches-sub-issues-at-every-depth.md),
  [ADR 0043](docs/adr/0043-the-owner-splits-issues-at-planning-time-and-the-pipeline-never-splits.md)).
- **Closing check.** A parent is not dispatched while any sub-issue is open. Once all are closed,
  an authorized parent gets a closing check, which writes no code and either closes the parent
  with a summary or hands it to the owner with `ready-for-human`. A middle parent inherits its
  closing check the same way; once it has been closed and reopened it needs the owner's own label
  ([ADR 0021](docs/adr/0021-a-parent-waits-for-its-sub-issues-then-gets-a-closing-check.md),
  [ADR 0043](docs/adr/0043-the-owner-splits-issues-at-planning-time-and-the-pipeline-never-splits.md)).
- **`tracking`.** baton gives this label no meaning: it dispatches only issues with the owner's
  `ready-for-agent` (see `## Issues`). So `tracking` is only for a roadmap that is never
  dispatched, and a parent to dispatch gets `ready-for-agent`.
- **Decision issues.** A new decision gets a decision issue (label `decision`, never
  `ready-for-agent`) that its ADR PR closes; an issue that rests on it is marked *blocked by* that
  decision issue and may get `ready-for-agent` before the ADR merges, and runs once the decision
  issue closes
  ([ADR 0038](docs/adr/0038-a-decision-issue-blocks-implementation-until-its-adr-merges.md)).

## Pull requests

1. Fork the repository and create a branch in your fork.
2. Keep the change focused. Describe the problem, resulting behavior and relevant validation.
3. Run the checks below. Add regression coverage for behavior changes.
4. Open a PR against `main`. A maintainer reviews fork PRs and approves CI when required.

Fork PRs are supported as community contributions and reviewed manually. The unattended runner
only reviews eligible same-repository PRs from its configured trusted accounts; applying
`agent-review` to a fork PR does not grant it access to the runner host.

## Development checks

The production runner targets Linux with systemd, Bash, jq and GNU coreutils. The offline suite
passes on macOS; GNU sed comparisons are skipped when GNU sed is unavailable. `uv` installs the
Python version pinned in `.python-version`. The duplicate-code check runs jscpd through `npx`, so
Node (with npx) is a development prerequisite; its tests skip when `npx` is missing. `flock` is a
host prerequisite too: `bin/verify.sh` writes its verify records under it. Linux has it; macOS
installs it separately (for example `brew install flock`). The check
scans the committed `HEAD` and reports only clones the merge-base with `origin/main` (or
`origin/$GITHUB_BASE_REF`) does not have; it needs that ref locally and does not fetch.

```sh
uv run --frozen pytest -q
uv run --frozen python -m baton --config config.example.toml --validate
bash bin/dup-check.sh
gitleaks git --log-opts=--all --redact
```

The suite runs in parallel by default (pytest-xdist, `-n auto`). Run it through `uv run --frozen`,
which supplies the plugin from the dev dependencies. Use `-n 0` for targeted or debugging runs,
for example `uv run --frozen pytest -n 0 --pdb tests/test_review.py`.

The real telemetry integration tests look for Alloy in `ALLOY_BIN`, then `alloy`, then
`grafana-alloy` on PATH. Without one they skip locally but fail when `CI` is set; CI installs
pinned Alloy 1.20.1. They use ephemeral loopback listeners and need permission to start
Alloy and bind local ports. Other offline checks need no vendor subscription or live credentials.

Agent files (descriptions, replies, drafts) live in each repository's scratch directory under the
state directory ([README](README.md#agent-scratch-files)); take the path from `baton/scratch.py`
instead of naming a file under `/tmp`, and point the state directory at a temporary one in tests.

CI runs the offline suite on Linux. Live provider compatibility and a fresh-host installation
must be checked separately; the offline suite does not call the coding-agent services.

Keep deployment-specific configuration in an ignored `config.toml`, and use
`config.example.toml` for documented placeholders. Contributions use the project's Apache-2.0
license; retain applicable third-party notices.
