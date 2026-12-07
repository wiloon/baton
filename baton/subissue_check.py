"""The stale-facts check of a runner-created sub-issue before dev (ADR 0020, #484).

The split was reviewed as a whole, so a sub-issue gets no full spec review. Earlier siblings may have merged
since: one narrow, read-only pass reads the piece against the tick's `origin/main` in a temporary detached
checkout and answers with the ordinary `spec_review` verdicts (`SPEC: accept` with or without a facts note,
`SPEC: changes`), so no adapter needs a new kind."""
import json
from pathlib import Path

from . import git_retry, notify, pr as pr_helpers, prompts, recovery, spec, split
from .common import RestoreFailed, git

REASON = "spec_review_run_failed"
HANDOFF = "subissue_check_handoff"
ROLE = "spec_reviewer"
REPLY_CAP = spec.REPLY_CAP
PROCEED, STOP = "proceed", "stop"


class Outcome:
    """PROCEED with the accept verdict's body as the plan, or STOP (the owner has the issue)."""

    def __init__(self, kind, plan="", vendor=""):
        self.kind, self.plan, self.vendor = kind, plan, vendor


def is_child(runner):
    return runner.path("split-child").exists()


def parent_plan(runner):
    """The parent's accepted split plan as saved when the split was accepted, or a note when it is missing."""
    try:
        parent = json.loads(runner.path("split-child").read_text())["parent"]
    except (OSError, ValueError, KeyError, TypeError):
        return "(the parent's plan could not be read)"
    plan = split.load(Path(runner.state), parent)
    if not isinstance(plan, dict):
        return "(the parent's plan could not be read)"
    return json.dumps({"parent": parent, "pieces": plan["pieces"]}, indent=2)


def context_file(tick, issue, payload, runner):
    path = tick.ctx / f"issue-{issue}-subissue-check.md"
    path.write_text(f"<issue>\n# {payload['title']}\n\n{payload['body']}\n</issue>\n"
                    f"<parent-plan>\n{parent_plan(runner)}\n</parent-plan>\n")
    return path


def verdict_body(vendor, note):
    facts = f"\n\n### Corrected facts\n\n{note[:REPLY_CAP]}" if note else ""
    return f"<!-- baton-verdict: accept by={vendor} -->\n## Stale-facts check ({vendor}): accept{facts}"


def run(tick, env, runner, issue, payload):
    """Check the sub-issue; raise Deferred on a temporary block. The Outcome says whether dev goes on."""
    base = git(tick.repo_dir, "rev-parse", "origin/main") or ""

    def inputs(body):
        return {"issue": str(issue), "issue_body": recovery.feedback_digest(body), "base": base}

    def binding():
        """The issue as it reads now."""
        fresh, _ = spec.read_issue(env, issue, recovery=True)
        return None if fresh is None or not base else inputs(fresh["body"])

    # What the reviewer is given: a grant is fingerprinted on this body, never on a fresh read of the issue.
    reviewed = inputs(payload["body"]) if base else None

    def current():
        return reviewed is not None and binding() == reviewed

    def hand_off(text, reason=REASON, **kw):
        return runner.handoff(text, reason, **kw)

    picker = dict(mode="contrib", candidates=tick.all_vendors(), issue=str(issue), spec_followup=True)
    pending = recovery.resume(env, issue, issue, lambda reason: reason == REASON, binding, hand_off, role=ROLE,
                              **picker)
    if pending is False:
        return Outcome(STOP)
    vendor = pending[1] if pending else tick.pick_vendor(ROLE, "contrib", tick.all_vendors(), issue=issue, env=env)
    attempt = int(bool(pending))
    wt = Path(tick.wt_root) / f"subcheck-{issue}"
    while True:
        if attempt and not current():   # a retry would read the old body of an issue the owner has since edited
            recovery.clear(env, issue, issue)
            hand_off(f"The sub-issue changed while {vendor}'s stale-facts check was being retried.")
            return Outcome(STOP)
        out = dispatch_check(tick, env, runner, issue, payload, vendor, base, wt, binding, attempt)
        outcome = out["outcome"]
        # Only a successful run whose last line is exactly the verdict counts (not prose after an earlier one).
        verdict = spec.terminal_verdict(out["reply"], ("accept", "changes")) if out["rc"] == 0 else ""
        if verdict and not current():
            recovery.clear(env, issue, issue)
            hand_off(f"The sub-issue changed while {vendor}'s stale-facts check was running; its verdict is stale.")
            return Outcome(STOP)
        reply = spec.reply_text(out["reply"])
        if verdict == "accept":
            return accept(runner, env, issue, vendor, reply)
        if verdict == "changes":
            return changes(runner, env, issue, vendor, reply)
        why = (f"{vendor}'s stale-facts check of the sub-issue did not end in an accept or changes verdict "
               f"({outcome or 'no verdict'}; log {out.get('log', '')}).")
        # A split, a reject or no verdict is a failed run of this check; the same grant path as a failed review,
        # and the failed vendor is excluded from the retry, as in the accepted plan.
        result = recovery.request(
            env, issue, issue, REASON, ROLE, vendor, why,
            reviewed, binding, lambda text=why, **kw: hand_off(text, **kw), exclusions=(vendor,), **picker)
        if result is None:
            return Outcome(STOP)
        vendor, attempt = result[1], attempt + 1


