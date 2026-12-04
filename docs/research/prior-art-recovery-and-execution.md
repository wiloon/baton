# Prior art: recovery after a crash, and where agent runs execute

Research date: 2026-12-04. Status: reference, not a decision. The decisions stay in `docs/adr/`.

baton keeps meeting two problems that mature projects have already solved in general form. Start
from these designs, and say in the issue or ADR which one a change follows or why it departs.

## 1. Recovery: durable execution

**baton's version.** ADR 0022 (intent before effect, reconcile on replay, keyed accounting), ADR
0015/0025 (resume an interrupted run once; the fix worker's redo with another vendor did not
converge, PR #479, #503) and ADR 0023 (an unfinished discard hands off). Each is a hand-written
part of a durable execution engine.

**The general form.** A durable execution engine records every step's input and result in an
event history; after a crash a worker replays the history, skips the finished steps and continues.
[Temporal](https://docs.temporal.io/) is the reference implementation.

What carries over to baton:

- **Steps with side effects are activities, and activities run at least once.** The engine
  guarantees a result is recorded once, not that the effect happens once; an activity may run, or
  partly run, several times. Make each effect idempotent, e.g. with a key built from the workflow
  and step identity ([Temporal: idempotency](https://temporal.io/blog/idempotency-and-durable-execution)).
  A `git reset`, a push or a vendor CLI's edits are such effects: no engine makes them atomic with
  the record, which is why ADR 0022 reconciles with the worktree instead of trusting the record.
- **Versioning of in-flight work.** Temporal Worker Versioning pins a workflow to the worker
  version it started on, or auto-upgrades it at safe points; an old version drains while pinned work
  still runs ([Worker Versioning](https://docs.temporal.io/production-deployment/worker-deployments/worker-versioning)).
  ADR 0026/0030 (releases side by side, at most two live) are the same model on a single host.
- **Agents on durable execution.** The Temporal + OpenAI Agents SDK integration runs the agent
  loop as a workflow and every model call or sandbox operation as an activity
  ([docs](https://docs.temporal.io/develop/python/integrations/openai-agents)). It needs agents
  written on the SDK; baton's vendor CLI runs are black boxes, so a CLI run can only be one
  activity and still restarts whole.

Adopting an engine would replace our own step records and replay code, not the idempotency work.
Reconsider it once runs execute in throwaway workspaces (section 2), when the remaining
orchestration is what is left to make durable.

## 2. Execution: one throwaway pod per run

**baton's version.** Agents run as the runner's user on SER8 in long-lived worktrees shared
between runs; the guard hook blocks pushes, tags and secret reads. Most crash windows in the
recovery work above come from that shared worktree (back up, reset, reattach, each step
interruptible). Exploration: #538.

**The general form.** Each run gets a fresh, isolated environment with a fresh clone, and is
thrown away afterwards. Discarding a run's uncommitted edits is then deleting the pod, and a redo
with another vendor is a new pod from the last pushed commit.

| Project | What to take from it |
|---|---|
| [Kelos](https://github.com/kelos-dev/kelos) (Apache-2.0) | Task = a Job pod with a `git-clone` init container; Session = a StatefulSet whose persistent volume keeps the workspace across pod replacement (fits ADR 0015's resume once); subscription logins as Secrets (`CLAUDE_CODE_OAUTH_TOKEN`, `CODEX_AUTH_JSON` with scheduled refresh); `agentGitHubToken: None` keeps the GitHub token out of the agent container and uses it only to clone; `runtimeClassName` for gVisor or Kata. |
| [Agent Sandbox](https://github.com/kubernetes-sigs/agent-sandbox) (Kubernetes SIG Apps) | Sandbox / SandboxTemplate / SandboxClaim / SandboxWarmPool: warm pools hide clone and install time; default-deny egress and no ServiceAccount token as the pod baseline. A runtime, not a pipeline. |
| Codex cloud (closed) and [openai/codex-universal](https://github.com/openai/codex-universal) | One base image with runtimes, a per-repository setup script, cached container state between tasks. |
| Claude Code on the web (closed) | Git credentials stay outside the sandbox; git traffic goes through a proxy ([announcement](https://www.anthropic.com/news/claude-code-on-the-web)). |

**What Kelos does not do, and why baton remains.** Kelos is driven by commands: in its own
self-development the maintainer comments `/kelos pick-up` or `/kelos review`, and each role has
one fixed vendor ([self-development](https://github.com/kelos-dev/kelos/blob/main/self-development/README.md)).
As of 2026-12-04 it has no quota-based vendor choice, no cross-vendor review beyond
configuration, no automatic handoff and no automatic retry. These are open proposals there, not
refusals: a budget policy (kelos-dev/kelos#355), task chaining (kelos-dev/kelos#283),
agent-initiated tasks (kelos-dev/kelos#829) and retry after CI failure (kelos-dev/kelos#369), so
Kelos may grow towards orchestration. baton's rule layer exists because no human sits between
its steps. 2,051 of Kelos's 2,119 commits come from one maintainer and its API is `v1alpha2`,
so a dependency on it sits behind a thin adapter.

**The property is the throwaway workspace, not Kubernetes.** A fresh clone (or a container) per
run on a single host gives the same discard-by-delete; a cluster adds isolation, scheduling and
image-based deploys on top. What a pod does not replace by itself: baton's own use of the
worktree (verify and gate hooks, conflict-fix merges, PR opening, contribution counting) and
re-attaching to a running step after the control plane restarts.

The earlier survey of orchestrators that could replace baton as a whole is
[agent-orchestration-landscape.md](agent-orchestration-landscape.md); it reached the same
"reference, not replacement" result for each candidate.

## Credit

Kelos and Agent Sandbox are Apache-2.0 like baton; Temporal's server and SDKs are MIT. Both licenses allow reuse in baton. A design taken from another
project is cited, with a link, in the ADR or PR that adopts it and added to this file. Code copied
from another project keeps its copyright and license notice, and its attribution goes into
`NOTICE`.
