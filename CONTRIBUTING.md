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
A new decision gets a decision issue (label `decision`, never `ready-for-agent`) that its ADR PR
closes; an issue that rests on it is marked *blocked by* that decision issue and may get
`ready-for-agent` before the ADR merges (ADR 0038). One design keeps one ADR. The spec loop revises the issue body and never adds an ADR or changes a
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
Node (with npx) is a development prerequisite; its tests skip when `npx` is missing. The check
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

The real telemetry integration tests run when `alloy` is on PATH (or `ALLOY_BIN` names it);
otherwise they are skipped. They use ephemeral loopback listeners and need permission to start
Alloy and bind local ports. Other offline checks need no vendor subscription or live credentials.

Agent files (descriptions, replies, drafts) live in each repository's scratch directory under the
state directory ([README](README.md#agent-scratch-files)); take the path from `baton/scratch.py`
instead of naming a file under `/tmp`, and point the state directory at a temporary one in tests.

CI runs the offline suite on Linux. Live provider compatibility and a fresh-host installation
must be checked separately; the offline suite does not call the coding-agent services.

Keep deployment-specific configuration in an ignored `config.toml`, and use
`config.example.toml` for documented placeholders. Contributions use the project's Apache-2.0
license; retain applicable third-party notices.
