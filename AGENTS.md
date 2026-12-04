# Agent notes for baton

Issue, PR and check conventions are in [CONTRIBUTING.md](CONTRIBUTING.md).

## ADRs

- **Keep ADRs short.** An ADR in `docs/adr/` is a few sentences: the context, the decision and why. Name a rejected option only where a reader would ask "why not X?". Implementation detail (module split, interfaces, steps, acceptance) goes in the issue, which stays editable; the ADR keeps only the decision. An accepted ADR may get wording, fact and link fixes, but its decision stays. A changed decision is a new ADR that names the ADR it supersedes and why; the old ADR stays in place with its status set to `Superseded by ADR-NNNN`. A new ADR that changes only some rules of an older one amends it instead: it names the rules it amends, and the older ADR stays in force for the rest, with `(amended by ADR NNNN)` added to its status and a closing line that points to the new ADR. At every status the body states only the current decision: what changed and why goes in the PR description and commit message, so an ADR has no `## Revision record` section. ADRs that already carry one keep it.
- **ADRs and issues link both ways.** An ADR in `docs/adr/` states its own context: it may cite the issue or PR that prompted it by number, as a reference, never as a stand-in for the context ("see #N for background"). An ADR needs no issue of its own. Once the ADR merges, comment on the prompting issue with its path (`Decision recorded in docs/adr/NNNN-….md`); an issue opened to implement the ADR links back to it.

## Prior art

- **Prior art first.** Before designing recovery after an interrupted or crashed step (resume, replay, idempotent effects) or how agent runs execute (pods, sandboxes, workspaces, credentials), read [docs/research/prior-art-recovery-and-execution.md](docs/research/prior-art-recovery-and-execution.md). The issue or ADR names the design it follows, or why it departs.
- **Credit what you borrow.** A design taken from another project is cited with a link in the ADR or PR that adopts it. Copied code keeps its copyright and license notice, and its attribution goes into `NOTICE`.
