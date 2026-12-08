"""A parent waits for its sub-issues (#483, ADR 0021): one guard at every entry point that would start
an issue, on the fake GitHub client."""
import pytest
from test_inherit import REPO, api, plan, world
from test_tick import (  # noqa: F401  (fixtures)
    ctx, env, issue, issues, label_event, label_history, numbered, queue,
)

from baton import dev, eligibility, handoff, spec, split, tick

BASE = "api repos/owner/app/issues"
SUBS = f"{BASE}/7/sub_issues?per_page=100"


def parent_world(ctx, monkeypatch, children=((11, "open"),), labels=("ready-for-agent",)):
    """Owner-authorized parent 7 with CHILDREN [(number, state)]; started issues are recorded."""
    issues(ctx, ready=[issue(7, labels=list(labels))])
    ctx.gh.answers[SUBS] = [[{"number": n, "state": s} for n, s in children]]
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    return started


def test_a_tick_never_starts_a_parent_with_an_open_sub_issue_and_logs_it(ctx, monkeypatch):
    started = parent_world(ctx, monkeypatch)
    t = ctx.make()
    assert t.start("7") is None
    assert started == []
    assert "#7: skipped; has open sub-issues" in ctx.log()


def test_an_unreadable_sub_issue_read_starts_nothing(ctx, monkeypatch):
    started = parent_world(ctx, monkeypatch)
    ctx.gh.answers[SUBS] = lambda args: None
    assert ctx.make().start("7") is None
    assert started == []
    assert "#7: skipped; its sub-issues cannot be read" in ctx.log()


def forced_refusal(ctx, capsys):
    """What a manual run of issue 7 prints on stderr when it is refused (it must stop)."""
    ctx.gh.answers["pr list"] = ""
    ctx.gh.answers["issue view"] = {"labels": [{"name": "claude-found"}], "author": {"login": "owner"},
                                    "blockedBy": {"nodes": [], "totalCount": 0}}
    with pytest.raises(tick.Stop):
        ctx.make("7").forced_issue()
    return capsys.readouterr().err


def test_a_manual_run_of_a_waiting_parent_prints_the_line_and_stops(ctx, monkeypatch, capsys):
    parent_world(ctx, monkeypatch)
    assert "#7: skipped; has open sub-issues" in forced_refusal(ctx, capsys)


def test_a_pending_spec_step_of_a_waiting_parent_is_not_continued(ctx, monkeypatch):
    started = parent_world(ctx, monkeypatch)
    ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": []}
    resumed = []
    monkeypatch.setattr(tick.Tick, "resume_spec", lambda self, n: resumed.append(n) or 80)
    t = ctx.make()
    handoff.retry_path(t.env, "7", handoff.SPEC_REVIEW_POST, "7").write_text("{}")
    assert t.resume_specs(only={"7"}) is None
    assert resumed == [] and started == []
    assert handoff.retry_path(t.env, "7", handoff.SPEC_REVIEW_POST, "7").exists()
    assert "#7: skipped; has open sub-issues" in ctx.log()
    ctx.gh.answers[SUBS] = [[]]   # once it has no open sub-issue, the step continues
    t.tried.clear()
    t.resume_specs(only={"7"})
    assert resumed == ["7"]


def test_a_supervisor_assignment_of_a_waiting_parent_does_not_start(ctx, monkeypatch):
    parent_world(ctx, monkeypatch)
    assert not ctx.make().assigned_ready("7")


@pytest.mark.parametrize("state, line", [
    ("incomplete", "#7: skipped; its split plan is not complete"),
    ("damaged", "#7: skipped; its split plan cannot be read"),
])
def test_a_present_incomplete_or_damaged_split_plan_makes_the_parent_wait(ctx, monkeypatch, state, line):
    started = parent_world(ctx, monkeypatch, children=[(11, "closed")])
    t = ctx.make()
    if state == "incomplete":
        split.save(t.state, 7, {"parent": 7, "pieces": [], "created": {}, "complete": False})
    else:
        split.plan_path(t.state, 7).write_text("{not json")
    assert t.start("7") is None
    assert started == []
    assert line in ctx.log()


def test_a_sub_issue_with_an_unknown_state_is_an_unreadable_response(ctx, monkeypatch):
    started = parent_world(ctx, monkeypatch)
    ctx.gh.answers[SUBS] = [[{"number": 11}]]
    assert ctx.make().start("7") is None
    assert started == []
    assert "#7: skipped; its sub-issues cannot be read" in ctx.log()
    ctx.gh.answers[SUBS] = [[{"number": 11, "state": "weird"}]]
    assert ctx.make().start("7") is None
    assert started == []


@pytest.mark.parametrize("children", [[(11, "open")], [(11, "closed")], None])
def test_a_damaged_split_plan_is_reported_whatever_the_sub_issues_say(ctx, monkeypatch, children):
    started = parent_world(ctx, monkeypatch, children=children or ())
    if children is None:
        ctx.gh.answers[SUBS] = lambda args: None
    t = ctx.make()
    split.plan_path(t.state, 7).write_text("{not json")
    assert t.start("7") is None
    assert started == []
    assert "#7: skipped; its split plan cannot be read" in ctx.log()
    if children == [(11, "open")]:
        assert "#7: skipped; has open sub-issues" in ctx.log()
    if children is None:
        assert "#7: skipped; its sub-issues cannot be read" in ctx.log()