def remove(repo_dir, wt):
    """Drop the temporary checkout; a missing one is not an error."""
    if wt.exists():
        removed = git_retry.worktree_remove(repo_dir, wt, capture_output=True, text=True)
        if removed.returncode != 0:
            notify.log(f"could not remove the sub-issue check's checkout {wt}: {removed.stderr.strip()}")


def dispatch_check(tick, env, runner, issue, payload, vendor, base, wt, binding, attempt):
    """One run of the check in a temporary detached checkout of BASE, removed afterwards."""
    git_dir = tick.repo_dir
    remove(git_dir, wt)
    added = git_retry.worktree_add_detached(git_dir, wt, base, capture_output=True, text=True)
    if added.returncode != 0:
        raise RuntimeError(f"could not check out origin/main for the sub-issue check: {added.stderr}")
    keep = False
    try:
        context = context_file(tick, issue, payload, runner)
        prompt = prompts.render(
            Path(str(env.config.paths.self_dir)) / "subissue-check-prompt.md",
            [("VENDOR", vendor), ("ISSUE", str(issue)), ("GH_REPO", runner.repo), ("WORKTREE", str(wt)),
             ("BASE_SHA", base), ("CONTEXT_FILE", str(context))], env=env)
        tag = f"issue-{issue}-subcheck" + (f"-retry{attempt}" if attempt else "")
        run_env = env.with_runtime(spec_followup=True)
        return spec.run_step(env, issue, binding, ROLE, vendor, "spec_review", prompt, tag, wt,
                             Path(str(env.config.paths.self_dir)) / "review-settings.json", "", run_env, runner.hooks)
    except RestoreFailed:
        keep = True   # the checkout is the owner's now: no further git operation on it (dispatch.dispatch)
        raise
    finally:
        if not keep:
            remove(git_dir, wt)


def accept(runner, env, issue, vendor, note):
    body = verdict_body(vendor, note.strip())
    posted = runner.gh("issue", "comment", issue, "--body", body)
    if posted.returncode != 0:
        runner.handoff(f"Could not post the stale-facts verdict{pr_helpers.why(posted)}.", "spec_accept_post_failed")
        return Outcome(STOP)
    recovery.clear(env, issue, issue)
    return Outcome(PROCEED, body, vendor)


def changes(runner, env, issue, vendor, reply):
    text = reply[:REPLY_CAP].strip() or "The check gave no explanation."
    note = (f"<!-- baton-note by={vendor} -->\n## Stale-facts check ({vendor}): changes\n\n{text}")

    def explain():
        posted = runner.gh("issue", "comment", issue, "--body", note)
        if posted.returncode != 0:
            notify.log(f"#{issue}: could not post the stale-facts note{pr_helpers.why(posted)}")

    recovery.clear(env, issue, issue)
    runner.handoff(f"{vendor}'s stale-facts check says the sub-issue needs a scope or acceptance change.",
                   HANDOFF, before_labels=explain)
    return Outcome(STOP)
