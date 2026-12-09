# Agent notes for baton

Issue, PR and check conventions are in [CONTRIBUTING.md](CONTRIBUTING.md).

Labels and rules for parent, sub and decision issues: [CONTRIBUTING.md#issues-in-a-baton-run-repo](CONTRIBUTING.md#issues-in-a-baton-run-repo).

## ADRs

- **Keep ADRs short.** An ADR in `docs/adr/` is a few sentences: the context, the decision and why. Name a rejected option only where a reader would ask "why not X?". Implementation detail (module split, interfaces, steps, acceptance) goes in the issue, which stays editable; the ADR keeps only the decision. An accepted ADR may get wording, fact and link fixes, but its decision stays. A changed decision is a new ADR that names the ADR it supersedes and why; the old ADR stays in place with its status set to `Superseded by ADR-NNNN`. A new ADR that changes only some rules of an older one amends it instead: it names the rules it amends, and the older ADR stays in force for the rest, with `(amended by ADR NNNN)` added to its status and a closing line that points to the new ADR. At every status the body states only the current decision: what changed and why goes in the PR description and commit message, so an ADR has no `## Revision record` section. ADRs that already carry one keep it.
- **ADRs and issues link both ways.** An ADR in `docs/adr/` states its own context: it may cite the issue or PR that prompted it by number, as a reference, never as a stand-in for the context ("see #N for background"). A new decision gets a short decision issue (label `decision`, never `ready-for-agent`); its ADR PR closes it with `Closes #N`, and every issue that implements the decision is marked *blocked by* it with GitHub's issue dependencies, so it can carry `ready-for-agent` before the ADR merges (ADR 0038). Once the ADR merges, comment on the prompting issue with its path (`Decision recorded in docs/adr/NNNN-….md`); an issue opened to implement the ADR links back to it.

## Reuse before you write

- **Search first.** Before adding a function, helper or prompt text, search the repository for one that does the same job. Call it or extend it; don't copy it.
- **Shared steps stay shared.** A step that vendors share stays in the shared module that runs it, such as the denial retry in `dispatch._dispatch` (`baton/dispatch.py`). A vendor module (`*_cli.py`) supplies its CLI's formats, the evidence the shared step reads (such as `Run.denial`) and its capability flags (ADR 0007); it does not reimplement the step.
- **Prompt text** shared by role templates lives in `bin/partials/` and is pulled in with a `{{> name}}` line, never pasted.
- **Second real caller.** Extract only when a second real caller exists; no abstraction for a hypothetical one. For module design see `mattpocock-skills:codebase-design`.
- **Two copies in one change become one.** When you write the same guard, comparison or setup block a second time and both copies are the same behaviour that should change together, extract it before committing (a helper, a fixture or a builder) and call it from both places. This is a second real caller, so it does not break the rule above.
- **Tests share setup through fixtures and builders**, not copied arrange blocks; a parametrized test beats near-identical copies.
- **The clone check gates the change.** After committing, run `bash bin/dup-check.sh` (part of the CI command; CONTRIBUTING.md). It scans the committed `HEAD`, needs the base ref (`origin/main`) locally and does not fetch, and fails on any new clone of 5 lines and 50 tokens. Remove the clone; don't silence it (no ignore markers, no threshold or scope changes). Where a host configures a verify hook (#638), the runner repeats the checks before pushing.

## Prior art

- **Prior art first.** Before designing recovery after an interrupted or crashed step (resume, replay, idempotent effects) or how agent runs execute (pods, sandboxes, workspaces, credentials), read [docs/research/prior-art-recovery-and-execution.md](docs/research/prior-art-recovery-and-execution.md). The issue or ADR names the design it follows, or why it departs.
- **Credit what you borrow.** A design taken from another project is cited with a link in the ADR or PR that adopts it. Copied code keeps its copyright and license notice, and its attribution goes into `NOTICE`.