def test_the_loader_tells_a_missing_plan_from_a_damaged_one(tmp_path):
    assert split.load(tmp_path, 7) is None
    split.plan_path(tmp_path, 7).write_text("{")
    assert split.load(tmp_path, 7) is split.DAMAGED


def open_child_during_spec(ctx):
    """A spec_loop stub that succeeds only after a sub-issue of 7 has opened."""
    def spec_loop(self, n, session=None):
        ctx.gh.answers[SUBS] = [[{"number": 11, "state": "open"}]]
        return True
    return spec_loop


def test_a_child_opened_while_the_spec_ran_stops_a_resumed_spec_before_dev(ctx, monkeypatch):
    started = parent_world(ctx, monkeypatch, children=())
    monkeypatch.setattr(tick.Tick, "spec_loop", open_child_during_spec(ctx))
    assert ctx.make().resume_spec("7") == 80
    assert started == []
    assert "#7: skipped; has open sub-issues" in ctx.log()


def test_a_child_opened_while_the_spec_ran_stops_dev_run_after_the_spec(ctx, monkeypatch):
    real = dev.run
    parent_world(ctx, monkeypatch, children=())
    monkeypatch.setattr(dev.restart, "fresh_start", lambda t, n, *a: ("agent/issue-7", "/wt"))
    monkeypatch.setattr(spec.Spec, "issue_payload", lambda self: {"comments": []})
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: None)
    monkeypatch.setattr(spec, "accept_pending", lambda env, n, listed=None: True)
    monkeypatch.setattr(tick.Tick, "spec_loop", open_child_during_spec(ctx))
    t = ctx.make()
    assert real(t, "7") == 80
    assert "#7: skipped; has open sub-issues" in ctx.log()


@pytest.mark.parametrize("p0", [False, True])
def test_the_scheduler_skips_a_waiting_parent_and_starts_its_sub_issue(ctx, queue, p0):
    mark = ("P0",) if p0 else ()
    queue.setup(ready=numbered((7, *mark)), p0=[7, 11] if p0 else [])
    ctx.gh.answers[SUBS] = [[{"number": 11, "state": "open"}]]
    ctx.gh.answers["issue view"] = {"number": 11, "state": "OPEN", "author": {"login": "owner"}, "body": "plain",
                                    "labels": [{"name": n} for n in mark], "blockedBy": {"nodes": [], "totalCount": 0}}
    ctx.gh.answers[f"{BASE}/11/parent"] = {"number": 7}
    ctx.gh.answers[f"{BASE}/11/timeline?per_page=100"] = [[{"event": "parent_issue_added", "actor": {"login": "owner"}}]]
    queue.run()
    assert queue.ran == ["dev 11"]
    assert ("#11: starting (P0)" in ctx.log()) == p0   # the P0 pass starts it, not ordinary scheduling
    assert "#7: skipped; has open sub-issues" in ctx.log()


def test_split_plan_states(tmp_path):
    assert split.plan_status(tmp_path, 7) == "none"
    split.save(tmp_path, 7, {"pieces": [], "complete": True})
    assert split.plan_status(tmp_path, 7) == "complete"
    split.save(tmp_path, 7, {"pieces": []})
    assert split.plan_status(tmp_path, 7) == "incomplete"
    split.plan_path(tmp_path, 7).write_text("[]")
    assert split.plan_status(tmp_path, 7) == "damaged"


def test_an_inherited_sub_parent_with_an_open_sub_issue_is_not_admitted(tmp_path):
    state = tmp_path / "s"
    gh = world(state, children={11: {}, 12: {}})
    gh.answers[api("issues/11/sub_issues?per_page=100")] = [[{"number": 21, "state": "open"}]]
    gh.answers[api("issues/12/sub_issues?per_page=100")] = [[{"number": 22, "state": "closed"}]]
    lines = []
    found = [c.number for c in eligibility.ready_candidates(gh, REPO, owner="alice", state=state, log=lines.append)]
    assert found == []   # a closed-out sub-parent needs its own owner label for its closing check
    assert "#11: skipped; has open sub-issues" in lines


def test_an_unreadable_sub_parent_read_admits_no_child(tmp_path):
    gh = world(tmp_path / "s", children={11: {}})
    gh.answers[api("issues/11/sub_issues?per_page=100")] = lambda args: None
    lines = []
    assert eligibility.ready_candidates(gh, REPO, owner="alice", state=tmp_path / "s", log=lines.append) == []
    assert "#11: skipped; its sub-issues cannot be read" in lines


def test_a_listed_issue_with_a_damaged_split_plan_is_not_admitted(tmp_path):
    state = tmp_path / "s"
    gh = world(state)
    gh.answers[api("issues/7/sub_issues?per_page=100")] = [[{"number": 3, "state": "closed"}]]
    state.mkdir(exist_ok=True)
    split.plan_path(state, 7).write_text("{")
    lines = []
    assert eligibility.ready_candidates(gh, REPO, owner="alice", state=state, log=lines.append) == []
    assert "#7: skipped; its split plan cannot be read" in lines
