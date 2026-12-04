"""Recovery of an interrupted fix run (#503, ADR 0025): resume once, otherwise discard and hand off.

The record of a PR's fix launches is `fix-interrupted-<pr>.json` (an `Interruptions` record, the dev
worker's, so a dev record of the same issue never collides with it). It is cleared or handed off before
`Runner.dispatch_fixer` returns, so a record still present at the start of a tick means the runner stopped
in the middle of a fix: `stopped_fixes` hands that PR off before any worktree git, saved push or vendor.
"""
from pathlib import Path
import shutil
import time
import types

from . import dev, dispatch, handoff as owner_handoff, notify, recovery_step
from .common import Deferred, RestoreFailed, Resume

Handoff, Interruptions = recovery_step.Handoff, recovery_step.Interruptions
PREFIX = "fix-interrupted-"
REASON = "fix_run_failed"


def record_path(state, pr):
    return Path(state) / f"{PREFIX}{pr}.json"


def present(state):
    """The PR numbers whose record exists, `.stuck-*` copies excluded."""
    return sorted((path.name[len(PREFIX):-len(".json")] for path in Path(state).glob(f"{PREFIX}*.json")
                   if path.name[len(PREFIX):-len(".json")].isdecimal()), key=int)


def retire(path):
    """Move PATH to `<path>.stuck-<UTC timestamp>`, never over an earlier one."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target, n = path.with_name(f"{path.name}.stuck-{stamp}"), 0
    while target.exists():
        n += 1
        target = path.with_name(f"{path.name}.stuck-{stamp}-{n}")
    path.replace(target)


def hand_off(runner, pr, text, path):
    """Hand PR to the owner (one label write: agent-fix off, ready-for-human on), then retire the record
    only once that write succeeded: while agent-fix may still be on the PR the record stays (ADR 0025)."""
    labelled = []
    runner.handoff(pr, REASON, f"PR #{pr}: fix run interrupted", text, remove=("agent-fix",),
                   after_labels=lambda done: labelled.append(done.returncode == 0))
    if labelled == [True]:
        retire(path)
    return 1


def stale_text(runner, record):
    """What a record found without its run says; no git runs in the worktree."""
    if record.launches():
        return ("A fix launch did not close: the runner stopped during or right after it, so the vendor may "
                "have run. The runner never continues it: no vendor was started and nothing was run in the "
                "worktree. The worktree's state was not read because the run may have changed its git "
                f"control files. Run logs are in {runner.env.dirs.logs}.\n{record.describe_launches()}")
    if record.unfinished():
        return ("A discard of an interrupted run did not finish. The runner never resumes it: nothing was "
                f"changed in the worktree and no vendor was started.\n{record.describe()}")
    return ("The fix run was interrupted and its recovery ended without a result. No other vendor was "
            f"started.\n{record.describe()}")


def report(runner, pr, error=""):
    """The handoff text for PR, read from its record, so the in-process handoff and a later one say the
    same and the repeated one posts no second comment. ERROR stands in when the record holds no run."""
    try:
        record = Interruptions(record_path(runner.state, pr))
    except Handoff as exc:
        text = str(exc)
    else:
        text = stale_text(runner, record) if record.runs or not error else error
    return f"{text} https://github.com/{runner.repo}/pull/{pr}"


def check(runner, pr):
    """The start-of-work check: a record present hands the PR off. 1 when it did, None when no record."""
    path = record_path(runner.state, pr)
    if not path.exists():
        return None
    return hand_off(runner, pr, report(runner, pr), path)


def discard_and_stop(runner, pr, wt, record, vendor, out, why):
    """Back up the uncommitted part, reset the tree, then end in a Handoff naming the evidence."""
    shim = types.SimpleNamespace(log=notify.log, ctx=Path(runner.ctx))
    dev.discard_run(shim, runner.env.runtime.issue or pr, wt, record, "interrupted", vendor,
                           out.get("model") or "unknown", out.get("log", ""), final=True)
    raise Handoff(f"{vendor}'s fix run {why}. No other vendor was started.\n{record.describe()}")


def run(runner, pr, wt, vendor, prompt, tag, output, env, settings, hooks):
    """One fix dispatch with its recovery; returns the outcome of a run that did not end interrupted,
    raises Deferred (rc 75 of a first run) or Handoff (the discard ran, or could not)."""
    record = Interruptions(record_path(runner.state, pr))
    issue = runner.env.runtime.issue or pr

    def launch(role, prompt, tag, **options):
        dev.open_launch(None, issue, wt, record, role, vendor, tag)
        try:
            return dispatch.dispatch(vendor, "fix", prompt, tag, str(wt), settings, output, env, hooks,
                                     recover_interrupt=True, **options)
        except RestoreFailed:
            record.clear()
            raise

    out = launch("first", prompt, tag)
    if out["rc"] == 75:
        dev.close_launch(issue, wt, record)
        raise Deferred(vendor, out["defer"])
    if out.get("interrupted"):
        data = out.get("resume")
        if not data:
            discard_and_stop(runner, pr, wt, record, vendor, out, "was interrupted without a result line")
        resume = Resume(**data)
        try:
            time.sleep(owner_handoff.DELAYS[0])   # the first launch's entry stays open through the delay
            resumed = launch("resume", dev.INTERRUPTED_RESUME_NOTE, f"{tag}-resume", continues_step=True,
                             recovery="resume", resume=resume)
        finally:
            if resume.artifacts:
                shutil.rmtree(resume.artifacts, ignore_errors=True)
        if resumed["rc"] == 75 or resumed.get("interrupted"):
            discard_and_stop(runner, pr, wt, record, vendor, resumed if resumed.get("interrupted") else out,
                             "was interrupted and its resume did not finish")
        out = resumed
    record.clear()   # a result line, or an outcome dispatch does not call interrupted: the recovery is over
    return out
