"""owner-action is a hold label (ADR 0053): the issue and everything below it never start."""
import subprocess

import pytest
from test_tick import ctx, env, issue, issues  # noqa: F401  (fixtures)

from baton import checkpoint, dev, handoff, spec, tick

BASE = "api repos/owner/app/issues"


def world(ctx, monkeypatch, *, held=(), closed=(), parents=None, ready=(8,)):
    """Open issues HELD carry owner-action, CLOSED ones are closed with it; PARENTS maps child to parent."""
    issues(ctx, ready=[issue(n, labels=["ready-for-agent"]) for n in ready])
    for n, parent in (parents or {}).items():
        ctx.gh.answers[f"{BASE}/{n}/parent"] = {"number": parent}

    def view(args):
        n = int(args[2])
        carried = n in held or n in closed
        return {"state": "CLOSED" if n in closed else "OPEN", "labels": [{"name": "owner-action"}] if carried else [],
                "author": {"login": "owner"}, "blockedBy": {"nodes": [], "totalCount": 0}}
    ctx.gh.answers["issue view"] = view
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    return started


def candidates(ctx):
    return ctx.make().candidates()


def test_an_issue_with_owner_action_is_not_listed(ctx):
    issues(ctx, ready=[issue(7, labels=["ready-for-agent", "owner-action"]), issue(8, labels=["ready-for-agent"])])
    assert candidates(ctx) == [8]


def test_a_descendant_under_an_open_owner_action_ancestor_is_not_listed_until_it_closes(ctx, monkeypatch):
    world(ctx, monkeypatch, held=(5,), parents={8: 6, 6: 5})
    assert candidates(ctx) == []
    assert "#8: skipped; #5 carries owner-action (ADR 0053)" in ctx.log()
    world(ctx, monkeypatch, closed=(5,), parents={8: 6, 6: 5})   # a closed ancestor has no effect
    assert candidates(ctx) == [8]


def test_a_sub_issue_of_an_owner_action_parent_does_not_inherit(ctx):
    issues(ctx, ready=[issue(7, labels=["ready-for-agent", "owner-action"])])
    ctx.gh.answers[f"{BASE}/7/sub_issues?per_page=100"] = [[{"number": 11, "state": "open"}]]
    assert candidates(ctx) == []


@pytest.mark.parametrize("stderr, expected", [("gh: Not Found (HTTP 404)", [8]), ("gh: HTTP 500 server error", [])])
def test_a_failed_parent_read_lists_the_issue_only_when_it_is_a_404(ctx, monkeypatch, stderr, expected):
    world(ctx, monkeypatch)

    def gh(*args, **kwargs):
        if args[0] == "api" and args[1].endswith("/parent"):
            return subprocess.CompletedProcess(args, 1, "", stderr)
        return ctx.gh(*args, **kwargs)
    monkeypatch.setattr(tick.pr_helpers, "gh", gh)
    assert candidates(ctx) == expected


@pytest.mark.parametrize("held, parents", [((7,), {}), ((5,), {7: 6, 6: 5})])
def test_a_manual_run_of_an_owner_action_issue_or_its_child_stops_with_the_reason(
        ctx, monkeypatch, capsys, held, parents):
    started = world(ctx, monkeypatch, held=held, parents=parents, ready=(7,))
    ctx.gh.answers["pr list"] = ""
    with pytest.raises(tick.Stop) as stop:
        ctx.make("7").forced_issue()
    assert stop.value.rc == 2
    assert "carries owner-action (ADR 0053)" in capsys.readouterr().err
    assert started == []


def test_pending_spec_work_of_an_owner_action_issue_starts_nothing_and_stays(ctx, monkeypatch):
    started = world(ctx, monkeypatch, held=(7,), ready=(7,))
    resumed = []
    monkeypatch.setattr(tick.Tick, "resume_spec", lambda self, n: resumed.append(n) or 80)
    t = ctx.make()
    path = handoff.retry_path(t.env, "7", handoff.SPEC_REVIEW_POST, "7")
    path.write_text("{}")
    assert t.resume_specs(only={"7"}) is None
    assert resumed == [] and started == [] and path.exists()
    assert "#7: skipped; #7 carries owner-action (ADR 0053)" in ctx.log()


def test_a_saved_pr_review_under_an_owner_action_ancestor_starts_no_vendor_and_keeps_the_checkpoint(ctx, monkeypatch):
    world(ctx, monkeypatch, held=(5,), parents={7: 5}, ready=())
    ctx.gh.answers["pr view"] = "OPEN"
    loops = []
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, *args, **kwargs: loops.append(args) or 0)
    t = ctx.make()
    path = t.state / "review-pending-30"
    checkpoint.write(path, {"ISSUE": "7", "wt": "/x", "pr": "30", "step": "review"})
    assert t.pending_review(path) == 0
    assert loops == [] and path.exists()
    assert "PR #30: review waits; #5 carries owner-action (ADR 0053)" in ctx.log()
