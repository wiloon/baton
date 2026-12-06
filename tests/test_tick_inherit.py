"""The tick's use of inherited authorization for native sub-issues (#482): assignment, fresh-start
recheck, manual entry and dev recovery."""
import pytest
from test_tick import ctx, env, issue, issues, label_event, label_history  # noqa: F401  (fixtures)

from baton import dev, spec, tick


def inherited_world(ctx, monkeypatch, author="owner", attached_by="owner", parent_by="owner"):
    """Parent 7 (labelled by PARENT_BY) with the open sub-issue 11."""
    issues(ctx, ready=[issue(7, labels=["ready-for-agent"])])
    label_history(ctx, 7, [label_event(1, parent_by)])
    base = "api repos/owner/app/issues"
    ctx.gh.answers[f"{base}/7/sub_issues?per_page=100"] = [[{"number": 11, "state": "open"}]]
    ctx.gh.answers[f"{base}/11/parent"] = {"number": 7}
    ctx.gh.answers[f"{base}/11/timeline?per_page=100"] = [[
        {"event": "parent_issue_added", "actor": {"login": attached_by}}]]
    ctx.gh.answers["issue view"] = lambda args: {
        "number": 11, "author": {"login": author}, "body": "scope", "labels": [], "state": "OPEN",
        "blockedBy": {"nodes": [], "totalCount": 0}}
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")


def test_a_supervisor_assignment_of_an_inherited_child_starts_and_a_foreign_one_does_not(ctx, monkeypatch):
    inherited_world(ctx, monkeypatch)
    assert ctx.make().assigned_ready("11")
    inherited_world(ctx, monkeypatch, author="stranger")
    assert not ctx.make().assigned_ready("11")


def test_a_fresh_start_rechecks_the_parents_label_but_a_resume_does_not(ctx, monkeypatch):
    inherited_world(ctx, monkeypatch)
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    t = ctx.make()
    assert t.candidates() == [11]
    label_history(ctx, 7, [label_event(1, "owner"), label_event(2, "owner", "unlabeled")])   # the parent lost it
    assert t.start("11") is None and started == []
    assert "no longer inherits #7" in ctx.log()
    monkeypatch.setattr(tick.Tick, "has_saved_runs", lambda self, issue: True)
    t.start("11")
    assert started == ["11"]


def test_a_forced_run_takes_an_inherited_child_and_refuses_a_foreign_one(ctx, monkeypatch, capsys):
    inherited_world(ctx, monkeypatch)
    ctx.gh.answers["pr list"] = ""   # no open PR on its branch
    assert ctx.make("11").forced_issue() == "11"
    inherited_world(ctx, monkeypatch, attached_by="stranger")
    ctx.gh.answers["pr list"] = ""
    with pytest.raises(tick.Stop):
        ctx.make("11").forced_issue()
    assert "needs the ready-for-agent label" in capsys.readouterr().err


def test_every_tick_resumes_incomplete_split_plans_before_admission(ctx, monkeypatch):
    from baton import split, subissues

    t = ctx.make()
    split.save(t.state, 7, {"parent": 7, "pieces": [], "created": []})
    resumed = []
    monkeypatch.setattr(subissues, "resume", lambda api, repo, state, **kw: resumed.append((repo, state)))
    t.pick_issue()
    assert resumed == [(t.gh_repo, t.state)]


@pytest.mark.parametrize("attached_by, bound", [("owner", True), ("stranger", False)])
def test_dev_recovery_binds_an_inherited_child_without_its_own_label(ctx, monkeypatch, attached_by, bound):
    inherited_world(ctx, monkeypatch, attached_by=attached_by)
    monkeypatch.setattr(dev.spec, "read_issue", lambda env, issue, **kw: ({"labels": []}, False))
    monkeypatch.setattr(dev, "issue_binding", lambda wt, issue, branch, fresh: "binding")
    t = ctx.make()
    assert dev.live_issue_binding(t, t.env, "/wt", "11", "agent/issue-11") == ("binding" if bound else None)


def runner_world(ctx, monkeypatch, plan_parent="7"):
    """Parent 7 owner-authorized, with the runner-created sub-issue 11 recorded in a complete plan whose
    parent is saved as Spec saves it: a string."""
    from baton import split

    inherited_world(ctx, monkeypatch, author="runner", attached_by="runner")
    body = f"{split.child_marker('owner/app', 7, 'a')}\nscope"
    ctx.gh.answers["issue view"] = lambda args: {
        "number": 11, "author": {"login": "runner"}, "body": body, "labels": [], "state": "OPEN",
        "blockedBy": {"nodes": [], "totalCount": 0}}
    t = ctx.make()
    split.save(t.state, 7, {"parent": plan_parent, "pieces": [], "created": {"a": 11}, "complete": True})
    return t


def test_a_runner_created_child_with_a_string_parent_record_is_admitted_everywhere(ctx, monkeypatch):
    t = runner_world(ctx, monkeypatch)
    assert t.child_authorized("11") and t.child_authorized(11)
    assert t.assigned_ready("11")                     # eligible_candidates reads the plan records
    assert t.candidates() == [11]
    ctx.gh.answers["pr list"] = ""
    assert ctx.make("11").forced_issue() == "11"
    monkeypatch.setattr(dev.spec, "read_issue", lambda env, issue, **kw: ({"labels": []}, False))
    monkeypatch.setattr(dev, "issue_binding", lambda wt, issue, branch, fresh: "binding")
    assert dev.live_issue_binding(t, t.env, "/wt", "11", "agent/issue-11") == "binding"


def test_a_saved_run_of_an_inherited_child_resumes_after_its_parent_lost_the_label(ctx, monkeypatch):
    t = runner_world(ctx, monkeypatch)
    started = []
    monkeypatch.setattr(dev, "run", lambda tick, n: started.append(n) or 80)
    label_history(ctx, 7, [label_event(1, "owner"), label_event(2, "owner", "unlabeled")])
    t.pick_issue()
    assert started == []                              # a fresh dispatch is refused
    (t.state / "dev-interrupted-11.json").write_text("{}")
    monkeypatch.setattr(tick.Tick, "has_saved_runs", lambda self, issue: str(issue) == "11")
    t.pick_issue()
    assert started == ["11"]
